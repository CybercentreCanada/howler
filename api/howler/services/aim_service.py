"""Calculate and persist Annotated Insight Model values for hits and events."""

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from math import prod
from typing import Any, Literal, cast

from pydantic import ValidationError

from howler.common.exceptions import HowlerValueError
from howler.common.logging import get_logger
from howler.config import config
from howler.datastore.howler_store import HowlerDatastore
from howler.odm.models.analytic import Analytic
from howler.odm.models.annotation import Annotation
from howler.odm.models.config import AimProfile
from howler.services import comms_service
from howler.utils.isotime import now_as_iso

logger = get_logger(__file__)

AimRecordType = Literal["hit", "event"]
AnalyticMatches = Mapping[str, Sequence[Analytic]]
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
AIM_COMPUTED_FIELDS = frozenset((*AIM_CALCULATED_FIELDS, "calculated"))


def validate_aim_create(data: Mapping[str, Any]) -> None:
    """Reject client-supplied AIM values when creating a hit or event.

    Args:
        data: Nested or dotted record fields supplied for creation.

    Raises:
        HowlerValueError: If the input contains any ``howler.aim`` field.
    """
    if any(_is_aim_path(key) for key in _flatten_fields(data)):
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
    if next_override is None:
        next_aim.pop("tier_override", None)
        next_aim.pop("tier_override_reason", None)
        calculated_tier = next_aim.get("calculated_tier")
        if calculated_tier is None:
            next_aim.pop("tier", None)
        else:
            next_aim["tier"] = calculated_tier
    else:
        next_aim["tier_override"] = next_override
        next_aim["tier_override_reason"] = next_reason
        next_aim["tier"] = next_override

    from howler.datastore.operations import OdmUpdateOperation

    if next_aim:
        retained.append(OdmUpdateOperation("SET", "howler.aim", next_aim, silent=True))
    else:
        retained.append(OdmUpdateOperation("DELETE", "howler", "aim", silent=True))

    return retained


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
        if not any(_is_aim_path(path) for path in _flatten_fields({key: value})):
            retained.append(operation)
            continue
        if not allow_tier_override:
            raise HowlerValueError("Client writes to howler.aim are not allowed")

        field = _aim_override_operation_field(operation_type, key, value, allowed_paths)
        if field is None:
            raise HowlerValueError("Only SET or DELETE of howler.aim tier override fields is allowed")
        if field in overrides:
            raise HowlerValueError(f"howler.aim.{field} may only be changed once per request")
        overrides[field] = (operation_type, value)

    return retained, overrides


def _aim_override_operation_field(operation_type: str, key: str, value: Any, allowed_paths: set[str]) -> str | None:
    """Return the override field targeted by an allowed SET or DELETE operation."""
    if operation_type == "SET" and key in allowed_paths:
        return key.rsplit(".", maxsplit=1)[-1]
    if operation_type != "DELETE":
        return None
    if key == "howler.aim" and isinstance(value, str) and value in AIM_OVERRIDE_FIELDS:
        return value
    if key in allowed_paths:
        return key.rsplit(".", maxsplit=1)[-1]
    return None


def _resolve_update_override(
    current_aim: dict[str, Any], requested_override: dict[str, tuple[str, Any]]
) -> tuple[Any, Any]:
    """Validate requested override changes and return the resulting override state."""
    current_override = current_aim.get("tier_override")
    override_change = requested_override.get("tier_override")
    reason_change = requested_override.get("tier_override_reason")
    clearing = override_change is not None and override_change[0] == "DELETE"

    if clearing:
        if reason_change is not None and reason_change[0] == "SET":
            raise HowlerValueError("Cannot set a reason while clearing the tier override")
        return None, None
    if override_change is not None:
        next_override = _validate_tier_override(override_change[1])
        if reason_change is None or reason_change[0] != "SET":
            raise HowlerValueError("Setting howler.aim.tier_override requires a reason in the same request")
        return next_override, _validate_tier_override_reason(reason_change[1])
    if reason_change is None:
        raise HowlerValueError("Invalid howler.aim override update")
    if reason_change[0] == "DELETE":
        raise HowlerValueError("Clearing howler.aim.tier_override_reason requires clearing the override")
    if current_override is None:
        raise HowlerValueError("A tier override reason requires an active tier override")

    return current_override, _validate_tier_override_reason(reason_change[1])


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
    current_fields = _flatten_fields(record)
    return {
        key.removeprefix("howler.aim."): value
        for key, value in current_fields.items()
        if key.startswith("howler.aim.") and value is not None
    }


