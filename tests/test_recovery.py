from app.jobs import JobStore, Worker
from app.signing import verify


def test_restart_fails_unfinished_jobs_and_notifies(tmp_path, monkeypatch):
    sent = []

    class R:
        status_code = 200

    monkeypatch.setattr("app.jobs.httpx.post", lambda url, json, headers, timeout: sent.append(json) or R())
    store = JobStore(tmp_path)
    job, _ = store.create("k1", "http://n8n/w", "")
    store.update(job["id"], status="running")
    Worker(store, "s").recover()
    assert store.get(job["id"])["status"] == "failed"
    assert verify("s", sent[0]["payload"], sent[0]["timestamp"], sent[0]["signature"])
    assert '"status":"failed"' in sent[0]["payload"]
