"""Case service module for managing security investigation cases.

This module provides functionality for creating, updating, retrieving, and managing
cases - collections of security alerts and investigation data organized by analysts.
"""

from datetime import datetime, timezone
from typing import Any, Literal, cast, overload

from prometheus_client import Counter

from howler.common.exceptions import (
    ForbiddenException,
    HowlerTypeError,
    HowlerValueError,
    InvalidDataException,
    NotFoundException,
    ResourceExists,
)
from howler.common.loader import APP_NAME, datastore
from howler.common.logging import get_logger
from howler.config import CLASSIFICATION
from howler.datastore.collection import CREATE_TOKEN
from howler.datastore.exceptions import DataStoreException
from howler.datastore.write_context import WriteContext
from howler.odm.models.case import Case, CaseItem, CaseItemTypes, CaseLog, CaseRule, validate_rule_triggers
from howler.odm.models.ecs.related import Related
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.log import Log
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import comms_service, event_service, hit_service, post_write_service, user_service
from howler.utils.isotime import now_as_iso

logger = get_logger(__file__)
resolve_user_access_control = user_service.resolve_user_access_control

CREATED_CASES = Counter(f"{APP_NAME.replace('-', '_')}_created_cases_total", "The number of created cases")
BACKREFERENCE_CONFLICT_RETRIES = 3
REMOVE_RELATED_SCRIPT = (
    "if (ctx._source.howler == null) { ctx._source.howler = new HashMap(); }\n"
    "if (ctx._source.howler.related == null) { ctx._source.howler.related = new ArrayList(); }\n"
    "boolean changed = false;\n"
    "for (def id : params.related_ids) {\n"
    "  if (ctx._source.howler.related.contains(id)) {\n"
    "    ctx._source.howler.related.removeAll(Collections.singleton(id));\n"
    "    if (params.log_user != null && params.log_timestamp != null) {\n"
    "      if (ctx._source.howler.log == null) { ctx._source.howler.log = new ArrayList(); }\n"
    "      def entry = new HashMap();\n"
    "      entry.timestamp = params.log_timestamp;\n"
    "      entry.explanation = 'Removed from case ' + id;\n"
    "      entry.user = params.log_user;\n"
    "      ctx._source.howler.log.add(entry);\n"
    "    }\n"
    "    changed = true;\n"
    "  }\n"
    "}\n"
    "if (!changed) { ctx.op = 'none'; }"
)
APPEND_RELATED_SCRIPT = (
    "if (ctx._source.howler == null) { ctx._source.howler = new HashMap(); }\n"
    "if (ctx._source.howler.related == null) { ctx._source.howler.related = new ArrayList(); }\n"
    "boolean changed = false;\n"
    "for (def id : params.related_ids) {\n"
    "  if (!ctx._source.howler.related.contains(id)) {\n"
    "    ctx._source.howler.related.add(id);\n"
    "    if (params.log_user != null && params.log_timestamp != null) {\n"
    "      if (ctx._source.howler.log == null) { ctx._source.howler.log = new ArrayList(); }\n"
    "      def entry = new HashMap();\n"
    "      entry.timestamp = params.log_timestamp;\n"
    "      entry.explanation = 'Added to case ' + id;\n"
    "      entry.user = params.log_user;\n"
    "      ctx._source.howler.log.add(entry);\n"
    "    }\n"
    "    changed = true;\n"
    "  }\n"
    "}\n"
    "if (!changed) { ctx.op = 'none'; }"
)


