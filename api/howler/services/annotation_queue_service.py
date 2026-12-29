"""Queue and apply annotation staleness checks for hit and event targets."""

from collections.abc import Iterable
from typing import Any, Literal, TypedDict, cast

from typing_extensions import NotRequired

from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import ANNOTATION_QUEUE_NAME, config
from howler.datastore.exceptions import VersionConflictException
from howler.datastore.howler_store import HowlerDatastore
from howler.odm.models.annotation import Annotation, AnnotationLink, TargetType
from howler.odm.models.log import Log
from howler.remote.datatypes.queues.named import NamedQueue
from howler.security.system_user import SYSTEM_USER
from howler.services import annotation_service, comms_service
from howler.utils.chunk import chunk
from howler.utils.isotime import now_as_iso

logger = get_logger(__file__)

TargetRecordType = Literal["hit", "event"]
MAX_VERSION_CONFLICT_RETRIES = 3
TARGET_BATCH_SIZE: int = config.system.annotation_queue.batch_size
ANNOTATION_STALENESS_FIELDS = [
    "link.type",
    "link.id",
    "link.field",
    "link.start",
    "link.end",
    "link.ref",
    "value",
    "stale",
]
TargetKey = tuple[TargetRecordType, str]


class AnnotationTarget(TypedDict):
    """A target reference placed on the annotation queue."""

    type: TargetRecordType
    id: str
    attempts: NotRequired[int]


_annotation_queue: NamedQueue[AnnotationTarget] | None = None


def get_annotation_queue() -> NamedQueue[AnnotationTarget]:
    """Return the persistent Redis queue used for annotation target references."""
    global _annotation_queue

    if _annotation_queue is None:
        _annotation_queue = NamedQueue(
            ANNOTATION_QUEUE_NAME,
            host=config.core.redis.persistent.host,
            port=config.core.redis.persistent.port,
            private=False,
        )

    return _annotation_queue


def enqueue_targets(targets: Iterable[AnnotationTarget]) -> None:
    """Schedule annotation checks for each distinct target.

    When the queue is disabled, targets are processed before this function returns.

    Args:
        targets: Hit or event references with ``type`` and ``id`` fields.
    """
    unique_targets = _unique_targets(targets)
    if not unique_targets:
        return

    if not config.system.annotation_queue.enabled:
        process_targets(unique_targets)
        return

    try:
        get_annotation_queue().push(*unique_targets)
    except Exception:
        logger.exception("Failed to enqueue annotation target checks; processing synchronously")
        process_targets(unique_targets)


def process_targets(targets: Iterable[AnnotationTarget]) -> list[AnnotationTarget]:
    """Recheck annotations for distinct targets in bounded, multi-get batches.

    Args:
        targets: Hit or event references to check.
    """
    unique_targets = _unique_targets(targets)
    if not unique_targets:
        return []

    try:
        ds = datastore()
        ds.annotation.refresh_all()
    except Exception:
        logger.exception("Unable to refresh annotation index before target processing")
        return unique_targets

    failed_targets: list[AnnotationTarget] = []
    for target_batch in chunk(unique_targets, TARGET_BATCH_SIZE):
        failed_targets.extend(_process_target_batch(ds, list(target_batch)))

    return failed_targets


