"""
Main Flask application: a single POST /webhook endpoint that wires together
signature verification, deduplication, retrying downstream work, and
structured logging.

Request flow (see README.md for the full diagram):
  1. Read the raw request body (needed for signature verification).
  2. Verify the HMAC signature -> 401 immediately if invalid.
  3. Parse JSON, derive an idempotency key.
  4. Atomically claim the event in the DB -> 200 "already_processed"
     immediately if this is a duplicate delivery, no further work done.
  5. Process the event, retrying transient failures with backoff.
  6. Mark the event completed/failed in the DB.
  7. Log the final outcome and return 200 (success) or 500 (failed).
"""
from __future__ import annotations

import json
import os
import time

from flask import Flask, request, jsonify

import dedup
from db import get_db
from logger import get_logger, log_event
from retry import retry_with_backoff, TransientError, PermanentError
from verify import verify_signature, InvalidSignatureError

app = Flask(__name__)
logger = get_logger("webhook_processor")

# Read once at import time. Tests reload this module after setting env vars
# (see tests/test_endpoint.py) so they can use a throwaway secret and much
# shorter retry delays than production defaults.
#
# On Vercel (VERCEL is set by the platform) there is no default secret: a
# deployment without WEBHOOK_SECRET refuses to start instead of accepting
# events signed with a key that anyone reading this file could know.
_DEV_WEBHOOK_SECRET = "dev-secret-change-me"
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET") or (
    None if os.environ.get("VERCEL") else _DEV_WEBHOOK_SECRET
)
if not WEBHOOK_SECRET:
    raise RuntimeError("Set the WEBHOOK_SECRET environment variable for this deployment.")
RETRY_MAX_ATTEMPTS = int(os.environ.get("RETRY_MAX_ATTEMPTS", "5"))
RETRY_BASE_DELAY = float(os.environ.get("RETRY_BASE_DELAY", "1.0"))
RETRY_MAX_DELAY = float(os.environ.get("RETRY_MAX_DELAY", "60.0"))


def process_event(payload: dict) -> None:
    """
    Stub business logic representing "do the actual work" for a webhook.

    In a real system this would call a downstream API, write to another
    system of record, send a notification, etc. It's kept as its own
    function so retry_with_backoff wraps exactly this call -- not the
    signature check or the DB bookkeeping around it, which should never be
    retried the same way.

    For demos and tests, this stub reads an optional "simulate" field out
    of the payload so behavior is deterministic without a real downstream
    dependency:
        "simulate": "transient_failure"  -> always raises TransientError
        "simulate": "permanent_failure"  -> always raises PermanentError
        (absent / anything else)         -> succeeds
    """
    simulate = payload.get("simulate")
    if simulate == "transient_failure":
        raise TransientError("Simulated downstream timeout")
    if simulate == "permanent_failure":
        raise PermanentError("Simulated 400 from downstream: invalid payload")
    time.sleep(0.01)  # stand-in for real work


@app.route("/", methods=["GET"])
def index():
    """Describe the service, so opening the deployment URL isn't a bare 404."""
    return jsonify({
        "service": "resilient-webhook-processor",
        "endpoints": {
            "POST /webhook": "HMAC-signed webhook (X-Signature-256: sha256=<hex>)",
            "GET /health": "liveness check",
        },
    }), 200


@app.route("/health", methods=["GET"])
def health():
    """Basic liveness check -- not part of the webhook flow itself."""
    return jsonify({"status": "ok"}), 200


@app.route("/webhook", methods=["POST"])
def webhook():
    raw_body = request.get_data()  # raw bytes, captured BEFORE any parsing
    signature_header = request.headers.get("X-Signature-256")

    # --- Step 1: verify signature against RAW bytes ---
    try:
        valid = verify_signature(raw_body, signature_header, WEBHOOK_SECRET)
    except InvalidSignatureError as exc:
        log_event(
            logger, "Signature verification failed",
            stage="signature_check", status="rejected", error=str(exc),
        )
        return jsonify({"error": "invalid_signature"}), 401

    if not valid:
        log_event(
            logger, "Signature mismatch",
            stage="signature_check", status="rejected", error="signature did not match",
        )
        return jsonify({"error": "invalid_signature"}), 401

    log_event(logger, "Signature verified", stage="signature_check", status="ok")

    # --- Step 2: parse payload and derive idempotency key ---
    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        log_event(logger, "Malformed JSON body", stage="dedup_check", status="rejected")
        return jsonify({"error": "invalid_json"}), 400

    header_key = request.headers.get("X-Idempotency-Key")
    idempotency_key = dedup.derive_idempotency_key(payload, header_key)

    # --- Step 3: claim the event (DB-enforced idempotency) ---
    db = get_db()
    is_new = dedup.claim_event(db, idempotency_key, payload)
    if not is_new:
        log_event(
            logger, "Duplicate delivery, skipping processing",
            idempotency_key=idempotency_key, stage="dedup_check", status="already_processed",
        )
        return jsonify({"status": "already_processed"}), 200

    log_event(
        logger, "Event claimed for processing",
        idempotency_key=idempotency_key, stage="dedup_check", status="claimed",
    )

    # --- Step 4: process with retries ---
    start = time.monotonic()
    try:
        retry_with_backoff(
            lambda: process_event(payload),
            max_attempts=RETRY_MAX_ATTEMPTS,
            base_delay=RETRY_BASE_DELAY,
            max_delay=RETRY_MAX_DELAY,
            idempotency_key=idempotency_key,
        )
    except (TransientError, PermanentError) as exc:
        dedup.mark_failed(db, idempotency_key)
        log_event(
            logger, "Event processing failed",
            idempotency_key=idempotency_key, stage="processing", status="failed",
            error=str(exc), latency_ms=round((time.monotonic() - start) * 1000, 2),
        )
        return jsonify({"status": "failed", "error": str(exc)}), 500

    # --- Step 5: mark completed and log ---
    dedup.mark_completed(db, idempotency_key)
    log_event(
        logger, "Event processed successfully",
        idempotency_key=idempotency_key, stage="processing", status="completed",
        latency_ms=round((time.monotonic() - start) * 1000, 2),
    )
    return jsonify({"status": "completed"}), 200


if __name__ == "__main__":
    get_db()  # fail fast on startup if the DB is unreachable / schema is bad
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
