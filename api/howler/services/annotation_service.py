"""Create and read annotations and validate their links and descriptors."""

import json
import re
from collections.abc import Iterable
from typing import Any, Literal, NamedTuple, cast

from howler.common.exceptions import (
    ForbiddenException,
    HowlerValueError,
    NotFoundException,
    VersionConflict,
)
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import config
from howler.datastore.collection import CREATE_TOKEN, ESCollection
from howler.datastore.exceptions import DataStoreException, VersionConflictException
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.types import SearchResult
from howler.odm.models.annotation import (
    Annotation,
    AnnotationLink,
    TargetType,
)
from howler.odm.models.log import Log
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import (
    annotation_deletion_service,
    annotation_link_service,
    annotation_projection_service,
    comms_service,
    user_service,
)
from howler.utils.chunk import chunk
from howler.utils.isotime import now_as_iso
from howler.utils.str_utils import sanitize_lucene_query


class PreparedAnnotation(NamedTuple):
    """A validated annotation and its linked target collection."""

    item_index: int
    annotation: Annotation
    target_collection: Any


class ParsedAnnotation(NamedTuple):
    """A create request item whose link and target collection are resolved."""

    item_index: int
    data: dict[str, Any]
    link: AnnotationLink
    target_collection: Any


logger = get_logger(__file__)

STALE_SAVE_ATTEMPTS = 3


def _rollback_annotation(ds: HowlerDatastore, annotation_id: str, version: str) -> None:
    """Delete a pending annotation at the saved version, logging any rollback failure."""
    try:
        cast("Any", ds.annotation.delete)(annotation_id, refresh="wait_for", version=version)
    except Exception:
        logger.exception("Failed to roll back pending annotation %s after verification failure", annotation_id)


def _save_if_stale(
    ds: HowlerDatastore,
    annotation: Annotation,
    version: str,
    latest_record: dict[str, Any],
    *,
    refresh: Literal["true", "false", "wait_for"],
) -> tuple[Annotation, str]:
    """Mark a new annotation stale if its target changed, reloading it when another writer updated it first."""
    annotation_id = cast(str, annotation["annotation_id"])
    for attempts_left in reversed(range(STALE_SAVE_ATTEMPTS)):
        captured = cast(str | None, annotation.value)
        if annotation["stale"] or not annotation_link_service.is_stale(annotation.link, captured, latest_record):
            break

        annotation["stale"] = True
        annotation["stale_checked"] = now_as_iso()
        try:
            return annotation, ds.annotation.save(annotation_id, annotation, version=version, refresh=refresh)
        except VersionConflictException:
            stored, stored_version = ds.annotation.get(annotation_id, as_obj=True, version=True)
            if stored is None or not attempts_left:
                raise
            annotation, version = stored, stored_version

    return annotation, version


def _target_collection(ds: HowlerDatastore, link: AnnotationLink) -> Any:
    """Select the hit or event collection that a link points at."""
    return ds.hit if link.type == TargetType.HIT else ds.event