@overload
def get_case(
    id: str, as_odm: Literal[True], version: Literal[True], user: User | None = None
) -> tuple[Case | None, str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_case(
    id: str, as_odm: Literal[True], version: Literal[False]
) -> Case | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_case(
    id: str, as_odm: Literal[True], version: Literal[False], user: User | None = None
) -> Case | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_case(id: str, as_odm: Literal[True]) -> Case | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_case(id: str) -> Case | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_case(
    id: str, as_odm: Literal[False], version: Literal[True]
) -> tuple[dict[str, Any] | None, str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_case(
    id: str, as_odm: Literal[False], version: Literal[False]
) -> dict[str, Any] | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_case(id: str, as_odm: Literal[False]) -> dict[str, Any] | None: ...  # codeql[py/ineffectual-statement]


def get_case(id: str, as_odm=False, version=False, user: User | None = None):
    """Retrieve a case from the datastore.

    Args:
        id: The unique identifier of the case to retrieve
        as_odm: Whether to return the case as an ODM object (True) or dictionary (False)
        version: Whether to include version information in the response

    Returns:
        Case object (if as_odm=True) or dictionary representation of the case.
        Returns None if the case doesn't exist.
    """
    case_version: str | None = None
    obj: Case | dict[str, Any] | None = None

    case = datastore().case.get(key=id, as_obj=as_odm, version=version)
    if user is None:
        return case

    if version:
        obj, case_version = cast(tuple[dict[str, Any] | Case, str], case)
    else:
        obj = cast(Case | dict[str, Any], case)

    classification: str | None = None
    if as_odm and obj:
        classification = cast(Case, obj).classification
    elif obj:
        classification = cast(dict[str, str], obj).get("classification")

    if obj is not None and not is_classification_accessible(user, classification):
        obj = None
        case_version = CREATE_TOKEN

    if version:
        return obj, case_version

    return obj


def create_case(
    case_data: dict,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    user: User | None = None,
    *,
    case_id: str | None = None,
) -> Case:  # type: ignore
    """Create a new case without replacing an existing case.

    Trusted internal callers may supply a stable ``case_id`` for first-time
    initialization or recovery when a case is missing. This is not an upsert:
    callers should load and update existing cases, or reload the winning case
    after a creation conflict. For example, Sentinel uses a tenant/incident ID
    so a retry can find the same case even if its hit back-reference is missing.

    IDs supplied in ``case_data`` are always ignored. Only the trusted keyword
    argument is honored; otherwise a random case ID is generated.

    Args:
        case_data: Initial case data and optional items.
        refresh: Elasticsearch refresh behavior for the creation write.
        user: User whose username is recorded in the creation log.
        case_id: Trusted internal ID for creation, not an existing-case update.

    Returns:
        Case: The newly created case model.

    Raises:
        VersionConflictException: If create-only persistence or an initial item
            back-reference write conflicts with another writer.
    """
    if not case_data:
        raise InvalidDataException("Case data is required to create a case")

    case_data.pop("case_id", None)
    if case_id is not None:
        case_data["case_id"] = case_id
    items = case_data.pop("items", [])

    case = Case(case_data)
    case.log = [CaseLog({"timestamp": "NOW", "explanation": "Case created", "user": user.uname if user else "system"})]

    if not is_classification_accessible(user, case.classification):
        raise ForbiddenException(f"User cannot create case at classification {case.classification}")

    # Accumulate initial case items in memory and write the case once after validation.
    for item in items:
        append_case_item(case, item=CaseItem(item), user=user)

    version = case.save(refresh=refresh, version=CREATE_TOKEN)

    comms_service.emit("cases", {"case": case.as_primitives(), "version": version})

    return case


def hide_cases(case_ids: set[str], user: User, refresh: Literal["true", "false", "wait_for"] | None = None) -> None:
    """Hide a set of cases by marking them and their references as not visible.

    Sets visible=False on all matching cases, and also sets visible=False on any
    CaseItem in other cases that references one of the hidden cases.

    Args:
        case_ids (set[str]): The IDs of the cases to hide
        user (str): The username performing the hide action
    """
    ds = datastore()
    access_control = resolve_user_access_control(user)

    # First pass: find other cases that reference any of the cases being hidden
    # and mark those reference items as not visible.
    for related_case in ds.case.stream_search(f"items.value:({' OR '.join(case_ids)})", access_control=access_control):
        # Skip cases that are themselves being hidden — they're handled below.
        if related_case.case_id in case_ids:
            continue

        # Walk items and hide any that point to one of the target case IDs.
        hidden_ids: list[str] = []
        for item in related_case.items:
            if item.value in case_ids:
                item.visible = False
                hidden_ids.append(item.value)

        # Only persist the related case if we actually changed something.
        if hidden_ids:
            related_case.log.append(
                CaseLog(
                    {
                        "timestamp": "NOW",
                        "user": user.uname,
                        "explanation": f"Referenced case(s) hidden: {', '.join(hidden_ids)}",
                    }
                )
            )
            related_case.save(refresh=refresh)

    # Second pass: mark each target case itself as not visible.
    for case_id in case_ids:
        case, version = get_case(case_id, as_odm=True, version=True, user=user)
        if not case:
            logger.warning("Case %s not found, skipping hide", case_id)
            continue

        case.visible = False
        case.log.append(
            CaseLog(
                {
                    "timestamp": "NOW",
                    "user": user.uname,
                    "explanation": "Case hidden",
                }
            )
        )
        case.save(refresh=refresh, version=version)


def delete_cases(
    case_ids: set[str], refresh: Literal["true", "false", "wait_for"] | None = None, user: User | None = None
) -> bool:
    """Delete a set of cases from the datastore.

    Also removes any CaseItem references to the deleted cases from other cases.

    Args:
        case_ids (set[str]): The IDs of the cases to delete

    Returns:
        bool: Was the deletion successful?
    """
    ds = datastore()

    access_control = resolve_user_access_control(user)

    for case in ds.case.stream_search(f"items.value:({' OR '.join(case_ids)})", access_control=access_control):
        related_case_id = case.case_id
        if related_case_id in case_ids:
            continue

        related_case, related_case_version = ds.case.get(related_case_id, as_obj=True, version=True)
        if related_case:
            related_case.items = [item for item in related_case.items if item.value not in case_ids]
            related_case.save(refresh=refresh, version=related_case_version)

    return ds.case.delete_by_query(f"case_id:({' OR '.join(case_ids)})", access_control=access_control, refresh=refresh)


def filter_case_items_by_classification(case_data: dict | Case, user_classification: str):
    """Remove items from a case dict that exceed the user's classification.

    Items without a ``classification`` value are always included. Items with a
    classification are only included when ``CLASSIFICATION.is_accessible``
    confirms the requesting user can see them.

    Args:
        case_data: Raw case data (as returned by ``as_obj=False`` datastore calls).
        user_classification: The requesting user's maximum classification string.
    """
    if isinstance(case_data, dict):
        if "items" not in case_data:
            return

        case_data["items"] = [
            item
            for item in case_data["items"]
            if item.get("classification") is None
            or CLASSIFICATION.is_accessible(user_classification, item["classification"])
        ]
    elif isinstance(case_data, Case):
        if not case_data.items:
            return

        case_data.items = [
            item
            for item in case_data.items
            if item.classification is None or CLASSIFICATION.is_accessible(user_classification, item.classification)
        ]
    else:
        raise HowlerTypeError("Invalid case type.")


def get_last_resolved_time(case: Case) -> datetime | None:
    """Return the timestamp of the most recent resolution of a case.

    Scans the case log newest-to-oldest for an entry where ``key='status'``
    and ``new_value='resolved'``. In the case of multiple resolve/unresolve
    cycles, returns the **final** resolved timestamp.

    Args:
        case: The Case object whose log to scan.

    Returns:
        A timezone-aware datetime if the case was ever resolved, else None.
    """
    for entry in reversed(case.log):
        if entry.key == "status" and entry.new_value == "resolved":
            ts = entry.timestamp
            if isinstance(ts, datetime):
                if ts.tzinfo is None:
                    return ts.replace(tzinfo=timezone.utc)
                return ts
            try:
                dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                return dt
            except (ValueError, TypeError):
                continue
    return None


def _describe_field_change(
    key: str, previous: Any, new: Any, compound_fields: set[str]
) -> tuple[str, str | None, str | None]:
    """Build a human-readable explanation and string snapshots for a field change.

    Returns:
        A tuple of (explanation, previous_value_str, new_value_str).
    """
    # Compound fields (items, rules, …) are too complex to diff meaningfully.
    if key in compound_fields:
        return f"Updated {key}", None, None

    # List fields: show which entries were added / removed.
    if isinstance(previous, list) and isinstance(new, list):
        prev_set = {str(v) for v in previous}
        new_set = {str(v) for v in new}
        added = sorted(new_set - prev_set)
        removed = sorted(prev_set - new_set)

        parts: list[str] = []
        if added:
            parts.append(f"added [{', '.join(added)}]")
        if removed:
            parts.append(f"removed [{', '.join(removed)}]")

        explanation = f"Updated {key}: {'; '.join(parts)}" if parts else f"Updated {key} (no changes)"
        return (
            explanation,
            ", ".join(str(v) for v in previous) or None,
            ", ".join(str(v) for v in new) or None,
        )

    # Scalar fields: simple before/after.
    return (
        f"Updated {key} from '{previous}' to '{new}'",
        str(previous) if previous is not None else None,
        str(new) if new is not None else None,
    )


def update_case(
    case_id: str,
    case_data: dict[str, Any],
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> Case:
    """Update one or more properties of a case in the database.

    This function validates the provided fields, applies changes to the case object,
    appends a CaseLog entry for each changed property.

    Args:
        case_id: Unique identifier of the case to update
        case_data: Dictionary containing fields to update
        user: User object representing the requesting user

    Returns:
        Updated Case object

    Raises:
        NotFoundException: If the case doesn't exist
        InvalidDataException: If invalid or immutable fields are provided
    """
    case, version = get_case(case_id, as_odm=True, version=True, user=user)
    if not case:
        raise NotFoundException(f"Case {case_id} does not exist")

    if "items" in case_data:
        raise InvalidDataException("You cannot modify the list of items via cae updates. Use the dedicated endpoints.")

    immutable_fields = {"case_id", "created", "updated"}
    compound_fields = {"items", "enrichments", "rules", "tasks"}

    immutable_violations = set(case_data.keys()) & immutable_fields
    if immutable_violations:
        raise InvalidDataException(f"Cannot modify immutable field(s): {', '.join(immutable_violations)}")

    updatable = {k: v for k, v in case_data.items() if k not in immutable_fields}
    if not updatable:
        raise InvalidDataException("No valid fields provided for update")

    if not is_classification_accessible(user, case_data.get("classification")):
        raise ForbiddenException(f"Cannot set case to invalid classification for user {user.uname}")

    if "classification" in case_data:
        max_item_classification: str | None = None
        for item in case.items:
            max_item_classification = CLASSIFICATION.max_classification(max_item_classification, item.classification)

        if not CLASSIFICATION.is_accessible(case_data["classification"], max_item_classification):
            raise ForbiddenException(
                f"Cannot lower case classification to {case_data['classification']}. Case items have "
                f"a maximum classification of {max_item_classification}."
            )

    for key, new_value in updatable.items():
        previous_value = getattr(case, key, None)

        explanation, prev_str, new_str = _describe_field_change(key, previous_value, new_value, compound_fields)

        case.log.append(
            CaseLog(
                {
                    "timestamp": "NOW",
                    "key": key,
                    "previous_value": prev_str,
                    "new_value": new_str,
                    "user": user.uname,
                    "explanation": explanation,
                }
            )
        )
        setattr(case, key, new_value)

    case.updated = "NOW"
    updated_version = case.save(refresh=refresh, version=version)

    comms_service.emit("cases", {"case": case.as_primitives(), "version": updated_version})

    return case


def get_parent_from_path(
    case: str | Case | None,
    path: str | None,
    create_if_missing: bool = False,
    user: User | None = None,
) -> CaseItem | None:
    """Given a path, return the lowest parent of the path in the case.

    If ensure is set to true, create folders in the case until the path exists.

    Args:
        case: The case to search for.
        path: The path to return the lowest parent for.
        create_if_missing: Whether to create the path if it's missing or return None.
        user: User whose case classification access should be enforced when loading by ID.

    Raises:
        InvalidDataException: If the path is invalid.
    """
    if isinstance(case, str):
        case = get_case(case, as_odm=True, version=False, user=user)

    if not case:
        raise NotFoundException("Case does not exist")

    if not path or path == "/":
        return None

    # Normalize path: remove leading/trailing slashes and split
    path_parts = [p for p in path.strip("/").split("/") if p]

    if not path_parts:
        return None

    current_parent: str | None = None
    for part in path_parts:
        # Find folder matching this part with current parent
        folder = next(
            (
                item
                for item in case.items
                if item.type == CaseItemTypes.FOLDER and item.name == part and item.parent == current_parent
            ),
            None,
        )

        if folder is None:
            if not create_if_missing:
                return None
            # Create the folder
            folder_item = CaseItem({"type": CaseItemTypes.FOLDER, "name": part, "parent": current_parent, "value": ""})
            case.items.append(folder_item)
            current_parent = folder_item.id
        else:
            current_parent = folder.id

    # Find the final parent folder
    if current_parent is None:  # pragma: no cover
        return None  # pragma: no cover

    return next((item for item in case.items if item.id == current_parent), None)


@overload
def append_case_item(
    case: str | Case | None,
    item: CaseItem,
    item_type: str | None = None,
    item_value: str | None = None,
    item_parent: str | None = None,
    item_name: str | None = None,
    *,
    user: User | None = None,
) -> Case: ...  # codeql[py/ineffectual-statement]


@overload
def append_case_item(
    case: str | Case | None,
    item: None = None,
    item_type: str = ...,
    item_value: str = ...,
    item_parent: str | None = ...,
    item_name: str | None = ...,
    *,
    user: User | None = None,
) -> Case: ...  # codeql[py/ineffectual-statement]


def append_case_item(  # noqa: C901
    case: str | Case | None,
    item: CaseItem | None = None,
    item_type: str | None = None,
    item_value: str | None = None,
    item_parent: str | None = None,
    item_name: str | None = None,
    user: User | None = None,
) -> Case:
    """Append an item to a case, dispatching to the appropriate handler based on item type.

    Can be called either with a pre-built CaseItem object or with individual
    item_type, item_value, item_parent, and item_name parameters to construct one.

    Args:
        case_id: Unique identifier of the case to append the item to.
        item: A pre-built CaseItem object. If provided, other params are ignored.
        item_type: The type of item to append. Required if item is not provided.
        item_value: The value/identifier of the item to append. Required if item
            is not provided.
        item_parent: Parent folder ID, or None for root placement.
        item_name: Optional display name for the item.
        user: The acting user.

    Raises:
        InvalidDataException: If item is not provided and item_type or item_value
            are missing, or if item_type is not a valid CaseItemTypes value.
    """
    if isinstance(case, str):
        case = get_case(case, as_odm=True, version=False, user=user)

    if not case:
        raise NotFoundException("Case does not exist")

    if item is None:
        if not all([item_type, item_value]):
            raise InvalidDataException("item_type and item_value are required if item is not provided")

        if item_type not in CaseItemTypes:
            raise InvalidDataException(f"Invalid item type: {item_type}, valid types are: {', '.join(CaseItemTypes)}")

        data: dict = {"type": item_type, "value": item_value, "parent": item_parent}
        if item_name is not None:
            data["name"] = item_name
        item = CaseItem(data)

    if item.name is None:
        item.name = item.value

    if not is_classification_accessible(user, item.classification):
        raise ForbiddenException(f"User cannot add item at classification {item.classification}.")

    if not CLASSIFICATION.is_accessible(case.classification, item.classification):
        raise ForbiddenException(
            f"User cannot add item at classification {item.classification} to "
            f"case at classification {case.classification}"
        )

    if item.parent is not None:
        _ensure_parent_exists(case, item.parent)

    conflict = check_conflicts(case, item)

    match item.type:
        case CaseItemTypes.HIT:
            if conflict:
                item.name = f"{item.name} ({item.value})" if item.name else item.value

            return append_hit(case, item, user=user)
        case CaseItemTypes.EVENT:
            if conflict:
                item.name = f"{item.name} ({item.value})" if item.name else item.value

            return append_event(case, item, user=user)
        case CaseItemTypes.CASE:
            if conflict:
                item.name = f"{item.name} ({item.value})" if item.name else item.value

            return append_case(case, item, user=user)
        case CaseItemTypes.REFERENCE | CaseItemTypes.MARKDOWN | CaseItemTypes.FOLDER:
            if conflict:
                raise ResourceExists("An item with the same name already exists in this location.")

            case.items.append(item)

            return case
        case _:
            raise InvalidDataException(f"Unsupported item type: {item.type}")


def check_conflicts(case: Case, item: CaseItem) -> bool:
    """Validate that two items are not created with the same name and parent.

    Args:
        case: The case whose items to search.
        item: The case item to check for conflicts with

    Raises:
        InvalidDataException: If there is a conflict between the existing case items and the new item
    """
    if item.type in {CaseItemTypes.HIT, CaseItemTypes.EVENT} and any(
        existing.type == item.type and existing.value == item.value for existing in case.items
    ):
        raise InvalidDataException(f"Item {item.value} already exists in case {case.case_id}")

    # Unnamed items (name=None) are identified by their value, not their name; skip name-based
    # conflict detection for them so that multiple unnamed hits can coexist in the same parent.
    name = item.name
    if item.name is None:
        name = item.value

    # Check for duplicate folder under same parent
    return any(ci.name == name and ci.parent == item.parent for ci in case.items)


def _ensure_parent_exists(case: Case, parent_id: str) -> None:
    """Validate that a parent ID references an existing folder item in the case.

    Args:
        case: The case whose items to search.
        parent_id: The ID that must correspond to a folder-type item.

    Raises:
        InvalidDataException: If the parent ID does not match any folder item.
    """
    parent = next((item for item in case.items if item.id == parent_id), None)
    if parent is None:
        raise InvalidDataException(f"Parent item '{parent_id}' does not exist in the case")
    if parent.type != CaseItemTypes.FOLDER:
        raise InvalidDataException(f"Parent item '{parent_id}' is not a folder (type: {parent.type})")


def move_case_item(
    case: str | Case | None,
    item_id: str,
    new_parent: str | None,
    user: User | None = None,
) -> Case:
    """Move an item to a different parent folder (or to root).

    Updates the item in memory; the caller is responsible for persisting the case and emitting the event.

    Args:
        case: Case object or unique identifier of the case.
        item_id: The UUID of the item to move.
        new_parent: The UUID of the target folder, or None for root.

    Returns:
        The updated Case object.

    Raises:
        NotFoundException: If the case or item does not exist.
        InvalidDataException: If the target parent is invalid or would create a cycle.
        DataStoreException: If loading the case from the datastore fails.
    """
    if isinstance(case, str):
        case = get_case(case, as_odm=True, version=False, user=user)

    if not case:
        raise NotFoundException("Case does not exist")

    item = next(
        (i for i in case.items if i.id == item_id and is_classification_accessible(user, i.classification)), None
    )
    if not item:
        raise NotFoundException(f"Item {item_id} does not exist in case {case.case_id}")

    # Case items must remain root-level
    if item.type == CaseItemTypes.CASE and new_parent is not None:
        raise InvalidDataException("Case items must be root-level (parent must be null)")

    # Validate new parent
    if new_parent is not None:
        _ensure_parent_exists(case, new_parent)

        # Prevent cycles: the new parent must not be a descendant of the item being moved
        if item.type == CaseItemTypes.FOLDER:
            if _is_descendant(case.items, new_parent, item_id):
                raise InvalidDataException(f"Cannot move folder '{item_id}' under its own descendant '{new_parent}'")

    if any(ci.name == item.name and ci.parent == new_parent and ci.id != item_id for ci in case.items):
        raise InvalidDataException(f"An item with name '{item.name}' already exists in destination.")

    item.parent = new_parent

    return case


def _is_descendant(items: list[CaseItem], candidate_id: str, ancestor_id: str) -> bool:
    """Check if candidate_id is a descendant of ancestor_id in the item tree.

    Walks up from candidate_id via parent pointers. Returns True if ancestor_id
    is encountered, indicating a cycle would be created.
    """
    items_by_id = {item.id: item for item in items}
    current: str | None = candidate_id
    visited: set[str] = set()
    while current is not None:
        if current == ancestor_id:
            return True
        if current in visited:
            break
        visited.add(current)
        item = items_by_id.get(current)
        if item is None:
            break
        current = item.parent
    return False


def remove_case_items(  # noqa: C901
    case: str | Case | None,
    item_ids: list[str],
    force: bool = False,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    version: str | None = None,
    user: User | None = None,
    defer_metadata: bool = False,
    remove_backreferences: bool = True,
) -> Case:  # noqa: C901
    """Remove items from a case by their IDs.

    Args:
        case: Case object or unique identifier of the case.
        item_ids: List of item UUIDs to remove.
        force: If True, also remove children of folder items. If False,
            reject removal of non-empty folders.
        refresh: Elasticsearch refresh policy for the case save.
        version: Expected case version.
        user: User performing the removal.
        defer_metadata: Skip metadata recomputation; the caller rebuilds it with refresh_case_metadata.
        remove_backreferences: Whether to load backing hits/events and remove their case back-references.
            Set to False when the backing documents have already been deleted.

    Returns:
        The updated Case object.

    Raises:
        NotFoundException: If the case or any item does not exist.
        InvalidDataException: If a non-empty folder is being removed without force=True.
        DataStoreException: If saving the case fails.
    """
    ds = datastore()

    if isinstance(case, str):
        case, version = get_case(case, as_odm=True, version=True, user=user)

    if not case:
        raise NotFoundException("Case does not exist")

    items_by_id = {item.id: item for item in case.items if is_classification_accessible(user, item.classification)}
    missing = [iid for iid in item_ids if iid not in items_by_id]
    if missing:
        raise NotFoundException(f"Item(s) not found in case: {', '.join(missing)}")

    # Collect all IDs to remove (including children if force=True)
    ids_to_remove: set[str] = set()
    for iid in item_ids:
        item = items_by_id[iid]
        if item.type == CaseItemTypes.FOLDER:
            children = [ci for ci in case.items if ci.parent == iid]
            if children and not force:
                raise InvalidDataException(
                    f"Folder '{iid}' is not empty. Use force=True to remove it and its children."
                )
            if force:
                # Recursively collect all descendants
                ids_to_remove.update(_collect_descendant_ids(case.items, iid))
        ids_to_remove.add(iid)

    # Resolve backing objects for back-reference cleanup
    backing_objs: list[tuple[Hit | Event, str]] = []
    if remove_backreferences:
        items_to_remove = [items_by_id[iid] for iid in ids_to_remove if iid in items_by_id]
        for item in items_to_remove:
            if item.type in [CaseItemTypes.HIT, CaseItemTypes.EVENT]:
                obj, obj_version = ds[item.type].get(item.value, as_obj=True, version=True)
                if obj:
                    backing_objs.append((obj, obj_version))

    case.items = [item for item in case.items if item.id not in ids_to_remove]

    for backing_obj, backing_obj_version in backing_objs:
        remove_backreference(backing_obj, case.case_id, user=user)
        backing_obj.save(version=backing_obj_version, user=user, cause="link")

    if not defer_metadata:
        recompute_case_metadata(case)

    new_version = case.save(refresh=refresh, version=version)
    if not new_version:  # pragma: no cover
        raise DataStoreException("Failed to save case after item removal")

    comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})

    return case


def refresh_case_metadata(case_id: str) -> None:
    """Recompute and save a case's metadata, failing on concurrent edits.

    Args:
        case_id: Unique identifier of the case to refresh.
    """
    case, version = get_case(case_id, as_odm=True, version=True)
    if case is None:
        return
    recompute_case_metadata(case)
    new_version = case.save(version=version)
    if not new_version:  # pragma: no cover
        raise DataStoreException("Failed to save refreshed case metadata")
    comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})


