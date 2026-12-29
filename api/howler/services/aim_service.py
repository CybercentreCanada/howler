"""Calculate and persist Annotated Insight Model values for hits and events."""

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from math import prod
from typing import Any, Literal, NamedTuple, cast

from pydantic import ValidationError

from howler.common.logging import get_logger
from howler.config import config
from howler.datastore.howler_store import HowlerDatastore
from howler.odm.aim import AIM_OWNED_FIELDS
from howler.odm.models.analytic import Analytic
from howler.odm.models.annotation import Annotation
from howler.odm.models.config import AimProfile
from howler.services import comms_service
from howler.utils.isotime import now_as_iso

logger = get_logger(__file__)

AimRecordType = Literal["hit", "event"]
AnalyticMatches = Mapping[str, Sequence[Analytic]]


@dataclass(frozen=True)
class AnnotationContribution:
    """An annotation's opinion weight and independently eligible efficacy."""

    weight: float | None
    efficacy: float | None
    timestamp: str


class AimUpdate(NamedTuple):
    """One record's current and calculated AIM values for a batched write."""

    record_id: str
    current_record: dict[str, Any]
    version: str
    calculated_aim: dict[str, Any] | None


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


def profile_hash(profile: AimProfile | None = None) -> str:
    """Return a stable fingerprint of the effective AIM profile.

    Args:
        profile: Profile to fingerprint. The effective system profile is used when omitted.
    """
    effective_profile = profile or config.system.aim.default_profile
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
        if contribution.weight is not None:
            count += 1
            if contribution.weight > 0:
                concern += contribution.weight
            elif contribution.weight < 0:
                assurance += contribution.weight
        if contribution.efficacy is not None:
            eligible_efficacies.append((contribution.timestamp, contribution.efficacy))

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
        "profile_hash": profile_hash(profile),
    }


def _calculate_annotation_contribution(annotation: Annotation) -> AnnotationContribution | None:
    """Return an annotation's opinion weight and independently eligible efficacy."""
    annotation_data = annotation.as_primitives(hidden_fields=True)
    opinion = cast("dict[str, Any] | None", annotation_data.get("opinion"))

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
    weight = cast(float, opinion.get("weight", 0.0)) * (1 + support) / denominator if opinion is not None else None
    efficacy: float | None = None
    efficacy_block = cast("dict[str, Any] | None", annotation_data.get("efficacy"))
    if efficacy_block is not None and (1 + support) / denominator >= 0.5:
        efficacy = cast(float, efficacy_block.get("value", 1.0))
    timestamp = cast(str, annotation_data.get("timestamp") or "")
    if weight is None and efficacy is None:
        return None
    return AnnotationContribution(weight=weight, efficacy=efficacy, timestamp=timestamp)


def resolve_effective_tier(aim: dict[str, Any]) -> int:
    """Return the record's effective tier, preferring a stored manual override.

    Args:
        aim: AIM fields containing the calculated tier and optionally a manual override.
    """
    override = aim.get("tier_override")
    return cast(int, override if override is not None else aim["calculated_tier"])


def update_records_aim(
    collection: Any,
    record_type: AimRecordType,
    records: list[AimUpdate],
) -> tuple[list[str], list[str]]:
    """Apply changed AIM blocks and emit events using at most one write and read batch.

    Args:
        collection: Hit or event collection to update.
        record_type: Index of the records.
        records: Record IDs, their loaded raw documents, and their newly calculated AIM fields.

    Returns:
        Changed record IDs and IDs that need a worker retry.

    """
    changes = [entry for entry in records if _aim_differs(entry.current_record, entry.calculated_aim)]
    if not changes:
        return [], []

    plan = collection.get_bulk_plan()
    for update in changes:
        record_id = update.record_id
        version = update.version
        calculated_aim = update.calculated_aim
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

    failed_ids = [] if success else [update.record_id for update in changes if update.record_id not in updated_ids]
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
        owned_fields: tuple[str, ...] = AIM_OWNED_FIELDS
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
    return current == proposed
