"""SQLite job store (idempotency + status) and the background worker."""
from __future__ import annotations

import gc
import json
import logging
import sqlite3
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .engine import ISSUE_LABELS, ISSUE_TYPES, reconcile
from .loaders import BadFileError, load_bank, load_orders, load_stripe
from .report import build_report
from .signing import signed_envelope

log = logging.getLogger("recon")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JobStore:
    def __init__(self, data_dir: Path):
        self.dir = data_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = self.dir / "jobs.sqlite3"
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute("""create table if not exists jobs(
                id text primary key, idempotency_key text unique not null, status text not null,
                created_at text not null, started_at text, finished_at text, resume_url text,
                error text, totals text, callback_status text, label text)""")

    def _conn(self):
        c = sqlite3.connect(self.db, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def create(self, key: str, resume_url: str, label: str) -> tuple[dict, bool]:
        """Return (job, created). Same idempotency key never creates a second job."""
        with self._lock, self._conn() as c:
            row = c.execute("select * from jobs where idempotency_key=?", (key,)).fetchone()
            if row:
                return dict(row), False
            jid = "job_" + uuid.uuid4().hex[:16]
            c.execute("insert into jobs(id, idempotency_key, status, created_at, resume_url, label) values (?,?,?,?,?,?)",
                      (jid, key, "queued", now_iso(), resume_url, label))
            return dict(c.execute("select * from jobs where id=?", (jid,)).fetchone()), True

    def get(self, jid: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("select * from jobs where id=?", (jid,)).fetchone()
            return dict(row) if row else None

    def update(self, jid: str, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock, self._conn() as c:
            c.execute(f"update jobs set {cols} where id=?", (*fields.values(), jid))

    def unfinished(self) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("select * from jobs where status in ('queued','running')")]

    def job_dir(self, jid: str) -> Path:
        return self.dir / "jobs" / jid


class Worker:
    def __init__(self, store: JobStore, hmac_secret: str, test_delay_allowed: bool = False):
        self.store = store
        self.secret = hmac_secret
        self.test_delay_allowed = test_delay_allowed
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recon")  # one job at a time keeps memory bounded

    def submit(self, jid: str, delay: float = 0.0, tamper: str = ""):
        if not self.test_delay_allowed:
            delay, tamper = 0.0, ""
        self.pool.submit(self._run, jid, delay, tamper)

    def _run(self, jid: str, delay: float, tamper: str = ""):
        job = self.store.get(jid)
        d = self.store.job_dir(jid)
        self.store.update(jid, status="running", started_at=now_iso())
        try:
            if delay:
                time.sleep(delay)
            res = reconcile(load_orders((d / "orders.csv").read_bytes()),
                            load_stripe((d / "payments.csv").read_bytes()),
                            load_bank((d / "bank.csv").read_bytes()))
            build_report(res, d / "report.xlsx")
            top = []
            for t in ISSUE_TYPES:
                for it in res.issues[t][:3]:
                    top.append({"type": ISSUE_LABELS[t], "ref": it["key"], "explanation": it["explanation"]})
            totals = dict(res.totals, examples=top)
            (d / "totals.json").write_text(json.dumps(totals, indent=2, default=str))
            self.store.update(jid, status="done", finished_at=now_iso(), totals=json.dumps(totals, default=str))
            del res
            gc.collect()
            self.callback(jid, {"job_id": jid, "status": "done", "totals": totals}, tamper=tamper)
        except BadFileError as exc:
            self._fail(jid, str(exc))
        except Exception as exc:  # noqa: BLE001
            log.error("job %s failed: %s", jid, traceback.format_exc())
            self._fail(jid, f"Internal error while reconciling ({type(exc).__name__}).")

    def _fail(self, jid: str, msg: str):
        self.store.update(jid, status="failed", finished_at=now_iso(), error=msg)
        self.callback(jid, {"job_id": jid, "status": "failed", "error": msg})

    def callback(self, jid: str, body: dict, tamper: str = ""):
        job = self.store.get(jid)
        url = job and job.get("resume_url")
        if not url:
            return
        status = "not_sent"
        # n8n only accepts the call once its Wait node is reached. A form run can need a few
        # seconds before that (the form page round-trip), so retry any non-2xx for about a minute.
        delays = [1, 2, 4, 8, 15, 30]
        for attempt in range(len(delays) + 1):
            envelope, headers = signed_envelope(self.secret, body)
            if tamper == "bad_signature":  # test hook: a forged callback
                envelope["signature"] = headers["X-Recon-Signature"] = "0" * 64
            elif tamper == "expired":  # test hook: correctly signed but 10 minutes old
                envelope, headers = signed_envelope(self.secret, body, timestamp=int(time.time()) - 600)
            try:
                r = httpx.post(url, json=envelope, headers=headers, timeout=15)
                status = f"http_{r.status_code}"
                if r.status_code < 300:
                    break
            except httpx.HTTPError as exc:
                status = f"error_{type(exc).__name__}"
            if attempt < len(delays):
                time.sleep(delays[attempt])
        self.store.update(jid, callback_status=status)

    def recover(self):
        """Jobs cut off by a restart are failed and n8n is told (it is still waiting)."""
        for job in self.store.unfinished():
            self._fail(job["id"], "The reconciliation service restarted while this job was running. Please resubmit.")
