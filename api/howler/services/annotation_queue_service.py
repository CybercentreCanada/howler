"""Queue and apply annotation staleness checks for hit and event targets."""

from collections.abc import Iterable, Mapping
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
from howler.services import aim_service, annotation_link_service, comms_service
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
    """Recheck annotations and AIM values for one bounded target batch."""
    try:
        annotations_by_target = _search_annotations(ds, targets)
    except Exception:
        logger.exception("Unable to search annotations for a target batch")
        return targets

    targets_with_annotations = [target for target in targets if annotations_by_target.get(_target_key(target))]
    targets_without_annotations = [target for target in targets if not annotations_by_target.get(_target_key(target))]

    try:
        targets_with_aim = _targets_with_aim(ds, targets_without_annotations)
        targets_to_process = _unique_targets([*targets_with_annotations, *targets_with_aim])
        if not targets_to_process:
            return []

        target_records = _load_target_records(ds, targets_to_process)
        annotation_ids = list(
            dict.fromkeys(
                annotation_id
                for target in targets_with_annotations
                for annotation_id in annotations_by_target[_target_key(target)]
            )
        )
        annotations = (
            ds.annotation.multiget(
                annotation_ids,
                as_dictionary=True,
                as_obj=True,
                error_on_missing=False,
                version=True,
            )
            if annotation_ids
            else {}
        )
    except Exception:
        logger.exception("Unable to load target or annotation records for a target batch")
        return targets

    targets_for_profile_lookup = [
        target
        for target in targets_with_annotations
        if target["type"] == "hit"
        and (target_record := target_records.get(_target_key(target))) is not None
        and _record_has_analytic(target_record[0])
    ]
    records_for_profile_lookup = [target_records[_target_key(target)][0] for target in targets_for_profile_lookup]
    profile_lookup_target_keys = {_target_key(target) for target in targets_for_profile_lookup}
    matching_analytics: aim_service.AnalyticMatches = {}
    failed_profile_lookup_keys: set[TargetKey] = set()
    if records_for_profile_lookup:
        try:
            matching_analytics = aim_service.matching_analytics_by_name(records_for_profile_lookup, ds=ds)
        except Exception:
            logger.exception("Unable to load analytic profiles for a target batch")
            failed_profile_lookup_keys = profile_lookup_target_keys

    failed_target_keys: set[TargetKey] = set()
    aim_updates: dict[TargetRecordType, list[aim_service.AimUpdate]] = {"hit": [], "event": []}
    for target in targets_to_process:
        target_key = _target_key(target)
        target_record = target_records.get(target_key)
        if target_record is None:
            continue
        record, version = target_record

        target_failed, aim_update = _process_loaded_target(
            ds,
            target,
            record,
            version,
            annotations_by_target.get(target_key, []),
            annotations,
            matching_analytics,
            target_key in failed_profile_lookup_keys,
        )
        if target_failed:
            failed_target_keys.add(target_key)
        if aim_update is not None:
            aim_updates[target["type"]].append(aim_update)

    _apply_aim_updates(ds, aim_updates, failed_target_keys)

    return [target for target in targets_to_process if _target_key(target) in failed_target_keys]


def _apply_aim_updates(
    ds: HowlerDatastore,
    updates_by_type: dict[TargetRecordType, list[aim_service.AimUpdate]],
    failed_target_keys: set[TargetKey],
) -> None:
    """Apply each index's calculated AIM updates with one bounded write batch."""
    for target_type, updates in updates_by_type.items():
        if not updates:
            continue
        try:
            collection = ds.hit if target_type == "hit" else ds.event
            _updated_ids, failed_ids = aim_service.update_records_aim(collection, target_type, updates)
            failed_target_keys.update((target_type, record_id) for record_id in failed_ids)
        except Exception:
            logger.exception("Unable to recalculate AIM for %s target batch", target_type)
            failed_target_keys.update((target_type, update.record_id) for update in updates)


def _process_loaded_target(
    ds: HowlerDatastore,
    target: AnnotationTarget,
    record: dict[str, Any],
    record_version: str,
    annotation_ids: list[str],
    annotations: Mapping[str, tuple[Annotation, str]],
    matching_analytics: aim_service.AnalyticMatches,
    profile_lookup_failed: bool,
) -> tuple[bool, aim_service.AimUpdate | None]:
    """Refresh one target's annotations and prepare its calculated AIM fields."""
    target_annotations: list[Annotation] = []
    failed = False
    for annotation_id in annotation_ids:
        if not (annotation_data := annotations.get(annotation_id)):
            continue
        annotation, version = annotation_data
        target_annotations.append(annotation)
        try:
            _refresh_annotation(ds, annotation_id, target, record, annotation, version)
        except Exception:
            logger.exception(
                "Unable to refresh annotation staleness for target type=%s id=%s",
                target["type"],
                target["id"],
            )
            failed = True

    if profile_lookup_failed:
        return True, None

    try:
        calculated_aim = aim_service.calculate_aim(
            target_annotations,
            record,
            record_type=target["type"],
            matching_analytics=matching_analytics,
        )
    except Exception:
        logger.exception("Unable to recalculate AIM for target type=%s id=%s", target["type"], target["id"])
        return True, None

    return failed, aim_service.AimUpdate(target["id"], record, record_version, calculated_aim)


