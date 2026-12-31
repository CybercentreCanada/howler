"""Case model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, TypeAlias, cast

from pydantic import Field, model_validator

from howler.common.exceptions import HowlerValueError
from howler.config import CLASSIFICATION
from howler.models import (
    UUID,
    Boolean,
    Classification,
    Date,
    HowlerBaseModel,
    HowlerESModel,
    Integer,
    Keyword,
    Text,
    export_model,
    metadata,
    one_of,
    register_model,
)
from howler.models.action import VALID_TRIGGERS
from howler.models.constants import CaseEscalation, HowlerStrEnum, Status
from howler.models.mixins import DatastoreMixin
from howler.utils.isotime import now_as_datetime
from howler.utils.uid import get_random_id


def validate_rule_triggers(triggers: object) -> list[str]:
    """Validate and deduplicate a list of case rule trigger names.

    Args:
        triggers: Candidate triggers value to validate.

    Returns:
        Deduplicated list of valid trigger names preserving order.

    Raises:
        HowlerValueError: If triggers is not a non-empty list of valid trigger names.
    """
    if not isinstance(triggers, list) or not triggers:
        raise HowlerValueError("Rule triggers must be a non-empty list")

    candidate_triggers = cast("list[object]", triggers)
    invalid = [t for t in candidate_triggers if not isinstance(t, str) or t not in VALID_TRIGGERS]
    if invalid:
        raise HowlerValueError(
            f"Invalid rule trigger(s): {', '.join(map(str, invalid))}. Must be one of: {', '.join(VALID_TRIGGERS)}"
        )

    return list(dict.fromkeys(cast("list[str]", candidate_triggers)))


class RuleIndexTypes(HowlerStrEnum):
    """Valid index types for case rules.

    Determines which Elasticsearch indexes a case rule query runs against during correlation.
    """

    HIT = "hit"
    EVENT = "event"


class CaseItemTypes(HowlerStrEnum):
    """Valid case item types.

    Case items represent different types of objects that can be associated with a case. Each
    item type corresponds to a specific kind of entity or reference that provides context,
    evidence, or relationships for the case investigation.
    """

    EVENT = "event"
    HIT = "hit"
    CASE = "case"
    REFERENCE = "reference"
    FOLDER = "folder"
    MARKDOWN = "markdown"


@register_model(index=True, store=True, description="Log definition.", embedded=True)
class CaseLog(HowlerBaseModel):
    """Log definition."""

    timestamp: Date = Field(default_factory=now_as_datetime)
    """Timestamp at which the Log event took place."""
    key: Keyword | None = None
    """The key whose value changed."""
    previous_value: Keyword | None = None
    """The value the key is changing from."""
    new_value: Keyword | None = None
    """The value the key is changing to."""
    user: Keyword
    """User ID who created the log event."""
    explanation: Text | None = None
    """A manual description of the changes made."""

    @model_validator(mode="before")
    @classmethod
    def _require_explanation_or_details(cls, data: Any) -> Any:
        """Mirror the legacy ``CaseLog.__init__`` requirement."""
        raw: object = data
        if isinstance(raw, dict) and "explanation" not in raw:
            required_keys = {"timestamp", "new_value", "user"}
            if required_keys.intersection(cast("dict[str, Any]", raw)) != required_keys:
                raise ValueError(
                    f"If no explanation provided, you must provide the following values: {','.join(required_keys)}"
                )
        return data


@register_model(index=True, store=True, description="An item included in a case.", embedded=True)
class CaseItem(HowlerBaseModel):
    """An item included in a case."""

    id: UUID = Field(default_factory=get_random_id)
    """Unique identifier for this item."""
    parent: Keyword | None = None
    """ID of the parent folder item, or null for root-level items."""
    name: Text | None = None
    """Display name for the item. Optional; the UI falls back to value when absent."""
    type: Annotated[str, one_of(CaseItemTypes)]
    """Type of case item."""
    value: Text
    """String reference value for the item (ID, URL, or token), or markdown."""
    visible: Boolean = True
    """Whether the item is visible/accessible in the frontend."""
    classification: Annotated[
        Classification | None,
        metadata(copyto="__text__", optional=True, default=CLASSIFICATION.UNRESTRICTED),
    ]
    """Classification of the related record. Automatically populated for hit and event items."""

    @model_validator(mode="before")
    @classmethod
    def _validate_item_shape(cls, data: Any) -> Any:
        """Mirror the legacy ``CaseItem.__init__`` root-level and folder-value rules."""
        if not isinstance(data, dict):
            return data
        data = dict(cast("dict[str, Any]", data))

        # Enforce: case items must be root-level (parent=null).
        if data.get("type") == CaseItemTypes.CASE and data.get("parent") is not None:
            raise ValueError("Case items must be root-level (parent must be null)")

        # Set value equal to name for folder items
        if data.get("type") == CaseItemTypes.FOLDER:
            data["value"] = data.get("name")

        return data


@register_model(index=True, store=True, description="Rule used to place/query data into case paths.", embedded=True)
class CaseRule(HowlerBaseModel):
    """Rule used to place/query data into case paths."""

    rule_id: UUID = Field(default_factory=get_random_id)
    """Unique rule identifier."""
    destination: Keyword
    """Destination case path template."""
    query: Keyword
    """Lucene query used by this rule."""
    author: Keyword
    """Username who created the rule."""
    enabled: Boolean = True
    """Whether the rule is currently active."""
    created_at: Date = Field(default_factory=now_as_datetime)
    """Timestamp when the rule was created."""
    timeframe: Annotated[Integer | None, metadata(ge=1)] = None
    """Number of days the rule stays active. Null means no expiry."""
    expire_after_resolved: Boolean = False
    """When true, the timeframe countdown starts from the case's last resolution time instead of from rule creation."""
    indexes: list[Annotated[str, one_of(RuleIndexTypes)]] = [RuleIndexTypes.HIT.value]
    """Indexes to run this rule against (hit, event, or both)."""
    triggers: list[Annotated[str, one_of(VALID_TRIGGERS)]] = ["create"]
    """Events that trigger evaluation of this rule (create, promote, demote, add_label, remove_label)."""

    @model_validator(mode="before")
    @classmethod
    def _validate_triggers(cls, data: Any) -> Any:
        """Reject empty or unknown triggers and drop duplicates."""
        raw: object = data
        if isinstance(raw, dict) and "triggers" in raw:
            rule = cast("dict[str, Any]", raw)
            return {**rule, "triggers": validate_rule_triggers(rule["triggers"])}
        return data

    @model_validator(mode="before")
    @classmethod
    def _validate_timeframe(cls, data: Any) -> Any:
        """Enforce that ``expire_after_resolved=True`` requires a positive ``timeframe``."""
        if not isinstance(data, dict):
            return data
        data = cast("dict[str, Any]", data)
        timeframe = data.get("timeframe")
        if timeframe is not None and (isinstance(timeframe, bool) or not isinstance(timeframe, int) or timeframe <= 0):
            raise ValueError("Rule timeframe must be a positive integer or None")
        if timeframe is None and data.get("expire_after_resolved", False):
            raise ValueError("Rule cannot expire after resolved when no timeframe is set")
        return data


