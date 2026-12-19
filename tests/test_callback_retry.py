from app.jobs import JobStore, Worker
from app.signing import verify


def test_callback_retries_until_n8n_is_waiting(tmp_path, monkeypatch):
    """n8n answers 409 until its Wait node is reached; the engine keeps trying."""
    answers = [409, 404, 200]
    calls = []

    class R:
        def __init__(self, code):
            self.status_code = code

    def fake_post(url, json, headers, timeout):
        calls.append(json)
        return R(answers[len(calls) - 1])

    monkeypatch.setattr("app.jobs.httpx.post", fake_post)
    monkeypatch.setattr("app.jobs.time.sleep", lambda s: None)
    store = JobStore(tmp_path)
    worker = Worker(store, "s")
    job, _ = store.create("k1", "http://n8n/w", "")
    jid = job["id"]
    worker.callback(jid, {"job_id": jid, "status": "done"})
    assert len(calls) == 3
    last = calls[-1]
    assert verify("s", last["payload"], last["timestamp"], last["signature"])
    assert store.get(jid)["callback_status"] == "http_200"
