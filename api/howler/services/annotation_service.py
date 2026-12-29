"""Create and read annotations and validate their links and descriptors."""

import json
import re
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from fnmatch import fnmatchcase
from typing import Any, Literal, cast

from howler.common.exceptions import (
    ForbiddenException,
    HowlerValueError,
    InvalidClassification,
    NotFoundException,
    VersionConflict,
)
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import CLASSIFICATION, config
from howler.datastore.collection import CREATE_TOKEN, ESCollection
from howler.datastore.exceptions import DataStoreException, VersionConflictException
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.types import SearchResult
from howler.odm.models.annotation import (
    Annotation,
    AnnotationLink,
    AnnotationRating,
    EfficacyOutcome,
    RatingSign,
    SourceMethod,
    TargetType,
)
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.log import Log
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import comms_service, config_service, user_service
from howler.utils.chunk import chunk
from howler.utils.isotime import now_as_iso
from howler.utils.str_utils import sanitize_lucene_query

VALID_PATH_REGEX = r"[A-Za-z0-9_@-]+(?:\.[A-Za-z0-9_@-]+)*"
SEARCH_DETAIL_FIELDS = frozenset({"snapshot.original_state", "snapshot.original_version", "log"})
EFFICACY_VALUES = {
    EfficacyOutcome.SUCCESSFUL: 1.0,
    EfficacyOutcome.UNKNOWN: 1.0,
    EfficacyOutcome.PARTIAL: 0.8,
    EfficacyOutcome.FAILED: 0.5,
    EfficacyOutcome.BLOCKED: 0.2,
}
PreparedAnnotation = tuple[int, Annotation, Any]
ParsedAnnotation = tuple[int, dict[str, Any], AnnotationLink, Any]

logger = get_logger(__file__)


def _field_error(field: str, message: str) -> HowlerValueError:
    """Raise a HowlerValueError due to an invalid ref."""
    return HowlerValueError(f"{field}: {message}")


def _parse_ref(ref: str) -> dict[str, Any]:
    """Parse a link reference into structured fields."""
    parts = ref.split(":")
    if len(parts) < 2 or len(parts) > 4 or parts[0] not in ("$hit", "$event"):
        raise _field_error("link", "malformed reference")

    result: dict[str, Any] = {"type": parts[0][1:], "id": parts[1]}
    if len(parts) >= 3:
        result["field"] = parts[2]

    if len(parts) != 4:
        return result

    if not parts[2]:
        raise _field_error("link.field", "a range requires a path")

    start_str, sep, end_str = parts[3].partition("-")
    if not sep or not (start_str.isascii() and start_str.isdigit() and end_str.isascii() and end_str.isdigit()):
        raise _field_error("link.range", "malformed range")

    try:
        result["start"], result["end"] = int(start_str), int(end_str)
    except ValueError as exc:
        raise _field_error("link.range", "range is too large") from exc

    return result


def _validate_target(result: dict[str, Any]) -> None:
    """Validate the target type, ID and structured fields."""
    if set(result) - {"type", "id", "field", "start", "end"}:
        raise _field_error("link", "unexpected link fields or multiple link forms")
    if result.get("type") not in ("hit", "event"):
        raise _field_error("link.type", "must be hit or event")
    record_id = result.get("id")
    if not isinstance(record_id, str) or re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", record_id) is None:
        raise _field_error("link.id", "must be an alphanumeric or hyphenated record ID")


def _validate_path_and_range(result: dict[str, Any]) -> None:
    """Validate the path and range, removing optional null fields."""
    for key in ("field", "start", "end"):
        if result.get(key) is None:
            result.pop(key, None)

    field = result.get("field")
    if field is not None and (not isinstance(field, str) or re.fullmatch(VALID_PATH_REGEX, field) is None):
        raise _field_error("link.field", "invalid path")

    if ("start" in result or "end" in result) and field is None:
        raise _field_error("link.field", "a range requires a path")

    if ("start" in result) != ("end" in result):
        missing = "end" if "start" in result else "start"
        raise _field_error(f"link.{missing}", "both range bounds are required")

    if "start" not in result:
        return

    for key in ("start", "end"):
        if type(result[key]) is not int or result[key] < 0:
            raise _field_error(f"link.{key}", "must be a non-negative integer")

    if result["start"] >= result["end"]:
        raise _field_error("link.range", "start must be less than end")


def normalize_link(*, ref: str | None = None, structured: dict[str, Any] | None = None) -> AnnotationLink:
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
        raise _field_error("link", "provide exactly one link form")
    if ref is not None and not isinstance(ref, str):
        raise _field_error("link", "reference must be a string")
    if structured is not None and not isinstance(structured, dict):
        raise _field_error("link", "structured link must be an object")
    result = _parse_ref(ref) if ref is not None else dict(structured or {})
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
                value = value[int(segment)]
            except (IndexError, ValueError) as exc:
                raise _field_error("link.field", "path does not resolve") from exc
        elif not segment.isdigit() and isinstance(value, Mapping) and segment in value:
            value = value[segment]
        else:
            raise _field_error("link.field", "path does not resolve")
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
    return _capture(link, record)[0]


def _capture(link: AnnotationLink, record: dict[str, Any]) -> tuple[str | None, Any]:
    """Resolve the path once and return the captured text and full original state."""
    if link.field is None:
        return None, None

    value = _resolve_path(link.field, record)
    if link.start is None or link.end is None:
        if isinstance(value, str):
            return value, value

        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False), value
        except (TypeError, ValueError) as exc:
            raise _field_error("link.field", "value is not JSON serializable") from exc

    if not isinstance(value, str):
        raise _field_error("link.range", "range requires a string value")

    if link.end > len(value):
        raise _field_error("link.range", "range is out of bounds")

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
    _reject_dotted_keys(result, "descriptor")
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

    raise _field_error("descriptor.code", "unknown MITRE ATT&CK code")


def _read_link(value: Any) -> AnnotationLink:
    """Normalize a create link, ignoring the response-only structured ref."""
    if isinstance(value, str):
        return normalize_link(ref=value)
    if isinstance(value, dict):
        return normalize_link(structured={key: val for key, val in cast(dict[str, Any], value).items() if key != "ref"})
    raise _field_error("link", "must be a reference string or an object")


def _classification(value: Any, target: str | None, user: User) -> str:
    """Inherit the target marking by default, and reject less restrictive or inaccessible markings."""
    if value is None:
        return target or CLASSIFICATION.UNRESTRICTED
    if not isinstance(value, str) or not value:
        raise _field_error("classification", "must be a classification string")
    try:
        normalized = CLASSIFICATION.normalize_classification(value)
        is_at_least_target = CLASSIFICATION.max_classification(normalized, target) == normalized
    except InvalidClassification as exc:
        raise _field_error("classification", str(exc)) from exc
    if not is_at_least_target:
        raise _field_error("classification", "must be at least as restrictive as the target")
    if not is_classification_accessible(user, normalized):
        raise _field_error("classification", "cannot exceed your classification clearance")
    return normalized


def _object(value: Any, field: str) -> dict[str, Any]:
    """Require a JSON object for a structured field."""
    if not isinstance(value, dict):
        raise _field_error(field, "must be an object")
    return cast(dict[str, Any], value)