def _collect_descendant_ids(items: list[CaseItem], parent_id: str) -> set[str]:
    """Recursively collect all descendant item IDs of a given parent."""
    result: set[str] = set()
    for item in items:
        if item.parent == parent_id:
            result.add(item.id)
            result.update(_collect_descendant_ids(items, item.id))
    return result


def _bulk_add_hit_backreferences(
    case_id: str,
    hits: list[tuple[Hit, str]],
    user: User | None = None,
    *,
    refresh: bool = True,
) -> list[str]:
    """Persist case back-references on hits in one bulk Painless update."""
    pending = [(hit, hit_version) for hit, hit_version in hits if case_id not in hit.howler.related]
    if not pending:
        return []

    ds = datastore()
    bulk_plan = ds.hit.get_bulk_plan()
    log_user = user.uname if user else "system"
    log_timestamp = now_as_iso()
    linked_records: list[Hit] = []
    for hit, hit_version in pending:
        target_index = ds.hit.get_version_write_target(hit_version)[0]
        bulk_plan.add_script_update_operation(
            hit.howler.id,
            {
                "lang": "painless",
                "source": APPEND_RELATED_SCRIPT,
                "params": {
                    "related_ids": [case_id],
                    "log_user": log_user,
                    "log_timestamp": log_timestamp,
                },
            },
            index=target_index,
            retry_on_conflict=BACKREFERENCE_CONFLICT_RETRIES,
        )
        linked_records.append(hit)

    try:
        bulk_result = post_write_service.bulk_write(
            "hit",
            ds.hit,
            bulk_plan,
            WriteContext(
                cause="link",
                user=user,
                records=tuple(linked_records),
                refresh="wait_for" if refresh else "false",
            ),
        )
    except Exception as exc:
        failure = DataStoreException("Failed to save hit back-references while appending hits to case")
        failure.written_ids = list(bulk_plan.written_ids)
        raise failure from exc
    if not bulk_result.success:
        failure = DataStoreException("Failed to save hit back-references while appending hits to case")
        failure.written_ids = bulk_result.written_ids
        raise failure
    return bulk_result.written_ids


