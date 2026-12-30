"""Websocket and inter-pod communication API endpoints."""

import base64
import json
import os
from collections.abc import Callable
from typing import Any

from flask import request
from opentelemetry import trace

import howler.services.comms_service as comms_service
import howler.services.viewer_service as viewer_service
from howler.api import DocumentedBlueprint, ok, unauthorized
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.helper.ws import ConnectionClosed, Server
from howler.odm.models.user import User
from howler.security.login import api_login
from howler.security.socket import require_current_reader, send_ws_event, websocket_auth, ws_response
from howler.security.utils import is_classification_accessible
from howler.services import case_service, user_service
from howler.utils.socket_utils import check_action

HWL_INTERPOD_COMMS_SECRET = os.getenv("HWL_INTERPOD_COMMS_SECRET", "secret")

socket_api = DocumentedBlueprint(
    "socket",
    "socket",
    url_prefix="/socket/v1",
    doc="Endpoints concerning websocket connectivity between the client and server",
)

logger = get_logger(__file__)
tracer = trace.get_tracer(__name__)


def _can_read_document(
    reader: User,
    classification: str | None,
    collection_factory: Callable[[], Any],
    doc_id: str | None,
    version: str | None,
) -> bool:
    """Check classification and custom access-control filters for a websocket delivery.

    Args:
        reader (User): The live reader the event is delivered to.
        classification (str | None): Classification of the document being delivered.
        collection_factory (Callable[[], Any]): Lazy factory returning the datastore collection for the document.
        doc_id (str | None): ID of the document being delivered.
        version (str | None): Version token of the revision carried by the event.

    Returns:
        bool: True when the reader may receive the document.
    """
    if not is_classification_accessible(reader, classification):
        return False
    return user_service.matches_access_control(
        reader,
        collection_factory,
        doc_id,
        version=version,
        use_dispatch_cache=True,
        require_version=True,
    )


@tracer.start_as_current_span(f"{__name__}.emit")
@socket_api.route("/emit/<event>", methods=["POST"])
def emit(event: str):
    """Emit an event to all listening websockets.

    .. deprecated::
        This endpoint is deprecated. Events are now propagated via Redis pubsub
        and no longer require a dedicated websocket pod.
    """
    if "Authorization" not in request.headers:
        return unauthorized(err="Missing authorization header")

    auth_data = base64.b64decode(request.headers["Authorization"].split(" ")[1]).decode().split(":")[1]

    if HWL_INTERPOD_COMMS_SECRET == "secret":  # noqa: S105
        logger.warning("Using default interpod secret! DO NOT allow this on a production instance.")

    if auth_data != HWL_INTERPOD_COMMS_SECRET:
        logger.warning("Invalid auth secret provided: %s (expected: %s)", auth_data, HWL_INTERPOD_COMMS_SECRET)

        return unauthorized(err="Invalid auth data")

    comms_service.emit(event, request.json)

    return ok()


@tracer.start_as_current_span(f"{__name__}.get_viewers")
@socket_api.route("/viewers/<entity_id>", methods=["GET"])
@api_login(audit=False, required_priv=["R"])
def get_viewers(entity_id: str, **kwargs):  # pragma: no cover
    """Get the list of users currently viewing the specified entity

    Variables:
    entity_id       => The ID of the entity to get viewers for

    Result Example:
    ["user1", "user2"]
    """
    return ok(viewer_service.get_viewers(entity_id))


