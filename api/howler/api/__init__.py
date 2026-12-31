from sys import exc_info
from typing import Any

from flask import Blueprint, Response, jsonify, make_response, request
from flask import session as flsk_session
from prometheus_client import Counter

from howler.common.loader import APP_NAME
from howler.common.logging import get_logger, log_with_traceback
from howler.config import QUOTA_TRACKER, get_version
from howler.models.base import HowlerBaseModel
from howler.utils.constants import TESTING
from howler.utils.str_utils import safe_str

API_PREFIX = "/api"
RAW_API_COUNTER = Counter(
    f"{APP_NAME.replace('-', '_')}_http_requests_total",
    "HTTP Requests broken down by method, path, and status",
    ["method", "path", "status"],
)

logger = get_logger(__file__)


class DocumentedBlueprint(Blueprint):
    """A Flask blueprint with a description for the API documentation."""

    def __init__(self, *args: Any, doc: str = "", **kwargs: Any):
        """Create the blueprint.

        Args:
            *args: Positional arguments for the Flask blueprint.
            doc: Description shown in the API documentation.
            **kwargs: Keyword arguments for the Flask blueprint.
        """
        super().__init__(*args, **kwargs)
        self._doc = doc


def make_subapi_blueprint(name: str, api_version: int = 1, doc: str = "") -> DocumentedBlueprint:
    """Create a flask Blueprint for a subapi in a standard way.

    Args:
        name: Name of the subapi, used in its URL.
        api_version: API version the subapi belongs to.
        doc: Description shown in the API documentation.

    Returns:
        The blueprint for the subapi.
    """
    full_name = f"v{api_version}_{name}"
    return DocumentedBlueprint(
        full_name, full_name, url_prefix="/".join([API_PREFIX, f"v{api_version}", name]), doc=doc
    )


def deprecation_headers(response: Response, sunset: str) -> Response:
    """Mark a response as deprecated.

    Args:
        response: Response to annotate.
        sunset: Advertised retirement date.
    """
    response.headers["Deprecation"] = "true"
    response.headers["Sunset"] = sunset
    return response


def _log_api_exception(err: Exception) -> None:
    """Log an exception with its original traceback, even outside its active handler."""
    _, active_exception, active_trace = exc_info()
    trace = err.__traceback__ or active_trace

    if trace is None:
        logger.error("Exception: %s", err)
    elif active_exception is err and active_trace is trace:
        log_with_traceback(trace, "Exception", is_exception=True)
    else:
        logger.error("Exception", exc_info=(type(err), err, trace))


def _coerce_response_data(data: Any) -> Any:
    """Convert Howler model responses into JSON-serializable primitives."""
    if isinstance(data, HowlerBaseModel):
        return data.as_primitives()

    if isinstance(data, list) and data and isinstance(data[0], HowlerBaseModel):
        return [item.as_primitives() for item in data]

    return data


def _make_api_response(
    data: Any,
    err: str | Exception = "",
    warnings: list[str] | None = None,
    status_code: int = 200,
    cookies: Any = None,
) -> Response:
    if not warnings:
        warnings = []

    quota_user = flsk_session.pop("quota_user", None)
    quota_set = flsk_session.pop("quota_set", False)
    if quota_user and quota_set and not request.path.startswith("/api/v1/clue"):
        QUOTA_TRACKER.end(quota_user)

    if isinstance(err, Exception):  # pragma: no cover
        _log_api_exception(err)
        err = str(err)

    data = _coerce_response_data(data)

    resp = make_response(
        jsonify(
            {
                "api_response": data,
                "api_error_message": err,
                "api_warning": warnings,
                "api_server_version": get_version(),
                "api_status_code": status_code,
            }
        ),
        status_code,
    )

    if isinstance(cookies, dict):
        for k, v in cookies.items():
            resp.set_cookie(k, v, secure=True, httponly=True, samesite="Lax")

    RAW_API_COUNTER.labels(request.method, str(request.url_rule), status_code).inc()
    if not TESTING:
        logger.info("%s %s - %s", request.method, request.path, status_code)

    return resp


# Some helper functions for make_api_response

DEFAULT_DATA = {True: {"success": True}, False: {"success": False}}


def ok(
    data: Any = DEFAULT_DATA[True],
    cookies: Any = None,
    *,
    warnings: list[str] | None = None,
):
    """Return a response with status code 200 and optional warnings.

    Args:
        data: The response payload.
        cookies: Cookies to set on the response.
        warnings: Warnings to place in the standard API response envelope.
    """
    return _make_api_response(data, warnings=warnings, status_code=200, cookies=cookies)


def created(
    data: Any = DEFAULT_DATA[True],
    warnings: list[str] = [],
    cookies: Any = None,
):
    """Return a response with status code 201 and optional warnings.

    Args:
        data: The response payload.
        warnings: Warnings to place in the standard API response envelope.
        cookies: Cookies to set on the response.
    """
    return _make_api_response(data, warnings=warnings, status_code=201, cookies=cookies)


def accepted(data=DEFAULT_DATA[True], cookies=None):
    """Returns response with status code 202"""
    return _make_api_response(data, status_code=202, cookies=cookies)