def _bulk_remove_hit_backreferences(
    case_id: str,
    hit_ids: list[str],
    hits: list[tuple[Hit, str]],
    user: User | None = None,
    *,
    refresh: bool = True,
) -> None:
    """Compensate successfully written hit back-references after a partial bulk failure."""
    if not hit_ids:
        return

    ds = datastore()
    bulk_plan = ds.hit.get_bulk_plan()
    written = set(hit_ids)
    log_user = user.uname if user else "system"
    log_timestamp = now_as_iso()
    linked_records: list[Hit] = []

    for hit, hit_version in hits:
        if hit.howler.id not in written:
            continue
        target_index = ds.hit.get_version_write_target(hit_version)[0]
        bulk_plan.add_script_update_operation(
            hit.howler.id,
            {
                "lang": "painless",
                "source": REMOVE_RELATED_SCRIPT,
                "params": {
                    "related_ids": [case_id],
                    "log_user": log_user,
                    "log_timestamp": log_timestamp,
                },
            },
            index=target_index,
            retry_on_conflict=BACKREFERENCE_CONFLICT_RETRIES,
        )
        linked_records.append(hit)

    if not linked_records:
        return

    bulk_result = post_write_service.bulk_write(
        "hit",
        ds.hit,
        bulk_plan,
        WriteContext(
            cause="link",
            user=user,
            records=tuple(linked_records),
            refresh="wait_for" if refresh else "false",
        ),
    )
    if bulk_result.success:
        for hit in linked_records:
            remove_backreference(hit, case_id, user=user)


