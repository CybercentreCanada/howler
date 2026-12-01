"""Standalone annotation link and descriptor validation."""

import json
import re
from collections.abc import Mapping
from typing import Any


class AnnotationValidationError(ValueError):
    """Invalid annotation input, with the field a caller should report."""

    def __init__(self, field: str, message: str) -> None:
        """Attach the offending field to the validation error."""
        self.field = field
        super().__init__(f"{field}: {message}")


def _parse_ref(ref: str) -> dict[str, Any]:
    """Parse a link reference into structured fields."""
    parts = ref.split(":")
    if len(parts) < 2 or len(parts) > 4 or parts[0] not in ("$hit", "$event"):
        raise AnnotationValidationError("link", "malformed reference")
    result: dict[str, Any] = {"type": parts[0][1:], "id": parts[1]}
    if len(parts) >= 3:
        result["field"] = parts[2]
    if len(parts) == 4:
        if not parts[2]:
            raise AnnotationValidationError("link.field", "a range requires a path")
        match = re.fullmatch(r"([0-9]+)-([0-9]+)", parts[3])
        if match is None:
            raise AnnotationValidationError("link.range", "malformed range")
        try:
            result["start"], result["end"] = (int(value) for value in match.groups())
        except ValueError as exc:
            raise AnnotationValidationError("link.range", "range is too large") from exc
    return result


def _validate_target(result: dict[str, Any]) -> None:
    """Validate the target type, ID and structured fields."""
    if set(result) - {"type", "id", "field", "start", "end"}:
        raise AnnotationValidationError("link", "unexpected link fields or multiple link forms")
    if result.get("type") not in ("hit", "event"):
        raise AnnotationValidationError("link.type", "must be hit or event")
    record_id = result.get("id")
    if not isinstance(record_id, str) or re.fullmatch(r"[A-Za-z0-9]+", record_id) is None:
        raise AnnotationValidationError("link.id", "must be a base62 record ID")


def _validate_path_and_range(result: dict[str, Any]) -> None:
    """Validate the path and range, removing optional null fields."""
    for key in ("field", "start", "end"):
        if result.get(key) is None:
            result.pop(key, None)
    field = result.get("field")
    if field is not None and (
        not isinstance(field, str) or re.fullmatch(r"[A-Za-z0-9_@-]+(?:\.[A-Za-z0-9_@-]+)*", field) is None
    ):
        raise AnnotationValidationError("link.field", "invalid path")
    if ("start" in result or "end" in result) and field is None:
        raise AnnotationValidationError("link.field", "a range requires a path")
    if ("start" in result) != ("end" in result):
        missing = "end" if "start" in result else "start"
        raise AnnotationValidationError(f"link.{missing}", "both range bounds are required")
    if "start" in result:
        for key in ("start", "end"):
            if type(result[key]) is not int or result[key] < 0:
                raise AnnotationValidationError(f"link.{key}", "must be a non-negative integer")
        if result["start"] >= result["end"]:
            raise AnnotationValidationError("link.range", "start must be less than end")


def normalize_link(*, ref: str | None = None, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate an annotation link and derive its canonical reference.

    Args:
        ref: A link in string form, such as ``$hit:id:field:0-2``.
        structured: A link object with ``type``, ``id`` and optional ``field``,
            ``start`` and ``end``. Supply exactly one of this and ``ref``.

    Returns:
        A structured link with its derived ``ref``.

    Raises:
        AnnotationValidationError: If the input forms or link fields are invalid.
    """
    if (ref is None) == (structured is None):
        raise AnnotationValidationError("link", "provide exactly one link form")
    if ref is not None and not isinstance(ref, str):
        raise AnnotationValidationError("link", "reference must be a string")
    if structured is not None and not isinstance(structured, dict):
        raise AnnotationValidationError("link", "structured link must be an object")
    result = _parse_ref(ref) if ref is not None else dict(structured or {})
    _validate_target(result)
    _validate_path_and_range(result)

    canonical = f"${result['type']}:{result['id']}"
    if "field" in result:
        canonical += f":{result['field']}"
    if "start" in result:
        canonical += f":{result['start']}-{result['end']}"
    return {**result, "ref": canonical}


def _resolve_path(field: str, record: dict[str, Any]) -> Any:
    """Resolve a dotted path, treating all-digit segments as list indexes."""
    value: Any = record
    for segment in field.split("."):
        if segment.isdigit() and isinstance(value, list):
            try:
                value = value[int(segment)]
            except (IndexError, ValueError) as exc:
                raise AnnotationValidationError("link.field", "path does not resolve") from exc
        elif not segment.isdigit() and isinstance(value, Mapping) and segment in value:
            value = value[segment]
        else:
            raise AnnotationValidationError("link.field", "path does not resolve")
    return value


def capture_value(link: dict[str, Any], record: dict[str, Any]) -> str | None:
    """Capture a normalized link's value as text for the annotation Keyword field.

    Strings are kept as-is; other JSON values use deterministic JSON. Different types
    can produce the same text, so a change of type alone is not always detectable.
    Whole-record links have no captured value; their snapshot is handled separately.

    Args:
        link: A structured link returned by ``normalize_link``.
        record: The target hit or event as a nested object.

    Returns:
        The captured text, or None for a whole-record link.

    Raises:
        AnnotationValidationError: If the path cannot be resolved, the value cannot
            be serialized as JSON, or the range is invalid for the current value.
    """
    if "field" not in link:
        return None
    value = _resolve_path(link["field"], record)
    if "start" not in link:
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise AnnotationValidationError("link.field", "value is not JSON serializable") from exc
    if not isinstance(value, str):
        raise AnnotationValidationError("link.range", "range requires a string value")
    if link["end"] > len(value):
        raise AnnotationValidationError("link.range", "range is out of bounds")
    return value[link["start"] : link["end"]]


def is_stale(link: dict[str, Any], captured: str | None, record: dict[str, Any]) -> bool:
    """Report whether a captured value no longer matches the target record.

    Args:
        link: A structured link returned by ``normalize_link``.
        captured: The text captured when the annotation was created or recaptured.
        record: The current target hit or event as a nested object.

    Returns:
        True if the path or range is invalid or its current capture differs;
        whole-record links are never stale.
    """
    if "field" not in link:
        return False
    try:
        return capture_value(link, record) != captured
    except AnnotationValidationError:
        return True


def validate_descriptor(descriptor: dict[str, Any], *, lookups: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalize a descriptor, checking MITRE codes against lookups.

    Args:
        descriptor: A descriptor object containing a framework, code and optional title.
        lookups: Optional tactic and technique lookup mappings; when omitted, load
            the configured Howler lookups.

    Returns:
        A copy of the descriptor, with the MITRE framework normalized and its title
        filled from the lookup when empty. Other frameworks are left unchanged.

    Raises:
        AnnotationValidationError: If a MITRE code is missing or unknown.
    """
    result = dict(descriptor)
    framework = result.get("framework")
    if not isinstance(framework, str) or framework.casefold() != "mitre att&ck".casefold():
        return result
    result["framework"] = "MITRE ATT&CK"
    if lookups is None:
        from howler.common.loader import get_lookups

        lookups = get_lookups()
    code = result.get("code")
    for kind in ("tactics", "techniques"):
        entries = lookups.get(kind) or {}
        if isinstance(code, str) and code in entries:
            if not result.get("title"):
                result["title"] = entries[code]["name"]
            return result
    raise AnnotationValidationError("descriptor.code", "unknown MITRE ATT&CK code")