def validate_aim_bulk_update_operations(operations: Iterable[Any]) -> None:
    """Reject client AIM changes in bulk updates and action operations.

    Args:
        operations: Operations that would be applied by an update-by-query.

    Raises:
        HowlerValueError: If any operation targets ``howler.aim``.
    """
    for operation in operations:
        _operation_type, key, value = operation
        if key == "howler":
            raise HowlerValueError("Client writes to the howler parent are not allowed in bulk updates")
        if any(_is_aim_path(path) for path in _flatten_fields({key: value})):
            raise HowlerValueError("Client writes to howler.aim are not allowed in bulk updates")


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
    requested_flat = _flatten_fields(requested_fields)
    requested_aim = {key: value for key, value in requested_flat.items() if _is_aim_path(key)}
    if not requested_aim:
        if "howler" in requested_fields and not isinstance(requested_fields["howler"], Mapping):
            raise HowlerValueError("Cannot replace the howler parent during overwrite")
        return merged_record, False
    if "howler.aim" in requested_aim:
        raise HowlerValueError("Cannot replace the howler.aim block")

    current_flat = _flatten_fields(current_record)
    _validate_aim_overwrite_fields(current_flat, requested_aim, allow_tier_override)
    override_key = "howler.aim.tier_override"
    reason_key = "howler.aim.tier_override_reason"
    override_present = override_key in requested_aim
    reason_present = reason_key in requested_aim
    if not allow_tier_override or not (override_present or reason_present):
        return merged_record, False

    old_override = current_flat.get(override_key)
    old_reason = current_flat.get(reason_key)
    proposed_override, proposed_reason = _resolve_overwrite_override(
        requested_aim, old_override, old_reason, override_present, reason_present
    )
    normalized = dict(merged_record)
    if proposed_override is None:
        normalized.pop(override_key, None)
        normalized.pop(reason_key, None)
        calculated_tier = normalized.get("howler.aim.calculated_tier")
        if calculated_tier is None:
            normalized.pop("howler.aim.tier", None)
            if not any(key.startswith("howler.aim.") for key in normalized):
                normalized.pop("howler.aim", None)
        else:
            normalized["howler.aim.tier"] = calculated_tier
    else:
        normalized[override_key] = proposed_override
        normalized[reason_key] = proposed_reason
        normalized["howler.aim.tier"] = proposed_override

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
        if field not in AIM_COMPUTED_FIELDS or value != current_fields.get(key):
            raise HowlerValueError(f"Cannot change computed field {key}")


def _resolve_overwrite_override(
    requested_aim: dict[str, Any],
    current_override: Any,
    current_reason: Any,
    override_present: bool,
    reason_present: bool,
) -> tuple[Any, Any]:
    """Validate requested override fields and return their normalized values."""
    proposed_override = requested_aim.get("howler.aim.tier_override", current_override)
    proposed_reason = requested_aim.get("howler.aim.tier_override_reason", current_reason)

    if override_present and proposed_override is None:
        if reason_present and proposed_reason is not None:
            raise HowlerValueError("Clearing the tier override also clears its reason")
        return None, None
    if override_present:
        if type(proposed_override) is not int or not 0 <= proposed_override <= 6:
            raise HowlerValueError("howler.aim.tier_override must be an integer from 0 to 6")
        if not reason_present:
            raise HowlerValueError("Setting howler.aim.tier_override requires a reason in the same request")
        if not isinstance(proposed_reason, str) or not proposed_reason.strip():
            raise HowlerValueError("howler.aim.tier_override_reason must be a non-empty string")
        return proposed_override, proposed_reason

    if current_override is None:
        raise HowlerValueError("A tier override reason requires an active tier override")
    if not isinstance(proposed_reason, str) or not proposed_reason.strip():
        raise HowlerValueError("howler.aim.tier_override_reason must be a non-empty string")
    return current_override, proposed_reason


def _is_aim_path(path: str) -> bool:
    return path == "howler.aim" or path.startswith("howler.aim.")


def _flatten_fields(data: Mapping[str, Any], parent: str = "") -> dict[str, Any]:
    """Flatten dotted or nested record fields without dropping empty parent mappings."""
    flattened: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{parent}.{key}" if parent else key
        if isinstance(value, Mapping) and value:
            flattened.update(_flatten_fields(cast(Mapping[str, Any], value), path))
        else:
            flattened[path] = value
    return flattened


