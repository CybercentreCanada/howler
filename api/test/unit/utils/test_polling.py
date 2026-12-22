import math
from typing import Any

from test.utils.polling import poll_until


def test_poll_until_returns_when_predicate_is_true() -> None:
    calls = 0

    def is_visible() -> bool:
        nonlocal calls
        calls += 1
        return True

    poll_until(is_visible)

    assert calls == 1


def test_poll_until_retries_with_short_backoff(monkeypatch: Any) -> None:
    now = 0.0
    intervals: list[float] = []
    calls = 0

    def monotonic() -> float:
        return now

    def sleep(interval: float) -> None:
        nonlocal now
        intervals.append(interval)
        now += interval

    def is_visible() -> bool:
        nonlocal calls
        calls += 1
        return calls == 3

    monkeypatch.setattr("test.utils.polling.time.monotonic", monotonic)
    monkeypatch.setattr("test.utils.polling.time.sleep", sleep)

    poll_until(is_visible, timeout=1.0, interval=0.05)

    assert calls == 3
    assert intervals == [0.05, 0.05]


def test_poll_until_stops_at_timeout(monkeypatch: Any) -> None:
    now = 0.0
    intervals: list[float] = []
    calls = 0

    def monotonic() -> float:
        return now

    def sleep(interval: float) -> None:
        nonlocal now
        intervals.append(interval)
        now += interval

    def not_visible() -> bool:
        nonlocal calls
        calls += 1
        return False

    monkeypatch.setattr("test.utils.polling.time.monotonic", monotonic)
    monkeypatch.setattr("test.utils.polling.time.sleep", sleep)

    try:
        poll_until(not_visible, timeout=0.12, interval=0.05, description="the hit")
    except TimeoutError as exc:
        assert str(exc) == "Timed out waiting for the hit after 0.12 seconds"
    else:
        raise AssertionError("poll_until should time out when the predicate stays false")

    assert calls == 4
    assert len(intervals) == 3
    assert all(math.isclose(actual, expected) for actual, expected in zip(intervals, [0.05, 0.05, 0.02]))
