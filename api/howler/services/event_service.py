import json
from hashlib import sha256
from typing import Any, Literal, cast, overload

from opentelemetry import trace
from prometheus_client import Counter

from howler.common.exceptions import HowlerTypeError, HowlerValueError, ResourceExists
from howler.common.loader import APP_NAME, datastore
from howler.common.logging import get_logger
from howler.datastore.collection import CREATE_TOKEN
from howler.datastore.write_context import WriteContext
from howler.odm.models.ecs.event import ECSEvent
from howler.odm.models.event import Event
from howler.odm.models.event import Log as EventLog
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import post_write_service
from howler.utils.dict_utils import extra_keys, flatten
from howler.utils.uid import get_random_id

logger = get_logger(__file__)
tracer = trace.get_tracer(__name__)


@tracer.start_as_current_span(f"{__name__}.exists")
def exists(id: str) -> bool:
    """Check if an event exists in the datastore.

    Args:
        id: The unique identifier of the event to check

    Returns:
        bool: True if the event exists, otherwise False
    """
    return datastore().event.exists(id)


@overload
def get_event(
    id: str, as_odm: Literal[True], version: Literal[True], user: User | None = None
) -> tuple[Event, str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_event(id: str, as_odm: Literal[True], version: Literal[False]) -> Event: ...  # codeql[py/ineffectual-statement]


@overload
def get_event(id: str, as_odm: Literal[True]) -> Event: ...  # codeql[py/ineffectual-statement]


@overload
def get_event(id: str) -> Event: ...  # codeql[py/ineffectual-statement]


@overload
def get_event(
    id: str, as_odm: Literal[False], version: Literal[True]
) -> tuple[dict[str, Any], str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_event(
    id: str, as_odm: Literal[False], version: Literal[False]
) -> dict[str, Any]: ...  # codeql[py/ineffectual-statement]


@overload
def get_event(id: str, as_odm: Literal[False]) -> dict[str, Any]: ...  # codeql[py/ineffectual-statement]


@tracer.start_as_current_span(f"{__name__}.get_event")
def get_event(id: str, as_odm=False, version=False, user: User | None = None):
    """Retrieve an event from the datastore.

    Args:
        id: The unique identifier of the event to retrieve
        as_odm: Whether to return the event as an ODM object (True) or dictionary (False)
        version: Whether to include version information in the response

    Returns:
        Event object (if as_odm=True) or dictionary representation of the event.
        Returns None if the event doesn't exist.
    """
    event_version: str | None = None
    obj: Event | dict[str, Any] | None = None

    event = datastore().event.get_if_exists(key=id, as_obj=as_odm, version=version)
    if user is None:
        return event

    if version:
        obj, event_version = cast(tuple[dict[str, Any] | Event, str], event)
    else:
        obj = cast(Event | dict[str, Any], event)

    classification: str | None = None
    if as_odm and obj:
        classification = cast(Event, obj).classification
    elif obj:
        classification = cast(dict[str, str], obj).get("classification")

    if obj is not None and not is_classification_accessible(user, classification):
        obj = None
        event_version = CREATE_TOKEN

    if version:
        return obj, event_version

    return obj


def convert_event(  # noqa: C901
    data: dict[str, Any], unique: bool, user: User | None = None, ignore_extra_values: bool = False
) -> tuple[Event, list[str]]:
    """Validate and convert a dictionary to an Event ODM object.

    This function performs validation on input data to ensure it can be safely
    converted to an Event object. It handles hash generation, ID assignment,
    data normalization, and validation warnings.

    Args:
        data: Dictionary containing event data to validate and convert
        unique: Whether to enforce uniqueness by checking if the event ID already exists
        ignore_extra_values: Whether to ignore invalid extra fields (True) or raise an exception (False)

    Returns:
        Tuple containing:
        - Event: The validated and converted ODM object
        - list[str]: List of validation warnings (unused fields, deprecated fields)

    Raises:
        HowlerValueError: If invalid parameters are provided
        HowlerTypeError: If the data cannot be converted to an Event ODM object
        ResourceExists: If unique=True and an event with the generated ID already exists
    """
    data = flatten(data, odm=Event)

    if "howler.hash" not in data:
        hash_contents = {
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

    try:
        odm = Event(data, ignore_extra_values=ignore_extra_values)
    except TypeError as e:
        raise HowlerTypeError(str(e), cause=e) from e

    odm_flatten = odm.flat_fields(show_compound=True)
    unused_keys = extra_keys(Event, data)

    if unused_keys and not ignore_extra_values:
        raise HowlerValueError(f"Event was created with invalid parameters: {', '.join(unused_keys)}")
    deprecated_keys = set(key for key in odm_flatten.keys() & data.keys() if odm_flatten[key].deprecated)

    warnings = [f"{key} is not currently used by howler." for key in unused_keys]
    warnings.extend(
        [f"{key} is deprecated." for key in deprecated_keys],
    )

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


CREATED_EVENTS = Counter(
    f"{APP_NAME.replace('-', '_')}_created_events_total",
    "The number of created events",
)


def create_event(
    id: str,
    event: Event,
    user: User | None = None,
    skip_exists: bool = False,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
) -> tuple[bool, list[str]]:
    """Create a new event in the database.

    This function saves an event to the datastore, optionally adding a creation
    log entry and updating metrics.

    Args:
        id: The unique identifier for the event
        event: The Event ODM object to save
        user: Optional acting user for logging and post-write processing
        skip_exists: Whether to skip the existence check
        refresh: Optional datastore refresh strategy ("true", "false", "wait_for")

    Returns:
        Tuple of whether the event was saved and post-write warnings.

    Raises:
        ResourceExists: If an event with the same ID already exists and skip_exists=False
    """
    if not skip_exists and exists(id):
        raise ResourceExists(f"Event {id} already exists in datastore")

    if user is not None:
        event.howler.log = [EventLog({"timestamp": "NOW", "explanation": "Created event", "user": user.uname})]

    CREATED_EVENTS.inc()
    result = datastore().event.save(id, event, refresh=refresh)
    write_context = WriteContext(cause="create", user=user, records=(event,), refresh=refresh)
    warnings = post_write_service.record_written({"type": "event", "id": id}, write_context)
    return result, warnings


@tracer.start_as_current_span(f"{__name__}.create_events")
def create_events(
    events: list[Event],
    user: User | None = None,
    overwrite: bool = False,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> list[Event]:
    """Bulk create multiple events in the database.

    Similar to create_event for batch.
    Will raise and abort the entire batch if any event already exists and overwrite=False.
    Post-write warnings are reported through the enclosing ``post_write_service.deferred`` scope.

    Args:
        events: Event records to create.
        user: Optional acting user for logging and post-write processing.
        overwrite: Whether existing events may be replaced.
        refresh: Datastore refresh strategy.

    Returns:
        The events that were actually written, in the order they were supplied.
    """
    storage = datastore()
    bulk_plan = storage.event.get_bulk_plan()

    for event in events:
        if not overwrite and storage.event.exists(event.howler.id):
            raise ResourceExists(f"Event {event.howler.id} already exists in datastore")

        if user is not None:
            event.howler.log = [EventLog({"timestamp": "NOW", "explanation": "Created event", "user": user.uname})]

        CREATED_EVENTS.inc()
        if overwrite:
            bulk_plan.add_index_operation(event.howler.id, event)
        else:
            bulk_plan.add_insert_operation(event.howler.id, event)

    write_context = WriteContext(cause="create", user=user, records=tuple(events), refresh=refresh)
    result = post_write_service.bulk_write("event", storage.event, bulk_plan, write_context, refresh=refresh)
    written_ids = set(result.written_ids)
    return [event for event in events if event.howler.id in written_ids]