def _search_annotations(ds: HowlerDatastore, targets: Iterable[AnnotationTarget]) -> dict[TargetKey, list[str]]:
    """Find annotations for a target batch with bounded Elasticsearch terms queries."""
    annotations_by_target: dict[TargetKey, list[str]] = {}
    target_types: tuple[TargetRecordType, ...] = ("hit", "event")
    for target_type in target_types:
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


def _targets_with_aim(ds: HowlerDatastore, targets: list[AnnotationTarget]) -> list[AnnotationTarget]:
    """Find unannotated queued records that still have a calculated AIM block.

    Args:
        ds: Datastore used to search the hit and event indexes.
        targets: Queued targets with no current annotations.
    """
    targets_with_aim: set[TargetKey] = set()
    for target_type in ("hit", "event"):
        target_ids = list(dict.fromkeys(target["id"] for target in targets if target["type"] == target_type))
        if not target_ids:
            continue

        collection = ds.hit if target_type == "hit" else ds.event
        query = {
            "bool": {
                "filter": [
                    {"ids": {"values": target_ids}},
                    {"exists": {"field": "howler.aim.count"}},
                ]
            }
        }
        for result in cast(Any, collection).scan_with_retry(
            query=query,
            source=["howler.aim.count"],
            index=collection.name,
            size=TARGET_BATCH_SIZE,
        ):
            record_id = result.get("_id")
            if isinstance(record_id, str) and record_id in target_ids:
                targets_with_aim.add((target_type, record_id))

    return [target for target in targets if _target_key(target) in targets_with_aim]


def _load_target_records(
    ds: HowlerDatastore, targets: list[AnnotationTarget]
) -> dict[TargetKey, tuple[dict[str, Any], str]]:
    """Multi-get only target records with linked annotations or stale AIM blocks."""
    records: dict[TargetKey, tuple[dict[str, Any], str]] = {}
    for target_type in ("hit", "event"):
        target_ids = list(dict.fromkeys(target["id"] for target in targets if target["type"] == target_type))
        if not target_ids:
            continue

        collection = ds.hit if target_type == "hit" else ds.event
        records.update(
            {
                (target_type, target_id): record_data
                for target_id, record_data in collection.multiget(
                    target_ids,
                    as_dictionary=True,
                    as_obj=False,
                    error_on_missing=False,
                    version=True,
                ).items()
            }
        )

    return records


def targets_with_stale_mismatches(ds: HowlerDatastore, annotations: list[dict[str, Any]]) -> list[AnnotationTarget]:
    """Return targets whose annotation staleness or calculated AIM fields need reconciliation.

    Args:
        ds: Datastore used to multi-get the annotated targets.
        annotations: One bounded stream page of annotation staleness fields.
    """
    targets_by_key, annotation_rows_by_target = _group_annotation_rows_by_target(annotations)

    if not targets_by_key:
        return []

    target_records = _load_target_records(ds, list(targets_by_key.values()))
    annotations_by_target = _search_annotations(ds, list(targets_by_key.values()))
    annotation_ids = list(
        dict.fromkeys(annotation_id for ids in annotations_by_target.values() for annotation_id in ids)
    )
    current_annotations: dict[str, Annotation] = (
        ds.annotation.multiget(
            annotation_ids,
            as_dictionary=True,
            as_obj=True,
            error_on_missing=False,
        )
        if annotation_ids
        else {}
    )

    profile_lookup_target_keys = {
        target_key
        for target_key, (record, _version) in target_records.items()
        if target_key[0] == "hit" and annotations_by_target.get(target_key) and _record_has_analytic(record)
    }
    records_for_profile_lookup = [target_records[target_key][0] for target_key in profile_lookup_target_keys]
    matching_analytics: aim_service.AnalyticMatches = {}
    failed_profile_lookup_keys: set[TargetKey] = set()
    if records_for_profile_lookup:
        try:
            matching_analytics = aim_service.matching_analytics_by_name(records_for_profile_lookup, ds=ds)
        except Exception:
            logger.exception("Unable to load analytic profiles during annotation reconciliation")
            failed_profile_lookup_keys = profile_lookup_target_keys

    mismatches: list[AnnotationTarget] = []
    for target_key, target in targets_by_key.items():
        if not (record_data := target_records.get(target_key)):
            continue
        record, _version = record_data
        stale_mismatch = any(
            _annotation_staleness_mismatch(annotation, record) for annotation in annotation_rows_by_target[target_key]
        )
        if target_key in failed_profile_lookup_keys:
            mismatches.append(target)
            continue

        target_annotations = [
            current_annotations[annotation_id]
            for annotation_id in annotations_by_target.get(target_key, [])
            if annotation_id in current_annotations
        ]
        calculated_aim = aim_service.calculate_aim(
            target_annotations,
            record,
            record_type=target_key[0],
            matching_analytics=matching_analytics,
        )
        if stale_mismatch or not aim_service.aim_matches_calculation(record, calculated_aim):
            mismatches.append(target)

    return mismatches


