import functools
import json
import re
import typing
from hashlib import sha256
from typing import Any, Literal, cast, overload

from opentelemetry import trace
from prometheus_client import Counter

import howler.services.comms_service as comms_service
from howler.actions.promote import Escalation
from howler.common.exceptions import HowlerTypeError, HowlerValueError, NotFoundException, ResourceExists
from howler.common.loader import APP_NAME, datastore
from howler.common.logging import get_logger
from howler.datastore.collection import CREATE_TOKEN, ESCollection
from howler.datastore.operations import OdmHelper, OdmUpdateOperation
from howler.datastore.types import SearchResult
from howler.datastore.write_context import WriteCause, WriteContext
from howler.helper.hit import (
    AssessmentEscalationMap,
    assess_hit,
    assign_hit,
    check_ownership,
    demote_hit,
    promote_hit,
    unassign_hit,
    vote_hit,
)
from howler.helper.workflow import Transition, Workflow
from howler.odm.models.ecs.event import ECSEvent
from howler.odm.models.hit import Hit
from howler.odm.models.howler_data import HitStatusTransition, Status
from howler.odm.models.log import Log, LogOperationType
from howler.odm.models.notification import Notification
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import (
    aim_validation_service,
    analytic_service,
    annotation_deletion_service,
    annotation_projection_service,
    dossier_service,
    ingest_service,
    notification_service,
    overview_service,
    post_write_service,
    template_service,
)
from howler.utils.dict_utils import extra_keys, flatten
from howler.utils.uid import get_random_id

logger = get_logger(__file__)

tracer = trace.get_tracer(__name__)
odm_helper = OdmHelper(Hit)


@tracer.start_as_current_span(f"{__name__}.get_hit_workflow")
def get_hit_workflow() -> Workflow:
    """Get the workflow that is used for transitioning between howler statuses

    Returns:
        Workflow: The workflow used to manage hit status transitions
    """
    return Workflow(
        "howler.status",
        [
            Transition(
                {
                    # current user starts investigation
                    "source": Status.OPEN,
                    "transition": HitStatusTransition.ASSIGN_TO_ME,
                    "dest": Status.IN_PROGRESS,
                    "actions": [assign_hit],
                }
            ),
            Transition(
                {
                    # assign to other user and starts investigation
                    "source": Status.OPEN,
                    "transition": HitStatusTransition.ASSIGN_TO_OTHER,
                    "dest": Status.OPEN,
                    "actions": [assign_hit],
                }
            ),
            Transition(
                {
                    # assign to other user and starts investigation
                    "source": Status.OPEN,
                    "transition": HitStatusTransition.START,
                    "dest": Status.IN_PROGRESS,
                    "actions": [check_ownership],
                }
            ),
            Transition(
                {
                    # provides vote
                    "source": Status.OPEN,
                    "transition": HitStatusTransition.VOTE,
                    "dest": Status.OPEN,
                    "actions": [vote_hit],
                }
            ),
            Transition(
                {
                    # assign to another user
                    "source": Status.IN_PROGRESS,
                    "transition": HitStatusTransition.ASSIGN_TO_OTHER,
                    "dest": Status.IN_PROGRESS,
                    "actions": [assign_hit],
                }
            ),
            Transition(
                {
                    # removes assignment
                    "source": Status.IN_PROGRESS,
                    "transition": HitStatusTransition.RELEASE,
                    "dest": Status.OPEN,
                    "actions": [unassign_hit],
                }
            ),
            Transition(
                {
                    # user completes investigation
                    "source": [Status.OPEN, Status.IN_PROGRESS],
                    "transition": HitStatusTransition.ASSESS,
                    "dest": Status.RESOLVED,
                    "actions": [assess_hit, assign_hit],
                }
            ),
            Transition(
                {
                    # vote on in_progress hit
                    "source": Status.IN_PROGRESS,
                    "transition": HitStatusTransition.VOTE,
                    "dest": Status.IN_PROGRESS,
                    "actions": [vote_hit],
                }
            ),
            Transition(
                {
                    # removes assignment
                    "source": Status.OPEN,
                    "transition": HitStatusTransition.RELEASE,
                    "dest": Status.OPEN,
                    "actions": [unassign_hit],
                }
            ),
            Transition(
                {
                    # user pauses investigation
                    "source": Status.IN_PROGRESS,
                    "transition": HitStatusTransition.PAUSE,
                    "dest": Status.ON_HOLD,
                    "actions": [check_ownership],
                }
            ),
            Transition(
                {
                    # user restarts investigation after pausing it
                    "source": Status.ON_HOLD,
                    "transition": HitStatusTransition.RESUME,
                    "dest": Status.IN_PROGRESS,
                    "actions": [check_ownership],
                }
            ),
            Transition(
                {
                    # current user starts investigation
                    "transition": HitStatusTransition.ASSIGN_TO_ME,
                    "source": Status.IN_PROGRESS,
                    "dest": Status.IN_PROGRESS,
                    "actions": [assign_hit],
                }
            ),
            Transition(
                {
                    # user restarts investigation after pausing it
                    "source": Status.ON_HOLD,
                    "transition": HitStatusTransition.ASSIGN_TO_OTHER,
                    "dest": Status.IN_PROGRESS,
                    "actions": [assign_hit],
                }
            ),
            Transition(
                {
                    # user restarts investigation after pausing it
                    "transition": HitStatusTransition.VOTE,
                    "source": Status.ON_HOLD,
                    "dest": Status.ON_HOLD,
                    "actions": [vote_hit],
                }
            ),
            Transition(
                {
                    # Reopen a task after resolving it
                    "source": Status.RESOLVED,
                    "transition": HitStatusTransition.RE_EVALUATE,
                    "dest": Status.IN_PROGRESS,
                    "actions": [assess_hit, assign_hit],
                }
            ),
            Transition(
                {
                    # Reopen a task after resolving it
                    "source": Status.RESOLVED,
                    "transition": HitStatusTransition.VOTE,
                    "dest": Status.RESOLVED,
                    "actions": [vote_hit],
                }
            ),
            Transition(
                {
                    "source": None,
                    "transition": HitStatusTransition.PROMOTE,
                    "dest": None,
                    "actions": [promote_hit],
                }
            ),
            Transition(
                {
                    "source": None,
                    "transition": HitStatusTransition.DEMOTE,
                    "actions": [demote_hit],
                    "dest": None,
                }
            ),
        ],
    )