def _process_target_batch(ds: HowlerDatastore, targets: list[AnnotationTarget]) -> list[AnnotationTarget]:
    """Recheck all annotated targets in one bounded batch and report failed targets."""
    try:
        annotations_by_target = _search_annotations(ds, targets)
    except Exception:
        logger.exception("Unable to search annotations for a target batch")
        return targets

    targets_with_annotations = [target for target in targets if annotations_by_target.get(_target_key(target))]
    if not targets_with_annotations:
        return []

    try:
        target_records = _load_target_records(ds, targets_with_annotations)
        annotation_ids = list(
            dict.fromkeys(
                annotation_id
                for target in targets_with_annotations
                for annotation_id in annotations_by_target[_target_key(target)]
            )
        )
        annotations = ds.annotation.multiget(
            annotation_ids,
            as_dictionary=True,
            as_obj=True,
            error_on_missing=False,
            version=True,
        )
    except Exception:
        logger.exception("Unable to load target or annotation records for a target batch")
        return targets_with_annotations

    failed_targets: list[AnnotationTarget] = []
    for target in targets_with_annotations:
        target_key = _target_key(target)
        record = target_records.get(target_key)
        if record is None:
            continue

        target_failed = False
        for annotation_id in annotations_by_target[target_key]:
            if annotation_data := annotations.get(annotation_id):
                annotation, version = annotation_data
                try:
                    _refresh_annotation(ds, annotation_id, target, record, annotation, version)
                except Exception:
                    logger.exception(
                        "Unable to refresh annotation staleness for target type=%s id=%s",
                        target["type"],
                        target["id"],
                    )
                    target_failed = True

        if target_failed:
            failed_targets.append(target)

    return failed_targets


def _search_annotations(ds: HowlerDatastore, targets: Iterable[AnnotationTarget]) -> dict[TargetKey, list[str]]:
    """Find annotations for a target batch with bounded Elasticsearch terms queries."""
    annotations_by_target: dict[TargetKey, list[str]] = {}
    for target_type in ("hit", "event"):
        target_ids = list(dict.fromkeys(target["id"] for target in targets if target["type"] == target_type))
        if not target_ids:
            continue

        query = {
            "bool": {
                "filter": [
                    {"term": {"link.type": target_type}},
                    {"terms": {"link.id": target_ids}},
                ]
            }
        }
        annotation_collection = cast(Any, ds.annotation)
        for result in annotation_collection.scan_with_retry(
            query=query,
            source=ANNOTATION_STALENESS_FIELDS,
            index=ds.annotation.name,
            size=TARGET_BATCH_SIZE,
        ):
            source = result.get("_source", {})
            link = source.get("link", {})
            annotation_id = result.get("_id")
            record_id = link.get("id")
            if not isinstance(annotation_id, str) or not isinstance(record_id, str):
                continue

            target_key = (target_type, record_id)
            if record_id in target_ids:
                annotation_ids = annotations_by_target.setdefault(target_key, [])
                if annotation_id not in annotation_ids:
                    annotation_ids.append(annotation_id)

    return annotations_by_target


def _load_target_records(ds: HowlerDatastore, targets: list[AnnotationTarget]) -> dict[TargetKey, dict[str, Any]]:
    """Multi-get only target records with at least one linked annotation."""
    records: dict[TargetKey, dict[str, Any]] = {}
    for target_type in ("hit", "event"):
        target_ids = list(dict.fromkeys(target["id"] for target in targets if target["type"] == target_type))
        if not target_ids:
            continue

        collection = ds.hit if target_type == "hit" else ds.event
        records.update(
            {
                (target_type, target_id): record
                for target_id, record in collection.multiget(
                    target_ids,
                    as_dictionary=True,
                    as_obj=False,
                    error_on_missing=False,
                ).items()
            }
        )

    return records


