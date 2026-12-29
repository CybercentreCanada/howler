"""Create and read annotations and validate their links and descriptors."""

import json
import re
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Literal, cast

from howler.common.exceptions import HowlerValueError, InvalidClassification, NotFoundException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import CLASSIFICATION
from howler.datastore.collection import CREATE_TOKEN
from howler.datastore.howler_store import HowlerDatastore
from howler.odm.models.annotation import (
    Annotation,
    AnnotationLink,
    AnnotationRating,
    EfficacyOutcome,
    RatingSign,
    SourceMethod,
    TargetType,
)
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


def parse_create_body(body: bytes) -> dict[str, Any]:
    """Parse a single annotation JSON object with no duplicate keys.

    Args:
        body: Raw JSON request body.
    """
    try:
        data = json.loads(body, object_pairs_hook=_unique_fields)
    except HowlerValueError:
        raise
    except ValueError as exc:
        raise _field_error("annotation", "must be a JSON object") from exc
    return _object(data, "annotation")


def _rollback_annotation(ds: HowlerDatastore, annotation_id: str, version: str) -> None:
    """Delete a pending annotation at the saved version, logging any rollback failure."""
    try:
        cast("Any", ds.annotation.delete)(annotation_id, refresh="wait_for", version=version)
    except Exception:
        logger.exception("Failed to roll back pending annotation %s after verification failure", annotation_id)


def _target_collection(ds: HowlerDatastore, link: AnnotationLink) -> Any:
    """Select the hit or event collection that a link points at."""
    return ds.hit if link.type == TargetType.HIT else ds.event


def create_annotation(
    data: dict[str, Any],
    *,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    ds: HowlerDatastore | None = None,
) -> tuple[dict[str, Any], str]:
    """Validate, capture and persist an annotation on a readable hit or event.

    Staleness is checked against a post-save target read during creation only;
    recalculation after later target writes is deferred to the #846
    reconciliation/write-hook work.

    Args:
        data: A single annotation input object.
        user: The authenticated creator.
        refresh: Refresh policy for the annotation write.
        ds: Datastore override for the random-data generator.
    """
    link = _read_link(data.get("link"))

    ds = ds if ds is not None else datastore()
    target_collection = _target_collection(ds, link)
    record, target_version = cast(
        "tuple[dict[str, Any] | None, str]",
        target_collection.get(link.id, as_obj=False, version=True),
    )
    if (
        record is None
        or not is_classification_accessible(user, record.get("classification"))
        or not user_service.matches_access_control(user, lambda: target_collection, link.id, version=target_version)
    ):
        raise NotFoundException("link.id: target does not exist")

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

    annotation_id = cast(str, annotation["annotation_id"])
    effective_refresh = "wait_for" if refresh is None else refresh
    version = ds.annotation.save(annotation_id, annotation, version=CREATE_TOKEN, refresh=effective_refresh)

    try:
        # Guard against concurrent target deletion while the annotation was being created.
        latest_record = cast(
            "dict[str, Any] | None",
            target_collection.get(link.id, as_obj=False, version=False),
        )
    except Exception:
        _rollback_annotation(ds, annotation_id, version)
        raise
    if latest_record is None:
        _rollback_annotation(ds, annotation_id, version)
        raise NotFoundException("link.id: target does not exist")

    if is_stale(link, value, latest_record):
        annotation["stale"] = True
        annotation["stale_checked"] = now_as_iso()
        # The version check must succeed before emitting; a conflict propagates so
        # clients never receive a stale=False event for a changed target.
        version = ds.annotation.save(annotation_id, annotation, version=version, refresh=effective_refresh)

    result = serialize_details(annotation.as_primitives())
    comms_service.emit("annotations", {"action": "created", "annotation": result, "version": version})
    from howler.services import annotation_queue_service

    try:
        annotation_queue_service.enqueue_targets([{"type": cast(Literal["hit", "event"], link.type), "id": link.id}])
    except Exception:
        logger.exception("Annotation queue processing failed after creating annotation %s", annotation_id)
    return result, version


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
