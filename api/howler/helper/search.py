from collections.abc import Callable
from typing import Any

from howler.common.loader import datastore
from howler.datastore.collection import ESCollection
from howler.odm.models.user import User
from howler.services.user_service import add_access_control
from howler.utils.indexes import normalize_indexes

# List of indices where queries are protected with classification access control
ACCESS_CONTROLLED_INDICES: set[str] = {"hit", "event", "case", "annotation"}

ADMIN_INDEX_MAP: dict[str, Callable[[], ESCollection[Any]]] = {}

ADMIN_INDEX_ORDER_MAP: dict[str, str] = {}

INDEX_MAP: dict[str, Callable[[], ESCollection[Any]]] = {
    "action": lambda: datastore().action,
    "analytic": lambda: datastore().analytic,
    "dossier": lambda: datastore().dossier,
    "hit": lambda: datastore().hit,
    "event": lambda: datastore().event,
    "case": lambda: datastore().case,
    "overview": lambda: datastore().overview,
    "template": lambda: datastore().template,
    "user": lambda: datastore().user,
    "view": lambda: datastore().view,
}

V2_ONLY_INDEX_MAP: dict[str, Callable[[], ESCollection[Any]]] = {"annotation": lambda: datastore().annotation}

INDEX_ORDER_MAP: dict[str, str] = {
    "action": "name asc",
    "analytic": "name asc",
    "dossier": "title asc",
    "hit": "event.created desc",
    "event": "event.created desc",
    "case": "created desc",
    "annotation": "created desc",
    "overview": "overview_id asc",
    "template": "template_id asc",
    "user": "id asc",
    "view": "title asc",
}


def get_collection(index: str, user: User | dict[str, Any]) -> Callable[[], ESCollection[Any]] | None:
    """Get the ESCollection for a given index

    Args:
        index (str): The name of the ESCollection to retrieve
        user (User): The user retrieving the collection

    Returns:
        ESCollection: The corresponding ESCollection
    """
    return INDEX_MAP.get(index, ADMIN_INDEX_MAP.get(index, None) if "admin" in user["type"] else None)


def get_default_sort(index: str, user: User | dict[str, Any]) -> str | None:
    """Retrieve the default sorting for a given index

    Args:
        index (str): The index to get the default sort of
        user (Union[User, dict[str, Any]]): The user retrieving the collection

    Returns:
        str: The default sort for the index
    """
    return INDEX_ORDER_MAP.get(
        index,
        ADMIN_INDEX_ORDER_MAP.get(index, None) if "admin" in user["type"] else None,
    )


def has_access_control(index: str | list[str]) -> bool:
    """Check if the given index has access control enabled

    Args:
        index (str): The index to check

    Returns:
        bool: Does the index have access control
    """
    if isinstance(index, str):
        if "," in index:
            index = index.split(",")
        else:
            index = [index]

    return any(_index in ACCESS_CONTROLLED_INDICES for _index in index)


def can_search_indexes(indexes: str, user: User) -> bool:
    """Allow annotation-only searches for automation while preserving other search roles.

    Args:
        indexes: Comma-separated logical indexes requested by the caller.
        user: Authenticated reader.
    """
    return {index.strip() for index in indexes.split(",") if index.strip()} == {"annotation"} or bool(
        {"admin", "user"}.intersection(user.type)
    )


def _annotation_access_control(user: User) -> str | None:
    """Derive the annotation filter even for users without an OAuth-generated filter."""
    if "admin" in user.type:
        return None
    clearance = {"classification": str(user.classification)}
    add_access_control(clearance)
    return clearance["access_control"]


def get_search_access_control(indexes: list[str], user: User | None) -> str | None:
    """Return the access-control query for v2 search, count and facet.

    Args:
        indexes: Logical indexes requested by the caller.
        user: Authenticated reader, if any.
    """
    if user is None:
        return None
    other_indexes = [index for index in indexes if index != "annotation"]
    other_filter = user.access_control if has_access_control(other_indexes) else None
    if "annotation" not in indexes:
        return other_filter

    annotation_filter = _annotation_access_control(user)
    if not other_indexes or annotation_filter == other_filter:
        return annotation_filter

    annotation_scope = f'_index:"{normalize_indexes("annotation")}"'
    return (
        f"(({annotation_scope}) AND ({annotation_filter or '*:*'})) OR "
        f"((*:* AND NOT {annotation_scope}) AND ({other_filter or '*:*'}))"
    )


def list_all_fields(is_admin: bool = False) -> dict[str, dict]:
    """Generate a list of all fields in each index

    Args:
        is_admin (bool, optional): Should administrator only indexes be included? Defaults to False.

    Returns:
        dict[str, dict]: A list of all fields in each index
    """
    fields_map = {k: INDEX_MAP[k]().fields(skip_mapping_children=True) for k in INDEX_MAP.keys()}

    if is_admin:
        fields_map.update({k: ADMIN_INDEX_MAP[k]().fields(skip_mapping_children=True) for k in ADMIN_INDEX_MAP.keys()})

    return fields_map