def append_hit(
    case: Case,
    item: CaseItem,
    user: User | None = None,
    *,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    recompute_metadata: bool = True,
) -> Case:
    """Append a hit item to a case and create a back-reference on the hit.

    Validates that the case and hit both exist and that the hit is not already
    present in the case. Sets the item's path to include the hit's analytic
    and ID, then persists the updated case and adds a back-reference from the
    hit to the case.

    Args:
        case_id: Unique identifier of the case to append the hit to.
        item: A CaseItem whose ``value`` is the ID of an existing hit.

    Raises:
        NotFoundException: If the case or hit does not exist.
        InvalidDataException: If the hit is already present in the case.
        DataStoreException: If saving the updated case fails.
    """
    hit, hit_version = hit_service.get_hit(item.value, as_odm=True, version=True, user=user)
    if hit is None:
        raise NotFoundException(f"Hit {item.value} not found, cannot be added to case")

    if not CLASSIFICATION.is_accessible(case.classification, hit.classification):
        raise ForbiddenException(
            f"Cannot add hit at classification {hit.classification} to case at classification {case.classification}"
        )

    item.classification = hit.classification
    case.items.append(item)
    add_backreference(hit, case.case_id, user=user)
    if refresh is None:
        hit.save(version=hit_version, user=user, cause="link")
    else:
        hit.save(version=hit_version, refresh=refresh, user=user, cause="link")
    if recompute_metadata:
        recompute_case_metadata(case)
    return case


