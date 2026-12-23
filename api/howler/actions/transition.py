import inspect
from typing import Annotated, Any, cast

from pydantic import model_validator

from howler.actions import check_hit_limit
from howler.actions.models import (
    ActionArguments,
    ActionDescription,
    ActionSpecification,
    ActionStep,
    EmptyToNone,
    StepValidationRule,
    one_of,
)
from howler.common.exceptions import InvalidDataException, NotFoundException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.datastore.exceptions import VersionConflictException
from howler.helper.workflow import Workflow, WorkflowException
from howler.odm.models.action import VALID_TRIGGERS
from howler.odm.models.howler_data import (
    Assessment,
    Escalation,
    HitStatusTransition,
    Status,
    Vote,
)
from howler.odm.models.user import User
from howler.services import comms_service, hit_service
from howler.utils.list_utils import flatten_list

OPERATION_ID = "transition"
MAX_HITS_BASIC = 10
MAX_HITS_ADVANCED = 1000
MAX_VERSION_CONFLICT_ATTEMPTS = 3
SKIP_CENTRAL_LIMIT = True  # This operation transforms the query, handles limit check locally

log = get_logger(__file__)

TRANSITION_ESCALATIONS = [Escalation.HIT.value, Escalation.ALERT.value]
DEFAULT_TRANSITION_ESCALATIONS: dict[str, str] = {
    HitStatusTransition.PROMOTE.value: Escalation.ALERT.value,
    HitStatusTransition.DEMOTE.value: Escalation.HIT.value,
}

# Arguments the workflow actions need for a given transition
REQUIRED_TRANSITION_ARGUMENTS: dict[str, list[str]] = {
    HitStatusTransition.ASSESS.value: ["assessment"],
    HitStatusTransition.ASSIGN_TO_OTHER.value: ["assignee"],
    HitStatusTransition.VOTE.value: ["vote", "email"],
}


class TransitionArguments(ActionArguments):
    """Arguments of the transition operation."""

    status: Annotated[str, one_of("status", Status.list)]
    transition: Annotated[str, one_of("transition", HitStatusTransition.list)]
    escalation: Annotated[str | None, EmptyToNone, one_of("escalation", TRANSITION_ESCALATIONS)] = None
    assessment: Annotated[str | None, EmptyToNone, one_of("assessment", Assessment.list)] = None
    rationale: Annotated[str | None, EmptyToNone] = None
    assignee: Annotated[str | None, EmptyToNone] = None
    vote: Annotated[str | None, EmptyToNone, one_of("vote", Vote.list)] = None
    email: Annotated[str | None, EmptyToNone] = None

    @model_validator(mode="after")
    def _validate_transition_arguments(self) -> "TransitionArguments":
        allowed_transitions = sorted(map(str, hit_service.get_transitions(cast(Status, self.status))))
        if self.transition not in allowed_transitions:
            raise ValueError(
                f"The transition '{self.transition}' is not valid for status '{self.status}'."
                f" Must be one of: {', '.join(allowed_transitions)}."
            )

        required = REQUIRED_TRANSITION_ARGUMENTS.get(self.transition, [])
        if missing := [name for name in required if not getattr(self, name)]:
            raise ValueError(f"The transition {self.transition} requires: {', '.join(missing)}.")

        if self.escalation is None and self.transition in DEFAULT_TRANSITION_ESCALATIONS:
            self.escalation = DEFAULT_TRANSITION_ESCALATIONS[self.transition]

        return self


def _transition_failure_report(hit_id: str, error: Exception) -> dict[str, str]:
    if isinstance(error, VersionConflictException):
        return {
            "query": f"howler.id:{hit_id}",
            "outcome": "error",
            "title": "Version Conflict",
            "message": "The hit was modified while this transition was running.",
        }

    return {
        "query": f"howler.id:{hit_id}",
        "outcome": "error",
        "title": "An error occurred while processing.",
        "message": str(error),
    }


def _transition_hit_with_retry(
    hit_id: str, transition: HitStatusTransition, user: User, automated: bool = False, **kwargs: Any
) -> None:
    for attempt in range(MAX_VERSION_CONFLICT_ATTEMPTS):
        try:
            hit_service.transition_hit(hit_id, transition, user, automated=automated, **kwargs)
            return
        except VersionConflictException:
            if attempt == MAX_VERSION_CONFLICT_ATTEMPTS - 1:
                raise


def __parse_workflow_actions(workflow: Workflow) -> dict[str, set[str]]:
    """Take in a workflow, and parse the steps and transitions of that workflow into a format understood by the UI"""
    parsed_args: dict[str, set[str]] = {}

    for wf in workflow.transitions.values():
        if wf["transition"] in [
            HitStatusTransition.RE_EVALUATE,
            HitStatusTransition.PROMOTE,
            HitStatusTransition.DEMOTE,
        ]:
            continue

        wf_args = flatten_list(
            [
                [var for var in inspect.getfullargspec(m)[0] if var not in ["kwargs", "hit", "user", "transition"]]
                for m in wf["actions"]
            ]
        )

        for key in wf_args:
            entry = f"transition:{str(wf['transition'])}"

            if key in parsed_args:
                parsed_args[key].add(entry)
            else:
                parsed_args[key] = {entry}

    return parsed_args


