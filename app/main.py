"""Reconciliation service: n8n uploads three CSV exports, gets a job id back at once,
and is called back (signed) on its Wait node's resume URL when the Excel report is ready."""
from __future__ import annotations

import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from .jobs import JobStore, Worker
from .loaders import BadFileError, quick_validate
from .signing import verify_request

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

HMAC_SECRET = os.getenv("HMAC_SECRET", "")
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
MAX_FILE_MB = float(os.getenv("MAX_FILE_MB", "15"))
ALLOWED_HOSTS = {h.strip().lower() for h in os.getenv("CALLBACK_ALLOWED_HOSTS", "").split(",") if h.strip()}
REWRITE_FROM = os.getenv("CALLBACK_REWRITE_FROM", "")  # e.g. public n8n base URL
REWRITE_TO = os.getenv("CALLBACK_REWRITE_TO", "")      # e.g. http://n8n:5678 (internal Docker DNS)
ALLOW_TEST_DELAY = os.getenv("ALLOW_TEST_DELAY", "false").lower() == "true"

store: JobStore | None = None
worker: Worker | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global store, worker
    if not HMAC_SECRET:
        raise RuntimeError("HMAC_SECRET must be set")
    store = JobStore(DATA_DIR)
    worker = Worker(store, HMAC_SECRET, ALLOW_TEST_DELAY)
    worker.recover()
    yield


app = FastAPI(
    title="Reconciliation Engine",
    version="1.0.0",
    description="Matches web-shop orders, card-processor charges/payouts and bank deposits; "
                "flags what does not reconcile and builds an Excel report for the accountant.",
    lifespan=lifespan,
)


def require_signature(
    request: Request,
    x_recon_timestamp: str = Header(default="", alias="X-Recon-Timestamp"),
    x_recon_signature: str = Header(default="", alias="X-Recon-Signature"),
):
    """Every call is signed and expires in 5 minutes: no static API key travels or gets logged.

    signature = hex(HMAC_SHA256(HMAC_SECRET, f"{timestamp}.req.{METHOD}.{path}"))
    """
    if not verify_request(HMAC_SECRET, request.method, request.url.path, x_recon_timestamp, x_recon_signature):
        raise HTTPException(status_code=401, detail="Missing, invalid or expired request signature.")


def _check_resume_url(url: str) -> str:
    if REWRITE_FROM and url.startswith(REWRITE_FROM):
        url = REWRITE_TO + url[len(REWRITE_FROM):]
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise HTTPException(422, "resume_url must be an http(s) URL.")
    if ALLOWED_HOSTS and u.hostname.lower() not in ALLOWED_HOSTS:
        raise HTTPException(422, "resume_url host is not allowed.")
    return url


async def _read_limited(f: UploadFile, label: str) -> bytes:
    limit = int(MAX_FILE_MB * 1024 * 1024)
    data = await f.read(limit + 1)
    if len(data) > limit:
        raise BadFileError(f"The {label} file is larger than {MAX_FILE_MB:g} MB.")
    return data


@app.get("/health", tags=["ops"])
def health():
    return {"status": "ok"}


@app.post("/jobs", status_code=202, dependencies=[Depends(require_signature)], tags=["jobs"])
async def create_job(
    orders: UploadFile = File(..., description="Orders export (Shopify-style CSV)"),
    payments: UploadFile = File(..., description="Card processor balance export (Stripe-style CSV)"),
    bank: UploadFile = File(..., description="Bank statement CSV"),
    resume_url: str = Form(..., description="n8n Wait node resume URL ($execution.resumeUrl)"),
    idempotency_key: str = Form("", description="Same key = same job, never a duplicate"),
    idempotency_header: str = Header(default="", alias="Idempotency-Key"),
    label: str = Form("", description="Free text, e.g. who uploaded the files"),
    test_delay_seconds: float = Form(0.0, description="Only honoured when ALLOW_TEST_DELAY=true"),
    test_callback: str = Form("", description="Only with ALLOW_TEST_DELAY=true: 'bad_signature' or 'expired' to test the receiver"),
):
    key = (idempotency_key or idempotency_header).strip()
    if not key or len(key) > 200 or not re.fullmatch(r"[\w.:\-]+", key):
        raise HTTPException(422, "An idempotency key (letters, digits, . : _ -) is required.")
    url = _check_resume_url(resume_url)
    try:
        blobs = {"orders": await _read_limited(orders, "orders"),
                 "payments": await _read_limited(payments, "payments"),
                 "bank": await _read_limited(bank, "bank")}
        # validate up front so the uploader gets a clear message right away
        for kind, data in blobs.items():
            quick_validate(data, kind)
    except BadFileError as exc:
        return JSONResponse(status_code=422, content={"error": "bad_file", "detail": str(exc)})
    job, created = store.create(key, url, label[:200])
    if not created:
        return JSONResponse(status_code=200, content=_public(job) | {"duplicate": True})
    d = store.job_dir(job["id"])
    d.mkdir(parents=True, exist_ok=True)
    for name, data in blobs.items():
        (d / f"{name}.csv").write_bytes(data)
    tamper = test_callback if test_callback in ("bad_signature", "expired") else ""
    worker.submit(job["id"], delay=min(max(test_delay_seconds, 0.0), 3600.0), tamper=tamper)
    return _public(job) | {"duplicate": False}


def _public(job: dict) -> dict:
    return {"job_id": job["id"], "status": job["status"], "created_at": job["created_at"],
            "finished_at": job.get("finished_at"), "error": job.get("error"),
            "totals": json.loads(job["totals"]) if job.get("totals") else None}


@app.get("/jobs/{job_id}", dependencies=[Depends(require_signature)], tags=["jobs"])
def get_job(job_id: str):
    job = store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    return _public(job)


@app.get("/jobs/{job_id}/report", dependencies=[Depends(require_signature)], tags=["jobs"])
def get_report(job_id: str):
    job = store.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    if job["status"] != "done":
        raise HTTPException(409, f"Report not ready (status: {job['status']}).")
    path = store.job_dir(job_id) / "report.xlsx"
    return FileResponse(path, filename=f"reconciliation_{job_id}.xlsx",
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.exception_handler(Exception)
async def unhandled(_req: Request, exc: Exception):
    logging.getLogger("recon").exception("unhandled: %s", exc)
    return JSONResponse(status_code=500, content={"error": "internal_error"})
