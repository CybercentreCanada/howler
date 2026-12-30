"""The Annotated Insight Model for hit and event annotations."""

from typing import Any, cast

from howler import odm
from howler.common.exceptions import HowlerValueError
from howler.odm.howler_enum import HowlerEnum
from howler.odm.models.log import Log


class TargetType(str, HowlerEnum):
    HIT = "hit"
    EVENT = "event"


class EntityPersona(str, HowlerEnum):
    THREAT = "threat"
    COLLATERAL = "collateral"
    PROVIDER = "provider"
    ORGANIZATION = "organization"
    SYSTEM = "system"
    USER = "user"


class OpinionCriteria(str, HowlerEnum):
    REPUTATION = "reputation"
    STATISTICS = "statistics"
    BEHAVIOUR = "behaviour"
    POSTURE = "posture"
    OTHER = "other"


class OpinionSentiment(str, HowlerEnum):
    SUSPICIOUS = "suspicious"
    CREDIBLE = "credible"
    ANOMALOUS = "anomalous"
    NORMAL = "normal"
    MALICIOUS = "malicious"
    BENIGN = "benign"


class RatingSign(str, HowlerEnum):
    CONCERN = "concern"
    ASSURANCE = "assurance"


class EfficacyOutcome(str, HowlerEnum):
    SUCCESSFUL = "successful"
    UNKNOWN = "unknown"
    PARTIAL = "partial"
    FAILED = "failed"
    BLOCKED = "blocked"


class SourceMethod(str, HowlerEnum):
    DETECTION = "detection"
    ENRICHMENT = "enrichment"
    INFERENCE = "inference"
    ROUTINE = "routine"
    ANALYST = "analyst"


class VerdictVote(str, HowlerEnum):
    SUPPORT = "support"
    REFUTE = "refute"


class PresentationStyle(str, HowlerEnum):
    BOLD = "bold"
    ITALIC = "italic"
    UNDERLINE = "underline"
    HIGHLIGHT = "highlight"


@odm.model(index=True, store=True)
class AnnotationLink(odm.Model):
    # ODM fields are declared with the type they return on an instance, not the field class assigned here.
    type: str = odm.Enum(values=TargetType)  # pyright: ignore[reportAssignmentType]
    id: str = odm.Keyword()  # pyright: ignore[reportAssignmentType]
    field: str | None = odm.Optional(odm.Keyword())  # pyright: ignore[reportAssignmentType]
    start: int | None = odm.Optional(odm.Integer(min=0))  # pyright: ignore[reportAssignmentType]
    end: int | None = odm.Optional(odm.Integer(min=0))  # pyright: ignore[reportAssignmentType]
    ref: str = odm.Keyword()  # pyright: ignore[reportAssignmentType]


@odm.model(index=True, store=True)
class AnnotationTarget(odm.Model):
    analytic = odm.Optional(
        odm.CaseInsensitiveKeyword(description="Analytic copied from a hit; events have no analytic.")
    )
    detection = odm.Optional(odm.CaseInsensitiveKeyword())
    timestamp = odm.Date()


@odm.model(index=True, store=True)
class AnnotationEntity(odm.Model):
    persona = odm.Enum(values=EntityPersona)
    name = odm.Keyword()


@odm.model(index=True, store=True)
class AnnotationDescriptor(odm.Model):
    scope = odm.Keyword()
    title = odm.Keyword()
    code = odm.Keyword()
    framework = odm.Keyword()
    version = odm.Keyword()
    definition = odm.Text()


@odm.model(index=True, store=True)
class AnnotationRating(odm.Model):
    sign = odm.Enum(values=RatingSign)
    scale = odm.Integer(min=1, max=5)


