"""Stable helpers for Elasticsearch 9 response and exception representations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast


def response_body(response: Any) -> dict[str, Any]:
    """Return a decoded object response from a client wrapper or mapping."""
    body = getattr(response, "body", response)
    if not isinstance(body, Mapping):
        raise TypeError(f"Expected an Elasticsearch object response, got {type(body).__name__}")
    return dict(cast("Mapping[str, Any]", body))


def error_message(error: BaseException) -> str:
    """Return the most useful public Elasticsearch error message available."""
    body: Any = getattr(error, "body", None)
    error_data: Any = cast("Mapping[str, Any]", body).get("error") if isinstance(body, Mapping) else None
    if isinstance(error_data, Mapping):
        details = cast("Mapping[str, Any]", error_data)
        root_causes: Any = details.get("root_cause")
        if isinstance(root_causes, list) and root_causes:
            first_cause: Any = cast("list[Any]", root_causes)[0]
            if isinstance(first_cause, Mapping):
                reason = cast("Mapping[str, Any]", first_cause).get("reason")
                if reason:
                    return str(reason)
        reason = details.get("reason")
        if reason:
            return str(reason)
        error_type = details.get("type")
        if error_type:
            return str(error_type)
    elif error_data:
        return str(error_data)
    return str(error)


def total_hits_value(total: Any) -> int:
    """Normalize Elasticsearch total-hit objects and legacy integer totals."""
    if isinstance(total, Mapping):
        total = cast("Mapping[str, Any]", total).get("value", 0)
    return int(total or 0)
