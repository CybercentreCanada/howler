"""Dossier service module for managing security investigation dossiers.

This module provides functionality for creating, updating, retrieving, and managing
dossiers - collections of security alerts and investigation data organized by analysts.
Dossiers can be personal (private to the creator) or global (shared with the team).
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, cast, overload

from mergedeep.mergedeep import merge

from howler.common.exceptions import (
    ForbiddenException,
    HowlerException,
    HowlerValueError,
    InvalidDataException,
    NotFoundException,
)
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.datastore.exceptions import SearchException
from howler.models.dossier import Dossier
from howler.models.user import User
from howler.services import lucene_service
from howler.utils.str_utils import sanitize_lucene_query

logger = get_logger(__file__)

# Define which fields are allowed to be updated in a dossier, preventing unauthorized modification of sensitive fields
PERMITTED_KEYS = {
    "title",
    "query",
    "leads",
    "pivots",
    "type",
}

# Cap the number of group suggestions returned, so the endpoint can't be used to dump the entire group list
MAX_GROUP_SUGGESTIONS = 25
GROUP_SUGGESTION_PAGE_SIZE = 100
# Group suggestions are a convenience feature, so bound aggregation work for broad prefixes.
MAX_GROUP_SUGGESTION_PAGES = 5


def exists(dossier_id: str) -> bool:
    """Check if a dossier exists in the datastore.

    Args:
        dossier_id: Unique identifier for the dossier

    Returns:
        True if the dossier exists, False otherwise
    """
    return datastore().dossier.exists(dossier_id)


@overload
def get_dossier(
    id: str, as_odm: Literal[True], version: Literal[True]
) -> tuple[Dossier, str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_dossier(
    id: str, as_odm: Literal[True], version: Literal[False]
) -> Dossier: ...  # codeql[py/ineffectual-statement]


@overload
def get_dossier(id: str, as_odm: Literal[True]) -> Dossier: ...  # codeql[py/ineffectual-statement]


@overload
def get_dossier(id: str) -> Dossier: ...  # codeql[py/ineffectual-statement]


@overload
def get_dossier(
    id: str, as_odm: Literal[False], version: Literal[True]
) -> tuple[dict[str, Any], str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_dossier(
    id: str, as_odm: Literal[False], version: Literal[False]
) -> dict[str, Any]: ...  # codeql[py/ineffectual-statement]


@overload
def get_dossier(id: str, as_odm: Literal[False]) -> dict[str, Any]: ...  # codeql[py/ineffectual-statement]


def get_dossier(
    id: str,
    as_odm=False,
    version=False,
):
    """Retrieve a dossier from the datastore.

    Args:
        id: Unique identifier for the dossier
        as_odm: Whether to return as ODM object (True) or dictionary (False)
        version: Whether to include version information in the response

    Returns:
        Dossier object or dictionary containing dossier data

    Raises:
        NotFoundException: If the dossier doesn't exist
    """
    return datastore().dossier.get_if_exists(key=id, as_obj=as_odm, version=version)


def create_dossier(  # noqa: C901
    dossier_data: Any | None,
    username: str,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> Dossier:
    """Create a new dossier in the datastore.

    This function validates the input data, ensures the query is valid by testing it
    against the hit collection, and creates a new dossier with the specified parameters.

    Args:
        dossier_data: Dictionary containing dossier configuration data
        username: Username of the user creating the dossier
        refresh: Whether to refresh the datastore before returning

    Returns:
        Newly created Dossier object

    Raises:
        InvalidDataException: If data format is invalid, required fields are missing,
                            or the query is invalid
        HowlerException: If there's an error during dossier creation
    """
    # Validate input data format
    if not isinstance(dossier_data, dict):
        raise InvalidDataException("Invalid data format")

    # Validate required fields for dossier creation
    if "title" not in dossier_data:
        raise InvalidDataException("You must specify a title when creating a dossier.")

    if "query" not in dossier_data:
        raise InvalidDataException("You must specify a query when creating a dossier.")

    if "type" not in dossier_data:
        raise InvalidDataException("You must specify a type when creating a dossier.")

    storage = datastore()

    try:
        # Validate the Lucene query by attempting to search with it
        # This ensures the query syntax is correct before saving the dossier
        if query := dossier_data.get("query", None):
            storage.hit.search(query)

        if "owner" not in dossier_data:
            dossier_data["owner"] = username

        dossier = Dossier.model_validate(dossier_data)

        # Ensure the owner is set to the current user.
        dossier.owner = username

        # Save the dossier to the datastore
        storage.dossier.save(dossier.dossier_id, dossier, refresh=refresh)

        return dossier
    except SearchException:
        # Handle invalid Lucene query syntax
        raise InvalidDataException("You must use a valid query when creating a dossier.")
    except HowlerException as e:
        # Handle other application-specific errors
        raise InvalidDataException(str(e))


def update_dossier(  # noqa: C901
    dossier_id: str,
    dossier_data: dict[str, Any],
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> Dossier:
    """Update one or more properties of a dossier in the database.

    This function enforces access control rules and validates data before updating.
    Personal dossiers can only be updated by their owners or admins.
    Global dossiers can only be updated by their owners or admins.

    Args:
        dossier_id: Unique identifier of the dossier to update
        dossier_data: Dictionary containing fields to update
        user: User object representing the requesting user
        refresh: Whether to refresh the datastore before returning

    Returns:
        Updated Dossier object

    Raises:
        NotFoundException: If the dossier doesn't exist
        InvalidDataException: If invalid fields are provided or data is malformed
        ForbiddenException: If user lacks permission to update the dossier
    """
    # Verify the dossier exists before attempting to update
    if not exists(dossier_id):
        raise NotFoundException(f"Dossier with id '{dossier_id}' does not exist.")

    # Validate that only permitted fields are being updated
    # This prevents unauthorized modification of sensitive fields
    if set(dossier_data.keys()) - PERMITTED_KEYS:
        raise InvalidDataException(f"Only {', '.join(PERMITTED_KEYS)} can be updated.")

    storage = datastore()

    # Retrieve the existing dossier for access control checks
    existing_dossier, server_version = get_dossier(dossier_id, as_odm=True, version=True)
    requesting_user = user

    # Enforce access control for dossiers
    # Only the owner or admin users can modify personal dossiers
    is_dossier_admin = (
        requesting_user.uname == existing_dossier.owner or requesting_user.uname in existing_dossier.admins
    )
    if not is_dossier_admin and "admin" not in requesting_user.type:
        raise ForbiddenException(
            "You cannot update a dossier that is not owned by you, or you are not an administrator of."
        )

    try:
        # Validate the Lucene query if it's being updated
        if "query" in dossier_data:
            # Test the query against the hit index to ensure it's valid
            storage.hit.search(dossier_data["query"])

        # Merge the new data with existing dossier data
        new_data = type(existing_dossier).model_validate(
            cast(dict, merge({}, existing_dossier.model_dump(by_alias=True), dossier_data))
        )

        storage.dossier.save(dossier_id, new_data, version=server_version, refresh=refresh)

        return new_data
    except SearchException:
        # Handle invalid Lucene query syntax
        raise InvalidDataException("You must use a valid query when updating a dossier.")
    except HowlerValueError as e:
        raise InvalidDataException(str(e), cause=e) from e
    except (HowlerException, TypeError) as e:
        # Log the error for debugging purposes
        logger.exception("Error when updating dossier.")
        # Provide a user-friendly error message while preserving the original exception
        raise InvalidDataException("We were unable to update the dossier.", cause=e) from e


def get_pivot_groups(prefix: str, username: str) -> list[str]:
    """Suggest existing pivot group paths matching a prefix, so users can reuse groups already in use.

    Args:
        prefix: Case-insensitive prefix to filter suggestions by.
        username: The requesting user, used to scope which dossiers are visible.

    Returns:
        Up to MAX_GROUP_SUGGESTIONS unique matching group paths from the visible dossier search, sorted alphabetically.
        Suggestions are best-effort and scan up to MAX_GROUP_SUGGESTION_PAGES matching aggregation pages.
    """
    groups: set[str] = set()
    lowered_prefix: str = (prefix or "").lower()
    after: dict[str, str] | None = None

    for _ in range(MAX_GROUP_SUGGESTION_PAGES):
        composite: dict[str, Any] = {
            "size": GROUP_SUGGESTION_PAGE_SIZE,
            "sources": [{"group": {"terms": {"field": "pivots.group"}}}],
        }
        if after:
            composite["after"] = after

        group_filter: dict[str, Any] = {"match_all": {}}
        if prefix:
            group_filter = {"prefix": {"pivots.group": {"value": prefix, "case_insensitive": True}}}

        result = datastore().dossier.search(
            f'(type:global OR owner:("{sanitize_lucene_query(username)}" OR none))',
            rows=0,
            aggregations=[("pivot_groups", {"filter": group_filter, "aggs": {"groups": {"composite": composite}}})],
        )
        aggregation = result["aggregations"]["pivot_groups"]["groups"]

        for bucket in aggregation["buckets"]:
            group = bucket["key"]["group"]
            if not group.lower().startswith(lowered_prefix):
                continue
            groups.add(group)

        after = aggregation.get("after_key")
        if not after:
            break

    return sorted(groups)[:MAX_GROUP_SUGGESTIONS]


def _extract_hit_id(hit: Mapping[str, Any]) -> str | None:
    """Extract the Elasticsearch document ID from a hit dictionary."""
    howler = hit.get("howler")
    if isinstance(howler, Mapping) and (hit_id := howler.get("id")):
        return str(hit_id)
    if hit_id := hit.get("howler.id"):
        return str(hit_id)
    hit_id = hit.get("id")
    if isinstance(hit_id, list):
        return str(hit_id[0]) if len(hit_id) == 1 and hit_id[0] else None
    if hit_id:
        return str(hit_id)
    return None


@overload
def get_matching_dossiers(
    hits: dict[str, Any], dossiers: list[dict[str, Any]] | None = None, username: str | None = None
) -> list[dict[str, Any]]: ...  # codeql[py/ineffectual-statement]


@overload
def get_matching_dossiers(
    hits: Sequence[dict[str, Any]], dossiers: list[dict[str, Any]] | None = None, username: str | None = None
) -> list[list[dict[str, Any]]]: ...  # codeql[py/ineffectual-statement]


def get_matching_dossiers(
    hits: dict[str, Any] | Sequence[dict[str, Any]],
    dossiers: list[dict[str, Any]] | None = None,
    username: str | None = None,
) -> list[dict[str, Any]] | list[list[dict[str, Any]]]:
    """Get the dossiers that match a single hit or each hit in a batch using Elasticsearch named queries.

    This function evaluates each dossier's query against the indexed hit(s) in Elasticsearch
    to determine which dossiers are relevant to the security event(s).

    Args:
        hits: Single hit dictionary or sequence of hit dictionaries (with ``howler.id`` or ``id``) to match against
        dossiers: Optional list of dossiers to check. If None, all dossiers
                 will be retrieved from the datastore
        username: Optional username to include personal dossiers alongside global ones

    Returns:
        List of matching dossier dictionaries when given a single hit, or a list of
        matching dossier lists aligned with ``hits`` when given a sequence of hits

    Note:
        Dossiers with no query are assumed to match all hits.
    """
    if isinstance(hits, dict):
        is_single_hit = True
        hit_list: list[dict[str, Any]] = [hits]
    else:
        is_single_hit = False
        hit_list = list(hits)

    if not hit_list:
        return []

    if dossiers is None:
        dossiers = datastore().dossier.search(
            f"type:global OR owner:{username}" if username else "type:global",
            as_obj=False,
            # TODO: Eventually implement caching here
            rows=1000,
        )["items"]

    dossier_list = cast(list[dict[str, Any]], dossiers)
    if not dossier_list:
        return [] if is_single_hit else cast(list[list[dict[str, Any]]], [[] for _ in hit_list])

    hit_ids = [_extract_hit_id(hit) for hit in hit_list]
    queries: dict[str, str] = {}
    for idx, dossier in enumerate(dossier_list):
        query = dossier.get("query")
        if isinstance(query, str) and query.strip():
            queries[str(idx)] = query

    valid_hit_ids = [hit_id for hit_id in hit_ids if hit_id is not None]
    matched_by_hit = lucene_service.match_queries(valid_hit_ids, queries) if valid_hit_ids and queries else {}

    results: list[list[dict[str, Any]]] = []
    for hit_id in hit_ids:
        matched_keys = matched_by_hit.get(hit_id, set()) if hit_id is not None else set()
        results.append(
            [
                dossier
                for idx, dossier in enumerate(dossier_list)
                if dossier.get("query") is None or str(idx) in matched_keys
            ]
        )

    return results[0] if is_single_hit else results