_AIM_SET_SCRIPT = """
def howler = ctx._source.get('howler');
if (howler == null) {
    ctx.op = 'noop';
} else {
    def aim = howler.get('aim');
    if (aim == null) {
        aim = [:];
        howler.put('aim', aim);
    }
    boolean changed = false;
    for (def entry : params.values.entrySet()) {
        if (entry.getKey() == 'tier') {
            continue;
        }
        def current = aim.get(entry.getKey());
        def proposed = entry.getValue();
        if (current == null || current.toString() != proposed.toString()) {
            aim.put(entry.getKey(), proposed);
            changed = true;
        }
    }
    def override = aim.get('tier_override');
    def effective_tier = override != null ? override : params.values.get('calculated_tier');
    def current_tier = aim.get('tier');
    if (current_tier == null || current_tier.toString() != effective_tier.toString()) {
        aim.put('tier', effective_tier);
        changed = true;
    }
    if (changed) {
        aim.put('calculated', params.calculated);
    } else {
        ctx.op = 'noop';
    }
}
"""

_AIM_DELETE_SCRIPT = """
def howler = ctx._source.get('howler');
if (howler == null) {
    ctx.op = 'noop';
} else {
    def aim = howler.get('aim');
    if (aim == null || !(aim instanceof Map)) {
        ctx.op = 'noop';
    } else {
        boolean changed = false;
        for (def field : params.fields) {
            if (field == 'tier' && aim.get('tier_override') != null) {
                continue;
            }
            if (aim.containsKey(field)) {
                aim.remove(field);
                changed = true;
            }
        }
        if (aim.isEmpty()) {
            howler.remove('aim');
            changed = true;
        }
        if (!changed) {
            ctx.op = 'noop';
        }
    }
}
"""


def matching_analytics_by_name(
    records: list[dict[str, Any]], ds: HowlerDatastore | None = None
) -> dict[str, list[Analytic]]:
    """Load matching hit analytics once and index them using hit-service name matching.

    Args:
        records: Raw hit records from one worker or reconciliation batch.
        ds: Optional datastore override for the batch already being processed.
    """
    hits = [
        record
        for record in records
        if isinstance(record.get("howler"), dict)
        and isinstance(record["howler"].get("analytic"), str)
        and record["howler"]["analytic"]
    ]
    if not hits:
        return {}

    from howler.services import analytic_service

    matched_analytics = analytic_service.get_matching_analytics(hits, ds=ds, raise_on_error=True)
    analytics_by_name: dict[str, list[Analytic]] = {}
    for analytic in matched_analytics:
        analytics_by_name.setdefault(analytic.name.lower(), []).append(analytic)
    return analytics_by_name


def resolve_effective_profile(
    record: dict[str, Any] | None = None,
    *,
    record_type: AimRecordType = "hit",
    matching_analytics: AnalyticMatches | None = None,
) -> AimProfile:
    """Return the profile applied to a record.

    Args:
        record: Raw hit or event document whose analytic may select an override.
        record_type: Record type; events always use the system default profile.
        matching_analytics: Optional batch-loaded analytics indexed by lowercase name.
    """
    default_profile = config.system.aim.default_profile
    if record is None or record_type != "hit":
        return default_profile

    howler = cast("dict[str, Any] | None", record.get("howler"))
    analytic_name = howler.get("analytic") if isinstance(howler, dict) else None
    if not isinstance(analytic_name, str) or not analytic_name:
        return default_profile

    analytics = matching_analytics
    if analytics is None:
        analytics = matching_analytics_by_name([record])
    candidates = analytics.get(analytic_name.lower(), ())
    analytic = next((candidate for candidate in candidates if candidate.name == analytic_name), None)
    if analytic is None and candidates:
        analytic = candidates[0]
    if analytic is None:
        return default_profile

    analytic_values = analytic.as_primitives()
    override = cast("dict[str, Any] | None", analytic_values.get("aim_profile"))
    if not isinstance(override, dict) or not override:
        return default_profile

    profile_fields = set(AimProfile.model_fields)
    if set(override) - profile_fields:
        logger.warning("Ignoring invalid AIM profile override for analytic %s", analytic.analytic_id)
        return default_profile

    effective_profile = default_profile.model_dump(mode="python")
    effective_profile.update({field: value for field, value in override.items() if value is not None})
    try:
        return AimProfile.model_validate(effective_profile)
    except ValidationError as exc:
        logger.warning("Ignoring invalid AIM profile override for analytic %s: %s", analytic.analytic_id, exc)
        return default_profile


