"""Delete annotations with access-aware socket notifications."""

from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from typing import Any, Literal, cast

from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.datastore.howler_store import HowlerDatastore
from howler.services import comms_service, user_service
from howler.utils.chunk import chunk
from howler.utils.str_utils import sanitize_lucene_query

logger = get_logger(__file__)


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
