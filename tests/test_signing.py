import time

from app.signing import sign, signed_envelope, verify

SECRET = "test-secret"


def test_valid_signature():
    env, headers = signed_envelope(SECRET, {"job_id": "j1", "status": "done"})
    assert verify(SECRET, env["payload"], env["timestamp"], env["signature"])
    assert headers["X-Recon-Signature"] == env["signature"]


def test_tampered_payload_rejected():
    env, _ = signed_envelope(SECRET, {"amount": 10})
    assert not verify(SECRET, env["payload"].replace("10", "99"), env["timestamp"], env["signature"])


def test_wrong_secret_rejected():
    env, _ = signed_envelope(SECRET, {"a": 1})
    assert not verify("other", env["payload"], env["timestamp"], env["signature"])


def test_expired_signature_rejected():
    old = int(time.time()) - 301
    ts, sig = sign(SECRET, "{}", old)
    assert not verify(SECRET, "{}", ts, sig)
    ts, sig = sign(SECRET, "{}", int(time.time()) - 299)
    assert verify(SECRET, "{}", ts, sig)


def test_garbage_timestamp_rejected():
    assert not verify(SECRET, "{}", "yesterday", "abc")
