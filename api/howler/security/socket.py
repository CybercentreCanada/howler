import functools
import json
import uuid
from collections.abc import Callable, Mapping
from typing import Any, cast

from flask import Flask, current_app, request
from jwt import InvalidTokenError

import howler.services.auth_service as auth_service
from howler.api import forbidden, ok, unauthorized
from howler.common.exceptions import AuthenticationException, HowlerException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.helper.ws import ConnectionClosed, Server
from howler.odm.models.user import User
from howler.services import jwt_service
from howler.utils.dispatch_context import get_dispatch_cache_value, set_dispatch_cache_value

logger = get_logger(__file__)


def ws_response(type: str, data: Mapping[str, Any] = {}, error: bool = False, status: int = 200, message: str = ""):
    "Create a formatted websocket response"
    return json.dumps({"error": error, "status": status, "message": message, "type": type, **data})


def _close_unauthorized(ws: Server, status: int = 401, message: str = "Authentication is no longer valid.") -> None:
    """Close a websocket connection with a policy error when still open."""
    if not ws.connected:
        return
    try:
        cast(Any, ws).close(1008, ws_response("error", error=True, status=status, message=message))
    except (ConnectionClosed, OSError):
        # The client may disconnect between the connected check and close; nothing left to clean up.
        logger.debug("Websocket already closed while terminating unauthenticated listener")


def require_current_reader(
    ws: Server, current_reader: Callable[[], User | None], required_type: list[str] | None = None
) -> User | None:
    """Resolve the active reader for a websocket operation, closing the socket if unauthorized.

    Args:
        ws (Server): The active websocket server connection.
        current_reader (Callable[[], User | None]): Live authorization lookup for the connection.
        required_type (list[str] | None): User types allowed on this websocket endpoint. Defaults to admin and user.

    Returns:
        User | None: The active user record, or None after closing the socket when authorization fails.
    """
    reader = current_reader()
    if reader is None:
        _close_unauthorized(ws)
        return None

    if required_type is None:
        required_type = ["admin", "user"]
    if not set(required_type).intersection(reader.type):
        _close_unauthorized(
            ws,
            status=403,
            message=f"This websocket endpoint requires one of the following user types: {', '.join(required_type)}.",
        )
        return None

    return reader


def send_ws_event(ws: Server, event_type: str, data: Mapping[str, Any]) -> None:
    """Send a formatted websocket event if the socket is still connected.

    Args:
        ws (Server): The active websocket server connection.
        event_type (str): The websocket event type name.
        data (Mapping[str, Any]): The JSON-serializable event payload.
    """
    if not ws.connected:
        return
    try:
        ws.send(ws_response(event_type, data))
    except (ConnectionClosed, OSError):
        # Disconnects can happen between the connected check and send; ignore closed sockets.
        logger.debug("Websocket closed before %s event could be delivered", event_type)


def _reader_lookup(app: Flask, username: str, credential: str) -> Callable[[], User | None]:
    """Resolve the reader for deliveries that require live authorization."""

    def current_reader() -> User | None:
        cache_key = (username, credential)
        cache_hit, cached_reader = get_dispatch_cache_value(cache_key)
        if cache_hit:
            return cast(User | None, cached_reader)

        try:
            if "." in credential:
                # Recheck the JWT without re-syncing the account from stale claims.
                with app.app_context():
                    jwt_service.decode(credential, validate_audience=True)
            elif "R" not in (auth_service.check_token(username, credential.split(":", 1)[1]) or []):
                set_dispatch_cache_value(cache_key, None)
                return None
        except (HowlerException, InvalidTokenError):
            set_dispatch_cache_value(cache_key, None)
            return None

        reader = datastore().user.get_if_exists(username)
        result = reader if reader and reader.is_active else None
        set_dispatch_cache_value(cache_key, result)
        return result

    return current_reader


