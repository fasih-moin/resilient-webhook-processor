import os
import tempfile

import pytest

from db import Database
import dedup


@pytest.fixture
def db():
    """A fresh, throwaway SQLite file per test so tests don't interfere."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)  # let sqlite create it fresh on first connect

    database = Database(database_url=f"sqlite:///{path}")
    database.init_schema()
    yield database
    database.close()
    if os.path.exists(path):
        os.remove(path)


def test_claim_event_new(db):
    assert dedup.claim_event(db, "evt_1", {"a": 1}) is True


def test_claim_event_duplicate_rejected(db):
    """Second claim of the same idempotency_key must be rejected by the DB."""
    assert dedup.claim_event(db, "evt_1", {"a": 1}) is True
    assert dedup.claim_event(db, "evt_1", {"a": 1}) is False


def test_claim_event_different_keys_both_succeed(db):
    assert dedup.claim_event(db, "evt_1", {"a": 1}) is True
    assert dedup.claim_event(db, "evt_2", {"a": 1}) is True


def test_mark_completed_updates_status(db):
    dedup.claim_event(db, "evt_1", {"a": 1})
    dedup.mark_completed(db, "evt_1")
    assert dedup.get_event_status(db, "evt_1") == "completed"


def test_mark_failed_updates_status(db):
    dedup.claim_event(db, "evt_1", {"a": 1})
    dedup.mark_failed(db, "evt_1")
    assert dedup.get_event_status(db, "evt_1") == "failed"


def test_get_status_of_unknown_event_is_none(db):
    assert dedup.get_event_status(db, "does_not_exist") is None


def test_derive_key_prefers_header_key():
    key = dedup.derive_idempotency_key({"event_id": "evt_99"}, header_key="hdr_key")
    assert key == "hdr_key"


def test_derive_key_prefers_event_id_field():
    key = dedup.derive_idempotency_key({"event_id": "evt_99", "amount": 5})
    assert key == "evt_99"


def test_derive_key_hashes_stable_fields_when_no_id():
    """Two deliveries differing only in a volatile field (timestamp) should
    still produce the same key, so they're recognized as the same event."""
    key1 = dedup.derive_idempotency_key({"amount": 5, "currency": "usd", "timestamp": "t1"})
    key2 = dedup.derive_idempotency_key({"amount": 5, "currency": "usd", "timestamp": "t2"})
    assert key1 == key2


def test_derive_key_changes_with_stable_field_change():
    key1 = dedup.derive_idempotency_key({"amount": 5, "currency": "usd"})
    key2 = dedup.derive_idempotency_key({"amount": 6, "currency": "usd"})
    assert key1 != key2
