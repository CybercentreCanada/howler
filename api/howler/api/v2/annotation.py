"""Create and read AIM annotations."""

from typing import Any, Literal

from flask import request

from howler.api import bad_request, conflict, created, make_subapi_blueprint, not_found, ok
from howler.api.v1.utils.etag import add_etag
from howler.api.v1.utils.params import parse_parameters, parse_refresh
from howler.common.exceptions import HowlerValueError, NotFoundException
from howler.common.swagger import generate_swagger_docs
from howler.datastore.exceptions import SearchException, VersionConflictException
from howler.odm.models.annotation import Annotation
from howler.odm.models.user import User
from howler.security.login import api_login
from howler.services import annotation_service

annotation_api = make_subapi_blueprint("annotation", api_version=2)
annotation_api._doc = "Create and read annotations on hits and events"  # type: ignore

ANNOTATION_CREATE_TYPES = ["admin", "user", "automation_basic", "automation_advanced"]


@generate_swagger_docs()
@annotation_api.route("/", methods=["POST"], strict_slashes=False)
@api_login(required_priv=["W"], required_type=ANNOTATION_CREATE_TYPES)
# required_priv is "any of", so a second check is needed to require read as well as write.
@api_login(required_priv=["R"], required_type=ANNOTATION_CREATE_TYPES, audit=False, enforce_quota=False)
@parse_parameters(refresh=parse_refresh)
@add_etag()
def create_annotation(user: User, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs: Any):
    """Create one or more annotations on hits or events.

    Automation-only accounts can also create annotations, but cannot use the analyst source method.
    The account needs both read and write privilege, because the response includes the captured target content.

    Variables:
    None

    Optional Arguments:
    refresh => Refresh the annotation index after writing

    Data Block:
    {
        "link": "$hit:targetId:message",
        "rationale": "Why this field matters",
        "source": {"method": "analyst"}
    }

    A list of up to the configured annotation bulk-create limit may be sent instead.
    Bulk validation errors are returned under ``api_response.errors`` by item index.

    Result Example:
    {
        "annotation_id": "6RRpmAABvOxqpANH",
        "link": {"type": "hit", "id": "targetId", "field": "message", "ref": "$hit:targetId:message"},
        "source": {"method": "analyst", "name": "analyst1"}
    }
    """
    if not request.is_json:
        return bad_request(err="annotation: must be a JSON object or array")
    try:
        data = annotation_service.parse_create_payload(request.get_data())
        if isinstance(data, list):
            annotations, errors = annotation_service.create_annotations(data, user=user, refresh=refresh)
            if errors:
                return bad_request({"errors": errors}, err="One or more annotations are invalid")
            return created(annotations)

        annotation, version = annotation_service.create_annotation(data, user=user, refresh=refresh)
    except NotFoundException as exc:
        return not_found(err=str(exc))
    except HowlerValueError as exc:
        return bad_request(err=str(exc))
    except VersionConflictException:
        return conflict(err="Annotation version conflict")
    return created(annotation), version


@generate_swagger_docs()
@annotation_api.route("/<id>", methods=["GET"])
@api_login(required_priv=["R"])
@add_etag(getter=annotation_service.get_annotation)
def get_annotation(id: str, user: User, record: Annotation | None = None, **kwargs: Any):
    """Read an annotation, including the original snapshot and change log.

    Variables:
    id => The annotation ID

    Arguments:
    None

    Result Example:
    {
        "annotation_id": "6RRpmAABvOxqpANH",
        "snapshot": {"locked": false, "original_state": "Full field text"},
        "log": []
    }
    """
    if record is None:
        return not_found(err="Annotation does not exist")
    return ok(annotation_service.serialize_details(record.as_primitives()))


@generate_swagger_docs()
@annotation_api.route("/<target_type>/<target_id>", methods=["GET"])
@api_login(required_priv=["R"])
def list_target_annotations(target_type: str, target_id: str, user: User, **kwargs: Any):
    """List annotations attached to a readable hit or event.

    Variables:
    target_type => The target type (hit or event)
    target_id => The target record ID

    Optional Arguments:
    offset => Number of matching annotations to skip
    rows => Maximum number of annotations to return (default 25)
    sort => Sort expression (default created asc)
    fl => Comma-separated annotation fields to return
    field => Exact link field to filter by

    Args:
        target_type: The target type (hit or event).
        target_id: The target record ID.
        user: Authenticated reader.
    """
    if target_type not in ("hit", "event"):
        return not_found(err="Target does not exist")

    try:
        result = annotation_service.list_target_annotations(
            target_type,
            target_id,
            user=user,
            offset=request.args.get("offset", 0, type=int),
            rows=request.args.get("rows", 25, type=int),
            sort=request.args.get("sort", "created asc", type=str),
            fl=request.args.get("fl", type=str),
            field=request.args.get("field", type=str),
        )
    except NotFoundException as exc:
        return not_found(err=str(exc))
    except HowlerValueError as exc:
        return bad_request(err=str(exc))
    except SearchException as exc:
        return bad_request(err=str(exc))

    return ok(result)
