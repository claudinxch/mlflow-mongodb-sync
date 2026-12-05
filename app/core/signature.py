"""HMAC-SHA256 signature verification for MLflow webhook deliveries.

MLflow signs ``f"{delivery_id}.{timestamp}.{payload}"`` with HMAC-SHA256 and
sends ``v1,<base64 digest>`` in the X-MLflow-Signature header.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

SIGNATURE_PREFIX = "v1,"
DEFAULT_TOLERANCE_S = 300


def compute_signature(
    secret: str, delivery_id: str, timestamp: str, raw_body: bytes
) -> str:
    """Return the ``v1,<base64>`` signature for the given delivery."""
    signed_content = f"{delivery_id}.{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).digest()
    return SIGNATURE_PREFIX + base64.b64encode(digest).decode("ascii")


def verify_signature(
    secret: str,
    raw_body: bytes,
    delivery_id: str | None,
    timestamp: str | None,
    signature: str | None,
    *,
    now: float | None = None,
    tolerance_s: int = DEFAULT_TOLERANCE_S,
) -> bool:
    """Return True only if the headers are present, fresh, and the signature matches.

    Never raises; any malformed input yields False.
    """
    if not delivery_id or not timestamp or not signature:
        return False
    if not signature.startswith(SIGNATURE_PREFIX):
        return False

    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False

    current = time.time() if now is None else now
    if abs(current - ts) > tolerance_s:
        return False

    expected = compute_signature(secret, delivery_id, timestamp, raw_body)
    return hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8"))
