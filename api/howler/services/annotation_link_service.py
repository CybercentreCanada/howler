"""Validate annotation links and fields, and serialize opaque annotation JSON."""

import json
import re
from collections.abc import Mapping
from typing import Any, cast

from howler.common.exceptions import HowlerValueError, InvalidClassification
from howler.config import CLASSIFICATION
from howler.odm.models.annotation import (
    AnnotationLink,
    AnnotationRating,
    EfficacyOutcome,
    RatingSign,
    SourceMethod,
)
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import config_service

VALID_PATH_REGEX = r"[A-Za-z0-9_@-]+(?:\.[A-Za-z0-9_@-]+)*"
EFFICACY_VALUES = {
    EfficacyOutcome.SUCCESSFUL: 1.0,
    EfficacyOutcome.UNKNOWN: 1.0,
    EfficacyOutcome.PARTIAL: 0.8,
    EfficacyOutcome.FAILED: 0.5,
    EfficacyOutcome.BLOCKED: 0.2,
}


def field_error(field: str, message: str) -> HowlerValueError:
    """Build a field-specific validation error.

    Args:
        field: The request field associated with the error.
        message: The validation failure description.

    Returns:
        The corresponding HowlerValueError.
    """
    return HowlerValueError(f"{field}: {message}")


def _parse_ref(ref: str) -> dict[str, Any]:
    """Parse a link reference into structured fields."""
    parts = ref.split(":")
    if len(parts) < 2 or len(parts) > 4 or parts[0] not in ("$hit", "$event"):
        raise field_error("link", "malformed reference")

    result: dict[str, Any] = {"type": parts[0][1:], "id": parts[1]}
    if len(parts) >= 3:
        result["field"] = parts[2]

    if len(parts) != 4:
        return result

    if not parts[2]:
        raise field_error("link.field", "a range requires a path")

    start_str, sep, end_str = parts[3].partition("-")
    if not sep or not (start_str.isascii() and start_str.isdigit() and end_str.isascii() and end_str.isdigit()):
        raise field_error("link.range", "malformed range")

    try:
        result["start"], result["end"] = int(start_str), int(end_str)
    except ValueError as exc:
        raise field_error("link.range", "range is too large") from exc

    return result


def _validate_target(result: dict[str, Any]) -> None:
    """Validate the target type, ID and structured fields."""
    if set(result) - {"type", "id", "field", "start", "end"}:
        raise field_error("link", "unexpected link fields or multiple link forms")
    if result.get("type") not in ("hit", "event"):
        raise field_error("link.type", "must be hit or event")
    record_id = result.get("id")
    if not isinstance(record_id, str) or re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", record_id) is None:
        raise field_error("link.id", "must be an alphanumeric or hyphenated record ID")


def _validate_path_and_range(result: dict[str, Any]) -> None:
    """Validate the path and range, removing optional null fields."""
    for key in ("field", "start", "end"):
        if result.get(key) is None:
            result.pop(key, None)

    field = result.get("field")
    if field is not None and (not isinstance(field, str) or re.fullmatch(VALID_PATH_REGEX, field) is None):
        raise field_error("link.field", "invalid path")

    if ("start" in result or "end" in result) and field is None:
        raise field_error("link.field", "a range requires a path")

    if ("start" in result) != ("end" in result):
        missing = "end" if "start" in result else "start"
        raise field_error(f"link.{missing}", "both range bounds are required")

    if "start" not in result:
        return

    for key in ("start", "end"):
        if type(result[key]) is not int or result[key] < 0:
            raise field_error(f"link.{key}", "must be a non-negative integer")

    if result["start"] >= result["end"]:
        raise field_error("link.range", "start must be less than end")