@register_model(index=True, store=True, description="Task associated with a case item path.", embedded=True)
class CaseTask(HowlerBaseModel):
    """Task associated with a case item path."""

    id: UUID = Field(default_factory=get_random_id)
    """Task identifier."""
    complete: Boolean = False
    """Whether the task is complete."""
    assignment: Keyword | None = None
    """Assigned discipline or user ID."""
    summary: Text
    """Task summary."""
    item: Keyword | None = None
    """Associated case item id."""


@register_model(
    index=True, store=True, description="Enrichment annotations associated with a case item id.", embedded=True
)
class CaseEnrichment(HowlerBaseModel):
    """Enrichment annotations associated with a case item id."""

    item: Keyword
    """Case item id associated with these annotations."""
    annotations: list[Keyword] = []
    """Annotation IDs associated with the case item id."""


@register_model(
    index=True, store=True, description="Case model with items, enrichments, rules, and tasks.", id_field="case_id"
)
class BaseCase(HowlerESModel, DatastoreMixin["Case"]):
    """Case model with items, enrichments, rules, and tasks."""

    _include_index = True

    case_id: UUID = Field(default_factory=get_random_id)
    """A unique identifier for this case."""
    classification: Annotated[Classification, metadata(copyto="__text__", default=CLASSIFICATION.UNRESTRICTED)]
    """Maximum classification for the case"""
    title: Text
    """Case title."""
    summary: Text
    """Short case summary."""
    overview: Text | None = None
    """Markdown overview of the case."""
    escalation: Annotated[str, one_of(CaseEscalation)] = CaseEscalation.NORMAL
    """Escalation of the case."""
    status: Annotated[str, one_of(Status)] = Status.OPEN
    """Status of the case."""
    created: Date = Field(default_factory=now_as_datetime)
    """Date/time when the case was created."""
    visible: Boolean = True
    """Whether the case is visible/accessible in the frontend."""
    updated: Date | None = None
    """Date/time when the case was last updated."""
    start: Date | None = None
    """Date/time when telemetry/alerts in this case started."""
    end: Date | None = None
    """Date/time when telemetry/alerts in this case ended."""
    targets: Annotated[list[Keyword], metadata(optional=True)] = []
    """A list of target entities related to this case."""
    threats: Annotated[list[Keyword], metadata(optional=True)] = []
    """A list of known or suspected threat entities related to this case."""
    indicators: Annotated[list[Keyword], metadata(optional=True)] = []
    """A list of indicators relevant to this case."""
    participants: Annotated[list[Keyword], metadata(optional=True)] = []
    """A list of users participating in this case."""
    items: Annotated[list[CaseItem], metadata(optional=True)] = []
    """Path-scoped case items referencing external object IDs or links."""
    enrichments: Annotated[list[CaseEnrichment], metadata(optional=True)] = []
    """Path-scoped enrichment annotations."""
    rules: Annotated[list[CaseRule], metadata(optional=True)] = []
    """Rules for routing matched data into case paths."""
    tasks: Annotated[list[CaseTask], metadata(optional=True)] = []
    """Tasks associated with this case."""
    log: Annotated[list[CaseLog], metadata(optional=True)] = []
    """A list of changes to the case with timestamps and attribution."""


if TYPE_CHECKING:
    Case: TypeAlias = BaseCase
else:
    Case = export_model(BaseCase, index="case")
