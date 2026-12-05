import os

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

from app.core.signature import (  # noqa: E402
    DEFAULT_TOLERANCE_S,
    SIGNATURE_PREFIX,
    compute_signature,
    verify_signature,
)

SECRET = "whsec_test_secret"
DELIVERY_ID = "delivery-123"
TIMESTAMP = "1700000000"
BODY = b'{"event":"model_version_created","data":{"name":"m"}}'
NOW = float(TIMESTAMP)


def _sig(secret=SECRET, delivery_id=DELIVERY_ID, timestamp=TIMESTAMP, body=BODY):
    return compute_signature(secret, delivery_id, timestamp, body)


def test_constants():
    assert SIGNATURE_PREFIX == "v1,"
    assert DEFAULT_TOLERANCE_S == 300


def test_valid_signature_passes():
    assert verify_signature(SECRET, BODY, DELIVERY_ID, TIMESTAMP, _sig(), now=NOW)


def test_wrong_secret_fails():
    sig = _sig(secret="other")
    assert not verify_signature(SECRET, BODY, DELIVERY_ID, TIMESTAMP, sig, now=NOW)


def test_tampered_body_fails():
    tampered = BODY.replace(b"m", b"x")
    assert not verify_signature(SECRET, tampered, DELIVERY_ID, TIMESTAMP, _sig(), now=NOW)


def test_missing_prefix_fails():
    sig = _sig().removeprefix(SIGNATURE_PREFIX)
    assert not verify_signature(SECRET, BODY, DELIVERY_ID, TIMESTAMP, sig, now=NOW)


def test_wrong_prefix_fails():
    sig = "v2," + _sig().removeprefix(SIGNATURE_PREFIX)
    assert not verify_signature(SECRET, BODY, DELIVERY_ID, TIMESTAMP, sig, now=NOW)


def test_missing_headers_fail():
    sig = _sig()
    assert not verify_signature(SECRET, BODY, None, TIMESTAMP, sig, now=NOW)
    assert not verify_signature(SECRET, BODY, DELIVERY_ID, None, sig, now=NOW)
    assert not verify_signature(SECRET, BODY, DELIVERY_ID, TIMESTAMP, None, now=NOW)
    assert not verify_signature(SECRET, BODY, "", TIMESTAMP, sig, now=NOW)


def test_expired_timestamp_fails():
    assert not verify_signature(
        SECRET, BODY, DELIVERY_ID, TIMESTAMP, _sig(), now=NOW + 301
    )


def test_expired_timestamp_at_boundary_passes():
    assert verify_signature(
        SECRET, BODY, DELIVERY_ID, TIMESTAMP, _sig(), now=NOW + 300
    )


def test_future_timestamp_beyond_tolerance_fails():
    assert not verify_signature(
        SECRET, BODY, DELIVERY_ID, TIMESTAMP, _sig(), now=NOW - 301
    )


def test_non_integer_timestamp_fails():
    ts = "1700000000.5"
    sig = _sig(timestamp=ts)
    assert not verify_signature(SECRET, BODY, DELIVERY_ID, ts, sig, now=NOW)
    assert not verify_signature(SECRET, BODY, DELIVERY_ID, "abc", _sig(), now=NOW)


def test_custom_tolerance():
    assert not verify_signature(
        SECRET, BODY, DELIVERY_ID, TIMESTAMP, _sig(), now=NOW + 11, tolerance_s=10
    )


def test_matches_mlflow_generator():
    from mlflow.webhooks.delivery import _generate_hmac_signature

    payload = BODY.decode("utf-8")
    expected = _generate_hmac_signature(SECRET, DELIVERY_ID, TIMESTAMP, payload)
    assert compute_signature(SECRET, DELIVERY_ID, TIMESTAMP, BODY) == expected
    assert verify_signature(
        SECRET, BODY, DELIVERY_ID, TIMESTAMP, expected, now=NOW
    )
