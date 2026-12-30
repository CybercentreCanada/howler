"""Validate client writes to record-level AIM fields."""

from collections.abc import Iterable, Mapping
from typing import Any

from howler.common.exceptions import HowlerValueError
from howler.odm.aim import AIM_OVERRIDE_FIELDS, AIM_OWNED_FIELDS, flatten_fields, is_aim_path


def validate_aim_create(data: Mapping[str, Any]) -> None:
    """Reject client-supplied AIM values when creating a hit or event.

    Args:
        data: Nested or dotted record fields supplied for creation.

    Raises:
        HowlerValueError: If the input contains any ``howler.aim`` field.
    """
    if any(is_aim_path(key) for key in flatten_fields(data)):
        raise HowlerValueError("Cannot set howler.aim during record creation")


def prepare_aim_update_operations(
    operations: Iterable[Any], current_record: Mapping[str, Any], *, allow_tier_override: bool = False
) -> list[Any]:
    """Validate client AIM update operations and apply an allowed override atomically.

    An override write is represented as one replacement of the AIM block, or one removal
    of the block when clearing an override-only record. This keeps the effective tier and
    override fields in the same versioned datastore update.

    Args:
        operations: Requested ODM update operations.
        current_record: Current nested hit or event document.
        allow_tier_override: Whether this caller is the explicit override endpoint.

    Returns:
        The original operations plus a trusted, normalized AIM block operation when needed.

    Raises:
        HowlerValueError: If a computed field or an invalid override is requested.
    """
    retained, requested_override = _partition_aim_update_operations(operations, allow_tier_override)
    if not requested_override:
        return retained

    current_aim = _aim_values(current_record)
    next_override, next_reason = _resolve_update_override(current_aim, requested_override)
    next_aim = dict(current_aim)
    _apply_override(next_aim, next_override, next_reason)

    from howler.datastore.operations import OdmUpdateOperation

    if next_aim:
        retained.append(OdmUpdateOperation("SET", "howler.aim", next_aim, silent=True))
    else:
        retained.append(OdmUpdateOperation("DELETE", "howler", "aim", silent=True))

    return retained


def _apply_override(aim: dict[str, Any], override: Any, reason: Any, prefix: str = "") -> None:
    """Set or clear the override fields and the effective tier, which falls back to the calculated tier."""
    calculated_tier = aim.get(f"{prefix}calculated_tier")
    tier = calculated_tier if override is None else override
    for field, value in (("tier_override", override), ("tier_override_reason", reason), ("tier", tier)):
        if value is None:
            aim.pop(f"{prefix}{field}", None)
        else:
            aim[f"{prefix}{field}"] = value


def _partition_aim_update_operations(
    operations: Iterable[Any], allow_tier_override: bool
) -> tuple[list[Any], dict[str, tuple[str, Any]]]:
    """Separate validated override operations from unrelated record updates."""
    retained: list[Any] = []
    overrides: dict[str, tuple[str, Any]] = {}
    allowed_paths = {f"howler.aim.{field}" for field in AIM_OVERRIDE_FIELDS}

    for operation in operations:
        operation_type, key, value = operation
        if key == "howler":
            raise HowlerValueError("Client writes to the howler parent are not allowed in hit updates")
        if not any(is_aim_path(path) for path in flatten_fields({key: value})):
            retained.append(operation)
            continue
        if not allow_tier_override:
            raise HowlerValueError("Client writes to howler.aim are not allowed")

        path = f"{key}.{value}" if operation_type == "DELETE" and key == "howler.aim" else key
        if operation_type not in ("SET", "DELETE") or path not in allowed_paths:
            raise HowlerValueError("Only SET or DELETE of howler.aim tier override fields is allowed")
        field = path.removeprefix("howler.aim.")
        if field in overrides:
            raise HowlerValueError(f"howler.aim.{field} may only be changed once per request")
        overrides[field] = (operation_type, value)

    return retained, overrides


def _resolve_update_override(
    current_aim: dict[str, Any], requested_override: dict[str, tuple[str, Any]]
) -> tuple[Any, Any]:
    """Validate requested override changes and return the resulting override state."""
    current_override = current_aim.get("tier_override")
    override_change = requested_override.get("tier_override")
    reason_change = requested_override.get("tier_override_reason")
    clearing = override_change is not None and override_change[0] == "DELETE"
    reason_deleted = reason_change is not None and reason_change[0] == "DELETE"
    return _resolve_override_values(
        current_override=current_override,
        override_present=override_change is not None,
        proposed_override=None if clearing else override_change[1] if override_change is not None else None,
        clearing=clearing,
        reason_present=reason_change is not None,
        proposed_reason=reason_change[1] if reason_change is not None and not reason_deleted else None,
        reason_deleted=reason_deleted,
        clear_reason_error="Cannot set a reason while clearing the tier override",
    )


