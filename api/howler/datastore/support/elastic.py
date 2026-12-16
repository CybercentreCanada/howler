"""Stable helpers for Elasticsearch 9 response and exception representations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def response_body(response: Any) -> dict[str, Any]:
    """Return a decoded object response from a client wrapper or mapping."""
    body = getattr(response, "body", response)
    if not isinstance(body, Mapping):
        raise TypeError(f"Expected an Elasticsearch object response, got {type(body).__name__}")
    return dict(body)


def error_message(error: BaseException) -> str:
    """Return the most useful public Elasticsearch error message available."""
    body = getattr(error, "body", None)
    error_data = body.get("error") if isinstance(body, Mapping) else None
    if isinstance(error_data, Mapping):
        root_causes = error_data.get("root_cause")
        if isinstance(root_causes, list) and root_causes and isinstance(root_causes[0], Mapping):
            reason = root_causes[0].get("reason")
            if reason:
                return str(reason)
        reason = error_data.get("reason")
        if reason:
            return str(reason)
        error_type = error_data.get("type")
        if error_type:
            return str(error_type)
    elif error_data:
        return str(error_data)
    return str(error)


def total_hits_value(total: Any) -> int:
    """Normalize Elasticsearch total-hit objects and legacy integer totals."""
    if isinstance(total, Mapping):
        total = total.get("value", 0)
    return int(total or 0)