def _validate_and_resolve_hit_item(
    case: Case,
    item: CaseItem,
    loaded_hit: tuple[Hit, str] | None,
    user: User | None = None,
) -> tuple[Hit, str]:
    """Validate a hit case item and return its accessible backing ``(hit, version)`` pair."""
    if item.type != CaseItemTypes.HIT:
        raise InvalidDataException("append_hits only accepts hit items")

    if item.name is None:
        item.name = item.value
    if not is_classification_accessible(user, item.classification):
        raise ForbiddenException(f"User cannot add item at classification {item.classification}.")
    if not CLASSIFICATION.is_accessible(case.classification, item.classification):
        raise ForbiddenException(
            f"User cannot add item at classification {item.classification} to "
            f"case at classification {case.classification}"
        )
    if item.parent is not None:
        _ensure_parent_exists(case, item.parent)

    conflict = check_conflicts(case, item)
    if conflict:
        item.name = f"{item.name} ({item.value})" if item.name else item.value

    hit, hit_version = loaded_hit if loaded_hit is not None else (None, "")
    if hit is not None and user is not None and not is_classification_accessible(user, hit.classification):
        hit = None
    if hit is None:
        raise NotFoundException(f"Hit {item.value} not found, cannot be added to case")

    if not CLASSIFICATION.is_accessible(case.classification, hit.classification):
        raise ForbiddenException(
            f"Cannot add hit at classification {hit.classification} to case at classification {case.classification}"
        )

    return hit, hit_version


def append_hits(
    case: Case,
    items: list[CaseItem],
    user: User | None = None,
    *,
    refresh: bool = True,
    preloaded_hits: dict[str, tuple[Hit, str]] | None = None,
) -> Case:
    """Batch hit attachment using one multiget and one bulk back-reference update.

    The caller is responsible for saving the case. When ``refresh=False``, the bulk
    back-reference update does not refresh the hit index.

    Args:
        case: Case to attach the hit items to.
        items: Hit items to validate and attach.
        user: Acting user for classification checks and back-reference log entries.
        refresh: Whether the bulk hit back-reference update should wait for refresh.

    Returns:
        The updated Case object (unsaved).

    Raises:
        InvalidDataException: If an item is not a hit, duplicates an existing hit, or
            references an invalid parent folder.
        NotFoundException: If a backing hit does not exist or is inaccessible to ``user``.
        ForbiddenException: If an item or backing hit exceeds ``case`` or ``user`` classification.
        DataStoreException: If loading hits or writing back-references fails.
    """
    if not items:
        return case

    hit_ids = list(dict.fromkeys(item.value for item in items if item.value))
    loaded_hits = (
        preloaded_hits
        if preloaded_hits is not None
        else datastore().hit.multiget(hit_ids, error_on_missing=False, version=True)
    )

    original_len = len(case.items)
    linked_hits: list[tuple[Hit, str]] = []
    success = False
    try:
        for item in items:
            hit, hit_version = _validate_and_resolve_hit_item(case, item, loaded_hits.get(item.value), user=user)
            item.classification = hit.classification
            case.items.append(item)
            linked_hits.append((hit, hit_version))

        _bulk_add_hit_backreferences(case.case_id, linked_hits, user=user, refresh=refresh)
        success = True
    except Exception as exc:
        written_ids = getattr(exc, "written_ids", []) if isinstance(exc, DataStoreException) else []
        try:
            _bulk_remove_hit_backreferences(
                case.case_id,
                written_ids,
                linked_hits,
                user=user,
                refresh=refresh,
            )
        except Exception as compensation_exc:
            logger.warning(
                "Could not compensate hit back-references for case %s after append failure: %s",
                case.case_id,
                compensation_exc,
            )
        raise
    finally:
        if not success:
            del case.items[original_len:]

    recompute_case_metadata(case)
    return case


def append_event(
    case: Case,
    item: CaseItem,
    user: User | None = None,
) -> Case:
    """Append an event item to a case and create a back-reference on the event.

    Validates that the case and event both exist and that the event is not already
    present in the case. It adds the item to the case in memory, persists the
    back-reference on the event, and recomputes the case metadata. The caller is
    responsible for persisting the updated case.

    Args:
        case: Case to append the event to.
        item: A CaseItem whose ``value`` is the ID of an existing event.

    Raises:
        NotFoundException: If the case or event does not exist.
        InvalidDataException: If the event is already present in the case.
        DataStoreException: If loading or saving the event fails.
        ForbiddenException: If the event classification cannot be added to the case.
    """
    event, event_version = event_service.get_event(item.value, as_odm=True, version=True, user=user)

    if event is None:
        raise NotFoundException(f"Event {item.value} not found, cannot be added to case")

    if not CLASSIFICATION.is_accessible(case.classification, event.classification):
        raise ForbiddenException(
            f"Cannot add event at classification {event.classification} to case at classification {case.classification}"
        )

    item.classification = event.classification

    case.items.append(item)

    add_backreference(event, case.case_id, user=user)
    event.save(version=event_version, user=user, cause="link")

    recompute_case_metadata(case)

    return case