def targets_with_stale_mismatches(ds: HowlerDatastore, annotations: list[dict[str, Any]]) -> list[AnnotationTarget]:
    """Return targets whose stored annotation staleness disagrees with their current values.

    This predicate is the reconciliation extension point for additional reasons to enqueue a target,
    such as a future AIM profile-hash mismatch.

    Args:
        ds: Datastore used to multi-get the annotated targets.
        annotations: One bounded stream page of annotation staleness fields.
    """
    targets_by_key: dict[TargetKey, AnnotationTarget] = {}
    for annotation in annotations:
        link = annotation.get("link")
        if not isinstance(link, dict):
            continue
        link = cast("dict[str, Any]", link)

        target_type, target_id = link.get("type"), link.get("id")
        if target_type not in ("hit", "event") or not isinstance(target_id, str) or not target_id:
            continue

        target: AnnotationTarget = {"type": target_type, "id": target_id}
        targets_by_key[_target_key(target)] = target

    if not targets_by_key:
        return []

    target_records = _load_target_records(ds, list(targets_by_key.values()))
    mismatches: dict[TargetKey, AnnotationTarget] = {}
    for annotation in annotations:
        link = annotation.get("link")
        if not isinstance(link, dict):
            continue
        link = cast("dict[str, Any]", link)

        target_type, target_id = link.get("type"), link.get("id")
        if target_type not in ("hit", "event") or not isinstance(target_id, str):
            continue

        target_key = (target_type, target_id)
        record = target_records.get(target_key)
        if record is None or not _annotation_needs_reconciliation(annotation, record):
            continue

        mismatches[target_key] = targets_by_key[target_key]

    return list(mismatches.values())


def _annotation_needs_reconciliation(annotation: dict[str, Any], record: dict[str, Any]) -> bool:
    """Check the staleness reason for a target; add independent AIM reasons here as needed."""
    link = annotation.get("link")
    if not isinstance(link, dict):
        return False
    link = cast("dict[str, Any]", link)

    actual_stale = annotation_service.is_stale(
        AnnotationLink(link), cast("str | None", annotation.get("value")), record
    )
    return bool(annotation.get("stale", False)) != actual_stale


def _target_key(target: AnnotationTarget) -> TargetKey:
    """Return the stable compound key for a hit or event reference."""
    return target["type"], target["id"]


def _unique_targets(targets: Iterable[AnnotationTarget]) -> list[AnnotationTarget]:
    """Deduplicate targets without resetting a queued item's retry count."""
    unique: dict[TargetKey, AnnotationTarget] = {}
    for target in targets:
        key = _target_key(target)
        previous = unique.get(key)
        if previous is None or target.get("attempts", 0) > previous.get("attempts", 0):
            unique[key] = target

    return list(unique.values())


def _refresh_annotation(
    ds: HowlerDatastore,
    annotation_id: str,
    target: AnnotationTarget,
    record: dict[str, Any],
    annotation: Annotation | None = None,
    version: str | None = None,
) -> None:
    """Save a current staleness check with optimistic concurrency and retry on conflict."""
    for _ in range(MAX_VERSION_CONFLICT_RETRIES):
        if annotation is None or version is None:
            annotation, version = ds.annotation.get(annotation_id, as_obj=True, version=True)
        if annotation is None or not _matches_target(annotation, target):
            return

        stale = annotation_service.is_stale(annotation.link, cast("str | None", annotation.value), record)
        stale_changed = cast(bool, annotation.stale) != stale
        if not stale_changed:
            return

        checked_at = now_as_iso()
        annotation.stale = stale
        annotation.stale_checked = checked_at

        annotation.timestamp = checked_at
        annotation.modified_by = SYSTEM_USER.uname
        explanation = "Annotation marked stale" if stale else "Annotation staleness cleared"
        cast(list[Log], annotation.log).append(
            Log({"timestamp": checked_at, "explanation": explanation, "user": SYSTEM_USER.uname})
        )

        try:
            version = ds.annotation.save(annotation_id, annotation, version=version)
        except VersionConflictException:
            annotation = None
            version = None
            continue

        result = annotation_service.serialize_details(annotation.as_primitives())
        comms_service.emit("annotations", {"action": "updated", "annotation": result, "version": version})
        return

    raise VersionConflictException(f"Unable to update staleness for annotation {annotation_id} after retries")


def _matches_target(annotation: Annotation, target: AnnotationTarget) -> bool:
    """Confirm the current annotation still references the target being processed."""
    expected_type = TargetType.HIT if target["type"] == "hit" else TargetType.EVENT
    return annotation.link.type == expected_type and annotation.link.id == target["id"]
