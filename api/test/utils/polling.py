"""Polling helpers shared by integration tests."""

import time
from collections.abc import Callable


def poll_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 5.0,
    interval: float = 0.05,
    description: str = "condition",
) -> None:
    """Poll until a condition becomes true or its timeout expires.

    Args:
        predicate: A side-effect-safe check for the state being awaited.
        timeout: Maximum number of seconds to wait.
        interval: Maximum delay between checks, in seconds.
        description: Short description included in the timeout error.

    Raises:
        ValueError: If timeout is negative or interval is not positive.
        TimeoutError: If the condition is still false when the timeout expires.
    """
    if timeout < 0:
        raise ValueError("timeout must be non-negative")
    if interval <= 0:
        raise ValueError("interval must be positive")

    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for {description} after {timeout:g} seconds")

        time.sleep(min(interval, remaining))
