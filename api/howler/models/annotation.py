"""The Annotated Insight Model for hit and event annotations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, TypeAlias, cast

from pydantic import Field, model_validator

from howler.models import (
    URI,
    UUID,
    Boolean,
    CaseInsensitiveKeyword,
    Classification,
    Date,
    EmptyableKeyword,
    Float,
    HowlerBaseModel,
    HowlerESModel,
    Integer,
    Json,
    Keyword,
    LowerKeyword,
    Text,
    export_model,
    metadata,
    one_of,
    register_model,
)
from howler.models.constants import HowlerStrEnum
from howler.models.log import Log
from howler.utils.isotime import now_as_datetime
from howler.utils.uid import get_random_id


class TargetType(HowlerStrEnum):
    """Type of record an annotation links to."""

    HIT = "hit"
    EVENT = "event"


class EntityPersona(HowlerStrEnum):
    """Role of the annotated entity."""

    THREAT = "threat"
    COLLATERAL = "collateral"
    PROVIDER = "provider"
    ORGANIZATION = "organization"
    SYSTEM = "system"
    USER = "user"


class OpinionCriteria(HowlerStrEnum):
    """Basis of an opinion."""

    REPUTATION = "reputation"
    STATISTICS = "statistics"
    BEHAVIOUR = "behaviour"
    POSTURE = "posture"
    OTHER = "other"


class OpinionSentiment(HowlerStrEnum):
    """Sentiment of an opinion."""

    SUSPICIOUS = "suspicious"
    CREDIBLE = "credible"
    ANOMALOUS = "anomalous"
    NORMAL = "normal"
    MALICIOUS = "malicious"
    BENIGN = "benign"


class RatingSign(HowlerStrEnum):
    """Direction of a rating."""

    CONCERN = "concern"
    ASSURANCE = "assurance"


class EfficacyOutcome(HowlerStrEnum):
    """Outcome of the annotated activity."""

    SUCCESSFUL = "successful"
    UNKNOWN = "unknown"
    PARTIAL = "partial"
    FAILED = "failed"
    BLOCKED = "blocked"


class SourceMethod(HowlerStrEnum):
    """How an annotation was produced."""

    DETECTION = "detection"
    ENRICHMENT = "enrichment"
    INFERENCE = "inference"
    ROUTINE = "routine"
    ANALYST = "analyst"


class VerdictVote(HowlerStrEnum):
    """Vote cast on an annotation."""

    SUPPORT = "support"
    REFUTE = "refute"


class PresentationStyle(HowlerStrEnum):
    """Text style used to present an annotation."""

    BOLD = "bold"
    ITALIC = "italic"
    UNDERLINE = "underline"
    HIGHLIGHT = "highlight"


@register_model(index=True, store=True, embedded=True)
class AnnotationLink(HowlerBaseModel):
    """Link from an annotation to a record, field or range."""

    type: Annotated[str, one_of(TargetType)]
    id: Keyword
    field: Keyword | None = None
    start: Annotated[Integer | None, metadata(ge=0)] = None
    end: Annotated[Integer | None, metadata(ge=0)] = None
    ref: Keyword


@register_model(index=True, store=True, embedded=True)
class AnnotationTarget(HowlerBaseModel):
    """Details copied from the annotated record."""

    analytic: CaseInsensitiveKeyword | None = None
    """Analytic copied from a hit; events have no analytic."""
    detection: CaseInsensitiveKeyword | None = None
    timestamp: Date


@register_model(index=True, store=True, embedded=True)
class AnnotationEntity(HowlerBaseModel):
    """Entity the annotation is about."""

    persona: Annotated[str, one_of(EntityPersona)]
    name: Keyword


@register_model(index=True, store=True, embedded=True)
class AnnotationDescriptor(HowlerBaseModel):
    """Framework descriptor attached to an annotation."""

    scope: Keyword
    title: Keyword
    code: Keyword
    framework: Keyword
    version: Keyword
    definition: Text


@register_model(index=True, store=True, embedded=True)
class AnnotationRating(HowlerBaseModel):
    """Signed rating of an opinion."""

    sign: Annotated[str, one_of(RatingSign)]
    scale: Annotated[Integer, metadata(ge=1, le=5)]


@register_model(index=True, store=True, embedded=True)
class AnnotationOpinion(HowlerBaseModel):
    """Opinion expressed by an annotation."""

    criteria: Annotated[str, one_of(OpinionCriteria)]
    sentiment: Annotated[str, one_of(OpinionSentiment)]
    factor: LowerKeyword
    label: Keyword
    rating: AnnotationRating
    confidence: Annotated[Float, metadata(ge=0, le=1)]
    weight: Float

    @model_validator(mode="before")
    @classmethod
    def _default_confidence(cls, data: Any) -> Any:
        """Default ``confidence`` here, since a field default would replace a valid zero."""
        if isinstance(data, dict):
            return {"confidence": 1.0, **cast("dict[str, Any]", data)}
        return data


@register_model(index=True, store=True, embedded=True)
class AnnotationEfficacy(HowlerBaseModel):
    """Efficacy of the annotated activity."""

    outcome: Annotated[str, one_of(EfficacyOutcome)]
    value: Float


@register_model(index=True, store=True, embedded=True)
class AnnotationSource(HowlerBaseModel):
    """Origin of an annotation."""

    method: Annotated[str, one_of(SourceMethod)]
    name: Keyword
    details: Annotated[Json | None, metadata(index=False)] = None


@register_model(index=True, store=True, embedded=True)
class AnnotationVerdict(HowlerBaseModel):
    """A vote on an annotation."""

    vote: Annotated[str, one_of(VerdictVote)]
    voter: Keyword
    rationale: Text | None = None
    timestamp: Date = Field(default_factory=now_as_datetime)
    outdated: Boolean = False


@register_model(index=True, store=True, embedded=True)
class AnnotationSnapshot(HowlerBaseModel):
    """State of the target captured when the annotation was made."""

    locked: Boolean = False
    original_state: Annotated[Json | None, metadata(index=False)] = None
    """Full value captured at the linked field path."""
    original_version: Annotated[Keyword | None, metadata(index=False)] = None
    """Target version captured for a whole-record link."""


@register_model(index=True, store=True, embedded=True)
class AnnotationPresentation(HowlerBaseModel):
    """How an annotation is displayed."""

    style: list[Annotated[str, one_of(PresentationStyle)]] = []
    icon: Keyword
    """Iconify icon identifier."""
    link: URI | None = None
    tooltip: Text | None = None


@register_model(index=True, store=True, description="An AIM insight on a hit or event.", id_field="annotation_id")
class BaseAnnotation(HowlerESModel):
    """An AIM insight on a hit or event."""

    annotation_id: UUID = Field(default_factory=get_random_id)
    owner: Keyword
    created: Date = Field(default_factory=now_as_datetime)
    timestamp: Date = Field(default_factory=now_as_datetime)
    modified_by: Keyword
    classification: Classification
    value: Annotated[EmptyableKeyword | None, metadata(copyto="__text__")] = None
    context: Annotated[Text | None, metadata(copyto="__text__")] = None
    link: AnnotationLink
    target: AnnotationTarget
    entity: AnnotationEntity | None = None
    descriptor: AnnotationDescriptor | None = None
    opinion: AnnotationOpinion | None = None
    efficacy: AnnotationEfficacy | None = None
    rationale: Annotated[Text | None, metadata(copyto="__text__")] = None
    source: AnnotationSource
    verdicts: list[AnnotationVerdict] = []
    snapshot: AnnotationSnapshot
    presentation: AnnotationPresentation | None = None
    stale: Boolean = False
    stale_checked: Date | None = None
    log: list[Log] = []

    @model_validator(mode="before")
    @classmethod
    def _require_insight(cls, data: Any) -> Any:
        """Require at least one kind of insight."""
        raw: object = data
        if isinstance(raw, dict):
            fields = cast("dict[Any, Any]", raw)
            present = {str(key).split(".", 1)[0] for key, value in fields.items() if value is not None}
            if present.isdisjoint({"opinion", "descriptor", "entity", "rationale"}):
                raise ValueError("annotation: at least one of opinion, descriptor, entity or rationale is required")
        return data


if TYPE_CHECKING:
    Annotation: TypeAlias = BaseAnnotation
else:
    Annotation = export_model(BaseAnnotation, index="annotation")
