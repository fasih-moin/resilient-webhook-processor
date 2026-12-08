"""
Retry wrapper with exponential backoff.

Not all failures are the same. A downstream 503 or a connection timeout is
often transient and worth retrying -- the same request will likely succeed
a few seconds later. A 400 (bad request) or a validation error is
permanent: retrying it will fail the exact same way every time and just
wastes time while holding up the caller. Separating these into two
exception types lets business logic signal which bucket a failure belongs
to, and lets retry_with_backoff stop immediately on permanent errors
instead of burning through all attempts for nothing.
"""
from __future__ import annotations

import random
import time
from typing import Callable, Optional, TypeVar

from logger import get_logger, log_event

logger = get_logger(__name__)

T = TypeVar("T")


class TransientError(Exception):
    """A failure likely to succeed if retried: timeouts, 5xx, connection errors."""


class PermanentError(Exception):
    """A failure that will not be fixed by retrying: 4xx, validation errors."""


def retry_with_backoff(
    fn: Callable[[], T],
    max_attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    idempotency_key: Optional[str] = None,
) -> T:
    """
    Call fn(), retrying on TransientError with exponential backoff + jitter.

    Backoff formula: delay = min(base_delay * 2**attempt, max_delay) + jitter

    The jitter (a small random addition) exists so that if many events fail
    at once -- e.g. a downstream outage affecting a batch of webhooks --
    their retries don't all land on the downstream service at exactly the
    same moment when it recovers, which would just knock it back over
    (the "thundering herd" problem).

    PermanentError is never retried: it's raised straight through on the
    first occurrence, since retrying it cannot succeed and would only add
    latency.

    After max_attempts TransientErrors, the last exception is re-raised so
    the caller (app.py) can mark the event as failed rather than silently
    losing it.

    Raises:
        PermanentError: immediately, on the first occurrence.
        TransientError: after max_attempts unsuccessful tries.
    """
    last_exception: Optional[Exception] = None

    for attempt in range(max_attempts):
        try:
            return fn()
        except PermanentError as exc:
            log_event(
                logger,
                "Permanent error, not retrying",
                idempotency_key=idempotency_key,
                stage="processing",
                status="permanent_failure",
                attempt=attempt + 1,
                error=str(exc),
            )
            raise
        except TransientError as exc:
            last_exception = exc
            is_last_attempt = attempt == max_attempts - 1
            if is_last_attempt:
                log_event(
                    logger,
                    "Retries exhausted, giving up",
                    idempotency_key=idempotency_key,
                    stage="processing",
                    status="retries_exhausted",
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    error=str(exc),
                )
                break

            delay = min(base_delay * (2 ** attempt), max_delay) + random.uniform(0, base_delay)
            log_event(
                logger,
                "Transient error, retrying",
                idempotency_key=idempotency_key,
                stage="processing",
                status="retrying",
                attempt=attempt + 1,
                max_attempts=max_attempts,
                delay_seconds=round(delay, 3),
                error=str(exc),
            )
            time.sleep(delay)

    assert last_exception is not None  # loop always sets this before breaking
    raise last_exception