def _reject_dotted_keys(data: Mapping[str, Any], field: str, *, opaque_keys: frozenset[str] = frozenset()) -> None:
    """Reject dotted keys before ODM normalization so client aliases cannot override validated fields."""
    for key, value in data.items():
        if "." in key:
            raise _field_error(f"{field}.{key}", "dotted keys are not allowed")
        if key not in opaque_keys and isinstance(value, Mapping):
            _reject_dotted_keys(cast("Mapping[str, Any]", value), f"{field}.{key}")


def _opinion(data: dict[str, Any]) -> dict[str, Any]:
    """Validate rating inputs and derive the label and signed weight."""
    _reject_dotted_keys(data, "opinion")
    scale = _object(data.get("rating"), "opinion.rating").get("scale")
    if type(scale) is not int:
        raise _field_error("opinion.rating.scale", "must be an integer from 1 to 5")
    rating = AnnotationRating(data["rating"], context=["opinion", "rating"]).as_primitives()
    confidence = data.get("confidence", 1.0)
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        raise _field_error("opinion.confidence", "must be a number between 0 and 1")
    factor = data.get("factor")
    if not isinstance(factor, str) or not factor.strip():
        raise _field_error("opinion.factor", "must be a non-empty string")
    sign = 1 if rating["sign"] == RatingSign.CONCERN else -1
    return {
        **data,
        "rating": rating,
        "confidence": confidence,
        "label": f"{data.get('criteria')}:{data.get('sentiment')}.{factor.lower()}",
        "weight": sign * scale**2 * confidence,
    }


def _insight_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Take only editable insight fields and replace client-derived values."""
    insight = {key: data[key] for key in ("context", "entity", "rationale", "presentation") if key in data}
    for key in ("entity", "presentation"):
        if insight.get(key) is not None:
            _reject_dotted_keys(_object(insight[key], key), key)
    if data.get("descriptor") is not None:
        insight["descriptor"] = validate_descriptor(
            _object(data["descriptor"], "descriptor"),
            lookups=cast("dict[str, Any]", config_service.lookups),
        )
    if data.get("opinion") is not None:
        insight["opinion"] = _opinion(_object(data["opinion"], "opinion"))
    if data.get("efficacy") is not None:
        efficacy = _object(data["efficacy"], "efficacy")
        outcome = efficacy.get("outcome")
        if not isinstance(outcome, str) or outcome not in EFFICACY_VALUES:
            raise _field_error("efficacy.outcome", "must be successful, unknown, partial, failed or blocked")
        insight["efficacy"] = {"outcome": outcome, "value": EFFICACY_VALUES[EfficacyOutcome(outcome)]}
    return insight


def _source(data: dict[str, Any], user: User) -> dict[str, Any]:
    """Authenticate the analyst source and encode opaque JSON details for the ODM."""
    source = _object(data.get("source"), "source").copy()
    _reject_dotted_keys(source, "source", opaque_keys=frozenset({"details"}))
    if source.get("method") == SourceMethod.ANALYST:
        if not {"user", "admin"}.intersection(user.type):
            raise _field_error("source.method", "analyst requires a user or admin account")
        source["name"] = user.uname
    if source.get("details") is not None:
        try:
            source["details"] = json.dumps(source["details"], allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise _field_error("source.details", "must be valid JSON") from exc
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
            raise _field_error(key, "provide only one value")
        data[key] = value
    return data


def _parse_create_json(body: bytes) -> Any:
    """Parse annotation JSON while rejecting duplicate object keys."""
    try:
        return json.loads(body, object_pairs_hook=_unique_fields)
    except HowlerValueError:
        raise
    except ValueError as exc:
        raise _field_error("annotation", "must be a JSON object or array") from exc


def parse_create_body(body: bytes) -> dict[str, Any]:
    """Parse a single annotation JSON object with no duplicate keys.

    Args:
        body: Raw JSON request body.
    """
    return _object(_parse_create_json(body), "annotation")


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
    raise _field_error("annotation", "must be a JSON object or array")


def _rollback_annotation(ds: HowlerDatastore, annotation_id: str, version: str) -> None:
    """Delete a pending annotation at the saved version, logging any rollback failure."""
    try:
        cast("Any", ds.annotation.delete)(annotation_id, refresh="wait_for", version=version)
    except Exception:
        logger.exception("Failed to roll back pending annotation %s after verification failure", annotation_id)


def _target_collection(ds: HowlerDatastore, link: AnnotationLink) -> Any:
    """Select the hit or event collection that a link points at."""
    return ds.hit if link.type == TargetType.HIT else ds.event


def _build_annotation(data: dict[str, Any], *, user: User, ds: HowlerDatastore) -> tuple[Annotation, Any]:
    """Validate an annotation and capture its target without writing it."""
    link = _read_link(data.get("link"))

    target_collection = _target_collection(ds, link)
    record, target_version = cast(
        "tuple[dict[str, Any] | None, str]",
        target_collection.get(link.id, as_obj=False, version=True),
    )
    if not _target_is_readable(user, target_collection, link.id, record, target_version):
        raise NotFoundException("link.id: target does not exist")

    return _construct_annotation(data, user, link, target_collection, cast(dict[str, Any], record), target_version)


def _target_is_readable(
    user: User, target_collection: Any, target_id: str, record: dict[str, Any] | None, version: str
) -> bool:
    """Check classification and custom access once for a loaded target."""
    return (
        record is not None
        and is_classification_accessible(user, record.get("classification"))
        and user_service.matches_access_control(user, lambda: target_collection, target_id, version=version)
    )


def _construct_annotation(
    data: dict[str, Any],
    user: User,
    link: AnnotationLink,
    target_collection: Any,
    record: dict[str, Any],
    target_version: str,
) -> tuple[Annotation, Any]:
    """Build an annotation model from a previously loaded, readable target."""
    classification = _classification(data.get("classification"), record.get("classification"), user)
    value, original_state = _capture(link, record)
    field_link = link.field is not None
    now = now_as_iso()
    try:
        annotation = Annotation(
            {
                **_insight_fields(data),
                "owner": user.uname,
                "created": now,
                "timestamp": now,
                "modified_by": user.uname,
                "classification": classification,
                "value": value,
                "link": link,
                "target": {
                    "analytic": record.get("howler", {}).get("analytic"),
                    "detection": record.get("howler", {}).get("detection"),
                    "timestamp": record["timestamp"],
                },
                "source": _source(data, user),
                "snapshot": {
                    "original_state": json.dumps(original_state, ensure_ascii=False) if field_link else None,
                    "original_version": None if field_link else target_version,
                },
                "stale_checked": now,
            }
        )
    except TypeError as exc:
        raise _field_error("annotation", str(exc)) from exc

    return annotation, target_collection


def create_annotation(
    data: dict[str, Any],
    *,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    ds: HowlerDatastore | None = None,
) -> tuple[dict[str, Any], str]:
    """Validate, capture and persist an annotation on a readable hit or event.

    Args:
        data: A single annotation input object.
        user: The authenticated creator.
        refresh: Refresh policy for the annotation write.
        ds: Datastore override for the random-data generator.
    """
    store = ds if ds is not None else datastore()
    annotation, target_collection = _build_annotation(data, user=user, ds=store)
    annotation_id = cast(str, annotation["annotation_id"])
    effective_refresh = "wait_for" if refresh is None else refresh
    version = store.annotation.save(annotation_id, annotation, version=CREATE_TOKEN, refresh=effective_refresh)

    try:
        # Guard against concurrent target deletion while the annotation was being created.
        latest_record = cast(
            "dict[str, Any] | None",
            target_collection.get(annotation.link.id, as_obj=False, version=False),
        )
    except Exception:
        _rollback_annotation(store, annotation_id, version)
        raise
    if latest_record is None:
        _rollback_annotation(store, annotation_id, version)
        raise NotFoundException("link.id: target does not exist")

    if is_stale(annotation.link, cast(str | None, annotation.value), latest_record):
        annotation["stale"] = True
        annotation["stale_checked"] = now_as_iso()
        # The version check must succeed before emitting; a conflict propagates so
        # clients never receive a stale=False event for a changed target.
        version = store.annotation.save(annotation_id, annotation, version=version, refresh=effective_refresh)

    result = serialize_details(annotation.as_primitives())
    comms_service.emit("annotations", {"action": "created", "annotation": result, "version": version})
    from howler.services import annotation_queue_service

    targets: list[annotation_queue_service.AnnotationTarget] = [
        {"type": cast(Literal["hit", "event"], annotation.link.type), "id": annotation.link.id}
    ]
    try:
        annotation_queue_service.enqueue_targets(targets)
    except Exception:
        logger.exception("Annotation queue processing failed after creating annotation %s", annotation_id)
    return result, version


def create_annotations(
    data: list[Any],
    *,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    ds: HowlerDatastore | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Validate a bulk-create request completely before writing any annotations.

    Args:
        data: Annotation objects submitted in one request.
        user: The authenticated creator.
        refresh: Refresh policy for the annotation write.
        ds: Optional datastore override.

    Returns:
        Created annotation primitives and an empty error map, or an empty list
        and validation errors keyed by the request item's zero-based index.

    Raises:
        HowlerValueError: If the request exceeds the configured bulk limit.
        DataStoreException: If the datastore cannot complete the bulk write.
    """
    limit = config.system.annotation_bulk_create_limit
    if len(data) > limit:
        raise _field_error("annotations", f"maximum of {limit} items allowed")

    store = ds if ds is not None else datastore()
    prepared, errors = _build_bulk_annotations(data, user=user, ds=store)
    if errors:
        return [], errors
    if not prepared:
        return [], {}

    return _write_bulk_annotations(prepared, refresh=refresh, ds=store)