def execute(
    query: str,
    status: str,
    transition: str,
    user: User,
    request_id: str | None = None,
    automated: bool = False,
    **kwargs: Any,
):
    """Attempt to excute a transition on a hit.

    The hit must be in the specified status in order for the action to execute - otherwise, the automation will filter
    out those options.

    Args:
        query: The query on which to apply the transition.
        status: The status from which to transition.
        transition: The transition to attempt to execute.
        user: The user executing the transition.
        request_id: The ID of this automation run for websocket progress updates.
        automated: Whether the transition was started by a trigger-fired action.
        **kwargs: Arguments required by the selected transition.
    """
    # Build effective query with status filter
    effective_query = f"({query}) AND howler.status:{status}"

    # Check hit limit against the effective query (not raw query)
    limit_error = check_hit_limit(effective_query, user, MAX_HITS_BASIC, MAX_HITS_ADVANCED)
    if limit_error:
        return [limit_error]

    is_advanced = "automation_advanced" in user.type or "actionrunner_advanced" in user.type or "admin" in user.type
    rows = MAX_HITS_ADVANCED if is_advanced else MAX_HITS_BASIC
    hits = datastore().hit.search(effective_query, rows=rows, fl="howler.id")

    ids = [hit.howler.id for hit in hits["items"]]

    if len(ids) < 1:
        return [
            {
                "query": query,
                "outcome": "skipped",
                "title": "No matching hits",
                "message": "No hits matched this query, so the automation skipped.",
            }
        ]

    report = []

    if rows < hits["total"]:
        report.append(
            {
                "query": query,
                "outcome": "skipped",
                "title": "Too Many Hits",
                "message": f"A maximum of {rows} hits can be processed at once, but {hits['total']} matched the query.",
            }
        )

    num_skipped = datastore().hit.search(f"({query}) AND -howler.status:{status}", rows=1)["total"]

    if num_skipped > 0:
        report.append(
            {
                "query": f"({query}) AND -howler.status:{status}",
                "outcome": "skipped",
                "title": f"Skipped {num_skipped} hits",
                "message": f"These hits did not have the correct status ({status}), and were skipped.",
            }
        )

    success_ids = set()
    total_processed = 0
    for hit_id in ids:
        try:
            _transition_hit_with_retry(
                hit_id,
                cast(HitStatusTransition, HitStatusTransition[transition]),
                user,
                automated=automated,
                **kwargs,
            )
            success_ids.add(hit_id)
        except (InvalidDataException, NotFoundException, VersionConflictException, WorkflowException) as e:
            report.append(_transition_failure_report(hit_id, e))

        total_processed += 1
        if total_processed % 10 == 0:
            log.debug("Transition executed on %s hits", total_processed)
            if request_id is not None:
                comms_service.emit(
                    "automation",
                    {
                        "request_id": request_id,
                        "processed": total_processed,
                        "total": len(ids),
                    },
                )

    log.info(
        "Transition %s processed on %s hits (%s successful)",
        transition,
        len(ids),
        len(success_ids),
    )

    if len(success_ids) > 0:
        report.append(
            {
                "query": f"howler.id:({' OR '.join(success_ids)})",
                "outcome": "success",
                "title": "Transition Executed Successfully",
                "message": f"The transition {transition} successfully executed on {len(success_ids)} hits.",
            }
        )

    datastore().hit.commit()

    return report


def specification() -> ActionSpecification:
    """Specify various properties of the action, such as title, descriptions, permissions and input steps."""
    workflow_args = __parse_workflow_actions(hit_service.get_hit_workflow())

    return ActionSpecification(
        id=OPERATION_ID,
        title="Transition",
        priority=9,
        i18n_key="operations.transition",
        description=ActionDescription(short="Transition a hit", long=execute.__doc__),
        roles=["automation_basic", "actionrunner_basic"],
        steps=[
            ActionStep(
                args={"status": []},
                options={"status": Status.list()},
                validation={"error": StepValidationRule(query="-howler.status:$status")},
            ),
            ActionStep(
                args={"transition": []},
                options={
                    "transition": {
                        f"status:{status}": sorted(map(str, hit_service.get_transitions(status)))
                        for status in Status.list()
                    },
                },
            ),
            ActionStep(
                args={
                    **{name: sorted(conditions) for name, conditions in workflow_args.items()},
                    "escalation": ["transition:promote", "transition:demote"],
                },
                options={
                    "vote": Vote.list(),
                    "assessment": Assessment.list(),
                    "escalation": TRANSITION_ESCALATIONS,
                },
            ),
        ],
        triggers=[trigger for trigger in VALID_TRIGGERS if trigger != "create"],
        arguments=TransitionArguments,
    )
