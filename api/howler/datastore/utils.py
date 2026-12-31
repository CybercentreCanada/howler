"""Shared helpers for building field-scoped Elasticsearch operations."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from collections.abc import Mapping as ABCMapping
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from howler.datastore.exceptions import SearchException
from howler.models.registry import BANNED_FIELDS, FieldDefinition, model_registry

if TYPE_CHECKING:
    from howler.datastore.collection import ESCollection


_FieldList = str | list[str] | None


def expand_field_patterns(
    model: type[BaseModel] | None, patterns: Iterable[str], preserve_all: bool = False
) -> set[str]:
    """Expand `*`-wildcard field patterns against a model's known dotted field paths.

    Entries without a `*` are kept as-is (even if the model doesn't recognize them, so
    synthetic keys like `__non_doc_raw__` still work). Without a model, patterns can't be
    expanded and are kept literally.
    """
    if model is None:
        return set(patterns)

    expanded: set[str] = set()
    for pattern in patterns:
        if "*" not in pattern:
            expanded.add(pattern)
            continue

        if pattern == "*" and preserve_all:
            expanded.add(pattern)
            continue

        regex = re.compile("^" + re.escape(pattern).replace(r"\*", ".*") + "$")
        expanded.update(path for path in model_registry.flat_field_view(model) if regex.match(path))
    return expanded


def prune_to_paths(value: Any, allowed: set[str], prefix: str = "") -> Any:
    """Recursively keep only the parts of `value` selected by dotted paths in `allowed`.

    A key is kept wholesale (subtree included as-is) if its own path is in `allowed`;
    otherwise it's kept and recursed into if some allowed path starts with it, so
    e.g. `allowed={"items.type"}` prunes each entry of a list field named `items` down
    to just its `type` subfield.
    """
    if isinstance(value, dict):
        result = {}
        for key, sub_value in value.items():
            cur_path = f"{prefix}.{key}" if prefix else key
            if cur_path in allowed:
                result[key] = sub_value
            elif isinstance(sub_value, (dict, list)) and any(path.startswith(f"{cur_path}.") for path in allowed):
                result[key] = prune_to_paths(sub_value, allowed, cur_path)
        return result

    if isinstance(value, list):
        return [prune_to_paths(entry, allowed, prefix) for entry in value]

    return value


def normalize_field_list(fields: object) -> list[str]:
    """Normalize a search field selection into comma-separated field names."""
    if fields is None:
        return []

    if isinstance(fields, str):
        entries = [fields]
    elif isinstance(fields, list) and all(isinstance(entry, str) for entry in cast("list[object]", fields)):
        entries = cast("list[str]", fields)
    else:
        raise SearchException("Field list must be a string or a list of strings.")

    return [field.strip() for entry in entries for field in entry.split(",") if field.strip()]


def needs_internal_id_for_dossiers(fl: _FieldList, metadata: Sequence[str], *, allow_id_wildcard: bool = True) -> bool:
    """Return True when dossier metadata needs a temporary synthetic document ID for hit matching."""
    if "dossiers" not in metadata or fl is None:
        return False
    requested_fields = normalize_field_list(fl)
    if not requested_fields or "*" in requested_fields:
        return False
    return not any(
        (fnmatchcase("id", field) if allow_id_wildcard else field == "id") or fnmatchcase("howler.id", field)
        for field in requested_fields
    )


def append_id_field(fl: str | list[str]) -> str | list[str]:
    """Return a field list with the synthetic ``id`` field appended."""
    if isinstance(fl, list):
        return [*fl, "id"]
    return f"{fl},id"


def strip_id_field(items: Sequence[dict[str, Any]], *, enabled: bool = True) -> None:
    """Remove the temporary synthetic ``id`` field from search result items in place."""
    if not enabled:
        return
    for item in items:
        item.pop("id", None)


def field_paths_with_parents(field_names: Iterable[str]) -> set[str]:
    """Return field paths plus their compound-object parents."""
    paths = set(field_names)
    for field_name in paths.copy():
        parts = field_name.split(".")
        paths.update(".".join(parts[:depth]) for depth in range(1, len(parts)))
    return paths


def stored_field_paths(fields: ABCMapping[str, FieldDefinition]) -> set[str]:
    """Return stored, non-internal source paths from model field metadata."""
    return {
        name
        for name, field in fields.items()
        if field.metadata is not None and field.metadata.store and name not in BANNED_FIELDS
    }


def _field_status(collection: ESCollection[Any], path: str) -> bool | None:
    """Return whether a declared field, compound parent, or Mapping child is stored."""
    fields = (
        model_registry.flat_field_view(collection.model_class) if collection.model_class else collection.stored_fields
    )
    if (exact := fields.get(path)) is not None:
        return bool(exact.metadata and exact.metadata.store)
    matches = [
        field
        for name, field in fields.items()
        if name.startswith(f"{path}.")
        or (field.metadata is not None and field.metadata.kind == "Mapping" and path.startswith(f"{name}."))
    ]
    return any(field.metadata is not None and field.metadata.store for field in matches) if matches else None


def _select_collection_fields(collection: ESCollection[Any], requested_fields: list[str]) -> list[str]:
    fields = collection.stored_fields
    stored_names = stored_field_paths(fields) - {"id", "__index"}
    mapping_names = {
        name for name in stored_names if (metadata := fields[name].metadata) is not None and metadata.kind == "Mapping"
    }
    selected: set[str] = set()

    def add_path(path: str) -> None:
        if path in stored_names:
            selected.add(path)
            return

        if any(name.startswith(f"{path}.") for name in stored_names):
            selected.update(name for name in stored_names if name.startswith(f"{path}."))
            return

        # Dynamic mapping keys are absent from the model's flat fields, but are still
        # addressable as stored source paths below a stored Mapping field.
        if any(path.startswith(f"{name}.") for name in mapping_names):
            selected.add(path)

    if not requested_fields or "*" in requested_fields:
        selected.update(stored_names)
    else:
        for requested in requested_fields:
            if "*" not in requested:
                add_path(requested)
                continue

            selected.update(name for name in stored_names if fnmatchcase(name, requested))
            # Mapping keys are dynamic. Retain their scoped patterns for Elasticsearch
            # source filtering and resolve them against the actual response when projecting.
            prefix = requested.split("*", 1)[0]
            for name in mapping_names:
                if requested.startswith(f"{name}."):
                    selected.add(requested)
                elif name.startswith(prefix):
                    # A wildcard may span the Mapping's root (e.g. *.team).
                    # Fetch that stored Mapping and intersect it with the original
                    # selector during projection, never with another index's schema.
                    selected.add(name)

    ordered_fields = [name for name in fields if name in selected]
    ordered_fields.extend(dict.fromkeys(name for name in requested_fields if name in selected and name not in fields))
    return ordered_fields


def _validate_explicit_fields(collections: ABCMapping[str, ESCollection[Any]], requested_fields: list[str]) -> None:
    """Reject explicitly declared non-stored fields unless another requested index stores them."""
    for requested in requested_fields:
        if "*" in requested or requested in {"id", "__index"}:
            continue
        if requested in BANNED_FIELDS:
            raise SearchException(f"Field '{requested}' is not stored in any requested index.")

        statuses = [_field_status(collection, requested) for collection in collections.values()]
        if any(status is True for status in statuses):
            continue
        if any(status is False for status in statuses):
            raise SearchException(f"Field '{requested}' is not stored in any requested index.")


def select_stored_fields(
    collections: ABCMapping[str, ESCollection[Any]],
    fields: _FieldList,
    *,
    default_excludes: ABCMapping[str, frozenset[str]] | None = None,
    whole_fields: ABCMapping[str, frozenset[str]] | None = None,
) -> tuple[list[str], dict[str, list[str]], bool]:
    """Select only stored source paths and build a per-index output allowlist.

    Compound parents expand to their stored descendants. A descendant of a stored
    Mapping is accepted as an explicit dynamic source path without widening it to
    the whole mapping. The synthetic document ID is tracked separately from source
    projection because it is supplied by Elasticsearch hit metadata.

    Args:
        collections: Collections keyed by logical index name.
        fields: Requested source fields, if any.
        default_excludes: Source subtrees to omit per index when no fields are requested.
        whole_fields: Stored top-level fields to fetch in full per index when a requested field matches them.
    """
    requested_fields = normalize_field_list(fields)
    _validate_explicit_fields(collections, requested_fields)
    fields_by_index = {
        index: _select_collection_fields(collection, requested_fields) for index, collection in collections.items()
    }
    if not requested_fields and default_excludes:
        for index, paths in default_excludes.items():
            if index in fields_by_index:
                fields_by_index[index] = [
                    field
                    for field in fields_by_index[index]
                    if not any(field == path or field.startswith(f"{path}.") for path in paths)
                ]
    if requested_fields and whole_fields:
        for index, paths in whole_fields.items():
            if index not in fields_by_index:
                continue
            for path in sorted(paths):
                if path not in fields_by_index[index] and any(
                    fnmatchcase(path, requested) for requested in requested_fields
                ):
                    fields_by_index[index].append(path)
    include_id = any(fnmatchcase("id", field) for field in requested_fields)

    source_fields = list(dict.fromkeys(field for paths in fields_by_index.values() for field in paths))
    return source_fields, fields_by_index, include_id


def _remove_banned_fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _remove_banned_fields(item) for key, item in value.items() if key not in BANNED_FIELDS}

    if isinstance(value, list):
        return [_remove_banned_fields(item) for item in value]

    return value


def _matching_source_paths(
    value: Any, stored_patterns: list[str], requested_patterns: list[str], prefix: str = ""
) -> set[str]:
    """Intersect requested wildcards with this index's stored scopes using concrete source paths."""
    paths: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else key
            stored = any(
                path == pattern or path.startswith(f"{pattern}.") or ("*" in pattern and fnmatchcase(path, pattern))
                for pattern in stored_patterns
            )
            requested = any(
                path == pattern or path.startswith(f"{pattern}.") or fnmatchcase(path, pattern)
                for pattern in requested_patterns
            )
            if stored and requested:
                paths.add(path)
            else:
                paths.update(_matching_source_paths(item, stored_patterns, requested_patterns, path))
    elif isinstance(value, list):
        for item in value:
            paths.update(_matching_source_paths(item, stored_patterns, requested_patterns, prefix))
    return paths


def project_stored_fields(
    items: list[dict[str, Any]],
    allowed_fields_by_index: ABCMapping[str, list[str]],
    include_id: bool,
    *,
    fields: str | list[str] | None,
) -> list[dict[str, Any]]:
    """Project items to stored fields, intersecting Mapping scopes with the original field request."""
    safe_items: list[dict[str, Any]] = []
    default_fields = next(iter(allowed_fields_by_index.values())) if len(allowed_fields_by_index) == 1 else []
    requested_fields = normalize_field_list(fields)

    for item in items:
        item_index = item.get("__index")
        if isinstance(item_index, str):
            selected_fields = allowed_fields_by_index.get(item_index, [])
        else:
            selected_fields = default_fields

        source = {key: value for key, value in item.items() if key not in {"__index", "id"}}
        selected_paths = (
            _matching_source_paths(source, selected_fields, requested_fields)
            if any("*" in field for field in requested_fields)
            else set(selected_fields)
        )
        safe_item = _remove_banned_fields(prune_to_paths(source, selected_paths))

        if include_id and item.get("id") is not None:
            safe_item["id"] = item["id"]
        if "__index" in item:
            safe_item["__index"] = item["__index"]

        safe_items.append(safe_item)

    return safe_items
