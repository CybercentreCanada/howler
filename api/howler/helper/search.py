from collections.abc import Callable
from typing import Any

from howler.common.loader import datastore
from howler.datastore.collection import ESCollection
from howler.datastore.types import FieldDescription
from howler.models.user import User

# List of indices where queries are protected with classification access control
ACCESS_CONTROLLED_INDICES: set[str] = {"hit", "event", "case", "annotation"}

ADMIN_INDEX_MAP: dict[str, Callable[[], ESCollection[Any]]] = {}

ADMIN_INDEX_ORDER_MAP: dict[str, str] = {}

INDEX_MAP: dict[str, Callable[[], ESCollection[Any]]] = {
    "action": lambda: datastore().action,
    "analytic": lambda: datastore().analytic,
    "annotation": lambda: datastore().annotation,
    "dossier": lambda: datastore().dossier,
    "hit": lambda: datastore().hit,
    "event": lambda: datastore().event,
    "case": lambda: datastore().case,
    "overview": lambda: datastore().overview,
    "template": lambda: datastore().template,
    "user": lambda: datastore().user,
    "view": lambda: datastore().view,
}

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
    roles = user["type"] if isinstance(user, dict) else user.type
    return INDEX_MAP.get(index, ADMIN_INDEX_MAP.get(index, None) if "admin" in roles else None)


def get_default_sort(index: str, user: User | dict[str, Any]) -> str | None:
    """Retrieve the default sorting for a given index

    Args:
        index (str): The index to get the default sort of
        user (Union[User, dict[str, Any]]): The user retrieving the collection

    Returns:
        str: The default sort for the index
    """
    roles = user["type"] if isinstance(user, dict) else user.type
    return INDEX_ORDER_MAP.get(
        index,
        ADMIN_INDEX_ORDER_MAP.get(index, None) if "admin" in roles else None,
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


def list_all_fields(is_admin: bool = False) -> dict[str, dict[str, FieldDescription]]:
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