def _build_annotation(data: dict[str, Any], *, user: User, ds: HowlerDatastore) -> tuple[Annotation, Any]:
    """Validate an annotation and capture its target without writing it."""
    link = annotation_link_service.read_link(data.get("link"))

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
    classification = annotation_link_service.validate_classification(
        data.get("classification"), record.get("classification"), user
    )
    value, original_state = annotation_link_service.capture_with_snapshot(link, record)
    field_link = link.field is not None
    now = now_as_iso()
    try:
        annotation = Annotation(
            {
                **annotation_link_service.normalize_insight_fields(data),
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
                "source": annotation_link_service.normalize_source(data, user),
                "snapshot": {
                    "original_state": json.dumps(original_state, ensure_ascii=False) if field_link else None,
                    "original_version": None if field_link else target_version,
                },
                "stale_checked": now,
            }
        )
    except TypeError as exc:
        raise annotation_link_service.field_error("annotation", str(exc)) from exc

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

    try:
        annotation, version = _save_if_stale(store, annotation, version, latest_record, refresh=effective_refresh)
    except Exception:
        _rollback_annotation(store, annotation_id, version)
        raise

    result = annotation_link_service.serialize_details(annotation.as_primitives())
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
        raise annotation_link_service.field_error("annotations", f"maximum of {limit} items allowed")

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
            link = annotation_link_service.read_link(data_item.get("link"))
            parsed.append(ParsedAnnotation(index, data_item, link, _target_collection(ds, link)))
        except HowlerValueError as exc:
            errors[str(index)] = str(exc)

    targets_by_type: dict[str, set[str]] = {}
    for item in parsed:
        targets_by_type.setdefault(item.link.type, set()).add(item.link.id)

    loaded_targets = _multiget_targets(ds, targets_by_type)
    readable_targets = _check_bulk_target_access(user, parsed, loaded_targets)
    prepared: list[PreparedAnnotation] = []
    for item in parsed:
        target_key = (item.link.type, item.link.id)
        if target_key not in readable_targets:
            errors[str(item.item_index)] = "link.id: target does not exist"
            continue
        try:
            record, target_version = loaded_targets[target_key]
            annotation, target_collection = _construct_annotation(
                item.data, user, item.link, item.target_collection, record, target_version
            )
            prepared.append(PreparedAnnotation(item.item_index, annotation, target_collection))
        except HowlerValueError as exc:
            errors[str(item.item_index)] = str(exc)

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
    target_collections = {(item.link.type, item.link.id): item.target_collection for item in parsed}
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
    for item in prepared:
        bulk_plan.add_insert_operation(cast(str, item.annotation["annotation_id"]), item.annotation)

    effective_refresh = "wait_for" if refresh is None else refresh
    expected_ids = [cast(str, item.annotation["annotation_id"]) for item in prepared]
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

    versions = {annotation_id: row[1] for annotation_id, row in versioned_annotations.items()}
    try:
        latest_targets = _latest_bulk_targets(prepared, ds=ds)
    except Exception:
        _rollback_bulk_annotations(ds, written_ids)
        raise

    errors = {
        str(item.item_index): "link.id: target does not exist"
        for item in prepared
        if (item.annotation.link.type, item.annotation.link.id) not in latest_targets
    }
    if errors:
        _rollback_bulk_annotations(ds, written_ids)
        return [], errors

    results: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    try:
        _mark_stale_bulk_annotations(prepared, latest_targets, versions, refresh=effective_refresh, ds=ds)
        for item in prepared:
            annotation = item.annotation
            annotation_id = cast(str, annotation["annotation_id"])
            result = annotation_link_service.serialize_details(annotation.as_primitives())
            results.append(result)
            events.append({"action": "created", "annotation": result, "version": versions[annotation_id]})
    except Exception:
        _rollback_bulk_annotations(ds, written_ids)
        raise

    for event in events:
        comms_service.emit("annotations", event)

    from howler.services import annotation_queue_service

    targets: list[annotation_queue_service.AnnotationTarget] = [
        {"type": cast(Literal["hit", "event"], target_type), "id": target_id}
        for target_type, target_id in dict.fromkeys(
            (item.annotation.link.type, item.annotation.link.id) for item in prepared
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
    """Delete all known successful writes in one bulk request."""
    unique_ids = list(dict.fromkeys(annotation_ids))
    if not unique_ids:
        return

    try:
        bulk_plan = ds.annotation.get_bulk_plan()
        for annotation_id in unique_ids:
            cast("Any", bulk_plan.add_delete_operation)(annotation_id)
        if not ds.annotation.bulk(bulk_plan, refresh="wait_for"):
            logger.error("Bulk rollback reported errors for %d annotation(s)", len(unique_ids))
    except Exception:
        logger.exception("Failed to roll back %d annotation(s) after bulk-create failure", len(unique_ids))


def _latest_bulk_targets(
    prepared: list[PreparedAnnotation], *, ds: HowlerDatastore
) -> dict[tuple[str, str], dict[str, Any]]:
    """Re-read targets after the bulk write, omitting any that were deleted meanwhile."""
    target_ids_by_type: dict[str, set[str]] = {}
    for item in prepared:
        target_ids_by_type.setdefault(item.annotation.link.type, set()).add(item.annotation.link.id)

    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for target_type, target_ids in target_ids_by_type.items():
        collection = ds.hit if target_type == TargetType.HIT else ds.event
        records = collection.multiget(sorted(target_ids), as_dictionary=True, as_obj=False, error_on_missing=False)
        latest.update({(target_type, target_id): record for target_id, record in records.items()})

    return latest


def _mark_stale_bulk_annotations(
    prepared: list[PreparedAnnotation],
    latest_targets: dict[tuple[str, str], dict[str, Any]],
    versions: dict[str, str],
    *,
    refresh: Literal["true", "false", "wait_for"],
    ds: HowlerDatastore,
) -> None:
    """Save annotations whose target changed during the bulk write as stale, updating `prepared` and `versions`."""
    any_stale = False
    for index, item in enumerate(prepared):
        annotation_id = cast(str, item.annotation["annotation_id"])
        # Refresh once below, since waiting for each save could take a second per annotation.
        annotation, version = _save_if_stale(
            ds,
            item.annotation,
            versions[annotation_id],
            latest_targets[(item.annotation.link.type, item.annotation.link.id)],
            refresh="false",
        )
        any_stale = any_stale or version != versions[annotation_id]
        prepared[index] = item._replace(annotation=annotation)
        versions[annotation_id] = version

    if any_stale and refresh != "false":
        ds.annotation.commit()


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
    result = annotation_link_service.serialize_details(updated.as_primitives())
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
        raise annotation_link_service.field_error("vote", "must be support or refute")
    if rationale is not None and not isinstance(rationale, str):
        raise annotation_link_service.field_error("rationale", "must be a string")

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
        if voter is None and not {"user", "admin"}.intersection(user.type):
            raise NotFoundException("Verdict does not exist")
        return annotation_link_service.serialize_details(values), version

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
        return annotation_link_service.serialize_details(annotation.as_primitives()), version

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
        return annotation_link_service.serialize_details(annotation.as_primitives()), version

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
            raise annotation_link_service.field_error(field, "only range start and end can be changed")
    if ("start" in range_data) != ("end" in range_data):
        raise annotation_link_service.field_error("link.range", "both start and end are required")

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
    link = annotation_link_service.normalize_link(structured=link_data)

    target_collection = _target_collection(datastore(), link)
    target, target_version = cast(
        "tuple[dict[str, Any] | None, str]", target_collection.get(link.id, as_obj=False, version=True)
    )
    if not _target_is_readable(user, target_collection, link.id, target, target_version):
        raise NotFoundException("link.id: target does not exist")
    target = cast(dict[str, Any], target)

    values = annotation.as_primitives()
    annotation_link_service.validate_classification(
        cast(str, values["classification"]), target.get("classification"), user
    )
    value = annotation_link_service.capture_value(link, target)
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
    store = datastore()
    unique_ids = list(dict.fromkeys(annotation_ids))
    readable_annotations = _readable_annotations_for_deletion(unique_ids, user=user, ds=store)
    results_by_id: dict[str, dict[str, Any]] = {}
    candidates: list[tuple[str, Annotation, str]] = []
    for annotation_id in unique_ids:
        row = readable_annotations.get(annotation_id)
        if row is None:
            results_by_id[annotation_id] = {
                "annotation_id": annotation_id,
                "success": False,
                "error": "Annotation does not exist",
            }
            continue

        annotation, version = row
        try:
            _require_owner_or_admin(annotation, user)
        except ForbiddenException as exc:
            results_by_id[annotation_id] = {"annotation_id": annotation_id, "success": False, "error": str(exc)}
            continue
        candidates.append((annotation_id, annotation, version))

    results_by_id.update(_delete_annotation_candidates(candidates, refresh=refresh, ds=store))
    results: list[dict[str, Any]] = []
    already_deleted: set[str] = set()
    for annotation_id in annotation_ids:
        if annotation_id in already_deleted:
            results.append({"annotation_id": annotation_id, "success": False, "error": "Annotation does not exist"})
            continue
        result = results_by_id[annotation_id]
        results.append(result)
        if result["success"]:
            already_deleted.add(annotation_id)
    return results


def _readable_annotations_for_deletion(
    annotation_ids: list[str], *, user: User, ds: HowlerDatastore
) -> dict[str, tuple[Annotation, str]]:
    """Load readable annotations and their existing targets in bounded multi-gets."""
    annotations_by_id: dict[str, tuple[Annotation, str]] = {}
    for id_chunk in chunk(annotation_ids, 200):
        annotations_by_id.update(
            ds.annotation.multiget(
                id_chunk,
                as_dictionary=True,
                as_obj=True,
                error_on_missing=False,
                version=True,
            )
        )

    target_ids_by_type: dict[str, set[str]] = {}
    for annotation, _version in annotations_by_id.values():
        target_ids_by_type.setdefault(annotation.link.type, set()).add(annotation.link.id)
    existing_targets: set[tuple[str, str]] = set()
    for target_type, target_ids in target_ids_by_type.items():
        collection = ds.hit if target_type == TargetType.HIT else ds.event
        for id_chunk in chunk(sorted(target_ids), 200):
            records = collection.multiget(id_chunk, as_dictionary=True, as_obj=False, error_on_missing=False)
            existing_targets.update((target_type, target_id) for target_id in records)

    return {
        annotation_id: (annotation, version)
        for annotation_id, (annotation, version) in annotations_by_id.items()
        if is_classification_accessible(user, cast(str, annotation["classification"]))
        and user_service.matches_access_control(user, lambda: ds.annotation, annotation_id, version=version)
        and (annotation.link.type, annotation.link.id) in existing_targets
    }


def _delete_annotation_candidates(
    candidates: list[tuple[str, Annotation, str]],
    *,
    refresh: Literal["true", "false", "wait_for"] | None,
    ds: HowlerDatastore,
) -> dict[str, dict[str, Any]]:
    """Capture one batch of socket permissions, then delete and emit confirmed rows."""
    events: list[dict[str, Any]] = []
    if candidates:
        try:
            events = annotation_deletion_service.capture_deleted_annotations(
                [(annotation.as_primitives(), version) for _annotation_id, annotation, version in candidates], ds=ds
            )
        except Exception:
            logger.exception("Unable to capture access filters for %d annotation deletions", len(candidates))

    confirmed_deleted_ids: set[str] = set()
    results: dict[str, dict[str, Any]] = {}
    try:
        for annotation_id, annotation, version in candidates:
            try:
                deleted = cast(
                    bool,
                    cast("Any", ds.annotation.delete)(annotation_id, version=version, refresh=refresh or "wait_for"),
                )
            except VersionConflictException:
                results[annotation_id] = {
                    "annotation_id": annotation_id,
                    "success": False,
                    "error": "Annotation version conflict",
                }
                continue
            if not deleted:
                results[annotation_id] = {
                    "annotation_id": annotation_id,
                    "success": False,
                    "error": "Annotation does not exist",
                }
                continue

            confirmed_deleted_ids.add(annotation_id)
            _enqueue_annotation_target(annotation)
            results[annotation_id] = {"annotation_id": annotation_id, "success": True}
    finally:
        annotation_deletion_service.emit_deleted_annotations(events, confirmed_deleted_ids)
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
            raise annotation_link_service.field_error(field, "field is not editable")
    return {field: value for field, value in data.items() if field not in computed_fields}


def _apply_source_details_patch(merged: dict[str, Any], source_data: Any) -> None:
    """Apply the editable source.details field to serialized annotation values."""
    source_patch = annotation_link_service.require_object(source_data, "source")
    for field in source_patch:
        if field != "details":
            raise annotation_link_service.field_error(f"source.{field}", "field is not editable")
    annotation_link_service.reject_dotted_keys(source_patch, "source", opaque_keys=frozenset({"details"}))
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
            raise annotation_link_service.field_error("source.details", "must be valid JSON") from exc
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
    merged.update(annotation_link_service.normalize_insight_fields(insight_input))

    if "classification" in patch:
        classification = patch["classification"]
        if not isinstance(classification, str):
            raise annotation_link_service.field_error("classification", "must be a classification string")
        merged["classification"] = annotation_link_service.validate_classification(
            classification, merged["classification"], user
        )
    if "source" in patch:
        _apply_source_details_patch(merged, patch["source"])

    try:
        updated = Annotation(merged)
    except TypeError as exc:
        raise annotation_link_service.field_error("annotation", str(exc)) from exc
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
        return annotation_link_service.serialize_details(annotation.as_primitives()), version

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
        raise annotation_link_service.field_error("offset", "must be a non-negative integer")
    if rows < 0:
        raise annotation_link_service.field_error("rows", "must be a non-negative integer")
    if field is not None and re.fullmatch(annotation_link_service.VALID_PATH_REGEX, field) is None:
        raise annotation_link_service.field_error("field", "invalid path")

    store = ds if ds is not None else datastore()
    target_collection = store.hit if target_type == "hit" else store.event
    target, token = cast(
        "tuple[dict[str, Any] | None, str | None]",
        target_collection.get(target_id, as_obj=False, version=True),
    )
    if not _target_is_readable(user, target_collection, target_id, target, cast(str, token)):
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
    return annotation_projection_service.format_annotation_search_result(result, fl)