def _group_annotation_rows_by_target(
    annotations: list[dict[str, Any]],
) -> tuple[dict[TargetKey, AnnotationTarget], dict[TargetKey, list[dict[str, Any]]]]:
    """Group streamed annotation rows by their linked target."""
    targets_by_key: dict[TargetKey, AnnotationTarget] = {}
    rows_by_target: dict[TargetKey, list[dict[str, Any]]] = {}
    for annotation in annotations:
        link = annotation.get("link")
        if not isinstance(link, dict):
            continue
        link = cast("dict[str, Any]", link)

        target_type, target_id = link.get("type"), link.get("id")
        if target_type not in ("hit", "event") or not isinstance(target_id, str) or not target_id:
            continue

        target: AnnotationTarget = {"type": target_type, "id": target_id}
        target_key = _target_key(target)
        targets_by_key[target_key] = target
        rows_by_target.setdefault(target_key, []).append(annotation)

    return targets_by_key, rows_by_target


def targets_with_unannotated_aim_mismatches(
    ds: HowlerDatastore, targets: list[AnnotationTarget]
) -> list[AnnotationTarget]:
    """Return records with stale calculated AIM blocks and no linked annotations.

    Args:
        ds: Datastore used to search annotations and multi-get candidate records.
        targets: Bounded references to records with a stored AIM count.
    """
    if not targets:
        return []

    annotations_by_target = _search_annotations(ds, targets)
    unannotated_targets = [target for target in targets if not annotations_by_target.get(_target_key(target))]
    if not unannotated_targets:
        return []

    target_records = _load_target_records(ds, unannotated_targets)
    mismatches: list[AnnotationTarget] = []
    for target in unannotated_targets:
        if not (record_data := target_records.get(_target_key(target))):
            continue
        record, _version = record_data
        if not aim_service.aim_matches_calculation(record, None):
            mismatches.append(target)

    return mismatches


def _annotation_staleness_mismatch(annotation: dict[str, Any], record: dict[str, Any]) -> bool:
    """Check whether a streamed annotation's stored staleness flag is current."""
    link = annotation.get("link")
    if not isinstance(link, dict):
        return False
    link = cast("dict[str, Any]", link)

    actual_stale = annotation_link_service.is_stale(
        AnnotationLink(link), cast("str | None", annotation.get("value")), record
    )
    return bool(annotation.get("stale", False)) != actual_stale


def _target_key(target: AnnotationTarget) -> TargetKey:
    """Return the stable compound key for a hit or event reference."""
    return target["type"], target["id"]


def _record_has_analytic(record: dict[str, Any]) -> bool:
    """Return whether a hit document has a usable analytic name."""
    howler = cast("dict[str, Any] | None", record.get("howler"))
    analytic_name = howler.get("analytic") if isinstance(howler, dict) else None
    return isinstance(analytic_name, str) and bool(analytic_name)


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

        stale = annotation_link_service.is_stale(annotation.link, cast("str | None", annotation.value), record)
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

        result = annotation_link_service.serialize_details(annotation.as_primitives())
        comms_service.emit("annotations", {"action": "updated", "annotation": result, "version": version})
        return

    raise VersionConflictException(f"Unable to update staleness for annotation {annotation_id} after retries")


def _matches_target(annotation: Annotation, target: AnnotationTarget) -> bool:
    """Confirm the current annotation still references the target being processed."""
    expected_type = TargetType.HIT if target["type"] == "hit" else TargetType.EVENT
    return annotation.link.type == expected_type and annotation.link.id == target["id"]
