"""
Structured JSON logging.

Plain-text logs are hard to grep and query at scale, and don't have a
consistent shape between call sites. Emitting one JSON object per line makes
every log entry machine-parseable (pipe into jq, or ship to
Datadog/CloudWatch/ELK) while remaining human-readable. We standardize a
small set of fields -- timestamp, idempotency_key, stage, status -- so every
log line about a given webhook delivery can be correlated by
idempotency_key, regardless of which module (verify/dedup/retry/app) wrote
it.
"""
from __future__ import annotations

import json
import logging
import sys
import time
from typing import Any, Optional

# Field names that must never make it into a log line, even if a caller
# accidentally passes them in kwargs. Defense in depth on top of simply
# never passing the secret into log_event in the first place.
_SENSITIVE_KEYS = {"secret", "webhook_secret", "signature", "raw_signature", "signature_header"}


class JSONFormatter(logging.Formatter):
    """Renders each LogRecord as a single JSON line.

    Structured fields are read from record.fields (attached via the
    `extra={"fields": {...}}` argument to logger.info, see log_event below)
    rather than parsed out of a formatted message string, so field values
    keep their real types (numbers stay numbers, not stringified).
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if fields:
            for key, value in fields.items():
                if key.lower() in _SENSITIVE_KEYS:
                    continue  # never log secrets or raw signatures
                if value is not None:
                    payload[key] = value
        return json.dumps(payload, default=str)

    def formatTime(self, record: logging.LogRecord, datefmt: Optional[str] = None) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z"


def get_logger(name: str) -> logging.Logger:
    """Return a logger configured to emit one JSON object per line to stdout.

    Guarded so repeated calls (e.g. from multiple modules, or re-imports in
    tests) don't attach duplicate handlers and double-log every line.
    """
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JSONFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_event(
    logger: logging.Logger,
    message: str,
    *,
    stage: str,
    status: str,
    idempotency_key: Optional[str] = None,
    **extras: Any,
) -> None:
    """
    Emit one structured log line describing a step in webhook processing.

    Every call site logs the same core fields (idempotency_key, stage,
    status) so log lines from signature_check, dedup_check, and processing
    can all be correlated for a single webhook delivery, plus whatever
    stage-specific extras are relevant (attempt number, delay, latency,
    error message).

    Args:
        message: short human-readable summary.
        stage: one of "signature_check" / "dedup_check" / "processing".
        status: outcome at this stage, e.g. "ok" / "rejected" / "retrying".
        idempotency_key: the event's dedup key, if known at this point.
        **extras: any additional structured fields (attempt, delay_seconds,
            error, latency_ms, etc). Never pass secrets/signatures here.
    """
    fields = {"idempotency_key": idempotency_key, "stage": stage, "status": status, **extras}
    logger.info(message, extra={"fields": fields})
