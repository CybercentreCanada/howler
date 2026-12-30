"""Project annotations for search and record metadata responses."""

from collections.abc import Iterable
from fnmatch import fnmatchcase
from typing import Any, Literal, cast

from howler.common.loader import datastore
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.types import SearchResult
from howler.odm.models.annotation import Annotation
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.services import annotation_link_service, user_service

SEARCH_DETAIL_FIELDS = frozenset({"snapshot.original_state", "snapshot.original_version", "log"})


def format_annotation_search_result(
    result: SearchResult[dict[str, Any]], fl: str | None
) -> SearchResult[dict[str, Any]]:
    """Decode opaque annotation fields and omit details not requested by the caller.

    Args:
        result: Search results containing serialized annotation rows.
        fl: Requested field list, if provided.

    Returns:
        The result with opaque fields decoded and unrequested details removed.
    """
    requested_fields = [field.strip() for field in fl.split(",")] if fl else []
    for annotation in result["items"]:
        annotation_link_service.serialize_details(annotation)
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
        fl: Annotation fields to include in each result. None includes every field; an empty string includes none.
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
    for query_target_type, target_ids in terms_by_type.items():
        target_terms = " OR ".join(f'"{target_id}"' for target_id in sorted(target_ids))
        query_groups.append(f"(link.type:{query_target_type} AND link.id:({target_terms}))")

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

        data = annotation_link_service.serialize_details(annotation.as_primitives())
        snapshot = data.get("snapshot")
        if isinstance(snapshot, dict):
            snapshot_fields = cast(dict[str, Any], snapshot)
            snapshot_fields.pop("original_state", None)
            snapshot_fields.pop("original_version", None)
        data.pop("log", None)
        created = str(data.get("created") or "")
        if fl is not None:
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
        A tuple of ``(record_fields, annotation_fields)``. Both are None when no fields were requested.
        ``annotation_fields`` is an empty string when only record fields were requested, and ``record_fields``
        is ``id`` when only annotation fields were, because an empty selection would return whole records.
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
        ",".join(selected_records) or "id",
        ",".join(selected_annotations),
    )