def websocket_auth(required_type: list[str] | None = None, required_priv: list[str] | None = None):  # noqa: C901
    """Authentication for a new websocket connection.

    Args:
        required_type (Optional[list[str]], optional): The type required to access this websocket endpoint.
            Defaults to ["admin", "user"].
        required_priv (Optional[list[str]], optional): The privileges required to access this websocket endpoint.
            Defaults to None.
    """
    if required_type is None:
        required_type = ["admin", "user"]

    if required_priv is None:
        required_priv = ["R", "W"]

    def wrapper(f):
        @functools.wraps(f)
        def auth(*args, **kwargs):
            ws_id = str(uuid.uuid4())
            ws = None
            try:
                logger.info("%s: Incoming websocket request", ws_id)
                handshake_ctx: dict[str, Any] = {
                    "remote_addr": request.environ.get("REMOTE_ADDR"),
                    "remote_port": request.environ.get("REMOTE_PORT"),
                    "x_forwarded_for": request.environ.get("HTTP_X_FORWARDED_FOR"),
                    "x_forwarded_proto": request.environ.get("HTTP_X_FORWARDED_PROTO"),
                    "host": request.environ.get("HTTP_HOST"),
                    "connection": request.environ.get("HTTP_CONNECTION"),
                    "upgrade": request.environ.get("HTTP_UPGRADE"),
                    "sec_websocket_key": request.environ.get("HTTP_SEC_WEBSOCKET_KEY"),
                    "sec_websocket_version": request.environ.get("HTTP_SEC_WEBSOCKET_VERSION"),
                    "sec_websocket_protocol": request.environ.get("HTTP_SEC_WEBSOCKET_PROTOCOL"),
                    "path_info": request.environ.get("PATH_INFO"),
                    "request_id": request.environ.get("HTTP_X_REQUEST_ID"),
                }
                logger.debug("%s: Websocket request context: %s", ws_id, handshake_ctx)
                ws = Server(request.environ, ping_interval=5)
                logger.info("%s: Websocket upgrade established", ws_id)

                auth_header = cast(str, ws.receive())
                logger.debug(
                    "%s: Received auth header; bearer_prefix=%s; length=%s",
                    ws_id,
                    bool(auth_header and auth_header.strip().lower().startswith("bearer ")),
                    len(auth_header) if auth_header is not None else 0,
                )

                user, privs = auth_service.bearer_auth(auth_header)

                if not user or not privs:
                    raise AuthenticationException()  # noqa: TRY301

                if not set(required_priv) & set(privs):
                    logger.warning("%s: Authentication header is invalid", ws_id)
                    ws.close(
                        1008,
                        ws_response(
                            "error",
                            error=True,
                            status=403,
                            message="The method you've used to login does not give you access to this API.",
                        ),
                    )
                    return forbidden()

                if require_current_reader(ws, lambda: user, required_type) is None:
                    logger.warning("%s: User does not have a required type", ws_id)
                    return forbidden()

                logger.info("%s authenticated as %s", ws_id, user.uname)
                ws.send(
                    ws_response(
                        "info",
                        {
                            "message": f"Listener authenticated as {user.uname}",
                            "id": ws_id,
                            "username": user.uname,
                        },
                    )
                )
                logger.debug("%s: Privileges: %s", ws_id, privs)

                app = cast(Flask, cast(Any, current_app)._get_current_object())
                current_reader = _reader_lookup(app, user.uname, auth_header)
                f(
                    ws,
                    *args,
                    ws_id=ws_id,
                    privs=privs,
                    current_reader=current_reader,
                    required_type=required_type,
                    **kwargs,
                )
            except ConnectionClosed:
                logger.info("%s: Client closed connection", ws_id)
            except (
                AuthenticationException,
                ValueError,
                InvalidTokenError,
            ):
                logger.warning("%s: Authentication header is invalid", ws_id)
                if ws:
                    ws.close(
                        1008,
                        ws_response(
                            "error",
                            error=True,
                            status=401,
                            message="Authentication header is invalid.",
                        ),
                    )

                return unauthorized()
            finally:
                if ws:
                    try:
                        ws.close()
                    except Exception as e:
                        logger.debug("%s: Exception on WS close: %s", ws_id, str(e))
                    finally:
                        ws.connected = False

                logger.info("%s: Websocket request finished", ws_id)
                return ok()

        return auth

    return wrapper