@tracer.start_as_current_span(f"{__name__}._modifies_prop")
def _modifies_prop(prop: str, operations: list[OdmUpdateOperation]) -> bool:
    """Check if the list of provided operations modifies the specified property

    Args:
        prop (str): The property to check for changes
        operations (list[OdmUpdateOperation]): The operations that will be performed

    Returns:
        bool: Is the property modified by these operations?
    """
    return any(op for op in operations if op.key == prop)


def convert_hit(  # noqa: C901
    data: dict[str, Any], unique: bool, user: User | None = None, ignore_extra_values: bool = False
) -> tuple[Hit, list[str]]:
    """Validate and convert a dictionary to a Hit ODM object.

    This function performs comprehensive validation on input data to ensure it can be
    safely converted to a Hit object. It handles hash generation, ID assignment,
    data normalization, and validation warnings. The function also checks for
    deprecated fields and enforces naming conventions for analytics and detections.

    Args:
        data: Dictionary containing hit data to validate and convert
        unique: Whether to enforce uniqueness by checking if the hit ID already exists
        ignore_extra_values: Whether to ignore invalid extra fields (True) or raise an exception (False)
        index: The index to validate against

    Returns:
        Tuple containing:
        - Hit: The validated and converted ODM object
        - list[str]: List of validation warnings (unused fields, deprecated fields, naming issues)

    Raises:
        HowlerValueError: If invalid parameters are provided or naming conventions are violated
        HowlerTypeError: If the data cannot be converted to a Hit ODM object
        ResourceExists: If unique=True and a hit with the generated ID already exists

    Note:
        - Automatically generates a hash based on analytic, detection, and raw data
        - Assigns a random ID if not provided
        - Normalizes data fields to ensure consistent storage format
        - Validates analytic and detection names against best practices (letters and spaces only)
    """
    data = flatten(data, odm=Hit)
    aim_validation_service.validate_aim_create(data)

    if "howler.hash" not in data:
        hash_contents = {
            "analytic": data.get("howler.analytic", "no_analytic"),
            "detection": data.get("howler.detection", "no_detection"),
            "raw_data": data.get("howler.data", {}),
        }

        data["howler.hash"] = sha256(
            json.dumps(hash_contents, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest()

    data["howler.id"] = get_random_id()

    if "howler.data" in data:
        parsed_data = []
        for entry in data["howler.data"]:
            if isinstance(entry, str):
                parsed_data.append(entry)
            else:
                parsed_data.append(json.dumps(entry))

        data["howler.data"] = parsed_data

    # TODO: This is a really strange double-validation check we should look to refactor
    try:
        odm = Hit(data, ignore_extra_values=ignore_extra_values)
    except TypeError as e:
        raise HowlerTypeError(str(e), cause=e) from e

    # Check for deprecated field and unused fields
    odm_flatten = odm.flat_fields(show_compound=True)
    unused_keys = extra_keys(Hit, data)

    if unused_keys and not ignore_extra_values:
        raise HowlerValueError(f"Hit was created with invalid parameters: {', '.join(unused_keys)}")
    deprecated_keys = set(key for key in odm_flatten.keys() & data.keys() if odm_flatten[key].deprecated)

    warnings = [f"{key} is not currently used by howler." for key in unused_keys]
    warnings.extend(
        [f"{key} is deprecated." for key in deprecated_keys],
    )

    if re.search(r"^([A-Za-z ])+$", odm.howler.analytic) is None:
        warnings.append(
            f"The value {odm.howler.analytic} does not match best practices for Howler analytic names. "
            "See howler's documentation for more information."
        )

    if odm.howler.detection and re.search(r"^([A-Za-z ])+$", odm.howler.detection) is None:
        warnings.append(
            f"The value {odm.howler.detection} does not match best practices for Howler detection names. "
            "See howler's documentation for more information."
        )

    if odm.howler.assessment:
        target_escalation = AssessmentEscalationMap[odm.howler.assessment]
        if odm.howler.escalation != target_escalation:
            warnings.append(
                f"Hits with assessment {odm.howler.assessment} must also have escalation set to {target_escalation}."
            )
            odm.howler.escalation = str(target_escalation)

    if odm.howler.escalation in [Escalation.MISS, Escalation.EVIDENCE] and odm.howler.status != Status.RESOLVED:
        warnings.append("Hits with escalation miss or evidence must also have their status set to resolved.")
        odm.howler.status = Status.RESOLVED.value

    if odm.event:
        odm.event.id = odm.howler.id
        if not odm.event.created:
            odm.event.created = "NOW"
    else:
        odm.event = ECSEvent({"created": "NOW", "id": odm.howler.id})

    if user and not is_classification_accessible(user, odm.classification):
        raise HowlerValueError(f"User {user.uname} cannot create hits at classification {odm.classification}")

    if unique and exists(odm.howler.id):
        raise ResourceExists(f"Resource with id {odm.howler.id} already exists")

    return odm, warnings


@tracer.start_as_current_span(f"{__name__}.exists")
def exists(id: str) -> bool:
    """Check if a hit exists in the datastore.

    Args:
        id: The unique identifier of the hit to check

    Returns:
        bool: True if the hit exists, otherwise False
    """
    return datastore().hit.exists(id)


@overload
def get_hit(id: str, as_odm: Literal[True], version: Literal[True], user: User | None = None) -> tuple[Hit | None, str]:
    pass


@overload
def get_hit(id: str, as_odm: Literal[True], version: Literal[False] = False, user: User | None = None) -> Hit | None:
    pass


@overload
def get_hit(
    id: str, as_odm: Literal[False], version: Literal[True], user: User | None = None
) -> tuple[dict[str, Any] | None, str]:
    pass


@overload
def get_hit(
    id: str, as_odm: Literal[False] = False, version: Literal[False] = False, user: User | None = None
) -> dict[str, Any] | None:
    pass


@tracer.start_as_current_span(f"{__name__}.get_hit")
def get_hit(id: str, as_odm=False, version=False, user: User | None = None):
    """Retrieve a hit from the datastore.

    Args:
        id: The unique identifier of the hit to retrieve
        as_odm: Whether to return the hit as an ODM object (True) or dictionary (False)
        version: Whether to include version information in the response

    Returns:
        Hit object (if as_odm=True) or dictionary representation of the hit.
        Returns None if the hit doesn't exist.
    """
    hit_version: str | None = None
    obj: Hit | dict[str, Any] | None = None

    hit = datastore().hit.get(key=id, as_obj=as_odm, version=version)
    if user is None:
        return hit

    if version:
        obj, hit_version = cast(tuple[dict[str, Any] | Hit | None, str], hit)
    else:
        obj = cast(Hit | dict[str, Any] | None, hit)

    classification: str | None = None
    if as_odm and obj:
        classification = cast(Hit, obj).classification
    elif obj:
        classification = cast(dict[str, str], obj).get("classification")

    if obj is not None and not is_classification_accessible(user, classification):
        obj = None
        hit_version = CREATE_TOKEN

    if version:
        return obj, hit_version

    return obj


CREATED_HITS = Counter(
    f"{APP_NAME.replace('-', '_')}_created_hits_total",
    "The number of created hits",
    ["analytic"],
)


@tracer.start_as_current_span(f"{__name__}.create_hit")
def create_hit(
    id: str,
    hit: Hit,
    user: User | None = None,
    skip_exists: bool = False,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    defer_post_write: bool = False,
) -> tuple[str, list[str]]:
    """Create a new hit in the database.

    This function saves a hit to the datastore, optionally adding a creation log entry
    and updating metrics. It will prevent overwriting existing hits unless explicitly allowed.

    Args:
        id: The unique identifier for the hit
        hit: The Hit ODM object to save
        user: Optional acting user for logging and post-write processing
        skip_exists: Whether to check for an existing record
        refresh: Datastore refresh strategy. Defaults to "wait_for" for non-deferred creates with a user.
        defer_post_write: Skip the post-write hook entirely, for callers that run it themselves later (for example
            after durable bookkeeping). Callers that only need the hook to run after other writes should use
            ``post_write_service.deferred`` instead.

    Returns:
        Tuple of the saved hit's version token and post-write warnings.

    Raises:
        ResourceExists: If a hit with the same ID already exists and overwrite=False
    """
    if not skip_exists and exists(id):
        raise ResourceExists(f"Hit {id} already exists in datastore")

    if user is not None:
        hit.howler.log = [Log({"timestamp": "NOW", "explanation": "Created hit", "user": user.uname})]

    if refresh is None and user is not None and not defer_post_write:
        refresh = "wait_for"
    CREATED_HITS.labels(hit.howler.analytic).inc()
    result = datastore().hit.save(id, hit, refresh=refresh)
    if defer_post_write:
        return result, []
    write_context = WriteContext(cause="create", user=user, records=(hit,), refresh=refresh)
    warnings = post_write_service.record_written({"type": "hit", "id": id}, write_context)
    return result, warnings


@tracer.start_as_current_span(f"{__name__}.create_hits")
def create_hits(
    hits: list[Hit],
    user: User | None = None,
    overwrite: bool = False,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> list[Hit]:
    """Bulk create multiple hits in the database.

    Similar to create_hit for batch.
    Will raise and abort the entire batch if any hit already exists and overwrite=False.
    Post-write warnings are reported through the enclosing ``post_write_service.deferred`` scope.

    Args:
        hits: Hit records to create.
        user: Optional acting user for logging and post-write processing.
        overwrite: Whether existing hits may be replaced.
        refresh: Datastore refresh strategy. Defaults to "wait_for" for creates with a user.

    Returns:
        The hits that were actually written, in the order they were supplied.
    """
    if refresh is None and user is not None:
        refresh = "wait_for"

    def _prepare_hit(hit: Hit) -> None:
        if user is not None:
            hit.howler.log = [Log({"timestamp": "NOW", "explanation": "Created hit", "user": user.uname})]
        CREATED_HITS.labels(hit.howler.analytic).inc()

    return ingest_service.bulk_create_records(
        "hit",
        hits,
        collection=datastore().hit,
        user=user,
        overwrite=overwrite,
        refresh=refresh,
        on_prepare=_prepare_hit,
    )


@tracer.start_as_current_span(f"{__name__}.update_hit")
def update_hit(
    hit_id: str,
    operations: list[OdmUpdateOperation],
    user: User | None = None,
    version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    cause: WriteCause = "update",
    allow_tier_override: bool = False,
):
    """Update one or more properties of a hit in the database.

    This function applies a list of update operations to modify hit properties.
    Note that hit status cannot be modified through this function - use transition_hit instead.

    Args:
        hit_id: The unique identifier of the hit to update
        operations: List of ODM update operations to apply
        user: Optional acting user for logging and post-write processing
        version: Optional version string for optimistic locking.
        refresh: Optional datastore refresh strategy ("true", "false", "wait_for").
        cause: Write cause passed to post-write processing (defaults to "update").
        allow_tier_override: Whether this update endpoint may change the manual AIM tier override.

    Returns:
        Tuple of (updated_hit_data, new_version). The hit is None if it was deleted before it could be read back.

    Raises:
        HowlerValueError: If attempting to modify hit status through this function
        NotFoundException: If the hit does not exist
    """
    # Status of a hit should only be updated through the transition function
    if _modifies_prop("howler.status", operations):
        raise HowlerValueError(
            "Status of a Hit cannot be modified like other properties. Please use a transition to do so."
        )

    return _update_hit(
        hit_id,
        operations,
        user=user,
        version=version,
        refresh=refresh,
        cause=cause,
        allow_tier_override=allow_tier_override,
    )


@tracer.start_as_current_span(f"{__name__}.overwrite_hits")
def overwrite_hits(
    hits: list[Hit], user: User | None = None, refresh: Literal["true", "false", "wait_for"] | None = None
) -> tuple[bool, list[str]]:
    """Bulk save multiple hits to the datastore.

    Similar to save_hit for batch without versioning. Will overwrite existing hits with the same ID.
    """
    storage = datastore()
    bulk_plan = storage.hit.get_bulk_plan()
    targets = storage.hit.get_overwrite_targets([hit.howler.id for hit in hits])

    for hit in hits:
        bulk_plan.add_index_operation(hit.howler.id, hit, index=targets.get(hit.howler.id))

    write_context = WriteContext(cause="update", user=user, records=tuple(hits), refresh=refresh)
    result = post_write_service.bulk_write("hit", storage.hit, bulk_plan, write_context)
    return result.success, result.warnings


@typing.no_type_check
@tracer.start_as_current_span(f"{__name__}.save_hit")
def save_hit(
    hit: Hit,
    version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    user: User | None = None,
) -> tuple[Hit, str]:
    """Save a hit to the datastore and emit an event notification.

    This function persists a hit object to the database and emits an event
    to notify other systems of the change.

    Args:
        hit: The Hit ODM object to save
        version: Optional version string for optimistic locking
        refresh: Optional refresh parameter for the datastore
        user: Optional acting user for post-write processing

    Returns:
        Tuple of (hit_data_dict, version_string)
    """
    datastore().hit.save(hit.howler.id, hit, version=version, refresh=refresh)
    post_write_service.record_written(
        {"type": "hit", "id": hit.howler.id},
        WriteContext(cause="update", user=user, records=(hit,), refresh=refresh),
    )
    data, _version = datastore().hit.get(hit.howler.id, as_obj=False, version=True)
    comms_service.emit("hits", {"hit": data, "version": _version})

    return data, _version


def _record_updated(
    hit_id: str,
    update_result: tuple[bool, str] | bool,
    context: WriteContext,
) -> None:
    """Call the post-write hook if a partial update changed the hit."""
    if isinstance(update_result, tuple) and update_result[0]:
        post_write_service.record_written({"type": "hit", "id": hit_id}, context)


def _notify_hit_assignee(
    hit: Hit,
    operations: list[OdmUpdateOperation],
    update_result: tuple[bool, str] | bool,
    user: User | None,
    automated: bool,
) -> None:
    """Notify the assignee of a saved hit if the operations changed it, comparing against the pre-update hit."""
    assignments = [
        operation.value
        for operation in operations
        if operation and operation.key == "howler.assignment" and operation.operation == ESCollection.UPDATE_SET
    ]
    if not assignments or not (isinstance(update_result, tuple) and update_result[0]):
        return

    assignee = assignments[-1]
    sender = user.uname if user and not automated else None
    if not assignee or assignee in ("unassigned", hit.howler.assignment, sender):
        return

    resource_name = hit.howler.analytic or hit.howler.id
    message = (
        f"{sender} assigned hit {resource_name} to you." if sender else f"{resource_name} has been assigned to you."
    )

    try:
        notification_service.create_notification(
            Notification(
                {
                    "recipient": assignee,
                    "sender": sender,
                    "resource_type": "hit",
                    "resource_id": hit.howler.id,
                    "resource_name": resource_name,
                    "message": message,
                    "url_path": f"/hits/{hit.howler.id}",
                }
            )
        )
    except Exception:
        logger.exception("Unable to notify %s of assignment to hit %s", assignee, hit.howler.id)


@tracer.start_as_current_span(f"{__name__}._update_hit")
def _update_hit(  # noqa: C901
    hit_id: str,
    operations: list[OdmUpdateOperation],
    user: User | None = None,
    version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    cause: WriteCause = "update",
    automated: bool = False,
    allow_tier_override: bool = False,
) -> tuple[Hit | None, str | None]:
    """Internal function to update a hit with proper logging and event emission.

    This function applies update operations to a hit, automatically adding worklog entries
    for non-silent operations and emitting events to notify other systems of changes.

    Args:
        hit_id: The unique identifier of the hit to update
        operations: List of ODM update operations to apply
        user: Optional acting user for logging and post-write processing
        version: Optional version string for optimistic locking
        refresh: Optional refresh parameter for the datastore
        cause: Write cause passed to post-write processing (defaults to "update")
        automated: Whether this assignment came from a trigger-fired action.

    Returns:
        Tuple of (updated_hit_data, new_version). The hit is None if it was deleted before it could be read back.

    Raises:
        NotFoundException: If the hit does not exist
    """
    final_operations = []

    if version is None:
        current_hit, version = datastore().hit.get(hit_id, as_obj=True, version=True)
    else:
        current_hit = get_hit(hit_id, as_odm=True)

    if current_hit is None:
        raise NotFoundException(f"Hit {hit_id} does not exist")

    operations = aim_validation_service.prepare_aim_update_operations(
        operations, current_hit.as_primitives(), allow_tier_override=allow_tier_override
    )

    for operation in operations:
        if not operation:
            continue

        try:
            is_list = current_hit.flat_fields(show_compound=True)[operation.key].multivalued
            try:
                previous_value = current_hit[operation.key]
            except (TypeError, KeyError):
                previous_value = None
        except KeyError:
            key = next(key for key in current_hit.flat_fields().keys() if key.startswith(operation.key))
            is_list = current_hit.flat_fields()[key].multivalued
            previous_value = "list"

        if is_list:
            operation_type = (
                LogOperationType.APPENDED
                if operation.operation
                in (
                    ESCollection.UPDATE_APPEND,
                    ESCollection.UPDATE_APPEND_IF_MISSING,
                )
                else LogOperationType.REMOVED
            )
        else:
            operation_type = LogOperationType.SET

        logger.debug("%s - %s - %s -> %s", hit_id, operation.key, previous_value, operation.value)
        final_operations.append(operation)

        if not operation.silent:
            final_operations.append(
                OdmUpdateOperation(
                    ESCollection.UPDATE_APPEND,
                    "howler.log",
                    {
                        "timestamp": "NOW",
                        "previous_version": version,
                        "key": operation.key,
                        "explanation": operation.explanation,
                        "new_value": operation.value or "None",
                        "previous_value": previous_value or "None",
                        "type": operation_type,
                        "user": user.uname if user else "Unknown",
                    },
                )
            )

    if (
        refresh is None
        and user is not None
        and not post_write_service.is_deferred()  # a deferring caller establishes visibility itself
        and cause in ("add_label", "remove_label", "promote", "demote")
    ):
        refresh = "wait_for"
    update_result = datastore().hit.update(hit_id, final_operations, version, refresh=refresh)
    _notify_hit_assignee(current_hit, operations, update_result, user, automated)

    hook_context = WriteContext(cause=cause, user=user, refresh=refresh)
    _record_updated(hit_id, update_result, hook_context)
    # Need to fetch the new data of the hit for the comms_service
    data, _version = datastore().hit.get(hit_id, as_obj=True, version=True) or (None, None)
    if data and _version:
        comms_service.emit("hits", {"hit": data.as_primitives(), "version": _version})

    return data, _version


@tracer.start_as_current_span(f"{__name__}.get_transitions")
def get_transitions(status: Status) -> list[str]:
    """Get a list of the valid transitions beginning from the specified status

    Args:
        status (HitStatus): The status we want to transition from

    Returns:
        list[str]: A list of valid transitions to execute
    """
    return get_hit_workflow().get_transitions(status)


def transition_hit(
    id: str,
    transition: HitStatusTransition,
    user: User,
    version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    automated: bool = False,
    **kwargs: Any,
) -> tuple[Hit | None, str | None]:
    """Transition a hit from one status to another while updating related properties.

    For certain transitions (PROMOTE, DEMOTE, ASSESS, RE_EVALUATE), it also executes bulk actions and emits events.

    Args:
        id: The id of the hit to transition
        transition: The transition to execute (e.g., ASSIGN_TO_ME, ASSESS, PROMOTE)
        user: The user running the transition
        version: Optional version to validate against. The transition will not run if the version doesn't match.
        automated: Whether the transition was started by a trigger-fired action.
        **kwargs: Additional arguments including potential 'hit' object and 'assessment' value

    Returns:
        A tuple containing the updated hit and the optimistic-lock version token after the transition.

    Raises:
        NotFoundException: If the hit does not exist
    """
    # Get the primary hit (either provided in kwargs or fetch from database)
    hit: dict[str, Any] | None = cast(dict[str, Any] | None, kwargs.pop("hit", None)) or get_hit(id, as_odm=False)

    if not hit:
        raise NotFoundException("Hit does not exist")

    workflow: Workflow = get_hit_workflow()

    # Log hit that will be transitioned
    logger.debug("Transitioning hit %s with transition %s", hit["howler"]["id"], transition)

    # Process each hit (primary + children) with the workflow transition
    hit_status = hit["howler"]["status"]
    hit_id = hit["howler"]["id"]

    # Apply the workflow transition to get required updates
    updates = workflow.transition(hit_status, transition, user=user, hit=hit, **kwargs)
    new_version = version

    # Execute bulk actions for transitions that require them
    # These transitions need additional processing beyond the workflow
    transitions_requiring_bulk_actions = [
        HitStatusTransition.PROMOTE,
        HitStatusTransition.DEMOTE,
        HitStatusTransition.ASSESS,
        HitStatusTransition.RE_EVALUATE,
    ]

    trigger: Literal["promote", "demote"] | None = None
    if transition in transitions_requiring_bulk_actions:
        # Determine the trigger action (promote/demote) based on transition type
        if transition == HitStatusTransition.ASSESS:
            # For assessments, determine promotion/demotion based on escalation level
            new_escalation = AssessmentEscalationMap[kwargs["assessment"]]  # pyright: ignore[reportInvalidTypeArguments]
            trigger = "promote" if new_escalation == Escalation.EVIDENCE else "demote"
        elif transition == HitStatusTransition.RE_EVALUATE:
            # Re-evaluation always promotes the hit
            trigger = "promote"
        else:
            # For direct PROMOTE/DEMOTE transitions, use the transition name
            trigger = cast(Literal["promote", "demote"], transition)

    # The post-write hook for promote/demote must only run once the write is search-visible, so it is deferred to
    # the end of the scope and discarded if anything in it fails. It runs even if the workflow produced no updates.
    updated_hit: Hit | None = None
    with post_write_service.deferred(flush_on_error=False) as pending:
        if updates:
            updated_hit, new_version = _update_hit(
                hit_id,
                updates,
                user=user,
                version=version,
                refresh=refresh,
                cause=trigger or "update",
                automated=automated,
            )

        if trigger is not None:
            post_write_service.record_written(
                {"type": "hit", "id": hit_id}, WriteContext(cause=trigger, user=user, refresh=refresh)
            )
            # The update may have landed in a historical ILM index, which commit() would not refresh
            datastore().hit.refresh_all()
            pending.mark_search_visible()

    if trigger is not None:
        updated_hit, new_version = datastore().hit.get(hit_id, as_obj=True, version=True)
        comms_service.emit(
            "hits", {"hit": updated_hit.as_primitives() if updated_hit else None, "version": new_version}
        )
    else:
        logger.debug("Transition %s does not require executing bulk actions", transition)

    return updated_hit, new_version


DELETED_HITS = Counter(f"{APP_NAME.replace('-', '_')}_deleted_hits_total", "The number of deleted hits")


@tracer.start_as_current_span(f"{__name__}.delete_hits")
def delete_hits(hit_ids: set[str], refresh: Literal["true", "false", "wait_for"] | None = None) -> bool:
    """Delete a set of hits from the database

    Args:
        hit_ids (set[str]): The IDs of the hits to delete
        refresh (str | None): Whether to refresh the datastore before returning.

    Returns:
        bool: Was the deletion successful?
    """
    ds = datastore()

    success = True
    operations: list[OdmUpdateOperation] = []

    with annotation_deletion_service.cleanup_deleted_targets("hit", refresh=refresh, ds=ds) as deleted_ids:
        for hit_id in hit_ids:
            deleted = bool(cast("Any", ds.hit.delete)(hit_id, refresh=refresh))
            success = deleted and success
            if deleted:
                deleted_ids.append(hit_id)
            operations.append(odm_helper.list_remove("howler.related", hit_id, silent=True))

        ds.hit.update_by_query(f"howler.related:({' OR '.join(hit_ids)})", operations, refresh=refresh)

    return success


@overload
def search(
    query: str,
    as_obj: Literal[True],
    offset: int = 0,
    rows: int | None = None,
    sort: Any | None = None,
    fl: str | None = None,
    timeout: int | None = None,
    deep_paging_id: str | None = None,
    track_total_hits: bool = False,
    filters: list[str] | None = None,
) -> SearchResult[Hit]: ...


@overload
def search(
    query: str,
    as_obj: Literal[False],
    offset: int = 0,
    rows: int | None = None,
    sort: Any | None = None,
    fl: str | None = None,
    timeout: int | None = None,
    deep_paging_id: str | None = None,
    track_total_hits: bool = False,
    filters: list[str] | None = None,
) -> SearchResult[dict[str, Any]]: ...


@tracer.start_as_current_span(f"{__name__}.search")
def search(
    query,
    as_obj=True,
    offset=0,
    rows=None,
    sort=None,
    fl=None,
    timeout=None,
    deep_paging_id=None,
    track_total_hits=False,
    filters=None,
):
    """Search for hits in the datastore using a query.

    This function provides a flexible search interface for finding hits based on
    various criteria. It supports pagination, sorting, field limiting, and other
    advanced search features.

    Args:
        query: The search query string (supports Lucene syntax)
        offset: Number of results to skip (for pagination)
        rows: Maximum number of results to return
        sort: Sort criteria for the results
        fl: Field list - which fields to include in results
        timeout: Query timeout duration
        deep_paging_id: Identifier for deep pagination
        track_total_hits: Whether to track the total hit count
        as_obj: Whether to return results as ODM objects (True) or dictionaries (False)

    Returns:
        HitSearchResult containing the matching hits and metadata
    """
    return datastore().hit.search(
        query=query,
        offset=offset,
        rows=rows,
        sort=sort,
        fl=fl,
        timeout=timeout,
        deep_paging_id=deep_paging_id,
        track_total_hits=track_total_hits,
        filters=filters,
        as_obj=as_obj,
    )


TYPE_PRIORITY = {"personal": 2, "readonly": 1, "global": 0, None: 0}


def __compare_metadata(object_a: dict[str, Any], object_b: dict[str, Any]) -> int:
    # Sort priority:
    # 1. personal > readonly > global
    # 2. detection > !detection

    if object_a.get("type", None) != object_b.get("type", None):
        return TYPE_PRIORITY[object_b.get("type", None)] - TYPE_PRIORITY[object_a.get("type", None)]

    if object_a.get("detection", None) and not object_b.get("detection", None):
        return -1

    if not object_a.get("detection", None) and object_b.get("detection", None):
        return 1

    return 0


def __match_metadata(candidates: list[dict[str, Any]], hit: dict[str, Any]) -> dict[str, Any] | None:
    matching_candidates: list[dict[str, Any]] = []

    for candidate in candidates:
        if candidate["analytic"].lower() != hit["howler"]["analytic"].lower():
            continue

        if not candidate.get("detection", None):
            matching_candidates.append(candidate)
            continue

        if not hit["howler"].get("detection", None):
            continue

        if hit["howler"]["detection"].lower() != candidate["detection"].lower():
            continue

        matching_candidates.append(candidate)

    if len(matching_candidates) < 1:
        return None

    return sorted(matching_candidates, key=functools.cmp_to_key(__compare_metadata))[0]


def augment_metadata(  # noqa: C901
    data: list[dict[str, Any]] | dict[str, Any] | None,
    metadata: list[str],
    user: User,
    fl: str | None = None,
    target_types: set[str] | None = None,
):
    """Augment hit search results with additional metadata.

    This function enriches hit and event data with requested metadata, including
    annotations, templates, overviews, and matching dossiers. The metadata is added
    as special fields prefixed with double underscores (e.g., __annotations).

    Args:
        data: Hit data - either a single hit dictionary or list of hit dictionaries
        metadata: Metadata types to include (for example, 'annotations', 'template', 'overview', 'dossiers')
        user: User context for determining accessible templates and other user-specific data
        fl: Optional field projection for embedded annotations.
        target_types: Target record types represented by the result data.

    Note:
        This function modifies the input data in-place, adding metadata fields.
        Templates are filtered based on user permissions (global or owned by user).
    """
    if isinstance(data, list):
        hits = data
    elif data is not None:
        hits = [data]
    else:
        hits = []

    if "annotations" in metadata:
        annotation_types = target_types or {"hit"}
        default_target_type = next(iter(annotation_types)) if len(annotation_types) == 1 else "hit"
        targets: list[tuple[Literal["hit", "event"], str]] = []
        for record in hits:
            target_type = record.get("__index", default_target_type)
            target_id = record.get("howler", {}).get("id") or record.get("id")
            if target_type in annotation_types and isinstance(target_id, str):
                targets.append((cast(Literal["hit", "event"], target_type), target_id))

        annotations = annotation_projection_service.annotations_by_target(targets, user=user, fl=fl)
        for record in hits:
            target_type = record.get("__index", default_target_type)
            target_id = record.get("howler", {}).get("id") or record.get("id")
            if target_type in annotation_types and isinstance(target_id, str):
                record["__annotations"] = annotations.get((cast(Literal["hit", "event"], target_type), target_id), [])

    hits = [hit for hit in hits if hit.get("__index", "hit") == "hit"]

    if len(hits) < 1:
        return

    logger.debug("Augmenting %s hits with %s", len(hits), ",".join(metadata))

    if "template" in metadata:
        template_candidates = template_service.get_matching_templates(hits, as_odm=False, uname=user.uname)

        logger.debug("\tRetrieved %s matching templates", len(template_candidates))

        for hit in hits:
            hit["__template"] = __match_metadata(template_candidates, hit)

    if "overview" in metadata:
        overview_candidates = overview_service.get_matching_overviews(hits, as_odm=False)

        logger.debug("\tRetrieved %s matching overviews", len(overview_candidates))

        for hit in hits:
            hit["__overview"] = __match_metadata(overview_candidates, hit)

    if "analytic" in metadata:
        matched_analytics = analytic_service.get_matching_analytics(hits)
        logger.debug("\tRetrieved %s matching analytics", len(matched_analytics))

        for hit in hits:
            matched_analytic = next(
                (
                    analytic
                    for analytic in matched_analytics
                    if analytic.name.lower() == hit["howler"]["analytic"].lower()
                ),
                None,
            )

            hit["__analytic"] = matched_analytic.as_primitives() if matched_analytic else None

    if "dossiers" in metadata:
        dossiers: list[dict[str, Any]] = datastore().dossier.search(
            f"type:global OR owner:{user.uname}",
            as_obj=False,
            # TODO: Eventually implement caching here
            rows=1000,
        )["items"]

        matched_dossiers = dossier_service.get_matching_dossiers(hits, dossiers, username=user.uname)
        for hit, hit_dossiers in zip(hits, matched_dossiers):
            hit["__dossiers"] = hit_dossiers


def filter_accessible_hits(user: User, hit_ids: list[str]) -> list[str]:
    """Drop hit ids that are missing or inaccessible to the given user.

    Used by the deprecated bundle endpoints, where inaccessible children are
    silently dropped, mirroring the handling of nonexistent hits.
    """
    if not hit_ids:
        return []

    unique_ids = list(dict.fromkeys(hit_ids))
    hits_by_id: dict[str, Hit] = datastore().hit.multiget(
        unique_ids, as_dictionary=True, as_obj=True, error_on_missing=False
    )
    return [
        hit_id
        for hit_id in hit_ids
        if (hit := hits_by_id.get(hit_id)) is not None and is_classification_accessible(user, hit.classification)
    ]