@tracer.start_as_current_span(f"{__name__}.connect")
# websocket_auth supplies the arguments, so the signature does not match what Flask's route expects.
@socket_api.route("/connect", websocket=True)  # type: ignore
@websocket_auth(required_priv=["R"])
def connect(  # noqa: C901
    ws: Server,
    *args: Any,
    ws_id: str,
    current_reader: Callable[[], User | None],
    required_type: list[str],
    **kwargs: Any,
):
    """Connect to the server to monitor for updates via websocket

    Variables:
    None

    Optional Arguments:
    None

    Result Example:
    A continuous websocket connection
    """
    logger.info("%s: WS connect handler started", ws_id)
    outstanding_actions: list[tuple[str, str, bool]] = []
    actor: User | None = None

    def send_hit(data: dict[str, Any]):
        """Send an access-controlled hit update to the websocket client."""
        reader = require_current_reader(ws, current_reader, required_type)
        if reader is None:
            return
        hit_data = data["hit"]
        hit_id = hit_data.get("howler", {}).get("id")
        if not _can_read_document(
            reader, hit_data.get("classification"), lambda: datastore().hit, hit_id, data.get("version")
        ):
            return

        logger.debug("Sending hit update: %s", hit_id)
        send_ws_event(ws, "hits", data)

    def send_event(data: dict[str, Any]):
        """Send an access-controlled event update to the websocket client."""
        reader = require_current_reader(ws, current_reader, required_type)
        if reader is None:
            return
        event_data = data["event"]
        event_id = event_data.get("howler", {}).get("id")
        if not _can_read_document(
            reader, event_data.get("classification"), lambda: datastore().event, event_id, data.get("version")
        ):
            return

        logger.debug("Sending event update: %s", event_id)
        send_ws_event(ws, "events", data)

    def send_broadcast(data: dict[str, str]):
        """Send a broadcast event to the websocket client."""
        if require_current_reader(ws, current_reader, required_type) is None:
            return

        logger.debug("Sending broadcast: %s", data)
        send_ws_event(ws, "broadcast", {"event": data})

    def send_action(data: dict[str, str]):
        """Send an action update to the websocket client."""
        if require_current_reader(ws, current_reader, required_type) is None:
            return

        logger.debug("Sending action: %s", data)
        send_ws_event(ws, "action", data)

    def send_notification(data: dict[str, str]):
        """Send a notification only to its intended recipient."""
        reader = require_current_reader(ws, current_reader, required_type)
        if reader is None or data.get("recipient") != reader.uname:
            return

        logger.debug("Sending notification to %s", reader.uname)
        send_ws_event(ws, "notification", data)

    def send_case(data: dict[str, Any]):  # pragma: no cover
        """Send an access-controlled case update to the websocket client."""
        reader = require_current_reader(ws, current_reader, required_type)
        if reader is None:
            return

        case_data = {**data.get("case", {})}
        if not _can_read_document(
            reader,
            case_data.get("classification"),
            lambda: datastore().case,
            case_data.get("case_id"),
            data.get("version"),
        ):
            return
        if reader.classification:
            case_service.filter_case_items_by_classification(case_data, reader.classification)

        logger.debug("Sending case update: %s", case_data.get("case_id"))
        send_ws_event(ws, "cases", {**data, "case": case_data})

    def send_annotation(data: dict[str, Any]):
        """Send an annotation only to authenticated readers permitted to read it."""
        reader = require_current_reader(ws, current_reader, required_type)
        if reader is None:
            return

        annotation_data = data["annotation"]
        classification = annotation_data.get("classification")
        if not classification:
            return

        if not {"user", "admin"}.intersection(reader.type):
            return
        if data.get("action") == "deleted" and "_authorized_filters" in data:
            authorized_filters = data["_authorized_filters"]
            if not isinstance(authorized_filters, list):
                return
            if not is_classification_accessible(reader, classification):
                return
            custom_access_control = user_service.resolve_custom_access_control(reader)
            if custom_access_control is not None and custom_access_control not in authorized_filters:
                return
        elif not _can_read_document(
            reader,
            classification,
            lambda: datastore().annotation,
            annotation_data.get("annotation_id"),
            data.get("version"),
        ):
            return

        event_data = {key: value for key, value in data.items() if key != "_authorized_filters"}
        send_ws_event(ws, "annotations", event_data)

    def send_viewers_update(data: dict[str, Any]):  # pragma: no cover
        """Send a viewer-presence update to the websocket client."""
        if require_current_reader(ws, current_reader, required_type) is None:
            return

        logger.debug("Sending viewers update: %s", data.get("id", "unknown"))
        send_ws_event(ws, "viewers_update", data)

    try:
        logger.debug(
            "%s: Registering comms listeners",
            ws_id,
        )
        comms_service.on("hits", send_hit)
        comms_service.on("events", send_event)
        comms_service.on("broadcast", send_broadcast)
        comms_service.on("action", send_action)
        comms_service.on("notification", send_notification)
        comms_service.on("cases", send_case)
        comms_service.on("annotations", send_annotation)
        comms_service.on("viewers_update", send_viewers_update)
        while ws.connected:
            data = ws.receive(10)
            if data:
                reader = require_current_reader(ws, current_reader, required_type)
                if reader is None:
                    return

                obj = json.loads(data)
                logger.debug("%s: Received message: keys=%s", ws_id, list(obj.keys()))

                if "id" not in obj or "action" not in obj or "broadcast" not in obj:
                    ws.close(
                        1008,
                        ws_response(
                            "error",
                            error=True,
                            status=400,
                            message="Sent data is invalid.",
                        ),
                    )
                    logger.warning("%s: Closed due to invalid payload: %s", ws_id, obj)
                    return

                actor = reader
                outstanding_actions = check_action(
                    obj["id"],
                    obj["action"],
                    obj["broadcast"],
                    outstanding_actions=outstanding_actions,
                    user=reader,
                    **kwargs,
                )
                logger.debug("%s: Outstanding actions count=%s", ws_id, len(outstanding_actions))
            else:
                logger.debug("%s listening", ws_id)  # pragma: no cover
    except Exception as e:
        if isinstance(e, ConnectionClosed):
            raise
        else:
            logger.exception("%s: Exception in connect loop", ws_id)  # pragma: no cover
    finally:
        logger.debug("%s: Deregistering comms listeners", ws_id)
        comms_service.off("hits", send_hit)
        comms_service.off("events", send_event)
        comms_service.off("broadcast", send_broadcast)
        comms_service.off("action", send_action)
        comms_service.off("notification", send_notification)
        comms_service.off("cases", send_case)
        comms_service.off("annotations", send_annotation)
        comms_service.off("viewers_update", send_viewers_update)

        for id, action, broadcast in outstanding_actions:
            outstanding_actions = check_action(
                id,
                action,
                broadcast,
                outstanding_actions=outstanding_actions,
                user=actor,
                **kwargs,
            )
        logger.info("%s: WS connect handler finished", ws_id)