def _resolve_override_values(
    *,
    current_override: Any,
    override_present: bool,
    proposed_override: Any,
    clearing: bool,
    reason_present: bool,
    proposed_reason: Any,
    reason_deleted: bool = False,
    clear_reason_error: str = "Clearing the tier override also clears its reason",
) -> tuple[Any, Any]:
    """Apply the shared tier override set, clear, and reason-only validation rules."""
    if clearing:
        if reason_present and proposed_reason is not None:
            raise HowlerValueError(clear_reason_error)
        return None, None

    if override_present:
        next_override = _validate_tier_override(proposed_override)
        if not reason_present:
            raise HowlerValueError("Setting howler.aim.tier_override requires a reason in the same request")
        return next_override, _validate_tier_override_reason(proposed_reason)

    if not reason_present:
        raise HowlerValueError("Invalid howler.aim override update")
    if reason_deleted:
        raise HowlerValueError("Clearing howler.aim.tier_override_reason requires clearing the override")
    if current_override is None:
        raise HowlerValueError("A tier override reason requires an active tier override")
    return current_override, _validate_tier_override_reason(proposed_reason)


def _validate_tier_override(value: Any) -> int:
    """Validate and return an integer override from zero through six."""
    if type(value) is not int or not 0 <= value <= 6:
        raise HowlerValueError("howler.aim.tier_override must be an integer from 0 to 6")
    return value


def _validate_tier_override_reason(value: Any) -> str:
    """Validate and return a non-empty tier override reason."""
    if not isinstance(value, str) or not value.strip():
        raise HowlerValueError("howler.aim.tier_override_reason must be a non-empty string")
    return value


def _aim_values(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return the non-empty fields from a record's current AIM block."""
    current_fields = flatten_fields(record)
    return {
        key.removeprefix("howler.aim."): value
        for key, value in current_fields.items()
        if key.startswith("howler.aim.") and value is not None
    }


def prepare_aim_overwrite(
    current_record: Mapping[str, Any],
    requested_fields: Mapping[str, Any],
    merged_record: dict[str, Any],
    *,
    allow_tier_override: bool,
) -> tuple[dict[str, Any], bool]:
    """Validate AIM fields in a record overwrite and normalize an allowed override.

    Unchanged AIM fields are accepted so a client can save back a record it read. For
    v2 ingest overwrite, only the two manual override fields may change; all calculated
    values remain server-managed.

    Args:
        current_record: Existing nested record.
        requested_fields: The partial nested or dotted overwrite payload.
        merged_record: Flattened record after merging the request with the current record.
        allow_tier_override: Whether the endpoint supports tier override mutations.

    Returns:
        The normalized flattened record and whether the override or reason changed.

    Raises:
        HowlerValueError: If the request attempts to change a computed or unsupported field.
    """
    requested_flat = flatten_fields(requested_fields)
    requested_aim = {key: value for key, value in requested_flat.items() if is_aim_path(key)}
    if not requested_aim:
        if "howler" in requested_fields and not isinstance(requested_fields["howler"], Mapping):
            raise HowlerValueError("Cannot replace the howler parent during overwrite")
        return merged_record, False
    if "howler.aim" in requested_aim:
        raise HowlerValueError("Cannot replace the howler.aim block")

    current_flat = flatten_fields(current_record)
    _validate_aim_overwrite_fields(current_flat, requested_aim, allow_tier_override)
    override_key = "howler.aim.tier_override"
    reason_key = "howler.aim.tier_override_reason"
    override_present = override_key in requested_aim
    reason_present = reason_key in requested_aim
    if not allow_tier_override or not (override_present or reason_present):
        return merged_record, False

    old_override = current_flat.get(override_key)
    old_reason = current_flat.get(reason_key)
    proposed_override, proposed_reason = _resolve_override_values(
        current_override=old_override,
        override_present=override_present,
        proposed_override=requested_aim.get(override_key),
        clearing=override_present and requested_aim.get(override_key) is None,
        reason_present=reason_present,
        proposed_reason=requested_aim.get(reason_key),
    )
    normalized = dict(merged_record)
    _apply_override(normalized, proposed_override, proposed_reason, prefix="howler.aim.")
    if not any(key.startswith("howler.aim.") for key in normalized):
        normalized.pop("howler.aim", None)

    return normalized, (old_override, old_reason) != (proposed_override, proposed_reason)


def _validate_aim_overwrite_fields(
    current_fields: dict[str, Any], requested_aim: dict[str, Any], allow_tier_override: bool
) -> None:
    """Reject computed or unsupported AIM values in an overwrite payload."""
    for key, value in requested_aim.items():
        field = key.removeprefix("howler.aim.")
        if field == "tier_override" and value is not None:
            _validate_tier_override(value)
        if field == "tier_override_reason" and value is not None:
            _validate_tier_override_reason(value)
        if field in AIM_OVERRIDE_FIELDS:
            if not allow_tier_override and value != current_fields.get(key):
                raise HowlerValueError(f"Cannot change howler.aim.{field} through this endpoint")
            continue
        if field not in AIM_OWNED_FIELDS or value != current_fields.get(key):
            raise HowlerValueError(f"Cannot change computed field {key}")