def normalize_link(*, ref: Any | None = None, structured: Any | None = None) -> AnnotationLink:
    """Validate an annotation link and derive its canonical reference.

    Args:
        ref: A link in string form, such as ``$hit:id:field:0-2``.
        structured: A link object with ``type``, ``id`` and optional ``field``,
            ``start`` and ``end``. Supply exactly one of this and ``ref``.

    Returns:
        A structured link model with its derived ``ref``.

    Raises:
        HowlerValueError: If the input forms or link fields are invalid.
    """
    if (ref is None) == (structured is None):
        raise field_error("link", "provide exactly one link form")
    if ref is not None and not isinstance(ref, str):
        raise field_error("link", "reference must be a string")
    if structured is not None and not isinstance(structured, dict):
        raise field_error("link", "structured link must be an object")
    result = _parse_ref(ref) if ref is not None else dict(cast(dict[str, Any], structured or {}))
    _validate_target(result)
    _validate_path_and_range(result)

    canonical = f"${result['type']}:{result['id']}"
    if "field" in result:
        canonical += f":{result['field']}"
    if "start" in result:
        canonical += f":{result['start']}-{result['end']}"
    return AnnotationLink({**result, "ref": canonical})


def _resolve_path(field: str, record: dict[str, Any]) -> Any:
    """Resolve a dotted path, treating all-digit segments as list indexes."""
    value: Any = record
    for segment in field.split("."):
        if segment.isdigit() and isinstance(value, list):
            try:
                value = cast(list[Any], value)[int(segment)]
            except (IndexError, ValueError) as exc:
                raise field_error("link.field", "path does not resolve") from exc
        elif not segment.isdigit() and isinstance(value, Mapping) and segment in value:
            value = cast(Mapping[str, Any], value)[segment]
        else:
            raise field_error("link.field", "path does not resolve")
    return value


def capture_value(link: AnnotationLink, record: dict[str, Any]) -> str | None:
    """Capture a normalized link's value as text for the annotation Keyword field.

    Strings are kept as-is; other JSON values use deterministic JSON. Different types
    can produce the same text, so a change of type alone is not always detectable.
    Whole-record links have no captured value; their snapshot is handled separately.

    Args:
        link: A structured link model returned by ``normalize_link``.
        record: The target hit or event as a nested object.

    Returns:
        The captured text, or None for a whole-record link.

    Raises:
        HowlerValueError: If the path cannot be resolved, the value cannot
            be serialized as JSON, or the range is invalid for the current value.
    """
    return capture_with_snapshot(link, record)[0]


def capture_with_snapshot(link: AnnotationLink, record: dict[str, Any]) -> tuple[str | None, Any]:
    """Resolve the path once and return the captured text and full original state.

    Args:
        link: The normalized link to resolve.
        record: The target hit or event.

    Returns:
        The captured keyword value and the original JSON value at the path.
    """
    if link.field is None:
        return None, None

    value = _resolve_path(link.field, record)
    if link.start is None or link.end is None:
        if isinstance(value, str):
            return value, value

        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False), value
        except (TypeError, ValueError) as exc:
            raise field_error("link.field", "value is not JSON serializable") from exc

    if not isinstance(value, str):
        raise field_error("link.range", "range requires a string value")

    if link.end > len(value):
        raise field_error("link.range", "range is out of bounds")

    return value[link.start : link.end], value


