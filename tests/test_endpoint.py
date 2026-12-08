import hashlib
import hmac
import importlib
import json
import os
import tempfile

import pytest

TEST_SECRET = "test-secret"


def _sign(body: bytes, secret: str = TEST_SECRET) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.fixture
def client(monkeypatch):
    """
    Spin up the Flask app against a fresh temp SQLite DB, with a known
    webhook secret and short retry delays so the retry tests run fast
    without weakening the real backoff logic (RETRY_BASE_DELAY /
    RETRY_MAX_ATTEMPTS are read the same way in tests as in production,
    just with smaller numbers).
    """
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("WEBHOOK_SECRET", TEST_SECRET)
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("RETRY_BASE_DELAY", "0.01")
    monkeypatch.setenv("RETRY_MAX_DELAY", "0.05")

    import db as db_module
    db_module.reset_db()

    import app as app_module
    importlib.reload(app_module)  # re-read env vars set above

    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as test_client:
        yield test_client, app_module

    db_module.reset_db()
    if os.path.exists(path):
        os.remove(path)


def test_happy_path_returns_200(client):
    test_client, _ = client
    body = json.dumps({"event_id": "evt_happy", "amount": 42}).encode()
    headers = {"X-Signature-256": _sign(body), "Content-Type": "application/json"}

    resp = test_client.post("/webhook", data=body, headers=headers)

    assert resp.status_code == 200
    assert resp.get_json()["status"] == "completed"


def test_duplicate_delivery_processed_only_once(client):
    test_client, _ = client
    body = json.dumps({"event_id": "evt_dup", "amount": 10}).encode()
    headers = {"X-Signature-256": _sign(body), "Content-Type": "application/json"}

    first = test_client.post("/webhook", data=body, headers=headers)
    second = test_client.post("/webhook", data=body, headers=headers)

    assert first.status_code == 200
    assert first.get_json()["status"] == "completed"
    assert second.status_code == 200
    assert second.get_json()["status"] == "already_processed"


def test_tampered_payload_rejected_with_401(client):
    test_client, _ = client
    original_body = json.dumps({"event_id": "evt_tamper", "amount": 10}).encode()
    header = _sign(original_body)  # signature computed over the ORIGINAL body
    tampered_body = json.dumps({"event_id": "evt_tamper", "amount": 999999}).encode()

    resp = test_client.post(
        "/webhook", data=tampered_body,
        headers={"X-Signature-256": header, "Content-Type": "application/json"},
    )

    assert resp.status_code == 401


def test_missing_signature_rejected_with_401(client):
    test_client, _ = client
    body = json.dumps({"event_id": "evt_nosig"}).encode()

    resp = test_client.post("/webhook", data=body, headers={"Content-Type": "application/json"})

    assert resp.status_code == 401


def test_malformed_signature_rejected_with_401(client):
    test_client, _ = client
    body = json.dumps({"event_id": "evt_badsig"}).encode()

    resp = test_client.post(
        "/webhook", data=body,
        headers={"X-Signature-256": "not-a-real-signature", "Content-Type": "application/json"},
    )

    assert resp.status_code == 401


def test_transient_failure_retries_then_ultimately_fails(client):
    test_client, _ = client
    body = json.dumps({"event_id": "evt_transient", "simulate": "transient_failure"}).encode()
    headers = {"X-Signature-256": _sign(body), "Content-Type": "application/json"}

    resp = test_client.post("/webhook", data=body, headers=headers)

    assert resp.status_code == 500
    assert resp.get_json()["status"] == "failed"


def test_permanent_failure_fails_immediately_without_retrying(client, monkeypatch):
    test_client, app_module = client
    calls = []
    original_process_event = app_module.process_event

    def counting_process_event(payload):
        calls.append(1)
        return original_process_event(payload)

    monkeypatch.setattr(app_module, "process_event", counting_process_event)

    body = json.dumps({"event_id": "evt_permanent", "simulate": "permanent_failure"}).encode()
    headers = {"X-Signature-256": _sign(body), "Content-Type": "application/json"}

    resp = test_client.post("/webhook", data=body, headers=headers)

    assert resp.status_code == 500
    assert len(calls) == 1  # PermanentError must not be retried


def test_malformed_json_body_rejected_with_400(client):
    test_client, _ = client
    body = b"not valid json {{{"
    headers = {"X-Signature-256": _sign(body), "Content-Type": "application/json"}

    resp = test_client.post("/webhook", data=body, headers=headers)

    assert resp.status_code == 400
