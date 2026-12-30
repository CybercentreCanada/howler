# mypy: ignore-errors
from datetime import datetime

from howler import odm
from howler.odm.constants import Status
from howler.odm.howler_enum import HowlerEnum
from howler.odm.models.header import Header
from howler.odm.models.lead import Lead
from howler.odm.models.log import Log


class Scrutiny(str, HowlerEnum):
    UNSEEN = "unseen"
    SURVEYED = "surveyed"
    SCANNED = "scanned"
    INSPECTED = "inspected"
    INVESTIGATED = "investigated"


class HitStatusTransition(str, HowlerEnum):
    ASSIGN_TO_ME = "assign_to_me"
    ASSIGN_TO_OTHER = "assign_to_other"
    VOTE = "vote"
    ASSESS = "assess"
    RELEASE = "release"
    START = "start"
    PAUSE = "pause"
    RESUME = "resume"
    RE_EVALUATE = "re_evaluate"
    PROMOTE = "promote"
    DEMOTE = "demote"


class Escalation(str, HowlerEnum):
    MISS = "miss"
    HIT = "hit"
    ALERT = "alert"
    EVIDENCE = "evidence"


class Vote(str, HowlerEnum):
    MALICIOUS = "malicious"
    OBSCURE = "obscure"
    BEINIGN = "benign"


class Assessment(str, HowlerEnum):
    # Keep this order!
    AMBIGUOUS = "ambiguous"
    SECURITY = "security"
    DEVELOPMENT = "development"
    FALSE_POSITIVE = "false-positive"
    LEGITIMATE = "legitimate"

    TRIVIAL = "trivial"
    RECON = "recon"
    ATTEMPT = "attempt"
    COMPROMISE = "compromise"
    MITIGATED = "mitigated"


class AssessmentEscalationMap(str, HowlerEnum):
    AMBIGUOUS = Escalation.MISS.value
    ATTEMPT = Escalation.EVIDENCE.value
    COMPROMISE = Escalation.EVIDENCE.value
    DEVELOPMENT = Escalation.MISS.value
    FALSE_POSITIVE = Escalation.MISS.value
    LEGITIMATE = Escalation.MISS.value
    MITIGATED = Escalation.EVIDENCE.value
    RECON = Escalation.EVIDENCE.value
    SECURITY = Escalation.MISS.value
    TRIVIAL = Escalation.EVIDENCE.value


@odm.model(index=True, store=True, description="Howler Link definition.")
class Link(odm.Model):
    href = odm.Keyword(description="Timestamp at which the comment was last edited.")
    title = odm.Keyword(description="The title to use for the link.", optional=True)
    icon = odm.Keyword(
        description=(
            "The icon to show. Either an ID corresponding to an analytical platform application, or an external link."
        ),
        optional=True,
    )


@odm.model(index=True, store=True, description="Comment definition.")
class Comment(odm.Model):
    id: str = odm.UUID(description="A unique ID for the comment.")
    timestamp = odm.Date(description="Timestamp at which the comment took place.", default="NOW")
    modified = odm.Date(description="Timestamp at which the comment was last edited.", default="NOW")
    value: str = odm.Text(description="The comment itself.")
    user: str = odm.Keyword(description="User ID who created the comment.")
    reactions: dict[str, str] = odm.Mapping(
        odm.Keyword(),
        default={},
        description="A list of reactions to the comment.",
    )


@odm.model(index=True, store=True, description="Fields describing the location where this alert has been retained.")
class Incident(odm.Model):
    platform: str = odm.Keyword(description="The name of the platform for this incident.")
    incident_id: str | None = odm.Keyword(description="The ID of the incident.", optional=True)
    url: str | None = odm.Keyword(description="The url where the incident can be found.", optional=True)


@odm.model(index=True, store=True, description="Labels for the hit")
class Label(odm.Model):
    assignments = odm.List(odm.Keyword(description="List of assignments for the hit."), default=[])
    generic = odm.List(odm.Keyword(description="List of generic labels for the hit."), default=[])
    insight = odm.List(odm.Keyword(description="List of insight labels for the hit."), default=[])
    mitigation = odm.List(odm.Keyword(description="List of mitigation labels for the hit."), default=[])
    victim = odm.List(odm.Keyword(description="List of victim labels for the hit."), default=[])
    campaign = odm.List(odm.Keyword(description="List of campaign labels for the hit."), default=[])
    threat = odm.List(odm.Keyword(description="List of threat labels for the hit."), default=[])
    tuning = odm.List(odm.Keyword(description="List of tuning labels for the hit."), default=[])
    operation = odm.List(odm.Keyword(description="List of operation labels for the hit."), default=[])


@odm.model(index=True, store=True, description="Votes for the hit")
class Votes(odm.Model):
    benign: list[str] = odm.List(odm.Keyword(), default=[], description="List of users who voted benign.")
    obscure: list[str] = odm.List(odm.Keyword(), default=[], description="List of users who voted obscure.")
    malicious: list[str] = odm.List(odm.Keyword(), default=[], description="List of users who voted malicious.")


DEFAULT_VOTES = {vote: [] for vote in Vote.list()}
DEFAULT_LABELS = {"assignments": [], "generic": []}
DEFAULT_ASSIGNMENT = "unassigned"