def append_case(
    case: Case,
    item: CaseItem,
    user: User | None = None,
) -> Case:
    """Append a case reference item to a case.

    Validates that both the parent case and the referenced case exist, and that
    the referenced case is not already present in the parent case. It adds the
    reference to the parent case in memory; the caller is responsible for
    persisting the updated parent case.

    Case items must always be root-level; the ``CaseItem.__init__`` guard rejects
    construction with a non-null ``parent`` for ``type == "case"``.

    Args:
        case: Parent case to append the reference to.
        item: A CaseItem whose ``value`` is the ID of an existing case to reference.

    Raises:
        NotFoundException: If the parent case or referenced case does not exist.
        InvalidDataException: If the referenced case is already present in the parent case.
        DataStoreException: If loading the referenced case fails.
        ForbiddenException: If the referenced case classification cannot be added to the parent case.
    """
    referenced_case = get_case(item.value, as_odm=True, version=False, user=user)
    if referenced_case is None:
        raise NotFoundException(f"Referenced case {item.name} not found, cannot be added to case")

    if not CLASSIFICATION.is_accessible(case.classification, referenced_case.classification):
        raise ForbiddenException(
            f"Cannot add case at classification {referenced_case.classification} to case at "
            f"classification {case.classification}"
        )

    item.classification = referenced_case.classification

    case.items.append(item)

    return case


def _collect_indicators_from_related(related: Related | None) -> set[str]:
    """Extract all indicator values from a Related ECS compound object."""
    if related is None:
        return set()

    indicators: set[str] = set()
    for key in related.fields().keys():
        value = related[key]
        if value:
            indicators.update(str(v) for v in value if v)

    return indicators


def recompute_case_metadata(case: Case) -> None:
    """Re-compute (in memory only) threat/target/indicator lists from all case items.

    Batches hit and event lookups into at most one ``multiget`` per collection and
    re-derives the ``targets``, ``threats``, and ``indicators`` lists from the backing
    objects' ECS ``related.*`` fields and outline fields. Does
    not persist the case; callers are responsible for saving it.

    Args:
        case: The case whose metadata lists should be recomputed from its items.
    """
    ds = datastore()

    targets: set[str] = set()
    threats: set[str] = set()
    indicators: set[str] = set()

    hit_ids = list(dict.fromkeys(item.value for item in case.items if item.type == CaseItemTypes.HIT and item.value))
    event_ids = list(
        dict.fromkeys(item.value for item in case.items if item.type == CaseItemTypes.EVENT and item.value)
    )

    hits_by_id: dict[str, Hit] = (
        ds.hit.multiget(hit_ids, as_dictionary=True, as_obj=True, error_on_missing=False) if hit_ids else {}
    )
    events_by_id: dict[str, Event] = (
        ds.event.multiget(event_ids, as_dictionary=True, as_obj=True, error_on_missing=False) if event_ids else {}
    )

    records: list[Event | Hit] = [*hits_by_id.values(), *events_by_id.values()]
    for record in records:
        indicators.update(_collect_indicators_from_related(record.related))

        if record.howler.outline:
            outline = record.howler.outline
            if outline.threat:
                threats.add(outline.threat)
            if outline.target:
                targets.add(outline.target)
            if outline.indicators:
                indicators.update(str(v) for v in outline.indicators if v)

    case.targets = sorted(targets)
    case.threats = sorted(threats)
    case.indicators = sorted(indicators)


def add_backreference(
    backing_obj: Hit | Event | None,
    case_id: str,
    user: User | None = None,
) -> bool:
    """Add a back-reference from a hit or event to a case, in memory only.

    Records the case ID in the backing object's ``howler.related`` list so
    that the relationship can be traversed from the hit/event side. Does not
    persist the change; callers are responsible for saving the object.

    Args:
        backing_obj: The Hit or Event object to add the back-reference to.
        case_id: Unique identifier of the case to reference.

    Returns:
        True if a new back-reference was added, False if it already existed.

    Raises:
        InvalidDataException: If backing_obj is None or case_id is empty/falsy.
    """
    if backing_obj is None:
        raise InvalidDataException("Cannot add back reference on a nonexistent object")

    if not case_id:
        raise InvalidDataException("Missing back reference case_id")

    if any(case_id == related_id for related_id in backing_obj.howler.related):
        return False

    backing_obj.howler.related.append(case_id)
    backing_obj.howler.log.append(
        Log(
            {
                "timestamp": "NOW",
                "explanation": f"Added to case {case_id}",
                "user": user.uname if user else "system",
            }
        )
    )

    return True


def remove_backreference(
    backing_obj: Hit | Event | None,
    case_id: str,
    user: User | None = None,
):
    """Remove a back-reference from a hit or event to a case, in memory only.

    Removes the case ID from the backing object's ``howler.related`` list.
    Does not persist the change; callers are responsible for saving the
    object. If the case ID is not present in the list, the call is a no-op.

    Args:
        backing_obj: The Hit or Event object to remove the back-reference from.
        case_id: Unique identifier of the case reference to remove.

    Raises:
        InvalidDataException: If backing_obj is None or case_id is empty/falsy.
    """
    if backing_obj is None:
        raise InvalidDataException("Cannot remove back reference on a nonexisting object")

    if not case_id:  # pragma: no cover
        raise InvalidDataException("Missing back reference case_id")

    if case_id in backing_obj.howler.related:
        backing_obj.howler.related.remove(case_id)

        backing_obj.howler.log.append(
            Log(
                {
                    "timestamp": "NOW",
                    "explanation": f"Removed from case {case_id}",
                    "user": user.uname if user else "system",
                }
            )
        )