def is_stale(link: AnnotationLink, captured: str | None, record: dict[str, Any]) -> bool:
    """Report whether a captured value no longer matches the target record.

    Args:
        link: A structured link model returned by ``normalize_link``.
        captured: The text captured when the annotation was created or recaptured.
        record: The current target hit or event as a nested object.

    Returns:
        True if the path or range is invalid or its current capture differs;
        whole-record links are never stale.
    """
    if link.field is None:
        return False

    try:
        return capture_value(link, record) != captured
    except HowlerValueError:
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
        HowlerValueError: If a MITRE code is missing or unknown.
    """
    result = dict(descriptor)
    reject_dotted_keys(result, "descriptor")
    framework = result.get("framework")
    if not isinstance(framework, str) or framework.casefold() != "mitre att&ck".casefold():
        return result
    result["framework"] = "MITRE ATT&CK"
    if lookups is None:
        from howler.common.loader import get_lookups

        lookups = cast(dict[str, Any], get_lookups())
    code = result.get("code")
    for kind in ("tactics", "techniques"):
        entries = cast(dict[str, Any], lookups.get(kind) or {})
        if isinstance(code, str) and code in entries:
            if not result.get("title"):
                result["title"] = entries[code]["name"]
            return result

    raise field_error("descriptor.code", "unknown MITRE ATT&CK code")


def read_link(value: Any) -> AnnotationLink:
    """Normalize a create link, ignoring the response-only structured ref.

    Args:
        value: A link string or structured link object from the request.

    Returns:
        The normalized annotation link.

    Raises:
        HowlerValueError: If the value is not a valid link form.
    """
    if isinstance(value, str):
        return normalize_link(ref=value)
    if isinstance(value, dict):
        return normalize_link(structured={key: val for key, val in cast(dict[str, Any], value).items() if key != "ref"})
    raise field_error("link", "must be a reference string or an object")


def validate_classification(value: Any, target: str | None, user: User) -> str:
    """Inherit the target marking by default and validate classification access.

    Args:
        value: The requested annotation classification, if provided.
        target: The linked target's classification.
        user: The caller whose clearance is checked.

    Returns:
        The normalized classification to store.

    Raises:
        HowlerValueError: If the requested classification is invalid or inaccessible.
    """
    if value is None:
        return target or CLASSIFICATION.UNRESTRICTED
    if not isinstance(value, str) or not value:
        raise field_error("classification", "must be a classification string")
    try:
        normalized = CLASSIFICATION.normalize_classification(value)
        is_at_least_target = CLASSIFICATION.max_classification(normalized, target) == normalized
    except InvalidClassification as exc:
        raise field_error("classification", str(exc)) from exc
    if not is_at_least_target:
        raise field_error("classification", "must be at least as restrictive as the target")
    if not is_classification_accessible(user, normalized):
        raise field_error("classification", "cannot exceed your classification clearance")
    return normalized


def require_object(value: Any, field: str) -> dict[str, Any]:
    """Require a JSON object for a structured field.

    Args:
        value: The decoded request value.
        field: The field name used in any validation error.

    Returns:
        The request value as a dictionary.

    Raises:
        HowlerValueError: If the value is not an object.
    """
    if not isinstance(value, dict):
        raise field_error(field, "must be an object")
    return cast(dict[str, Any], value)


def reject_dotted_keys(data: Mapping[str, Any], field: str, *, opaque_keys: frozenset[str] = frozenset()) -> None:
    """Reject dotted keys before ODM normalization so client aliases cannot override validated fields.

    Args:
        data: A structured request mapping to inspect.
        field: The parent field name used in any error message.
        opaque_keys: Child keys whose contents are opaque JSON and may contain dots.

    Raises:
        HowlerValueError: If a non-opaque key contains a dot.
    """
    for key, value in data.items():
        if "." in key:
            raise field_error(f"{field}.{key}", "dotted keys are not allowed")
        if key not in opaque_keys and isinstance(value, Mapping):
            reject_dotted_keys(cast("Mapping[str, Any]", value), f"{field}.{key}")


def _opinion(data: dict[str, Any]) -> dict[str, Any]:
    """Validate rating inputs and derive the label and signed weight."""
    reject_dotted_keys(data, "opinion")
    scale = require_object(data.get("rating"), "opinion.rating").get("scale")
    if type(scale) is not int:
        raise field_error("opinion.rating.scale", "must be an integer from 1 to 5")
    rating = AnnotationRating(data["rating"], context=["opinion", "rating"]).as_primitives()
    confidence = data.get("confidence", 1.0)
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        raise field_error("opinion.confidence", "must be a number between 0 and 1")
    factor = data.get("factor")
    if not isinstance(factor, str) or not factor.strip():
        raise field_error("opinion.factor", "must be a non-empty string")
    sign = 1 if rating["sign"] == RatingSign.CONCERN else -1
    return {
        **data,
        "rating": rating,
        "confidence": confidence,
        "label": f"{data.get('criteria')}:{data.get('sentiment')}.{factor.lower()}",
        "weight": sign * scale**2 * confidence,
    }


def normalize_insight_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Take only editable insight fields and replace client-derived values.

    Args:
        data: Validated annotation fields from a create or edit request.

    Returns:
        The normalized editable insight fields.
    """
    insight = {key: data[key] for key in ("context", "entity", "rationale", "presentation") if key in data}
    for key in ("entity", "presentation"):
        if insight.get(key) is not None:
            reject_dotted_keys(require_object(insight[key], key), key)
    if data.get("descriptor") is not None:
        insight["descriptor"] = validate_descriptor(
            require_object(data["descriptor"], "descriptor"),
            lookups=cast("dict[str, Any]", config_service.lookups),
        )
    if data.get("opinion") is not None:
        insight["opinion"] = _opinion(require_object(data["opinion"], "opinion"))
    if data.get("efficacy") is not None:
        efficacy = require_object(data["efficacy"], "efficacy")
        outcome = efficacy.get("outcome")
        if not isinstance(outcome, str) or outcome not in EFFICACY_VALUES:
            raise field_error("efficacy.outcome", "must be successful, unknown, partial, failed or blocked")
        insight["efficacy"] = {"outcome": outcome, "value": EFFICACY_VALUES[EfficacyOutcome(outcome)]}
    return insight


