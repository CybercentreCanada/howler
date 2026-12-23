"""Context-local cache helpers scoped to one event dispatch."""

from collections.abc import Generator, Hashable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_dispatch_cache: ContextVar[dict[Hashable, Any] | None] = ContextVar("dispatch_cache", default=None)


@contextmanager
def dispatch_cache_scope() -> Generator[None, None, None]:
    """Create a fresh cache for the duration of one event dispatch."""
    token = _dispatch_cache.set({})
    try:
        yield
    finally:
        _dispatch_cache.reset(token)


def get_dispatch_cache_value(key: Hashable) -> tuple[bool, Any]:
    """Return whether a value is cached in the current dispatch and its value."""
    cache = _dispatch_cache.get()
    if cache is None or key not in cache:
        return False, None

    return True, cache[key]


def set_dispatch_cache_value(key: Hashable, value: Any) -> None:
    """Cache a value for the current dispatch, when a dispatch scope is active."""
    cache = _dispatch_cache.get()
    if cache is not None:
        cache[key] = value
