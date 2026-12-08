"""
Idempotency / deduplication for webhook processing.

Webhook senders (Stripe, GitHub, etc.) guarantee "at least once" delivery,
not "exactly once". Network retries, timeouts on the sender's side, or the
sender's own retry logic can all cause the same event to arrive more than
once. If we processed every delivery, a payment webhook could double-charge
a customer, an order webhook could ship two boxes, and so on.

An in-memory "seen" set does NOT solve this correctly:
  - It's wiped on every restart or deploy.
  - It doesn't work across multiple app instances behind a load balancer.
  - Two concurrent requests for the same event can both check the set as
    "not seen yet" before either has finished adding to it -- a race.

The fix is a UNIQUE constraint enforced by the database itself. Both
Postgres and SQLite will reject a second INSERT with the same
idempotency_key, and that rejection is atomic: the database resolves the
race, not our application code.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Optional

from db import Database

# Fields that vary between otherwise-identical deliveries of "the same"
# logical event, and so must be excluded when deriving a key by hashing
# payload contents -- otherwise every delivery would hash differently and
# deduplication would never trigger.
_VOLATILE_FIELDS = {"timestamp", "created_at", "sent_at", "delivery_id", "request_id"}


def derive_idempotency_key(payload: dict[str, Any], header_key: Optional[str] = None) -> str:
    """
    Determine the idempotency key for an incoming webhook.

    Preference order:
      1. A key supplied out-of-band by the sender (e.g. an
         X-Idempotency-Key / X-Delivery-Id header). This is exactly what
         the sender uses to identify one delivery attempt, so it's the
         most reliable option when available.
      2. A natural event ID field inside the payload itself
         (event_id / id / eventId).
      3. As a last resort, a hash of the payload's STABLE fields (i.e.
         excluding timestamps or other per-delivery-varying fields), so
         that two deliveries of the same logical event still produce the
         same key even with no explicit ID anywhere.
    """
    if header_key:
        return header_key

    for field in ("event_id", "id", "eventId"):
        value = payload.get(field)
        if value:
            return str(value)

    stable_payload = {k: v for k, v in payload.items() if k not in _VOLATILE_FIELDS}
    stable_json = json.dumps(stable_payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(stable_json.encode("utf-8")).hexdigest()


def claim_event(db: Database, idempotency_key: str, payload: dict[str, Any]) -> bool:
    """
    Attempt to atomically "claim" this event for processing.

    Returns:
        True  - this is a new event; this call successfully claimed it and
                the caller should proceed to process it.
        False - a row with this idempotency_key already exists (a duplicate
                delivery); the caller should skip processing entirely.

    Implementation note: this works by attempting an INSERT and letting the
    database's unique constraint reject duplicates, rather than doing a
    SELECT to check existence followed by an INSERT. A SELECT-then-INSERT
    has a race window between the two statements where two concurrent
    requests could both see "not found" and both proceed -- exactly the bug
    this function exists to prevent.
    """
    try:
        db.execute(
            "INSERT INTO processed_events (idempotency_key, status, payload, created_at) "
            "VALUES (?, 'processing', ?, ?)",
            (idempotency_key, payload, datetime.now(timezone.utc)),
        )
        return True
    except db.IntegrityError:
        return False


def mark_completed(db: Database, idempotency_key: str) -> None:
    """Mark an event as successfully processed, recording completion time."""
    db.execute(
        "UPDATE processed_events SET status = 'completed', completed_at = ? "
        "WHERE idempotency_key = ?",
        (datetime.now(timezone.utc), idempotency_key),
    )


def mark_failed(db: Database, idempotency_key: str) -> None:
    """
    Mark an event as failed after all retries were exhausted.

    This intentionally does NOT delete the row or free up the
    idempotency_key: a failed event stays "claimed" so that a raw retried
    delivery of the exact same webhook doesn't get reprocessed from scratch
    and re-run any side effects that already partially happened. Deliberate
    reprocessing of failed events should be a separate, explicit
    administrative action (see README "Limitations" re: dead-letter table).
    """
    db.execute(
        "UPDATE processed_events SET status = 'failed', completed_at = ? "
        "WHERE idempotency_key = ?",
        (datetime.now(timezone.utc), idempotency_key),
    )


def get_event_status(db: Database, idempotency_key: str) -> Optional[str]:
    """Look up the current status of an event, or None if it doesn't exist."""
    cur = db.execute(
        "SELECT status FROM processed_events WHERE idempotency_key = ?",
        (idempotency_key,),
    )
    row = cur.fetchone()
    return row[0] if row is not None else None
