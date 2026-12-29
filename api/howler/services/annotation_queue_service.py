"""Queue and apply annotation staleness checks for hit and event targets."""

from collections.abc import Iterable
from typing import Any, Literal, TypedDict, cast

from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import ANNOTATION_QUEUE_NAME, config
from howler.datastore.exceptions import VersionConflictException
from howler.datastore.howler_store import HowlerDatastore
from howler.odm.models.annotation import Annotation, TargetType
from howler.odm.models.log import Log
from howler.remote.datatypes.queues.named import NamedQueue
from howler.security.system_user import SYSTEM_USER
from howler.services import annotation_service, comms_service
from howler.utils.isotime import now_as_iso

logger = get_logger(__file__)

TargetRecordType = Literal["hit", "event"]
MAX_VERSION_CONFLICT_RETRIES = 3


class AnnotationTarget(TypedDict):
    """A target reference placed on the annotation queue."""

    type: TargetRecordType
    id: str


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
    unique_targets = list({(target["type"], target["id"]): target for target in targets}.values())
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


def process_targets(targets: Iterable[AnnotationTarget]) -> None:
    """Recheck annotations for distinct targets, loading each target record once.

    Args:
        targets: Hit or event references to check.
    """
    unique_targets = list({(target["type"], target["id"]): target for target in targets}.values())
    if not unique_targets:
        return

    ds = datastore()
    for target in unique_targets:
        _process_target(ds, target)


def _process_target(ds: HowlerDatastore, target: AnnotationTarget) -> None:
    """Refresh annotations that point to one already-loaded target."""
    target_collection = ds.hit if target["type"] == "hit" else ds.event
    record = target_collection.get(target["id"], as_obj=False, version=False)
    if record is None:
        return

    query = f'link.type:{target["type"]} AND link.id:"{target["id"]}"'
    for item in ds.annotation.stream_search(query, fl="annotation_id", as_obj=False):
        annotation_id = item.get("annotation_id")
        if annotation_id:
            _refresh_annotation(ds, annotation_id, target, record)


def _refresh_annotation(
    ds: HowlerDatastore, annotation_id: str, target: AnnotationTarget, record: dict[str, Any]
) -> None:
    """Save a current staleness check with optimistic concurrency and retry on conflict."""
    for _ in range(MAX_VERSION_CONFLICT_RETRIES):
        annotation, version = ds.annotation.get(annotation_id, as_obj=True, version=True)
        if annotation is None or not _matches_target(annotation, target):
            return

        stale = annotation_service.is_stale(annotation.link, cast("str | None", annotation.value), record)
        stale_changed = cast(bool, annotation.stale) != stale
        checked_at = now_as_iso()
        annotation.stale = stale
        annotation.stale_checked = checked_at

        if stale_changed:
            annotation.timestamp = checked_at
            annotation.modified_by = SYSTEM_USER.uname
            explanation = "Annotation marked stale" if stale else "Annotation staleness cleared"
            cast(list[Log], annotation.log).append(
                Log({"timestamp": checked_at, "explanation": explanation, "user": SYSTEM_USER.uname})
            )

        try:
            version = ds.annotation.save(annotation_id, annotation, version=version)
        except VersionConflictException:
            continue

        if stale_changed:
            result = annotation_service.serialize_details(annotation.as_primitives())
            comms_service.emit("annotations", {"action": "updated", "annotation": result, "version": version})
        return

    raise VersionConflictException(f"Unable to update staleness for annotation {annotation_id} after retries")


def _matches_target(annotation: Annotation, target: AnnotationTarget) -> bool:
    """Confirm the current annotation still references the target being processed."""
    expected_type = TargetType.HIT if target["type"] == "hit" else TargetType.EVENT
    return annotation.link.type == expected_type and annotation.link.id == target["id"]
