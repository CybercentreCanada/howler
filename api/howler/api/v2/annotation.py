"""Create and read AIM annotations."""

from typing import Any, Literal, cast

from flask import request

from howler.api import bad_request, conflict, created, forbidden, make_subapi_blueprint, not_found, ok
from howler.api.v1.utils.etag import add_etag
from howler.api.v1.utils.params import parse_parameters, parse_refresh
from howler.common.exceptions import ForbiddenException, HowlerValueError, NotFoundException, VersionConflict
from howler.common.swagger import generate_swagger_docs
from howler.datastore.exceptions import SearchException, VersionConflictException
from howler.odm.models.annotation import Annotation
from howler.odm.models.user import User
from howler.security.login import api_login
from howler.services import annotation_link_service, annotation_service, etag_service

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
        data = annotation_link_service.parse_create_payload(request.get_data())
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
@annotation_api.route("/", methods=["DELETE"], strict_slashes=False)
@api_login(required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def delete_annotations(
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Delete annotations individually after checking each owner/admin permission."""
    if not request.is_json:
        return bad_request(err="annotation: expected an object with an ids list")
    raw_body: Any = cast(Any, request.get_json(silent=True))
    if not isinstance(raw_body, dict):
        return bad_request(err="annotation: expected an object with an ids list")
    ids_data = cast(dict[str, Any], raw_body).get("ids")
    if not isinstance(ids_data, list) or not ids_data:
        return bad_request(err="annotation.ids: must be a non-empty list")
    annotation_ids: list[str] = []
    for annotation_id in cast(list[Any], ids_data):
        if not isinstance(annotation_id, str) or not annotation_id:
            return bad_request(err="annotation.ids: all IDs must be non-empty strings")
        annotation_ids.append(annotation_id)

    results = annotation_service.delete_annotations(annotation_ids, user=user, refresh=refresh)
    return ok({"results": results})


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
    return ok(annotation_link_service.serialize_details(record.as_primitives()))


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


@generate_swagger_docs()
@annotation_api.route("/<id>", methods=["PATCH"])
@api_login(required_priv=["W"])
@api_login(required_priv=["R"], audit=False, enforce_quota=False)
@add_etag(getter=annotation_service.get_annotation, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def update_annotation(
    id: str,
    user: User,
    record: Annotation | None = None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Edit an annotation's editable fields."""
    if record is None or server_version is None:
        return not_found(err="Annotation does not exist")
    try:
        etag_service.validate_if_match(server_version, request.headers.get("If-Match"), "Annotation")
    except VersionConflict as exc:
        return conflict(err=exc.message)
    if not request.is_json:
        return bad_request(err="annotation: must be a JSON object")
    raw_data: Any = cast(Any, request.get_json(silent=True))
    if not isinstance(raw_data, dict):
        return bad_request(err="annotation: must be a JSON object")
    data = cast(dict[str, Any], raw_data)

    try:
        updated, version = annotation_service.update_annotation(
            record, server_version, data, user=user, refresh=refresh
        )
    except ForbiddenException as exc:
        return forbidden(err=str(exc))
    except HowlerValueError as exc:
        return bad_request(err=str(exc))
    except VersionConflict as exc:
        return conflict(err=exc.message)
    except VersionConflictException:
        return conflict(err="Annotation version conflict")
    return ok(updated), version


@generate_swagger_docs()
@annotation_api.route("/<id>/verdict", methods=["PUT"])
@api_login(required_priv=["W"], required_type=ANNOTATION_CREATE_TYPES)
@api_login(required_priv=["R"], required_type=ANNOTATION_CREATE_TYPES, audit=False, enforce_quota=False)
@add_etag(getter=annotation_service.get_annotation, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def vote_annotation(
    id: str,
    user: User,
    record: Annotation | None = None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Add or replace the caller's verdict on an annotation.

    Args:
        id: Annotation identifier.
        user: Authenticated voter.
        record: The readable annotation loaded with its version by the ETag decorator.
        server_version: Current annotation version from the ETag decorator.
        refresh: Datastore refresh policy.
        kwargs: Additional request arguments injected by decorators.
    """
    if record is None or server_version is None:
        return not_found(err="Annotation does not exist")
    try:
        etag_service.validate_if_match(server_version, request.headers.get("If-Match"), "Annotation")
    except VersionConflict as exc:
        return conflict(err=exc.message)
    if not request.is_json:
        return bad_request(err="verdict: must be a JSON object")
    raw_data: Any = cast(Any, request.get_json(silent=True))
    if not isinstance(raw_data, dict):
        return bad_request(err="verdict: must be a JSON object")
    data = cast(dict[str, Any], raw_data)
    invalid_fields = set(data) - {"vote", "rationale", "voter", "timestamp", "outdated"}
    if invalid_fields:
        field = sorted(invalid_fields)[0]
        return bad_request(err=f"verdict.{field}: field is not editable")

    try:
        updated, version = annotation_service.vote_annotation(
            record,
            server_version,
            vote=data.get("vote"),
            rationale=data.get("rationale"),
            user=user,
            refresh=refresh,
        )
    except ForbiddenException as exc:
        return forbidden(err=str(exc))
    except HowlerValueError as exc:
        return bad_request(err=str(exc))
    except VersionConflict as exc:
        return conflict(err=exc.message)
    except VersionConflictException:
        return conflict(err="Annotation version conflict")
    return ok(updated), version


@generate_swagger_docs()
@annotation_api.route("/<id>/verdict", methods=["DELETE"])
@api_login(required_priv=["W"], required_type=ANNOTATION_CREATE_TYPES)
@api_login(required_priv=["R"], required_type=ANNOTATION_CREATE_TYPES, audit=False, enforce_quota=False)
@add_etag(getter=annotation_service.get_annotation, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def delete_own_verdict(
    id: str,
    user: User,
    record: Annotation | None = None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Remove the caller's own verdict from an annotation.

    Args:
        id: Annotation identifier.
        user: Authenticated voter.
        record: The readable annotation loaded with its version by the ETag decorator.
        server_version: Current annotation version from the ETag decorator.
        refresh: Datastore refresh policy.
        kwargs: Additional request arguments injected by decorators.
    """
    if record is None or server_version is None:
        return not_found(err="Annotation does not exist")
    try:
        etag_service.validate_if_match(server_version, request.headers.get("If-Match"), "Annotation")
    except VersionConflict as exc:
        return conflict(err=exc.message)

    try:
        updated, version = annotation_service.delete_verdict(record, server_version, user=user, refresh=refresh)
    except ForbiddenException as exc:
        return forbidden(err=str(exc))
    except VersionConflict as exc:
        return conflict(err=exc.message)
    except VersionConflictException:
        return conflict(err="Annotation version conflict")
    return ok(updated), version


@generate_swagger_docs()
@annotation_api.route("/<id>/verdict/<voter>", methods=["DELETE"])
@api_login(required_priv=["W"], required_type=["admin"])
@api_login(required_priv=["R"], required_type=["admin"], audit=False, enforce_quota=False)
@add_etag(getter=annotation_service.get_annotation, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def delete_voter_verdict(
    id: str,
    voter: str,
    user: User,
    record: Annotation | None = None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Remove a voter's verdict as an administrator.

    Args:
        id: Annotation identifier.
        voter: Username whose verdict is being removed.
        user: Authenticated administrator.
        record: The readable annotation loaded with its version by the ETag decorator.
        server_version: Current annotation version from the ETag decorator.
        refresh: Datastore refresh policy.
        kwargs: Additional request arguments injected by decorators.
    """
    if record is None or server_version is None:
        return not_found(err="Annotation does not exist")
    try:
        etag_service.validate_if_match(server_version, request.headers.get("If-Match"), "Annotation")
    except VersionConflict as exc:
        return conflict(err=exc.message)

    try:
        updated, version = annotation_service.delete_verdict(
            record, server_version, user=user, voter=voter, refresh=refresh
        )
    except ForbiddenException as exc:
        return forbidden(err=str(exc))
    except VersionConflict as exc:
        return conflict(err=exc.message)
    except VersionConflictException:
        return conflict(err="Annotation version conflict")
    return ok(updated), version


@generate_swagger_docs()
@annotation_api.route("/<id>/lock", methods=["POST"])
@api_login(required_priv=["W"])
@api_login(required_priv=["R"], audit=False, enforce_quota=False)
@add_etag(getter=annotation_service.get_annotation, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def lock_annotation(
    id: str,
    user: User,
    record: Annotation | None = None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Lock an annotation as its owner."""
    if record is None or server_version is None:
        return not_found(err="Annotation does not exist")
    try:
        etag_service.validate_if_match(server_version, request.headers.get("If-Match"), "Annotation")
    except VersionConflict as exc:
        return conflict(err=exc.message)

    try:
        updated, version = annotation_service.lock_annotation(record, server_version, user=user, refresh=refresh)
    except ForbiddenException as exc:
        return forbidden(err=str(exc))
    except VersionConflict as exc:
        return conflict(err=exc.message)
    except VersionConflictException:
        return conflict(err="Annotation version conflict")
    return ok(updated), version


@generate_swagger_docs()
@annotation_api.route("/<id>/lock", methods=["DELETE"])
@api_login(required_priv=["W"])
@api_login(required_priv=["R"], audit=False, enforce_quota=False)
@add_etag(getter=annotation_service.get_annotation, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def unlock_annotation(
    id: str,
    user: User,
    record: Annotation | None = None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Unlock an annotation as an administrator."""
    if record is None or server_version is None:
        return not_found(err="Annotation does not exist")
    try:
        etag_service.validate_if_match(server_version, request.headers.get("If-Match"), "Annotation")
    except VersionConflict as exc:
        return conflict(err=exc.message)

    try:
        updated, version = annotation_service.unlock_annotation(record, server_version, user=user, refresh=refresh)
    except ForbiddenException as exc:
        return forbidden(err=str(exc))
    except VersionConflict as exc:
        return conflict(err=exc.message)
    except VersionConflictException:
        return conflict(err="Annotation version conflict")
    return ok(updated), version


@generate_swagger_docs()
@annotation_api.route("/<id>/recapture", methods=["POST"])
@api_login(required_priv=["W"])
@api_login(required_priv=["R"], audit=False, enforce_quota=False)
@add_etag(getter=annotation_service.get_annotation, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def recapture_annotation(
    id: str,
    user: User,
    record: Annotation | None = None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Refresh an annotation's captured value and optionally replace its range."""
    if record is None or server_version is None:
        return not_found(err="Annotation does not exist")
    try:
        etag_service.validate_if_match(server_version, request.headers.get("If-Match"), "Annotation")
    except VersionConflict as exc:
        return conflict(err=exc.message)

    try:
        new_range = annotation_link_service.parse_recapture_body(request.get_data(), is_json=request.is_json)
        updated, version = annotation_service.recapture_annotation(
            record, server_version, user=user, new_range=new_range, refresh=refresh
        )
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
    return ok(updated), version
