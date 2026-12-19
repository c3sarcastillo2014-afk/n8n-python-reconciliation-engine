"""HMAC-SHA256 signatures for the callback to n8n.

signature = hex(HMAC_SHA256(secret, f"{timestamp}.{payload}")) where payload is the exact JSON
string sent in the body field "payload". The receiver rejects bad signatures and timestamps
older than max_age seconds (default 300).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time


def sign(secret: str, payload: str, timestamp: int | None = None) -> tuple[int, str]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    mac = hmac.new(secret.encode(), f"{ts}.{payload}".encode(), hashlib.sha256).hexdigest()
    return ts, mac


def verify(secret: str, payload: str, timestamp, signature: str, max_age: int = 300, now: float | None = None) -> bool:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    now = time.time() if now is None else now
    if abs(now - ts) > max_age:
        return False
    _, expected = sign(secret, payload, ts)
    return hmac.compare_digest(expected, str(signature or ""))


def signed_envelope(secret: str, body: dict, timestamp: int | None = None) -> tuple[dict, dict]:
    """Return (json_body, headers) ready to POST."""
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True, default=str)
    ts, sig = sign(secret, payload, timestamp)
    return ({"payload": payload, "timestamp": ts, "signature": sig},
            {"X-Recon-Timestamp": str(ts), "X-Recon-Signature": sig})
