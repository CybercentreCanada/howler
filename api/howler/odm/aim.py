"""Pure helpers and field definitions for the record-level AIM block."""

from collections.abc import Iterable, Mapping
from typing import Any, cast

from howler.common.exceptions import HowlerValueError

AIM_CALCULATED_FIELDS = (
    "concern",
    "assurance",
    "efficacy",
    "score",
    "ambiguity",
    "score_tier",
    "ambiguity_tier",
    "calculated_tier",
    "tier",
    "count",
    "profile_hash",
)
AIM_OWNED_FIELDS = (*AIM_CALCULATED_FIELDS, "calculated")
AIM_OVERRIDE_FIELDS = frozenset({"tier_override", "tier_override_reason"})


def is_aim_path(path: str) -> bool:
    """Return whether a flattened field path targets the AIM block.

    Args:
        path: The dotted record field path.
    """
    return path == "howler.aim" or path.startswith("howler.aim.")


def flatten_fields(data: Mapping[str, Any], parent: str = "") -> dict[str, Any]:
    """Flatten dotted or nested record fields without dropping empty parent mappings.

    Args:
        data: The nested or dotted field mapping.
        parent: The dotted path prefix for a recursive call.

    Returns:
        A flattened mapping from field paths to values.
    """
    flattened: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{parent}.{key}" if parent else key
        if isinstance(value, Mapping) and value:
            flattened.update(flatten_fields(cast(Mapping[str, Any], value), path))
        else:
            flattened[path] = value
    return flattened


def validate_aim_bulk_update_operations(operations: Iterable[Any]) -> None:
    """Reject client AIM changes in bulk updates and action operations.

    Args:
        operations: Operations that would be applied by an update-by-query.

    Raises:
        HowlerValueError: If any operation targets ``howler.aim``.
    """
    for _operation_type, key, value in operations:
        if key == "howler":
            raise HowlerValueError("Client writes to the howler parent are not allowed in bulk updates")
        if any(is_aim_path(path) for path in flatten_fields({key: value})):
            raise HowlerValueError("Client writes to howler.aim are not allowed in bulk updates")