def rename_case_item(
    case: str | Case | None,
    item_id: str,
    new_name: str,
    user: User | None = None,
) -> Case:
    """Rename a single item within a case by updating its display name.

    Updates the item in memory; the caller is responsible for persisting the case and emitting the event.

    Args:
        case_id: Unique identifier of the case.
        item_id: The UUID of the item to rename.
        new_name: The new display name for the item.

    Returns:
        The updated Case object.

    Raises:
        NotFoundException: If the case or item does not exist.
        InvalidDataException: If new_name is empty.
        DataStoreException: If loading the case from the datastore fails.
    """
    if not new_name or not new_name.strip():
        raise InvalidDataException("new_name must be a non-empty string")

    if isinstance(case, str):
        case = get_case(case, as_odm=True, version=False, user=user)

    if not case:
        raise NotFoundException("Case does not exist")

    item = next(
        (i for i in case.items if i.id == item_id and is_classification_accessible(user, i.classification)), None
    )
    if not item:
        raise NotFoundException(f"Item {item_id} does not exist in case {case.case_id}")

    # Guard: reject if the target name is already used by a sibling (item with the same parent).
    if any(i.name == new_name.strip() and i.id != item_id and i.parent == item.parent for i in case.items):
        raise InvalidDataException(f"Name '{new_name.strip()}' is already used by a sibling item in this case")

    item.name = new_name.strip()

    if item.type == CaseItemTypes.FOLDER:
        item.value = item.name

    return case


def add_case_rule(
    case_id: str, rule_data: dict[str, Any], user: User, refresh: Literal["true", "false", "wait_for"] | None = None
) -> Case:
    """Add a correlation rule to a case.

    Injects a unique id and the author from the current user, then appends
    the rule to the case's rules list.

    Args:
        case_id: Unique identifier of the case.
        rule_data: Dictionary with ``query``, ``destination``, and optionally ``timeframe``.
        user: The user creating the rule.

    Returns:
        The updated Case object.

    Raises:
        NotFoundException: If the case does not exist.
        InvalidDataException: If required rule fields are missing.
    """
    case, version = get_case(case_id, as_odm=True, version=True, user=user)
    if not case:
        raise NotFoundException(f"Case {case_id} does not exist")

    if not rule_data.get("query"):
        raise InvalidDataException("Rule 'query' is required")

    if not rule_data.get("destination"):
        raise InvalidDataException("Rule 'destination' is required")

    rule_data.pop("rule_id", None)
    rule_data.pop("created_at", None)
    rule_data["author"] = user.uname
    rule_data.setdefault("enabled", True)
    rule_data.setdefault("expire_after_resolved", False)

    try:
        rule = CaseRule(rule_data)
    except HowlerValueError as ex:
        raise InvalidDataException(str(ex)) from ex

    case.rules.append(rule)

    case.log.append(
        CaseLog(
            {
                "timestamp": "NOW",
                "user": user.uname,
                "explanation": f"Added correlation rule targeting '{rule.destination}'",
            }
        )
    )

    case.updated = "NOW"
    new_version = case.save(refresh=refresh, version=version)
    comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})
    return case


def remove_case_rule(
    case_id: str, rule_id: str, user: User, refresh: Literal["true", "false", "wait_for"] | None = None
) -> Case:
    """Remove a correlation rule from a case.

    Args:
        case_id: Unique identifier of the case.
        rule_id: UUID of the rule to remove.
        user: The user performing the deletion.

    Returns:
        The updated Case object.

    Raises:
        NotFoundException: If the case or rule does not exist.
        DataStoreException: If loading or saving the case fails.
    """
    case, version = get_case(case_id, as_odm=True, version=True, user=user)
    if not case:
        raise NotFoundException(f"Case {case_id} does not exist")

    original_len = len(case.rules)
    case.rules = [r for r in case.rules if r.rule_id != rule_id]

    if len(case.rules) == original_len:
        raise NotFoundException(f"Rule {rule_id} not found in case {case_id}")

    case.log.append(
        CaseLog(
            {
                "timestamp": "NOW",
                "user": user.uname,
                "explanation": f"Removed correlation rule {rule_id}",
            }
        )
    )

    case.updated = "NOW"
    new_version = case.save(refresh=refresh, version=version)
    comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})
    return case


def update_case_rule(
    case_id: str,
    rule_id: str,
    update_data: dict[str, Any],
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> Case:
    """Update fields on an existing correlation rule.

    Allowed fields: ``enabled``, ``query``, ``destination``, ``timeframe``,
    ``expire_after_resolved``, ``triggers``.

    Args:
        case_id: Unique identifier of the case.
        rule_id: UUID of the rule to update.
        update_data: Dictionary of fields to patch.
        user: The user performing the update.
        refresh: Optional Elasticsearch refresh policy for saving the updated case.

    Returns:
        The updated Case object.

    Raises:
        NotFoundException: If the case or rule does not exist.
        InvalidDataException: If no valid fields are provided or a field value is invalid.
        DataStoreException: If loading or saving the case fails.
    """
    case, version = get_case(case_id, as_odm=True, version=True, user=user)
    if not case:
        raise NotFoundException(f"Case {case_id} does not exist")

    allowed_fields = {"enabled", "query", "destination", "timeframe", "expire_after_resolved", "triggers"}
    patch = {k: v for k, v in update_data.items() if k in allowed_fields}
    if not patch:
        raise InvalidDataException(
            f"No valid fields provided for update. Allowed fields: {', '.join(sorted(allowed_fields))}"
        )

    rule = next((r for r in case.rules if r.rule_id == rule_id), None)
    if rule is None:
        raise NotFoundException(f"Rule {rule_id} not found in case {case_id}")

    changes: list[str] = []
    for key, value in patch.items():
        if key == "timeframe" and value is not None and (not isinstance(value, int) or value <= 0):
            raise HowlerValueError("Rule timeframe must be a positive integer or None")
        if key == "triggers":
            try:
                value = validate_rule_triggers(value)
            except HowlerValueError as ex:
                raise InvalidDataException(str(ex)) from ex

        old_value = getattr(rule, key, None)
        setattr(rule, key, value)
        changes.append(f"{key}: '{old_value}' → '{value}'")

    if rule.timeframe is not None and (not isinstance(rule.timeframe, int) or rule.timeframe <= 0):
        raise HowlerValueError("Rule timeframe must be a positive integer or None")
    elif rule.timeframe is None and rule.expire_after_resolved:
        raise InvalidDataException("Rule cannot expire after resolved when no timeframe is set")

    case.log.append(
        CaseLog(
            {
                "timestamp": "NOW",
                "user": user.uname,
                "explanation": f"Updated correlation rule {rule_id}: {'; '.join(changes)}",
            }
        )
    )

    case.updated = "NOW"
    new_version = case.save(refresh=refresh, version=version)
    comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})
    return case