def profile_hash(profile: AimProfile | None = None, record: dict[str, Any] | None = None) -> str:
    """Return a stable fingerprint of the effective AIM profile.

    Args:
        profile: Profile to fingerprint. The effective system profile is used when omitted.
        record: Record whose effective profile is being fingerprinted when ``profile`` is omitted.
    """
    effective_profile = profile or resolve_effective_profile(record)
    serialized = json.dumps(effective_profile.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def calculate_aim(
    annotations: Iterable[Annotation],
    record: dict[str, Any] | None = None,
    *,
    record_type: AimRecordType = "hit",
    matching_analytics: AnalyticMatches | None = None,
) -> dict[str, Any] | None:
    """Calculate an AIM score and tier from the annotations for one record.

    Args:
        annotations: Current annotations linked to the record.
        record: Raw record used to resolve profile and effective tier.
        record_type: Record type; events always use the system default profile.
        matching_analytics: Optional batch-loaded analytics indexed by lowercase name.

    Returns:
        The calculated AIM fields, or ``None`` when no annotation has an opinion.
    """
    concern = 0.0
    assurance = 0.0
    eligible_efficacies: list[tuple[str, float]] = []
    count = 0
    for annotation in annotations:
        contribution = _calculate_annotation_contribution(annotation)
        if contribution is None:
            continue
        weight, efficacy, timestamp = contribution
        count += 1
        if weight > 0:
            concern += weight
        elif weight < 0:
            assurance += weight
        if efficacy is not None:
            eligible_efficacies.append((timestamp, efficacy))

    if count == 0:
        return None

    profile = resolve_effective_profile(
        record,
        record_type=record_type,
        matching_analytics=matching_analytics,
    )
    efficacy = _combine_efficacies(eligible_efficacies, profile.efficacy)
    score = (concern + assurance) * efficacy
    ambiguity = min(concern, abs(assurance)) * efficacy
    score_tier = _tier(score, profile.score_thresholds)
    ambiguity_tier = _tier(ambiguity, profile.ambiguity_thresholds)
    calculated_tier = max(score_tier, ambiguity_tier)
    howler = cast("dict[str, Any] | None", record.get("howler")) if record is not None else None
    stored_aim = cast("dict[str, Any] | None", howler.get("aim")) if howler is not None else None
    effective_tier_fields: dict[str, Any] = dict(stored_aim) if isinstance(stored_aim, dict) else {}
    effective_tier_fields["calculated_tier"] = calculated_tier

    return {
        "concern": concern,
        "assurance": assurance,
        "efficacy": efficacy,
        "score": score,
        "ambiguity": ambiguity,
        "score_tier": score_tier,
        "ambiguity_tier": ambiguity_tier,
        "calculated_tier": calculated_tier,
        "tier": resolve_effective_tier(effective_tier_fields),
        "count": count,
        "profile_hash": profile_hash(profile, record),
    }


def _calculate_annotation_contribution(annotation: Annotation) -> tuple[float, float | None, str] | None:
    """Return an annotation's weighted opinion and any eligible efficacy value."""
    annotation_data = annotation.as_primitives(hidden_fields=True)
    opinion = cast("dict[str, Any] | None", annotation_data.get("opinion"))
    if opinion is None:
        return None

    support = 0
    refute = 0
    verdicts = cast("list[dict[str, Any]]", annotation_data.get("verdicts") or [])
    for verdict in verdicts:
        if verdict.get("outdated"):
            continue
        if verdict.get("vote") == "support":
            support += 1
        elif verdict.get("vote") == "refute":
            refute += 1

    denominator = 1 + support + refute
    weight = cast(float, opinion.get("weight", 0.0)) * (1 + support) / denominator
    efficacy: float | None = None
    efficacy_block = cast("dict[str, Any] | None", annotation_data.get("efficacy"))
    if efficacy_block is not None and (1 + support) / denominator >= 0.5:
        efficacy = cast(float, efficacy_block.get("value", 1.0))
    timestamp = cast(str, annotation_data.get("timestamp") or "")
    return weight, efficacy, timestamp


def resolve_effective_tier(aim: dict[str, Any]) -> int:
    """Return the record's effective tier, centralizing later override precedence.

    Args:
        aim: AIM fields containing the calculated tier and optionally a future override.
    """
    override = aim.get("tier_override")
    return cast(int, override if override is not None else aim["calculated_tier"])


def update_records_aim(
    collection: Any,
    record_type: AimRecordType,
    records: list[tuple[str, dict[str, Any], str, dict[str, Any] | None]],
) -> tuple[list[str], list[str]]:
    """Apply changed AIM blocks and emit events using at most one write and read batch.

    Args:
        collection: Hit or event collection to update.
        record_type: Index of the records.
        records: Record IDs, their loaded raw documents, and their newly calculated AIM fields.

    Returns:
        Changed record IDs and IDs that need a worker retry.

    """
    changes = [entry for entry in records if _aim_differs(entry[1], entry[3])]
    if not changes:
        return [], []

    plan = collection.get_bulk_plan()
    for record_id, _record, version, calculated_aim in changes:
        if calculated_aim is None:
            script = {"lang": "painless", "source": _AIM_DELETE_SCRIPT, "params": {"fields": AIM_OWNED_FIELDS}}
        else:
            script = {
                "lang": "painless",
                "source": _AIM_SET_SCRIPT,
                "params": {"values": calculated_aim, "calculated": now_as_iso()},
            }
        target_index = collection.get_version_write_target(version)[0]
        plan.add_script_update_operation(record_id, script, index=target_index, retry_on_conflict=3)

    success = collection.bulk(plan, refresh="wait_for")
    updated_ids = list(plan.written_ids)

    if updated_ids:
        updated_records = collection.multiget(
            updated_ids,
            as_dictionary=True,
            as_obj=False,
            error_on_missing=False,
            version=True,
        )
        record_key = "hit" if record_type == "hit" else "event"
        event_name = "hits" if record_type == "hit" else "events"
        for record_id in updated_ids:
            if not (record_data := updated_records.get(record_id)):
                continue
            updated_record, version = record_data
            try:
                comms_service.emit(event_name, {record_key: updated_record, "version": version})
            except Exception:
                logger.exception("Unable to emit the AIM update event for %s %s", record_type, record_id)

    failed_ids = (
        [] if success else [record_id for record_id, _record, _version, _aim in changes if record_id not in updated_ids]
    )
    return updated_ids, failed_ids


def _combine_efficacies(eligible: list[tuple[str, float]], mode: str) -> float:
    """Combine eligible annotation efficacy values according to the profile mode."""
    if not eligible:
        return 1.0

    values = [value for _, value in eligible]
    if mode == "min":
        return min(values)
    if mode == "max":
        return max(values)
    if mode == "product":
        return prod(values)

    return max(eligible, key=lambda item: item[0])[1]


def _tier(value: float, thresholds: list[float]) -> int:
    """Map a non-negative value to its threshold tier."""
    if value < 0:
        return 0
    return sum(value >= threshold for threshold in thresholds)


def _aim_differs(record: dict[str, Any], calculated_aim: dict[str, Any] | None) -> bool:
    """Compare calculated fields while deliberately ignoring the calculated timestamp."""
    howler = cast("dict[str, Any] | None", record.get("howler"))
    current_aim = cast("dict[str, Any] | None", howler.get("aim")) if howler is not None else None
    if not isinstance(current_aim, dict):
        return calculated_aim is not None

    if calculated_aim is None:
        owned_fields = AIM_OWNED_FIELDS
        if current_aim.get("tier_override") is not None:
            owned_fields = tuple(field for field in AIM_OWNED_FIELDS if field != "tier")
        return not current_aim or any(field in current_aim for field in owned_fields)

    return any(not _same_value(current_aim.get(field), value) for field, value in calculated_aim.items())


def aim_matches_calculation(record: dict[str, Any], calculated_aim: dict[str, Any] | None) -> bool:
    """Return whether the stored AIM block agrees with the current calculation.

    Args:
        record: Raw hit or event record.
        calculated_aim: Current calculated AIM values, or ``None`` if no annotation counts.
    """
    return not _aim_differs(record, calculated_aim)


def _same_value(current: Any, proposed: Any) -> bool:
    """Compare serialized numeric values without treating integers and floats as different."""
    if isinstance(current, bool) or isinstance(proposed, bool):
        return current is proposed
    if isinstance(current, (int, float)) and isinstance(proposed, (int, float)):
        return current == proposed
    return current == proposed
