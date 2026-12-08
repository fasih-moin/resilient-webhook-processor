import hmac

import pytest

from verify import verify_signature, compute_signature, InvalidSignatureError

SECRET = "test-secret"


def _sign(body: bytes) -> str:
    return "sha256=" + compute_signature(body, SECRET)


def test_valid_signature_accepted():
    body = b'{"event_id": "evt_1", "amount": 100}'
    header = _sign(body)
    assert verify_signature(body, header, SECRET) is True


def test_tampered_payload_rejected():
    """The classic case: same signature header, body bytes changed after signing."""
    body = b'{"event_id": "evt_1", "amount": 100}'
    header = _sign(body)
    tampered_body = b'{"event_id": "evt_1", "amount": 999999}'
    assert verify_signature(tampered_body, header, SECRET) is False


def test_missing_header_raises():
    body = b'{"event_id": "evt_1"}'
    with pytest.raises(InvalidSignatureError):
        verify_signature(body, None, SECRET)


def test_empty_header_raises():
    body = b'{"event_id": "evt_1"}'
    with pytest.raises(InvalidSignatureError):
        verify_signature(body, "", SECRET)


def test_malformed_header_raises():
    body = b'{"event_id": "evt_1"}'
    with pytest.raises(InvalidSignatureError):
        verify_signature(body, "sha256=not-hex-and-too-short", SECRET)


def test_unsupported_algorithm_raises():
    body = b'{"event_id": "evt_1"}'
    digest = compute_signature(body, SECRET)
    with pytest.raises(InvalidSignatureError):
        verify_signature(body, f"sha1={digest}", SECRET)


def test_wrong_secret_rejected():
    body = b'{"event_id": "evt_1"}'
    header = _sign(body)
    assert verify_signature(body, header, "wrong-secret") is False


def test_bare_hex_signature_without_prefix_accepted():
    body = b'{"event_id": "evt_1"}'
    header = compute_signature(body, SECRET)  # no "sha256=" prefix
    assert verify_signature(body, header, SECRET) is True


def test_uses_constant_time_comparison(monkeypatch):
    """Guard against a regression back to a plain `==` comparison."""
    import verify as verify_module

    called = {}
    original = hmac.compare_digest

    def spy(a, b):
        called["used"] = True
        return original(a, b)

    monkeypatch.setattr(verify_module.hmac, "compare_digest", spy)
    body = b'{"event_id": "evt_1"}'
    header = _sign(body)
    verify_signature(body, header, SECRET)
    assert called.get("used") is True