@odm.model(index=True, store=True)
class AnnotationOpinion(odm.Model):
    criteria = odm.Enum(values=OpinionCriteria)
    sentiment = odm.Enum(values=OpinionSentiment)
    factor = odm.LowerKeyword()
    label = odm.Keyword()
    rating = odm.Compound(AnnotationRating)
    confidence = odm.Float()
    weight = odm.Float()

    def __init__(self, data: dict[str, Any] | None = None, mask: list[str] | None = None, **kwargs: Any):
        # Float's default handling would replace a valid zero on a datastore read.
        if isinstance(data, dict) and mask is None:
            data = {"confidence": 1.0, **data}
        super().__init__(data, mask=mask, **kwargs)
        confidence = cast(object, self.get("confidence"))
        if isinstance(confidence, float) and not 0 <= confidence <= 1:
            raise HowlerValueError("opinion.confidence: must be between 0 and 1")


@odm.model(index=True, store=True)
class AnnotationEfficacy(odm.Model):
    outcome = odm.Enum(values=EfficacyOutcome)
    value = odm.Float()


@odm.model(index=True, store=True)
class AnnotationSource(odm.Model):
    method = odm.Enum(values=SourceMethod)
    name = odm.Keyword()
    details = odm.Optional(odm.Json(index=False))


@odm.model(index=True, store=True)
class AnnotationVerdict(odm.Model):
    vote = odm.Enum(values=VerdictVote)
    voter = odm.Keyword()
    rationale = odm.Optional(odm.Text())
    timestamp = odm.Date(default="NOW")
    outdated = odm.Boolean(default=False)


@odm.model(index=True, store=True)
class AnnotationSnapshot(odm.Model):
    locked = odm.Boolean(default=False)
    original_state = odm.Optional(odm.Json(index=False, description="Full value captured at the linked field path."))
    original_version = odm.Optional(
        odm.Keyword(index=False, description="Target version captured for a whole-record link.")
    )


@odm.model(index=True, store=True)
class AnnotationPresentation(odm.Model):
    style = odm.List(odm.Enum(values=PresentationStyle), default=[])
    icon = odm.Keyword(description="Iconify icon identifier.")
    link = odm.Optional(odm.URI())
    tooltip = odm.Optional(odm.Text())


@odm.model(index=True, store=True, description="An AIM insight on a hit or event.", id_field="annotation_id")
class Annotation(odm.Model):
    annotation_id = odm.UUID()
    owner = odm.Keyword()
    created = odm.Date(default="NOW")
    timestamp = odm.Date(default="NOW")
    modified_by = odm.Keyword()
    classification = odm.Classification(is_user_classification=False)
    value = odm.Optional(odm.EmptyableKeyword(copyto="__text__"))
    # Model.context is the validation path. The ODM serializes context_ as context.
    context_ = odm.Optional(odm.Text(copyto="__text__"))
    # As in AnnotationLink, the annotation is the instance type rather than the field class.
    link: AnnotationLink = odm.Compound(AnnotationLink)  # pyright: ignore[reportAssignmentType]
    target = odm.Compound(AnnotationTarget)
    entity = odm.Optional(odm.Compound(AnnotationEntity))
    descriptor = odm.Optional(odm.Compound(AnnotationDescriptor))
    opinion = odm.Optional(odm.Compound(AnnotationOpinion))
    efficacy = odm.Optional(odm.Compound(AnnotationEfficacy))
    rationale = odm.Optional(odm.Text(copyto="__text__"))
    source = odm.Compound(AnnotationSource)
    verdicts = odm.List(odm.Compound(AnnotationVerdict), default=[])
    snapshot = odm.Compound(AnnotationSnapshot)
    presentation = odm.Optional(odm.Compound(AnnotationPresentation))
    stale = odm.Boolean(default=False)
    stale_checked = odm.Optional(odm.Date())
    log = odm.List(odm.Compound(Log), default=[])

    def __init__(self, data: dict[str, Any] | None = None, mask: list[str] | None = None, **kwargs: Any):
        super().__init__(data, mask=mask, **kwargs)
        if mask is None and not any(
            self.get(field) is not None for field in ("opinion", "descriptor", "entity", "rationale")
        ):
            raise HowlerValueError("annotation: at least one of opinion, descriptor, entity or rationale is required")