def _build_bulk_annotations(
    data: list[Any], *, user: User, ds: HowlerDatastore
) -> tuple[list[PreparedAnnotation], dict[str, str]]:
    """Preload readable distinct targets, then build valid annotations and index errors."""
    parsed: list[ParsedAnnotation] = []
    errors: dict[str, str] = {}
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            errors[str(index)] = "annotation: must be a JSON object"
            continue
        data_item = cast(dict[str, Any], item)
        try:
            link = _read_link(data_item.get("link"))
            parsed.append((index, data_item, link, _target_collection(ds, link)))
        except HowlerValueError as exc:
            errors[str(index)] = str(exc)

    targets_by_type: dict[str, set[str]] = {}
    for _, _, link, _ in parsed:
        targets_by_type.setdefault(link.type, set()).add(link.id)

    loaded_targets = _multiget_targets(ds, targets_by_type)
    readable_targets = _check_bulk_target_access(user, parsed, loaded_targets)
    prepared: list[PreparedAnnotation] = []
    for index, item, link, target_collection in parsed:
        target_key = (link.type, link.id)
        if target_key not in readable_targets:
            errors[str(index)] = "link.id: target does not exist"
            continue
        try:
            record, target_version = loaded_targets[target_key]
            annotation, target_collection = _construct_annotation(
                item, user, link, target_collection, record, target_version
            )
            prepared.append((index, annotation, target_collection))
        except HowlerValueError as exc:
            errors[str(index)] = str(exc)

    return prepared, errors


def _multiget_targets(
    ds: HowlerDatastore, targets_by_type: dict[str, set[str]]
) -> dict[tuple[str, str], tuple[dict[str, Any], str]]:
    """Load every distinct target with one multi-get per target collection."""
    targets: dict[tuple[str, str], tuple[dict[str, Any], str]] = {}
    for target_type, target_ids in targets_by_type.items():
        collection = ds.hit if target_type == TargetType.HIT else ds.event
        records = collection.multiget(
            sorted(target_ids),
            as_dictionary=True,
            as_obj=False,
            error_on_missing=False,
            version=True,
        )
        targets.update({(target_type, target_id): value for target_id, value in records.items()})

    return targets


def _check_bulk_target_access(
    user: User,
    parsed: list[ParsedAnnotation],
    loaded_targets: dict[tuple[str, str], tuple[dict[str, Any], str]],
) -> set[tuple[str, str]]:
    """Check each loaded target's classification and custom ACL exactly once."""
    target_collections = {(link.type, link.id): target_collection for _, _, link, target_collection in parsed}
    readable: set[tuple[str, str]] = set()
    for target_key, (record, version) in loaded_targets.items():
        target_type, target_id = target_key
        target_collection = target_collections[target_key]
        if _target_is_readable(user, target_collection, target_id, record, version):
            readable.add((target_type, target_id))

    return readable


