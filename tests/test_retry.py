import pytest

from retry import retry_with_backoff, TransientError, PermanentError


def test_succeeds_first_try_no_retry_needed():
    calls = []

    def fn():
        calls.append(1)
        return "ok"

    result = retry_with_backoff(fn, max_attempts=5, base_delay=0.001)
    assert result == "ok"
    assert len(calls) == 1


def test_retries_then_succeeds():
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise TransientError("temporary")
        return "recovered"

    result = retry_with_backoff(fn, max_attempts=5, base_delay=0.001)
    assert result == "recovered"
    assert len(calls) == 3


def test_gives_up_after_max_attempts():
    calls = []

    def fn():
        calls.append(1)
        raise TransientError("always fails")

    with pytest.raises(TransientError):
        retry_with_backoff(fn, max_attempts=4, base_delay=0.001)
    assert len(calls) == 4


def test_permanent_error_not_retried():
    calls = []

    def fn():
        calls.append(1)
        raise PermanentError("bad request")

    with pytest.raises(PermanentError):
        retry_with_backoff(fn, max_attempts=5, base_delay=0.001)
    assert len(calls) == 1  # no retries at all


def test_backoff_delay_increases_exponentially(monkeypatch):
    """Verify the delay formula itself: min(base * 2**attempt, max) + jitter."""
    delays = []
    monkeypatch.setattr("retry.time.sleep", lambda d: delays.append(d))
    monkeypatch.setattr("retry.random.uniform", lambda a, b: 0)  # strip jitter for a deterministic check

    calls = []

    def fn():
        calls.append(1)
        raise TransientError("fails")

    with pytest.raises(TransientError):
        retry_with_backoff(fn, max_attempts=4, base_delay=1.0, max_delay=60.0)

    # attempts 0,1,2 each sleep before the next try; attempt 3 is the last
    # attempt so it fails and raises without sleeping again.
    assert delays == [1.0, 2.0, 4.0]
    assert len(calls) == 4


def test_backoff_delay_respects_max_delay_cap(monkeypatch):
    delays = []
    monkeypatch.setattr("retry.time.sleep", lambda d: delays.append(d))
    monkeypatch.setattr("retry.random.uniform", lambda a, b: 0)

    def fn():
        raise TransientError("fails")

    with pytest.raises(TransientError):
        retry_with_backoff(fn, max_attempts=6, base_delay=10.0, max_delay=25.0)

    # Uncapped would be 10, 20, 40, 80, 160 -- all after the cap should clamp to 25.
    assert delays == [10.0, 20.0, 25.0, 25.0, 25.0]
