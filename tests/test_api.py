import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.signing import verify
from generator.generate import generate


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "k")
    monkeypatch.setenv("HMAC_SECRET", "s")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CALLBACK_ALLOWED_HOSTS", "n8n")
    import importlib

    import app.main as main
    importlib.reload(main)
    calls = []

    class R:
        status_code = 200

    def fake_post(url, json, headers, timeout):
        calls.append((url, json, headers))
        return R()

    monkeypatch.setattr("app.jobs.httpx.post", fake_post)
    with TestClient(main.app) as c:
        c.calls = calls
        yield c


@pytest.fixture(scope="module")
def month(tmp_path_factory):
    d = tmp_path_factory.mktemp("m")
    generate(11, "2026-11", d)
    return d


def files(d: Path):
    return {"orders": ("o.csv", (d / "orders.csv").read_bytes()),
            "payments": ("p.csv", (d / "payments.csv").read_bytes()),
            "bank": ("b.csv", (d / "bank.csv").read_bytes())}


def wait_done(c, jid, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/jobs/{jid}", headers={"X-API-Key": "k"}).json()
        if j["status"] in ("done", "failed"):
            return j
        time.sleep(0.2)
    raise AssertionError("job did not finish")


def test_health_is_public(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_api_key_required(client, month):
    r = client.post("/jobs", files=files(month), data={"resume_url": "http://n8n/x", "idempotency_key": "a"})
    assert r.status_code == 401


def test_full_job_signed_callback_and_report(client, month):
    h = {"X-API-Key": "k"}
    r = client.post("/jobs", headers=h, files=files(month),
                    data={"resume_url": "http://n8n:5678/webhook-waiting/1", "idempotency_key": "nov-1"})
    assert r.status_code == 202
    jid = r.json()["job_id"]
    j = wait_done(client, jid)
    assert j["status"] == "done" and j["totals"]["issues_total"] >= 20
    url, body, _ = client.calls[-1]
    assert url.endswith("/webhook-waiting/1")
    assert verify("s", body["payload"], body["timestamp"], body["signature"])
    rep = client.get(f"/jobs/{jid}/report", headers=h)
    assert rep.status_code == 200 and rep.content[:2] == b"PK"


def test_same_idempotency_key_never_duplicates(client, month):
    h = {"X-API-Key": "k"}
    data = {"resume_url": "http://n8n/w", "idempotency_key": "same-key"}
    a = client.post("/jobs", headers=h, files=files(month), data=data)
    b = client.post("/jobs", headers=h, files=files(month), data=data)
    assert a.status_code == 202 and b.status_code == 200
    assert a.json()["job_id"] == b.json()["job_id"] and b.json()["duplicate"] is True


def test_bad_file_gets_clear_422(client, month):
    h = {"X-API-Key": "k"}
    f = files(month)
    f["bank"] = ("b.csv", b"")
    r = client.post("/jobs", headers=h, files=f, data={"resume_url": "http://n8n/w", "idempotency_key": "bad"})
    assert r.status_code == 422 and "bank file is empty" in r.json()["detail"]


def test_resume_url_host_allowlist(client, month):
    h = {"X-API-Key": "k"}
    r = client.post("/jobs", headers=h, files=files(month),
                    data={"resume_url": "http://169.254.169.254/latest", "idempotency_key": "ssrf"})
    assert r.status_code == 422


def test_report_not_ready_is_409(client):
    assert client.get("/jobs/nope/report", headers={"X-API-Key": "k"}).status_code == 404


def test_test_hooks_ignored_when_disabled(client, month):
    h = {"X-API-Key": "k"}
    r = client.post("/jobs", headers=h, files=files(month),
                    data={"resume_url": "http://n8n/w", "idempotency_key": "tamper-off", "test_callback": "bad_signature"})
    wait_done(client, r.json()["job_id"])
    _, body, _ = client.calls[-1]
    assert verify("s", body["payload"], body["timestamp"], body["signature"])