def _write_bulk_annotations(
    prepared: list[PreparedAnnotation],
    *,
    refresh: Literal["true", "false", "wait_for"] | None,
    ds: HowlerDatastore,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Persist a prevalidated batch and emit its creation events."""
    bulk_plan: Any = ds.annotation.get_bulk_plan()
    for _, annotation, _ in prepared:
        bulk_plan.add_insert_operation(cast(str, annotation["annotation_id"]), annotation)

    effective_refresh = "wait_for" if refresh is None else refresh
    expected_ids = [cast(str, annotation["annotation_id"]) for _, annotation, _ in prepared]
    written_ids = _execute_annotation_bulk(ds, bulk_plan, expected_ids, effective_refresh)

    try:
        versioned_annotations = ds.annotation.multiget(
            written_ids,
            as_dictionary=True,
            as_obj=False,
            error_on_missing=False,
            version=True,
        )
    except Exception:
        _rollback_bulk_annotations(ds, written_ids)
        raise

    if set(versioned_annotations) != set(expected_ids):
        _rollback_bulk_annotations(ds, written_ids)
        raise DataStoreException("Unable to retrieve versions for every annotation in the bulk request")

    try:
        missing_targets = _missing_bulk_targets(prepared, ds=ds)
    except Exception:
        _rollback_bulk_annotations(ds, written_ids)
        raise

    if missing_targets:
        _rollback_bulk_annotations(ds, written_ids)
        errors = {
            str(index): "link.id: target does not exist"
            for index, annotation, _ in prepared
            if (annotation.link.type, annotation.link.id) in missing_targets
        }
        return [], errors

    results: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    try:
        for _, annotation, _ in prepared:
            annotation_id = cast(str, annotation["annotation_id"])
            result = serialize_details(annotation.as_primitives())
            results.append(result)
            events.append(
                {"action": "created", "annotation": result, "version": versioned_annotations[annotation_id][1]}
            )
    except Exception:
        _rollback_bulk_annotations(ds, written_ids)
        raise

    for event in events:
        comms_service.emit("annotations", event)

    from howler.services import annotation_queue_service

    targets: list[annotation_queue_service.AnnotationTarget] = [
        {"type": cast(Literal["hit", "event"], target_type), "id": target_id}
        for target_type, target_id in dict.fromkeys(
            (annotation.link.type, annotation.link.id) for _, annotation, _ in prepared
        )
    ]
    try:
        annotation_queue_service.enqueue_targets(targets)
    except Exception:
        logger.exception("Annotation queue processing failed after bulk create")

    return results, {}


def _execute_annotation_bulk(ds: HowlerDatastore, bulk_plan: Any, expected_ids: list[str], refresh: str) -> list[str]:
    """Run the bulk write, compensating for partial success or an exception."""
    try:
        succeeded = ds.annotation.bulk(bulk_plan, refresh=refresh)
    except Exception:
        _rollback_bulk_annotations(ds, bulk_plan.written_ids)
        raise

    written_ids = list(dict.fromkeys(bulk_plan.written_ids))
    if not succeeded or set(written_ids) != set(expected_ids):
        _rollback_bulk_annotations(ds, written_ids)
        raise DataStoreException("Unable to create every annotation in the bulk request")

    return written_ids


def _rollback_bulk_annotations(ds: HowlerDatastore, annotation_ids: Iterable[str]) -> None:
    """Delete every known successful write, continuing if one cleanup fails."""
    for annotation_id in dict.fromkeys(annotation_ids):
        try:
            cast("Any", ds.annotation.delete)(annotation_id, refresh="wait_for")
        except Exception:
            logger.exception("Failed to roll back annotation %s after bulk-create failure", annotation_id)


def _missing_bulk_targets(prepared: list[PreparedAnnotation], *, ds: HowlerDatastore) -> set[tuple[str, str]]:
    """Find targets deleted between validation and the end of the bulk write."""
    target_ids_by_type: dict[str, set[str]] = {}
    for _, annotation, _ in prepared:
        target_ids_by_type.setdefault(annotation.link.type, set()).add(annotation.link.id)

    missing: set[tuple[str, str]] = set()
    for target_type, target_ids in target_ids_by_type.items():
        collection = ds.hit if target_type == TargetType.HIT else ds.event
        records = collection.multiget(sorted(target_ids), as_dictionary=True, as_obj=False, error_on_missing=False)
        missing.update((target_type, target_id) for target_id in target_ids if target_id not in records)

    return missing


def get_annotation(
    id: str, *, as_odm: Literal[True], version: Literal[True], user: User | None
) -> tuple[Annotation | None, str | None]:
    """Fetch a classification-filtered annotation and its ETag version.

    Args:
        id: Annotation ID.
        as_odm: Return the annotation as an ODM object.
        version: Include the datastore version token.
        user: Reader whose classification is checked.
    """
    ds = datastore()
    annotation, token = cast(
        "tuple[Annotation | None, str | None]", ds.annotation.get(id, as_obj=as_odm, version=version)
    )
    if (
        annotation is None
        or not is_classification_accessible(user, cast(str, annotation["classification"]))
        or not user_service.matches_access_control(user, lambda: ds.annotation, id, version=token)
    ):
        return None, None

    link = annotation.link
    target = _target_collection(ds, link).get(link.id, as_obj=False, version=False)
    if target is None:
        return None, None

    return annotation, token


def save_annotation(
    annotation: Annotation,
    version: str,
    *,
    user: User,
    explanation: str,
    key: str | None = None,
    previous_value: str | None = None,
    new_value: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Version-save a mutation, append its audit entry and emit the updated annotation.

    Args:
        annotation: The annotation revision being changed.
        version: The revision token used to protect the write.
        user: The actor making the change.
        explanation: Human-readable description of the change.
        key: Optional field changed by the operation.
        previous_value: Optional previous scalar value for the audit log.
        new_value: Optional new scalar value for the audit log.
        refresh: Datastore refresh policy.

    Returns:
        The serialized updated annotation and its new datastore version.
    """
    values = annotation.as_primitives()
    timestamp = now_as_iso()
    values["timestamp"] = timestamp
    values["modified_by"] = user.uname
    logs = cast(list[dict[str, Any]], values.get("log") or [])
    logs.append(
        Log(
            {
                "timestamp": timestamp,
                "key": key,
                "previous_value": previous_value,
                "new_value": new_value,
                "previous_version": version,
                "explanation": explanation,
                "user": user.uname,
            }
        ).as_primitives()
    )
    values["log"] = logs
    updated = Annotation(values)

    new_version = datastore().annotation.save(
        cast(str, values["annotation_id"]), updated, version=version, refresh=refresh or "wait_for"
    )
    result = serialize_details(updated.as_primitives())
    try:
        comms_service.emit("annotations", {"action": "updated", "annotation": result, "version": new_version})
    except Exception:
        logger.exception("Failed to emit updated annotation event for %s", values["annotation_id"])
    _enqueue_annotation_target(updated)
    return result, new_version


def vote_annotation(
    annotation: Annotation,
    version: str,
    *,
    vote: Any,
    rationale: Any = None,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Create or replace the caller's verdict on an annotation.

    Args:
        annotation: The visible annotation revision receiving the verdict.
        version: The revision token used to protect the write.
        vote: The support or refute vote supplied by the caller.
        rationale: Optional explanation for the verdict.
        user: The authenticated voter.
        refresh: Datastore refresh policy.

    Returns:
        The serialized updated annotation and its new datastore version.
    """
    if cast(str, annotation.as_primitives()["owner"]) == user.uname:
        raise ForbiddenException("Annotation owners cannot vote on their own annotations")
    if not isinstance(vote, str) or vote not in {"support", "refute"}:
        raise _field_error("vote", "must be support or refute")
    if rationale is not None and not isinstance(rationale, str):
        raise _field_error("rationale", "must be a string")

    values = annotation.as_primitives()
    verdicts = cast(list[dict[str, Any]], values.get("verdicts") or [])
    previous_verdict = next((verdict for verdict in verdicts if verdict.get("voter") == user.uname), None)
    verdicts = [verdict for verdict in verdicts if verdict.get("voter") != user.uname]
    verdict = {
        "vote": vote,
        "voter": user.uname,
        "timestamp": now_as_iso(),
        "outdated": False,
    }
    if rationale is not None:
        verdict["rationale"] = rationale
    verdicts.append(verdict)
    values["verdicts"] = verdicts

    return save_annotation(
        Annotation(values),
        version,
        user=user,
        explanation=f"Submitted {vote} verdict",
        key="verdicts",
        previous_value=cast(str | None, previous_verdict.get("vote") if previous_verdict else None),
        new_value=vote,
        refresh=refresh,
    )


def delete_verdict(
    annotation: Annotation,
    version: str,
    *,
    user: User,
    voter: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Remove the caller's verdict, or an arbitrary voter's verdict as an admin.

    Args:
        annotation: The visible annotation revision being changed.
        version: The revision token used to protect the write.
        user: The authenticated requester.
        voter: Optional voter name to remove; only admins may supply this.
        refresh: Datastore refresh policy.

    Returns:
        The serialized annotation and its current or new datastore version.

    Raises:
        ForbiddenException: If a non-admin tries to remove another voter's verdict.
    """
    if voter is not None and "admin" not in user.type:
        raise ForbiddenException("Only an admin can remove another user's verdict")

    target_voter = voter or user.uname
    values = annotation.as_primitives()
    verdicts = cast(list[dict[str, Any]], values.get("verdicts") or [])
    removed_verdict = next((verdict for verdict in verdicts if verdict.get("voter") == target_voter), None)
    if removed_verdict is None:
        return serialize_details(values), version

    values["verdicts"] = [verdict for verdict in verdicts if verdict.get("voter") != target_voter]
    return save_annotation(
        Annotation(values),
        version,
        user=user,
        explanation=f"Removed {target_voter}'s verdict",
        key="verdicts",
        previous_value=cast(str | None, removed_verdict.get("vote")),
        refresh=refresh,
    )


def validate_if_match(version: str, if_match: str | None) -> None:
    """Reject a stale optional If-Match value before a single-annotation mutation.

    Args:
        version: Current annotation version from the ETag getter.
        if_match: Optional If-Match header supplied by the caller.

    Raises:
        VersionConflict: If the caller supplied a version other than the current one.
    """
    if if_match is not None and if_match != version:
        raise VersionConflict("Annotation version conflict")


def _enqueue_annotation_target(annotation: Annotation) -> None:
    """Queue the target affected by a successfully saved annotation mutation."""
    link = annotation.link
    annotation_id = cast(str, annotation.as_primitives()["annotation_id"])
    try:
        from howler.services import annotation_queue_service

        annotation_queue_service.enqueue_targets([{"type": cast(Literal["hit", "event"], link.type), "id": link.id}])
    except Exception:
        logger.exception("Annotation queue processing failed for annotation %s", annotation_id)


def _require_owner_or_admin(annotation: Annotation, user: User) -> None:
    """Require the annotation owner or an administrator."""
    owner = cast(str, annotation.as_primitives()["owner"])
    if owner != user.uname and "admin" not in user.type:
        raise ForbiddenException("Only the annotation owner or an admin can make this change")


def _annotation_is_locked(annotation: Annotation) -> bool:
    """Report the locked state from an annotation's snapshot."""
    values = annotation.as_primitives()
    snapshot = cast(dict[str, Any], values.get("snapshot") or {})
    return bool(snapshot.get("locked", False))


def lock_annotation(
    annotation: Annotation,
    version: str,
    *,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Lock an annotation; only its owner may do so.

    Args:
        annotation: The visible annotation revision being locked.
        version: The revision token used to protect the write.
        user: The actor making the change.
        refresh: Datastore refresh policy.

    Returns:
        The serialized annotation and its current or new datastore version.
    """
    if cast(str, annotation.as_primitives()["owner"]) != user.uname:
        raise ForbiddenException("Only the annotation owner can lock it")
    values = annotation.as_primitives()
    snapshot = cast(dict[str, Any], values.get("snapshot") or {})
    if snapshot.get("locked"):
        return serialize_details(annotation.as_primitives()), version

    snapshot["locked"] = True
    values["snapshot"] = snapshot
    updated = Annotation(values)
    return save_annotation(
        updated,
        version,
        user=user,
        explanation="Locked annotation",
        key="snapshot.locked",
        previous_value="false",
        new_value="true",
        refresh=refresh,
    )


def unlock_annotation(
    annotation: Annotation,
    version: str,
    *,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Unlock an annotation; only an administrator may do so.

    Args:
        annotation: The visible annotation revision being unlocked.
        version: The revision token used to protect the write.
        user: The actor making the change.
        refresh: Datastore refresh policy.

    Returns:
        The serialized annotation and its current or new datastore version.
    """
    if "admin" not in user.type:
        raise ForbiddenException("Only an admin can unlock an annotation")
    values = annotation.as_primitives()
    snapshot = cast(dict[str, Any], values.get("snapshot") or {})
    if not snapshot.get("locked"):
        return serialize_details(annotation.as_primitives()), version

    snapshot["locked"] = False
    values["snapshot"] = snapshot
    updated = Annotation(values)
    return save_annotation(
        updated,
        version,
        user=user,
        explanation="Unlocked annotation",
        key="snapshot.locked",
        previous_value="true",
        new_value="false",
        refresh=refresh,
    )


def recapture_annotation(
    annotation: Annotation,
    version: str,
    *,
    user: User,
    new_range: dict[str, Any] | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Refresh an annotation's captured value and optionally replace its substring range.

    Args:
        annotation: The visible annotation revision being recaptured.
        version: The revision token used to protect the write.
        user: The actor making the change.
        new_range: Optional pair of ``start`` and ``end`` offsets.
        refresh: Datastore refresh policy.

    Returns:
        The serialized updated annotation and its new datastore version.
    """
    _require_owner_or_admin(annotation, user)
    if _annotation_is_locked(annotation):
        raise VersionConflict("annotation is locked")

    range_data = new_range or {}
    for field in range_data:
        if field not in {"start", "end"}:
            raise _field_error(field, "only range start and end can be changed")
    if ("start" in range_data) != ("end" in range_data):
        raise _field_error("link.range", "both start and end are required")

    link_data: dict[str, Any] = {
        "type": annotation.link.type,
        "id": annotation.link.id,
    }
    if annotation.link.field is not None:
        link_data["field"] = annotation.link.field
    if range_data:
        link_data.update(range_data)
    elif annotation.link.start is not None:
        link_data["start"] = annotation.link.start
        link_data["end"] = annotation.link.end
    link = normalize_link(structured=link_data)

    target_collection = _target_collection(datastore(), link)
    target, target_version = cast(
        "tuple[dict[str, Any] | None, str]", target_collection.get(link.id, as_obj=False, version=True)
    )
    if (
        target is None
        or not is_classification_accessible(user, target.get("classification"))
        or not user_service.matches_access_control(user, lambda: target_collection, link.id, version=target_version)
    ):
        raise NotFoundException("link.id: target does not exist")

    values = annotation.as_primitives()
    _classification(cast(str, values["classification"]), target.get("classification"), user)
    value = capture_value(link, target)
    previous_value = cast(str | None, values.get("value"))
    values["link"] = link.as_primitives()
    values["value"] = value
    values["stale"] = False
    values["stale_checked"] = now_as_iso()
    for verdict in cast(list[dict[str, Any]], values.get("verdicts") or []):
        verdict["outdated"] = True
    updated = Annotation(values)

    return save_annotation(
        updated,
        version,
        user=user,
        explanation="Recaptured annotation value",
        key="value",
        previous_value=previous_value,
        new_value=value,
        refresh=refresh,
    )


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
        raise _field_error("annotation", "recapture body must be an object")
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise _field_error("annotation", "recapture body must be valid JSON") from exc
    return _object(parsed, "annotation")


def delete_annotations(
    annotation_ids: list[str],
    *,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> list[dict[str, Any]]:
    """Delete annotations individually and return a result for each requested ID.

    Args:
        annotation_ids: IDs to delete.
        user: The actor requesting deletion.
        refresh: Datastore refresh policy.

    Returns:
        One success or error result per requested annotation ID.
    """
    results: list[dict[str, Any]] = []
    store = datastore()
    for annotation_id in annotation_ids:
        annotation, version = get_annotation(annotation_id, as_odm=True, version=True, user=user)
        if annotation is None or version is None:
            results.append({"annotation_id": annotation_id, "success": False, "error": "Annotation does not exist"})
            continue

        try:
            _require_owner_or_admin(annotation, user)
        except ForbiddenException as exc:
            results.append({"annotation_id": annotation_id, "success": False, "error": str(exc)})
            continue

        try:
            events = capture_deleted_annotations([(annotation.as_primitives(), version)], ds=store)
        except Exception:
            logger.exception("Unable to capture access filters for deleted annotation %s", annotation_id)
            events = []

        try:
            deleted = cast(
                bool,
                cast("Any", store.annotation.delete)(annotation_id, version=version, refresh=refresh or "wait_for"),
            )
        except VersionConflictException:
            results.append({"annotation_id": annotation_id, "success": False, "error": "Annotation version conflict"})
            continue
        if not deleted:
            results.append({"annotation_id": annotation_id, "success": False, "error": "Annotation does not exist"})
            continue

        emit_deleted_annotations(events, [annotation_id])
        _enqueue_annotation_target(annotation)
        results.append({"annotation_id": annotation_id, "success": True})

    return results


def _editable_patch(data: dict[str, Any]) -> dict[str, Any]:
    """Return editable fields, ignoring server-computed values and rejecting other fields."""
    editable_fields = {
        "context",
        "entity",
        "descriptor",
        "opinion",
        "efficacy",
        "rationale",
        "presentation",
        "source",
        "classification",
    }
    computed_fields = {"value", "stale", "stale_checked"}
    for field in data:
        if field not in computed_fields and field not in editable_fields:
            raise _field_error(field, "field is not editable")
    return {field: value for field, value in data.items() if field not in computed_fields}


def _apply_source_details_patch(merged: dict[str, Any], source_data: Any) -> None:
    """Apply the editable source.details field to serialized annotation values."""
    source_patch = _object(source_data, "source")
    for field in source_patch:
        if field != "details":
            raise _field_error(f"source.{field}", "field is not editable")
    _reject_dotted_keys(source_patch, "source", opaque_keys=frozenset({"details"}))
    if "details" not in source_patch:
        return

    source = dict(cast(dict[str, Any], merged.get("source") or {}))
    details = source_patch["details"]
    if details is None:
        source.pop("details", None)
    else:
        try:
            source["details"] = json.dumps(details, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise _field_error("source.details", "must be valid JSON") from exc
    merged["source"] = source


def _build_annotation_patch(annotation: Annotation, patch: dict[str, Any], user: User) -> tuple[Annotation, list[str]]:
    """Merge and validate an annotation patch, returning its normalized fields for logging."""
    merged = annotation.as_primitives()
    insight_input: dict[str, Any] = {field: patch[field] for field in ("context", "rationale") if field in patch}
    for field in ("entity", "descriptor", "opinion", "efficacy", "presentation"):
        if field not in patch:
            continue
        if patch[field] is None:
            merged[field] = None
        else:
            insight_input[field] = patch[field]
    merged.update(_insight_fields(insight_input))

    if "classification" in patch:
        classification = patch["classification"]
        if not isinstance(classification, str):
            raise _field_error("classification", "must be a classification string")
        merged["classification"] = _classification(classification, merged["classification"], user)
    if "source" in patch:
        _apply_source_details_patch(merged, patch["source"])

    try:
        updated = Annotation(merged)
    except TypeError as exc:
        raise _field_error("annotation", str(exc)) from exc
    log_fields = ["source.details" if field == "source" else field for field in patch]
    return updated, log_fields


def _meaning_changed(before: Annotation, after: Annotation) -> bool:
    """Report whether a patch changed an annotation field that affects its meaning."""
    before_values = before.as_primitives()
    after_values = after.as_primitives()
    return any(
        before_values.get(field) != after_values.get(field) for field in ("opinion", "descriptor", "entity", "efficacy")
    )


def _mark_verdicts_outdated(annotation: Annotation) -> Annotation:
    """Mark every verdict on a meaningfully edited annotation as outdated."""
    values = annotation.as_primitives()
    verdicts = cast(list[dict[str, Any]], values.get("verdicts") or [])
    for verdict in verdicts:
        verdict["outdated"] = True
    values["verdicts"] = verdicts
    return Annotation(values)


def update_annotation(
    annotation: Annotation,
    version: str,
    data: dict[str, Any],
    *,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Apply a validated partial edit to an annotation.

    Args:
        annotation: The visible annotation revision being edited.
        version: The revision token used to protect the write.
        data: Editable fields supplied by the caller.
        user: The actor making the change.
        refresh: Datastore refresh policy.

    Returns:
        The serialized updated annotation and its new datastore version.

    Raises:
        ForbiddenException: If the caller is neither the owner nor an admin.
        HowlerValueError: If the patch contains invalid or non-editable fields.
    """
    _require_owner_or_admin(annotation, user)
    if _annotation_is_locked(annotation):
        raise VersionConflict("annotation is locked")

    patch = _editable_patch(data)
    if not patch:
        return serialize_details(annotation.as_primitives()), version

    updated, log_fields = _build_annotation_patch(annotation, patch, user)
    if _meaning_changed(annotation, updated):
        updated = _mark_verdicts_outdated(updated)

    return save_annotation(
        updated,
        version,
        user=user,
        explanation=f"Updated annotation fields: {', '.join(log_fields)}",
        key=", ".join(log_fields),
        refresh=refresh,
    )


def list_target_annotations(
    target_type: Literal["hit", "event"],
    target_id: str,
    *,
    user: User,
    offset: int = 0,
    rows: int = 25,
    sort: str = "created asc",
    fl: str | None = None,
    field: str | None = None,
    ds: HowlerDatastore | None = None,
) -> SearchResult[dict[str, Any]]:
    """List readable annotations for a readable hit or event.

    Args:
        target_type: Type of the linked target.
        target_id: Target record ID.
        user: Reader whose access is checked for both target and annotations.
        offset: Number of matching annotations to skip.
        rows: Maximum page size, capped at the datastore search limit.
        sort: Sort expression, defaulting to creation time ascending.
        fl: Optional annotation field projection.
        field: Optional exact linked-field filter.
        ds: Optional datastore override.

    Returns:
        Search results containing the requested annotation page.

    Raises:
        NotFoundException: If the target is missing or unreadable.
        HowlerValueError: If paging or field parameters are invalid.
    """
    if offset < 0:
        raise _field_error("offset", "must be a non-negative integer")
    if rows < 0:
        raise _field_error("rows", "must be a non-negative integer")
    if field is not None and re.fullmatch(VALID_PATH_REGEX, field) is None:
        raise _field_error("field", "invalid path")

    store = ds if ds is not None else datastore()
    target_collection = store.hit if target_type == "hit" else store.event
    target, token = cast(
        "tuple[dict[str, Any] | None, str | None]",
        target_collection.get(target_id, as_obj=False, version=True),
    )
    if (
        target is None
        or not is_classification_accessible(user, target.get("classification"))
        or not user_service.matches_access_control(user, lambda: target_collection, target_id, version=token)
    ):
        raise NotFoundException("Target does not exist")

    safe_target_id = sanitize_lucene_query(target_id)
    query = f'link.type:{target_type} AND link.id:"{safe_target_id}"'
    if field is not None:
        safe_field = sanitize_lucene_query(field)
        query += f' AND link.field:"{safe_field}"'

    result: SearchResult[dict[str, Any]] = store.annotation.search(
        query,
        as_obj=False,
        offset=offset,
        rows=min(rows, ESCollection.MAX_SEARCH_ROWS),
        sort=sort,
        fl=fl,
        access_control=user_service.resolve_user_access_control(user),
    )
    return _format_annotation_search_result(result, fl)


def _format_annotation_search_result(
    result: SearchResult[dict[str, Any]], fl: str | None
) -> SearchResult[dict[str, Any]]:
    """Decode opaque annotation fields and omit details not requested by the caller."""
    requested_fields = [field.strip() for field in fl.split(",")] if fl else []
    for annotation in result["items"]:
        serialize_details(annotation)
        for detail_field in SEARCH_DETAIL_FIELDS:
            parent, _, leaf = detail_field.partition(".")
            if not _search_field_requested(detail_field, requested_fields):
                if parent in annotation and isinstance(annotation[parent], dict):
                    annotation[parent].pop(leaf, None)
                elif parent == "log":
                    annotation.pop(parent, None)

    return result


def _search_field_requested(field: str, requested_fields: list[str]) -> bool:
    """Check whether a search field or wildcard selects a stored path."""
    return any(
        requested == "*" or field == requested or field.startswith(f"{requested}.") or fnmatchcase(field, requested)
        for requested in requested_fields
    )


def annotations_by_target(
    targets: list[tuple[Literal["hit", "event"], str]],
    *,
    user: User,
    fl: str | None = None,
    ds: HowlerDatastore | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Fetch caller-readable annotations for many target records in one streamed query.

    Args:
        targets: Target type and record ID pairs from one result page.
        user: Reader whose annotation access is enforced by classification and ACL filters.
        fl: Optional list of annotation fields to include in each result.
        ds: Optional datastore override.

    Returns:
        Readable annotations grouped by ``(target_type, target_id)``.
    """
    target_set = set(targets)
    if not target_set:
        return {}

    terms_by_type: dict[str, set[str]] = {}
    for target_type, target_id in target_set:
        terms_by_type.setdefault(target_type, set()).add(target_id)

    query_groups: list[str] = []
    for target_type, target_ids in terms_by_type.items():
        target_terms = " OR ".join(f'"{target_id}"' for target_id in sorted(target_ids))
        query_groups.append(f"(link.type:{target_type} AND link.id:({target_terms}))")

    store = ds if ds is not None else datastore()
    access_control = user_service.resolve_user_access_control(user)
    annotations_by_target: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
    stream = cast(
        Iterable[Annotation],
        store.annotation.stream_search(" OR ".join(query_groups), access_control=access_control, as_obj=True),
    )
    for annotation in stream:
        key = (str(annotation.link.type), annotation.link.id)
        if key not in target_set:
            continue

        data = serialize_details(annotation.as_primitives())
        snapshot = data.get("snapshot")
        if isinstance(snapshot, dict):
            snapshot_fields = cast(dict[str, Any], snapshot)
            snapshot_fields.pop("original_state", None)
            snapshot_fields.pop("original_version", None)
        data.pop("log", None)
        created = str(data.get("created") or "")
        if fl:
            data = _project_annotation_fields(data, fl)
        annotations_by_target.setdefault(key, []).append((created, data))

    return {
        key: [annotation for _, annotation in sorted(target_annotations, key=lambda item: item[0])]
        for key, target_annotations in annotations_by_target.items()
    }


def _project_annotation_fields(annotation: dict[str, Any], fl: str) -> dict[str, Any]:
    """Project a serialized annotation onto requested dotted fields."""
    projected: dict[str, Any] = {}
    for requested in fl.split(","):
        path = requested.strip()
        if path.startswith("__annotations."):
            path = path.removeprefix("__annotations.")
        if not path or path in SEARCH_DETAIL_FIELDS:
            continue
        if path == "*":
            return annotation

        if path.endswith(".*"):
            _copy_annotation_wildcard(annotation, projected, path[:-2])
            continue

        _copy_annotation_path(annotation, projected, path)

    return projected


def _copy_annotation_path(source: dict[str, Any], destination: dict[str, Any], path: str) -> None:
    """Copy a dotted path from a serialized annotation into a projection."""
    parts = path.split(".")
    for part in parts[:-1]:
        child = source.get(part)
        if not isinstance(child, dict):
            return
        destination = cast(dict[str, Any], destination.setdefault(part, {}))
        source = cast(dict[str, Any], child)

    leaf = parts[-1]
    if leaf in source:
        destination[leaf] = source[leaf]


def _copy_annotation_wildcard(source: dict[str, Any], destination: dict[str, Any], parent_path: str) -> None:
    """Copy all immediate child fields below a requested annotation path."""
    parts = parent_path.split(".")
    for part in parts[:-1]:
        child = source.get(part)
        if not isinstance(child, dict):
            return
        destination = cast(dict[str, Any], destination.setdefault(part, {}))
        source = cast(dict[str, Any], child)

    leaf = parts[-1]
    child = source.get(leaf)
    if isinstance(child, dict):
        destination[leaf] = dict(cast(dict[str, Any], child))


def split_metadata_fl(fl: str | list[str] | None, target_types: set[str]) -> tuple[str | None, str | None]:
    """Split hit/event search fields from annotation metadata fields.

    Unprefixed fields may select either record or annotation fields. The
    ``__annotations.`` prefix selects an annotation field explicitly.

    Args:
        fl: Comma-separated field list from the v2 search request.
        target_types: Record types included in the search.

    Returns:
        A tuple of ``(record_fields, annotation_fields)``; either can be None
        when that side has no explicit projection.
    """
    if not fl:
        return None, None

    annotation_fields = set(Annotation.flat_fields())
    record_fields: set[str] = set()
    if "hit" in target_types:
        record_fields.update(Hit.flat_fields())
    if "event" in target_types:
        record_fields.update(Event.flat_fields())

    selected_records: list[str] = []
    selected_annotations: list[str] = []
    entries = [field for item in (fl if isinstance(fl, list) else [fl]) for field in item.split(",")]
    for requested in entries:
        field = requested.strip()
        if not field:
            continue

        explicit_annotation_field = field.startswith("__annotations.")
        annotation_field = field.removeprefix("__annotations.") if explicit_annotation_field else field
        matches_annotation = annotation_field == "*" or any(
            stored == annotation_field
            or stored.startswith(f"{annotation_field}.")
            or fnmatchcase(stored, annotation_field)
            for stored in annotation_fields
        )
        matches_record = field in {"id", "__index"} or any(
            stored == field or stored.startswith(f"{field}.") or fnmatchcase(stored, field) for stored in record_fields
        )

        if explicit_annotation_field or matches_annotation:
            selected_annotations.append(annotation_field)
        if matches_record or not matches_annotation:
            selected_records.append(field)

    return (
        ",".join(selected_records) or None,
        ",".join(selected_annotations) or None,
    )


@contextmanager
def cleanup_deleted_targets(
    target_type: Literal["hit", "event"],
    *,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    ds: HowlerDatastore | None = None,
) -> Generator[list[str], None, None]:
    """Collect confirmed target deletions and delete their annotations on exit, even if the block fails.

    When the block raises, a cleanup failure is logged so the original error still propagates.

    Args:
        target_type: Target index type ("hit" or "event").
        refresh: Refresh policy for the annotation delete operation.
        ds: Optional datastore override.

    Yields:
        The list to append each confirmed deleted target ID to.
    """
    deleted_ids: list[str] = []
    try:
        yield deleted_ids
    except BaseException:
        if deleted_ids:
            try:
                delete_target_annotations(target_type, deleted_ids, refresh=refresh, ds=ds)
            except Exception:
                logger.exception("Annotation cleanup failed for %d deleted %s(s)", len(deleted_ids), target_type)
        raise
    if deleted_ids:
        delete_target_annotations(target_type, deleted_ids, refresh=refresh, ds=ds)


def _active_reader_access_controls(store: HowlerDatastore) -> set[str]:
    """Collect custom filters for active user/admin socket readers, excluding classification-only filters."""
    # access_control is not searchable, so restrict the search to socket reader roles then inspect its source via mget.
    user_ids: list[str] = [
        cast(str, user["uname"])
        for user in store.user.stream_search("type:(user OR admin) AND is_active:true", fl="uname", as_obj=False)
    ]
    access_controls: set[str] = set()
    for user_id_chunk in chunk(user_ids, 200):
        readers = store.user.multiget(user_id_chunk, as_dictionary=False, as_obj=True, error_on_missing=False)
        for reader in readers:
            if not reader.is_active or not {"user", "admin"}.intersection(reader.type):
                continue
            if access_control := user_service.resolve_custom_access_control(reader):
                access_controls.add(access_control)
    return access_controls


def _matching_annotation_ids(
    store: HowlerDatastore,
    annotations: Sequence[tuple[dict[str, Any], str]],
    access_control: str,
) -> set[str]:
    """Find annotations matching one custom reader filter, constrained to their captured revisions."""
    if not annotations:
        return set()

    versions = {annotation["annotation_id"]: version for annotation, version in annotations}
    annotation_ids = list(versions)
    query = {
        "bool": {
            "filter": [
                {"ids": {"values": annotation_ids}},
                {"query_string": {"query": access_control}},
            ]
        }
    }
    try:
        response = store.annotation.with_retries(
            store.annotation.datastore.client.search,
            index=store.annotation.name,
            query=query,
            size=len(annotation_ids),
            source=False,
            seq_no_primary_term=True,
        )
    except Exception:
        logger.warning("Failed to evaluate an annotation deletion reader filter", exc_info=True)
        return set()

    if response.get("timed_out") or response.get("_shards", {}).get("failed"):
        logger.warning("Incomplete search while evaluating an annotation deletion reader filter")
        return set()

    matched_ids: set[str] = set()
    for hit in response.get("hits", {}).get("hits", []):
        annotation_id = hit.get("_id")
        version = f"{hit['_seq_no']}---{hit['_primary_term']}"
        if store.annotation.ilm_config:
            version = f"{hit['_index']}---{version}"
        if annotation_id in versions and version == versions[annotation_id]:
            matched_ids.add(annotation_id)
    return matched_ids


def capture_deleted_annotations(
    annotations: Iterable[tuple[dict[str, Any], str]],
    *,
    ds: HowlerDatastore | None = None,
) -> list[dict[str, Any]]:
    """Prepare minimal delete socket payloads and capture matching custom reader filters in bounded searches.

    Args:
        annotations: Annotation document and version pairs captured before deletion.
        ds: Optional datastore override.

    Returns:
        Prepared socket event payloads. The private ``_authorized_filters`` field is removed at socket delivery.
    """
    rows = list(annotations)
    if not rows:
        return []

    store = ds if ds is not None else datastore()
    access_controls: set[str]
    try:
        access_controls = _active_reader_access_controls(store)
    except Exception:
        logger.exception("Failed to collect custom socket reader access controls for annotation deletions")
        access_controls = set()

    prepared: list[dict[str, Any]] = []
    for annotation_chunk in chunk(rows, 200):
        authorized_by_id: dict[str, list[str]] = {
            annotation["annotation_id"]: [] for annotation, _version in annotation_chunk
        }
        for access_control in access_controls:
            for annotation_id in _matching_annotation_ids(store, annotation_chunk, access_control):
                authorized_by_id[annotation_id].append(access_control)

        for annotation, version in annotation_chunk:
            prepared.append(
                {
                    "action": "deleted",
                    "annotation": {
                        "annotation_id": annotation["annotation_id"],
                        "link": annotation["link"],
                        "classification": annotation["classification"],
                    },
                    "version": version,
                    "_authorized_filters": authorized_by_id[annotation["annotation_id"]],
                }
            )
    return prepared


def emit_deleted_annotations(events: Iterable[dict[str, Any]], deleted_ids: Iterable[str]) -> None:
    """Emit prepared annotation delete events only for confirmed deletions, isolating publisher failures.

    Args:
        events: Payloads returned by :func:`capture_deleted_annotations`.
        deleted_ids: Annotation IDs confirmed absent after the delete operation.
    """
    confirmed_ids = set(deleted_ids)
    for event in events:
        annotation_id = event["annotation"]["annotation_id"]
        if annotation_id not in confirmed_ids:
            continue
        try:
            comms_service.emit("annotations", event)
        except Exception:
            logger.exception("Failed to emit deleted annotation event for %s", annotation_id)


def delete_target_annotations(
    target_type: Literal["hit", "event"],
    target_ids: Iterable[str],
    *,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    ds: HowlerDatastore | None = None,
) -> None:
    """Delete all annotations linked to the given hit or event IDs.

    Args:
        target_type: Target index type ("hit" or "event").
        target_ids: Target document IDs whose linked annotations should be removed.
        refresh: Refresh policy for the annotation delete operation.
        ds: Optional datastore override.
    """
    ids = list(dict.fromkeys(target_ids))
    if not ids:
        return

    store = ds if ds is not None else datastore()
    store.annotation.refresh_all()
    effective_refresh = refresh or "true"

    annotation_ids: list[str] = []
    for target_id_chunk in chunk(ids, 200):
        target_ids_query = " OR ".join(f'"{sanitize_lucene_query(target_id)}"' for target_id in target_id_chunk)
        annotation_ids.extend(
            annotation["annotation_id"]
            for annotation in store.annotation.stream_search(
                f"link.type:{target_type} AND link.id:({target_ids_query})", fl="annotation_id", as_obj=False
            )
        )

    captured_annotations: list[tuple[dict[str, Any], str]] = []
    for annotation_id_chunk in chunk(annotation_ids, 200):
        annotations = store.annotation.multiget(
            annotation_id_chunk,
            as_dictionary=False,
            as_obj=False,
            error_on_missing=False,
            version=True,
        )
        captured_annotations.extend(annotations)

    events = capture_deleted_annotations(captured_annotations, ds=store)
    delete_error: Exception | None = None

    for id_chunk in chunk(ids, 200):
        try:
            cast("Any", store.annotation.delete_by_search_object)(
                {
                    "bool": {
                        "filter": [
                            {"term": {"link.type": target_type}},
                            {"terms": {"link.id": list(id_chunk)}},
                        ]
                    }
                },
                refresh=effective_refresh,
            )
        except Exception as error:
            logger.exception("Failed to delete annotations for %d %s target(s)", len(id_chunk), target_type)
            if delete_error is None:
                delete_error = error

    confirmed_deleted_ids: set[str] = set()
    for annotation_id_chunk in chunk(annotation_ids, 200):
        try:
            remaining_ids = store.annotation.existing_ids(annotation_id_chunk)
        except Exception:
            logger.exception("Failed to confirm annotation deletions for %d annotation(s)", len(annotation_id_chunk))
            continue
        confirmed_deleted_ids.update(set(annotation_id_chunk) - remaining_ids)

    emit_deleted_annotations(events, confirmed_deleted_ids)
    if delete_error is not None:
        raise delete_error