@odm.model(index=True, store=True, description="Calculated AIM values for a hit or event.")
class AimData(odm.Model):
    concern: float | None = odm.Optional(odm.Float(description="Sum of positive effective annotation weights."))
    assurance: float | None = odm.Optional(odm.Float(description="Sum of negative effective annotation weights."))
    efficacy: float | None = odm.Optional(odm.Float(description="Profile-combined efficacy multiplier."))
    score: float | None = odm.Optional(odm.Float(description="Concern plus assurance, multiplied by efficacy."))
    ambiguity: float | None = odm.Optional(odm.Float(description="Concern-assurance conflict, multiplied by efficacy."))
    score_tier: int | None = odm.Optional(
        odm.Integer(min=0, max=5, description="Tier calculated from the score thresholds.")
    )
    ambiguity_tier: int | None = odm.Optional(
        odm.Integer(min=0, max=5, description="Tier calculated from the ambiguity thresholds.")
    )
    calculated_tier: int | None = odm.Optional(
        odm.Integer(min=0, max=5, description="Higher of the calculated score and ambiguity tiers.")
    )
    tier_override: int | None = odm.Optional(
        odm.Integer(min=0, max=6, description="Analyst-set tier that takes precedence over the calculated tier.")
    )
    tier_override_reason: str | None = odm.Optional(
        odm.Text(description="Reason provided by the analyst for the tier override.")
    )
    tier: int | None = odm.Optional(
        odm.Integer(min=0, max=6, description="Effective tier, equal to the calculated tier until overridden.")
    )
    count: int | None = odm.Optional(
        odm.Integer(min=1, description="Number of annotations with an opinion that counted.")
    )
    profile_hash: str | None = odm.Optional(
        odm.Keyword(description="Fingerprint of the profile used for this calculation.")
    )
    calculated: datetime | None = odm.Optional(odm.Date(description="Time at which the AIM values were calculated."))


@odm.model(  # pyright: ignore[reportUnknownMemberType]
    index=True,
    store=True,
    description="Howler specific definition of the hit that matches the outline.",
)
class HowlerData(odm.Model):
    id: str = odm.UUID(description="A UUID for this hit.")
    analytic: str = odm.CaseInsensitiveKeyword(description="Title of the analytic.")
    assignment: str = odm.Keyword(
        description="Unique identifier of the assigned user.",
        default=DEFAULT_ASSIGNMENT,
    )
    data: list[str] = odm.List(
        odm.Keyword(description="Raw telemetry records associated with this hit."),
        default=[],
        store=False,
        sync=False,
    )
    links: list[Link] = odm.List(
        odm.Compound(Link),
        default=[],
        description="A list of links associated with this hit.",
        sync=False,
    )
    detection: str | None = odm.Optional(
        odm.CaseInsensitiveKeyword(description="The detection that produced this hit.")
    )
    hash: str = odm.HowlerHash(
        description=(
            "A hash of the event used for deduplicating hits. Supports any hexadecimal string between 1 "
            "and 64 characters long."
        )
    )
    related: list[str] = odm.List(
        odm.Keyword(description="Related records."),
        default=[],
    )
    reliability: float | None = odm.Optional(
        odm.Float(description="Metric decoupled from the value in the detection information.")
    )
    severity: float | None = odm.Optional(
        odm.Float(description="Metric decoupled from the value in the detection information.")
    )
    volume: float | None = odm.Optional(
        odm.Float(description="Metric decoupled from the value in the detection information.")
    )
    confidence: float | None = odm.Optional(
        odm.Float(description="Metric decoupled from the value in the detection information.")
    )
    score: float | None = odm.Optional(
        odm.Float(
            description="Deprecated enrichment score. Use howler.aim.score; ingested values remain unchanged.",
            default=0,
            deprecated=True,
            deprecated_description="Use howler.aim.score instead.",
        )
    )
    aim: AimData | None = odm.Optional(
        odm.Compound(AimData),
        description="Calculated Annotated Insight Model (AIM) score and tier.",
    )
    status: str = odm.Enum(values=Status, default=Status.OPEN, description="Status of the hit.")
    scrutiny: str = odm.Enum(
        values=Scrutiny,
        default=Scrutiny.UNSEEN,
        description="Level of scrutiny done to this hit.",
    )
    escalation: str = odm.Enum(
        values=Escalation,
        default=Escalation.HIT,
        description="Level of escalation of this hit.",
    )
    expiry = odm.Optional(
        odm.Date(
            description="User selected time for hit expiry",
        )
    )
    assessment: str | None = odm.Optional(odm.Enum(values=Assessment, description="Assessment of the hit."))
    rationale: str | None = odm.Optional(
        odm.Keyword(
            description=(
                "The rationale behind the hit assessment. Allows it to be understood and verified by other analysts."
            )
        )
    )
    triaged: datetime | None = odm.Optional(odm.Date(description="Timestamp at which the hit was triaged."))
    comment: list[Comment] = odm.List(
        odm.Compound(Comment),
        default=[],
        description="A list of comments with timestamps and attribution.",
        sync=False,
    )
    log: list[Log] = odm.List(
        odm.Compound(Log),
        default=[],
        description="A list of changes to the hit with timestamps and attribution.",
        sync=False,
    )
    monitored: str | None = odm.Optional(odm.Keyword(description="Link to the incident monitoring dashboard."))
    reported: str | None = odm.Optional(odm.Keyword(description="Link to the incident report."))
    mitigated: str | None = odm.Optional(odm.Keyword(description="Link to the mitigation record (tool dependent)."))
    outline: Header | None = odm.Optional(odm.Compound(Header), description="The user specified header of the hit")
    incidents: list[Incident] = odm.List(
        odm.Compound(Incident), default=[], description="Fields describing an incident associated with this alert."
    )
    labels: Label = odm.Optional(
        odm.Compound(Label),
        default=DEFAULT_LABELS,
        description="List of labels relating to the hit",
    )
    votes: Votes = odm.Optional(
        odm.Compound(Votes),
        default=DEFAULT_VOTES,
        description="Votes relating to the hit",
    )
    dossier: list[Lead] = odm.List(
        odm.Compound(Lead),
        default=[],
        description="A list of leads forming the dossier associated with this hit",
        sync=False,
    )