def no_content(data=None, cookies=None):
    """Returns response with status code 204"""
    return _make_api_response(data or DEFAULT_DATA[True], status_code=204, cookies=cookies)


def not_modified(data=DEFAULT_DATA[True], cookies=None):
    """Returns response with status code 304"""
    return _make_api_response(data, status_code=304, cookies=cookies)


def bad_request(data: Any = DEFAULT_DATA[False], err: str = "", cookies: Any = None, warnings: list[str] | None = None):
    """Returns response with status code ies"""
    return _make_api_response(data, err, status_code=400, cookies=cookies, warnings=warnings)


def unauthorized(data: Any = DEFAULT_DATA[False], err: str | Exception = "", cookies: Any = None) -> Response:
    """Returns response with status code 401"""
    return _make_api_response(data, err, status_code=401, cookies=cookies)


def forbidden(data=DEFAULT_DATA[False], err="", cookies=None):
    """Returns response with status code 403"""
    return _make_api_response(data, err, status_code=403, cookies=cookies)


def not_found(data: Any = DEFAULT_DATA[False], err: str = "", cookies: Any = None) -> Response:
    """Returns response with status code 404"""
    return _make_api_response(data, err, status_code=404, cookies=cookies)


def conflict(data: Any = DEFAULT_DATA[False], err: str = "", cookies: Any = None) -> Response:
    """Returns response with status code 409"""
    return _make_api_response(data, err, status_code=409, cookies=cookies)


def precondition_failed(data=DEFAULT_DATA[False], err="", cookies=None):
    """Returns response with status code 412"""
    return _make_api_response(data, err, status_code=412, cookies=cookies)


def teapot(data={**DEFAULT_DATA[False], "teapot": True}, err="", cookies=None):
    """Returns response with status code 418"""
    return _make_api_response(data, err, status_code=418, cookies=cookies)


def too_many_requests(data=DEFAULT_DATA[False], err="", cookies=None):
    """Returns response with status code 429"""
    return _make_api_response(data, err, status_code=429, cookies=cookies)


def internal_error(
    data={**DEFAULT_DATA[False]},
    err="Something went wrong. Contact an administrator.",
    cookies=None,
):
    """Returns response with status code 500"""
    return _make_api_response(data, err, status_code=500, cookies=cookies)


def not_implemented(
    data={**DEFAULT_DATA[False]},
    err="Something went wrong. Contact an administrator.",
    cookies=None,
):
    """Returns response with status code 501"""
    return _make_api_response(data, err, status_code=501, cookies=cookies)


def bad_gateway(
    data={**DEFAULT_DATA[False]},
    err="Something went wrong. Contact an administrator.",
    cookies=None,
):
    """Returns response with status code 502"""
    return _make_api_response(data, err, status_code=502, cookies=cookies)


def service_unavailable(
    data={**DEFAULT_DATA[False]},
    err="Something went wrong. Contact an administrator.",
    cookies=None,
):
    """Returns response with status code 503"""
    return _make_api_response(data, err, status_code=503, cookies=cookies)


def make_file_response(data, name, size, status_code=200, content_type="application/octet-stream"):
    """Returns file response with arbitrary status code"""
    quota_user = flsk_session.pop("quota_user", None)
    quota_set = flsk_session.pop("quota_set", False)
    if quota_user and quota_set:
        QUOTA_TRACKER.end(quota_user)

    response = make_response(data, status_code)
    response.headers["Content-Type"] = content_type
    response.headers["Content-Length"] = size
    response.headers["Content-Disposition"] = f'attachment; filename="{safe_str(name)}"'
    return response


def stream_file_response(reader, name, size, status_code=200):
    """Returns stream response with arbitrary status code"""
    quota_user = flsk_session.pop("quota_user", None)
    quota_set = flsk_session.pop("quota_set", False)
    if quota_user and quota_set:
        QUOTA_TRACKER.end(quota_user)

    chunk_size = 65535

    def generate():
        reader.seek(0)
        while True:
            data = reader.read(chunk_size)
            if not data:
                break
            yield data
        reader.close()

    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": size,
        "Content-Disposition": f'attachment; filename="{safe_str(name)}"',
    }
    return Response(generate(), status=status_code, headers=headers)


def make_binary_response(data, size, status_code=200):
    """Returns binary response with arbitrary status code"""
    quota_user = flsk_session.pop("quota_user", None)
    quota_set = flsk_session.pop("quota_set", False)
    if quota_user and quota_set:
        QUOTA_TRACKER.end(quota_user)

    response = make_response(data, status_code)
    response.headers["Content-Type"] = "application/octet-stream"
    response.headers["Content-Length"] = size
    return response


def stream_binary_response(reader, status_code=200):
    """Returns streamed binary response with arbitrary status code"""
    quota_user = flsk_session.pop("quota_user", None)
    quota_set = flsk_session.pop("quota_set", False)
    if quota_user and quota_set:
        QUOTA_TRACKER.end(quota_user)

    chunk_size = 4096

    def generate():
        reader.seek(0)
        while True:
            data = reader.read(chunk_size)
            if not data:
                break
            yield data

    return Response(generate(), status=status_code, mimetype="application/octet-stream")