def normalize_source(data: dict[str, Any], user: User) -> dict[str, Any]:
    """Authenticate the analyst source and encode opaque JSON details for the ODM.

    Args:
        data: The requested source block.
        user: The caller creating or editing the annotation.

    Returns:
        A normalized source object suitable for the annotation ODM.
    """
    source = require_object(data.get("source"), "source").copy()
    reject_dotted_keys(source, "source", opaque_keys=frozenset({"details"}))
    if source.get("method") == SourceMethod.ANALYST:
        if not {"user", "admin"}.intersection(user.type):
            raise field_error("source.method", "analyst requires a user or admin account")
        source["name"] = user.uname
    if source.get("details") is not None:
        try:
            source["details"] = json.dumps(source["details"], allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise field_error("source.details", "must be valid JSON") from exc
    return source


def serialize_details(annotation: dict[str, Any]) -> dict[str, Any]:
    """Decode opaque ODM JSON fields present in an annotation response.

    Args:
        annotation: Serialized annotation or field projection to update in place.
    """
    for block, field in (("snapshot", "original_state"), ("source", "details")):
        if field in (fields := annotation.get(block, {})):
            fields[field] = json.loads(fields[field])
    return annotation


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate fields so two link forms cannot silently override each other."""
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise field_error(key, "provide only one value")
        data[key] = value
    return data


def _parse_create_json(body: bytes) -> Any:
    """Parse annotation JSON while rejecting duplicate object keys."""
    try:
        return json.loads(body, object_pairs_hook=_unique_fields)
    except HowlerValueError:
        raise
    except ValueError as exc:
        raise field_error("annotation", "must be a JSON object or array") from exc


def parse_create_body(body: bytes) -> dict[str, Any]:
    """Parse a single annotation JSON object with no duplicate keys.

    Args:
        body: Raw JSON request body.
    """
    return require_object(_parse_create_json(body), "annotation")


def parse_create_payload(body: bytes) -> dict[str, Any] | list[Any]:
    """Parse either one annotation object or a bulk-create array.

    Args:
        body: Raw JSON request body.
    """
    data = _parse_create_json(body)
    if isinstance(data, dict):
        return cast(dict[str, Any], data)
    if isinstance(data, list):
        return cast(list[Any], data)
    raise field_error("annotation", "must be a JSON object or array")


def parse_recapture_body(body: bytes, *, is_json: bool) -> dict[str, Any]:
    """Parse an optional JSON recapture body, rejecting malformed or non-object payloads.

    Args:
        body: Raw request body bytes.
        is_json: Whether Flask considers the request content type JSON.

    Returns:
        The requested range fields, or an empty dictionary when no body was sent.
    """
    if not body:
        return {}
    if not is_json:
        raise field_error("annotation", "recapture body must be an object")
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise field_error("annotation", "recapture body must be valid JSON") from exc
    return require_object(parsed, "annotation")
