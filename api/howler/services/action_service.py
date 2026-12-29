from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal, overload

from cryptography.exceptions import InvalidTag
from flask import Response
from pydantic import ValidationError

from howler import actions
from howler.actions.models import (
    format_validation_error,
    invalid_arguments_report,
    parse_data_json,
)
from howler.api import bad_request
from howler.common.exceptions import HowlerValueError
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.common.logging.audit import audit
from howler.config import config
from howler.odm.models.action import VALID_TRIGGERS, Action
from howler.odm.models.user import User
from howler.remote.datatypes.queues.named import NamedQueue
from howler.security.system_user import SYSTEM_USER
from howler.services import auth_service
from howler.utils.compat import NotRequired, TypedDict
from howler.utils.constants import TESTING
from howler.utils.str_utils import sanitize_lucene_query

logger = get_logger(__file__)


class TriggeredAction(TypedDict):
    """Type for triggered actions"""

    hit_ids: list[str]
    uname: str | None
    auth_token: str | None
    is_system: NotRequired[bool]
    search_visible: NotRequired[bool]


# Per-trigger persistent queues for buffering action execution requests.
_action_queues: dict[str, NamedQueue[TriggeredAction]] = {}


@overload
def get_action(
    id: str, as_odm: Literal[True], version: Literal[True], user: User | None = None
) -> tuple[Action | None, str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_action(
    id: str, as_odm: Literal[True], version: Literal[False]
) -> Action | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_action(id: str, as_odm: Literal[True]) -> Action | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_action(id: str) -> Action | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_action(
    id: str, as_odm: Literal[False], version: Literal[True]
) -> tuple[dict[str, Any] | None, str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_action(
    id: str, as_odm: Literal[False], version: Literal[False]
) -> dict[str, Any] | None: ...  # codeql[py/ineffectual-statement]


@overload
def get_action(id: str, as_odm: Literal[False]) -> dict[str, Any] | None: ...  # codeql[py/ineffectual-statement]


def get_action(id: str, as_odm=False, version=False, user: User | None = None):
    """Retrieve an action from the datastore.

    Args:
        id: Unique identifier of the action
        as_odm: Whether to return an ODM object (True) or dictionary (False)
        version: Whether to also return the version token
        user: Accepted for compatibility with add_etag; not used to filter the result

    Returns:
        The action, or None if it doesn't exist. When version is True, a tuple of that value and the version token.
    """
    return datastore().action.get(key=id, as_obj=as_odm, version=version)


def _parse_and_audit_operation(
    data_json: Any,
    query: str,
    operation_id: str,
    user: User | None,
    audit_fn: Callable[..., Any],
) -> tuple[dict[str, Any], dict[str, str] | None]:
    try:
        op_data = parse_data_json(data_json, forbid_dispatcher_args=True)
        invalid_report = None
    except ValueError as error:
        op_data = {}
        invalid_report = invalid_arguments_report(query, str(error))

    audit(
        [],
        {**op_data, "user": user, "query": query, "operation_id": operation_id},
        user["uname"] if user is not None else "unknown",
        user,
        audit_fn,
    )
    return op_data, invalid_report


def execute_saved_action(
    action_id: str,
    *,
    query_override: str | None,
    request_id: str | None,
    user: User | None,
    audit_fn: Callable[..., Any],
) -> dict[str, list[dict[str, Any]]] | None:
    """Execute a saved action, reporting invalid persisted argument JSON per operation."""
    action = datastore().action.get(action_id)
    if not action:
        return None

    return execute_operations(
        query_override or action.query,
        request_id,
        [{"operation_id": operation.operation_id, "data_json": operation.data_json} for operation in action.operations],
        user,
        audit_fn=audit_fn,
    )


def execute_operations(
    query: str,
    request_id: str | None,
    operations: list[Mapping[str, Any]],
    user: User | None,
    *,
    audit_fn: Callable[..., Any],
) -> dict[str, list[dict[str, Any]]]:
    """Execute operations and return reports grouped by operation ID."""
    reports: dict[str, list[dict[str, Any]]] = {}
    for operation in operations:
        operation_id = operation["operation_id"]
        op_data, invalid_report = _parse_and_audit_operation(
            operation.get("data_json"), query, operation_id, user, audit_fn
        )
        report = (
            [invalid_report]
            if invalid_report is not None
            else actions.execute(
                operation_id=operation_id,
                request_id=request_id,
                query=query,
                user=user,
                **op_data,
            )
        )
        reports.setdefault(operation_id, []).extend(report)

    return reports


def get_action_queue(trigger: str) -> NamedQueue[TriggeredAction]:
    """Return the action queue for *trigger*, creating it on first use.

    Raises:
        ValueError: If *trigger* is not in ``VALID_TRIGGERS``.
    """
    if trigger not in VALID_TRIGGERS:
        raise HowlerValueError(f"Invalid trigger {trigger!r}. Must be one of {VALID_TRIGGERS}")

    if trigger not in _action_queues:
        _action_queues[trigger] = NamedQueue(
            f"howler.action_queue.{trigger}",
            host=config.core.redis.persistent.host,
            port=config.core.redis.persistent.port,
            private=False,
        )

    return _action_queues[trigger]


def _build_hit_ids_query(hit_ids: Iterable[str]) -> str:
    unique_ids = dict.fromkeys(hit_ids)
    return f"howler.id:({' OR '.join(sanitize_lucene_query(h) for h in unique_ids)})"


def _execute_actions_directly(
    hit_ids: list[str],
    trigger: str,
    user: User | None,
    auth_token: str | None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> None:
    """Run query-based actions synchronously, ensuring newly written hits are searchable first."""
    if refresh not in ("true", "wait_for"):
        datastore().hit.refresh_all()

    query = _build_hit_ids_query(hit_ids)
    bulk_execute_on_query(query, trigger=trigger, user=user, auth_token=auth_token)


def enqueue_action_execution(
    hit_ids: str | list[str],
    trigger: str = "create",
    user: User | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> None:
    """Buffer action execution by pushing to a Redis queue.

    When the action queue is disabled in configuration, falls back to
    calling ``bulk_execute_on_query`` directly for backwards compatibility.

    Args:
        hit_ids: List of hit IDs to execute actions against.
        trigger: The trigger type (create, promote, demote, add_label, remove_label).
        user: The user initiating the action.
        refresh: Refresh policy already applied by the caller's write. When not
            ``"true"`` or ``"wait_for"``, synchronous execution refreshes the hit
            index once before searching.
    """
    if not hit_ids:
        return

    if not isinstance(hit_ids, list):
        hit_ids = [hit_ids]

    if trigger not in VALID_TRIGGERS:
        raise HowlerValueError(f"Invalid trigger {trigger!r}. Must be one of {VALID_TRIGGERS}")

    auth_token = auth_service.get_token()

    if not config.system.action_queue.enabled:
        logger.debug(
            "Executing actions for trigger %s on hit id(s) [%s] with user %s",
            trigger,
            ", ".join(hit_ids),
            user.uname if user else "NO_USER",
        )

        _execute_actions_directly(hit_ids, trigger=trigger, user=user, auth_token=auth_token, refresh=refresh)
        return

    try:
        logger.debug(
            "Enqueuing actions for trigger %s on hit id(s) [%s] with user %s",
            trigger,
            ", ".join(hit_ids),
            user.uname if user else "NO_USER",
        )
        get_action_queue(trigger).push(
            {
                "hit_ids": hit_ids,
                "uname": user.uname if user else None,
                "auth_token": auth_service.encrypt_token(auth_token),
                "is_system": user is SYSTEM_USER,
                "search_visible": refresh in ("true", "wait_for"),
            }
        )
    except Exception:
        logger.exception("Failed to enqueue action execution, falling back to direct execution")
        _execute_actions_directly(hit_ids, trigger=trigger, user=user, auth_token=auth_token, refresh=refresh)


def process_action_batch(trigger: str, items: list[TriggeredAction]) -> None:
    """Process a batch of queued action execution requests for a single trigger.

    Groups items by user and issues a single coalesced
    ``bulk_execute_on_query`` call per group, reducing Elasticsearch load. Items
    without confirmed search visibility cause one refresh of the hit alias.

    Args:
        trigger: The trigger type this batch belongs to.
        items: Queued action requests, optionally carrying search visibility metadata.

    Raises:
        Exception: Whatever the visibility refresh raised, after the items have been requeued.
    """
    if not items:
        return

    # Older queue items and writes explicitly made without a refresh need one
    # visibility barrier for the whole batch. A completed wait_for write needs none.
    if any(not item.get("search_visible", False) for item in items):
        try:
            datastore().hit.refresh_all()
        except Exception:
            # The worker has already removed these items from the queue, so put them back before failing
            get_action_queue(trigger).push(*items)
            raise

    groups: dict[tuple[str | None, str | None, bool], list[str]] = defaultdict(list)

    for item in items:
        uname = item.get("uname")
        groups[(uname, item.get("auth_token"), bool(item.get("is_system")))].extend(item["hit_ids"])

    for (uname, encrypted_auth_token, is_system), hit_ids in groups.items():
        query = _build_hit_ids_query(hit_ids)

        try:
            auth_token = auth_service.decrypt_token(encrypted_auth_token)
        except InvalidTag:
            logger.error(  # noqa: TRY400
                "Queued authorization token for user=%s was encrypted with a different key. "
                "Ensure all Howler instances sharing persistent Redis use the same system.encryption_key.",
                uname,
            )
            auth_token = None
        except Exception:
            logger.exception("Unable to decrypt queued authorization token for user=%s", uname)
            auth_token = None

        try:
            user = SYSTEM_USER if is_system else datastore().user.get(uname)
            bulk_execute_on_query(query, trigger=trigger, user=user, auth_token=auth_token)
        except Exception:
            logger.exception("Error processing action batch for trigger=%s user=%s", trigger, uname)


def _validate_operations_list(operations: Any, *, scope: str) -> Response | None:
    if not isinstance(operations, list):
        return bad_request(
            err="'operations' must be a list of operations."
            if scope == "action"
            else "You must specify a list of operations."
        )

    if scope == "action" and not operations:
        return bad_request(err="You must specify at least one operation.")

    if any(
        not isinstance(op, dict) or not isinstance(op.get("operation_id"), str) or not op["operation_id"]
        for op in operations
    ):
        return bad_request(err="Every operation must specify an operation_id.")

    operation_ids = [op["operation_id"] for op in operations]
    if len(operation_ids) != len(set(operation_ids)):
        target = "the action" if scope == "action" else "request"
        return bad_request(err=f"You must have a maximum of one operation of each type in {target}.")

    return None


def validate_execute_request(execute_req: Any) -> Response | None:
    """Validate a direct operation execution request payload."""
    if not isinstance(execute_req, dict):
        return bad_request(err="Incorrect data structure!")

    if error := _validate_operations_list(execute_req.get("operations"), scope="request"):
        return error

    query = execute_req.get("query")
    if not isinstance(query, str) or not query:
        return bad_request(err="You must specify a query.")

    return None


def validate_action(new_action: Any) -> Response | None:  # noqa: C901
    """Validate a new action"""
    if not isinstance(new_action, dict):
        return bad_request(err="Incorrect data structure!")

    if "name" not in new_action:
        return bad_request(err="You must specify a name.")
    if not isinstance(new_action["name"], str) or not new_action["name"]:
        return bad_request(err="Name cannot be empty.")

    if "query" not in new_action:
        return bad_request(err="You must specify a query.")
    if not isinstance(new_action["query"], str) or not new_action["query"]:
        return bad_request(err="Query cannot be empty.")

    operations = new_action.get("operations")
    if operations is None:
        return bad_request(err="You must specify a list of operations.")
    if error := _validate_operations_list(operations, scope="action"):
        return error

    triggers = new_action.get("triggers", [])
    if not isinstance(triggers, list) or any(not isinstance(t, str) or t not in VALID_TRIGGERS for t in triggers):
        return bad_request(err="Invalid trigger provided.")

    for operation in operations:
        op_id = operation["operation_id"]
        try:
            op_data = parse_data_json(operation.get("data_json"), allow_empty=False)
        except ValueError as e:
            return bad_request(err=f"Invalid arguments for operation {op_id}: {e}")

        specification = actions.get_specification(op_id)
        if specification is None:
            return bad_request(err=f"The operation ID provided ({op_id}) does not match any enabled operations.")

        try:
            specification.validate_arguments(op_data)
        except ValidationError as e:
            return bad_request(err=f"Invalid arguments for operation {op_id}: {format_validation_error(e)}")

    return None


def _execute_bulk_operation(
    action: Action,
    operation: Any,
    intersected_query: str,
    user: User | None,
    auth_token: str | None,
    automated: bool = False,
) -> None:
    parsed_data, invalid_report = _parse_and_audit_operation(
        operation.data_json, intersected_query, operation.operation_id, user, bulk_execute_on_query
    )

    if invalid_report:
        logger.warning(
            "Invalid Arguments for action %s operation %s: %s",
            action.action_id,
            operation.operation_id,
            invalid_report["message"],
        )
        return

    if not user:
        raise NotImplementedError("Running actions without a user object is not currently supported")

    report = actions.execute(
        operation_id=operation.operation_id,
        query=intersected_query,
        user=user,
        auth_token=auth_token,
        automated=automated,
        **parsed_data,
    )

    for entry in report:
        logger.info(
            "%s (%s): %s",
            operation.operation_id,
            entry["outcome"],
            entry["message"],
        )
        logger.debug("\t%s", entry["query"])


def bulk_execute_on_query(query: str, trigger: str = "create", user: User | None = None, auth_token: str | None = None):
    """Execute the operations specified in registered actions on the given query"""
    storage = datastore()

    if trigger not in VALID_TRIGGERS:
        raise HowlerValueError(f"{trigger} is not a valid trigger. It must be one of {','.join(VALID_TRIGGERS)}")

    on_trigger_actions: list[Action] = storage.action.search(f"triggers:{sanitize_lucene_query(trigger)}", rows=10000)[
        "items"
    ]

    for action in on_trigger_actions:
        intersected_query = f"({query}) AND ({action.query})"

        if datastore().hit.search(intersected_query, rows=0)["total"] < 1:
            if TESTING:
                logger.debug("Action %s does not apply to query %s", action.action_id, query)

            continue

        logger.info("Running action %s on bulk query %s", action.action_id, query)
        for operation in action.operations:
            if operation.operation_id == "example_plugin":
                continue

            _execute_bulk_operation(action, operation, intersected_query, user, auth_token, automated=True)
