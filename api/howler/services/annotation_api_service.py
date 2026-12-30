"""Shared request handling for versioned annotation mutations."""

from collections.abc import Callable
from functools import wraps
from typing import Any, cast

from flask import request

from howler.api import bad_request, conflict, forbidden, not_found
from howler.common.exceptions import ForbiddenException, HowlerValueError, NotFoundException, VersionConflict
from howler.datastore.exceptions import VersionConflictException
from howler.services import etag_service


def mutation_endpoint(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Apply the common annotation existence, ETag and error handling contract.

    Args:
        handler: Route function that performs one annotation mutation.

    Returns:
        A route wrapper that checks the loaded record and maps mutation errors to API responses.
    """

    @wraps(handler)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        record = kwargs.get("record")
        server_version = kwargs.get("server_version")
        if record is None or server_version is None:
            return not_found(err="Annotation does not exist")

        try:
            etag_service.validate_if_match(cast(str, server_version), request.headers.get("If-Match"), "Annotation")
            return handler(*args, **kwargs)
        except ForbiddenException as exc:
            return forbidden(err=str(exc))
        except NotFoundException as exc:
            return not_found(err=str(exc))
        except HowlerValueError as exc:
            return bad_request(err=str(exc))
        except VersionConflict as exc:
            return conflict(err=exc.message)
        except VersionConflictException:
            return conflict(err="Annotation version conflict")

    return wrapped
