import difflib
import json
from typing import Any, Literal, cast

from flask import request
from mergedeep import Strategy, merge

from howler.api import (
    bad_request,
    conflict,
    created,
    forbidden,
    internal_error,
    make_subapi_blueprint,
    no_content,
    not_found,
    ok,
)
from howler.api.search_utils import issue_scroll_token, resolve_deep_paging_id
from howler.api.v1.utils.etag import add_etag
from howler.api.v1.utils.params import parse_parameters, parse_refresh
from howler.common.exceptions import (
    HowlerException,
    HowlerValueError,
    InvalidDataException,
    NotFoundException,
)
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.common.swagger import generate_swagger_docs
from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import DataStoreException, InvalidScrollTokenException, VersionConflictException
from howler.datastore.operations import OdmHelper, OdmUpdateOperation
from howler.helper.workflow import WorkflowException
from howler.odm.models.hit import Hit
from howler.odm.models.howler_data import Comment, HitStatusTransition
from howler.odm.models.log import LogOperationType
from howler.odm.models.user import User
from howler.security.login import api_login
from howler.security.utils import is_classification_accessible, validate_bulk_operation_targets
from howler.services import (
    aim_validation_service,
    hit_service,
    ingest_service,
    post_write_service,
    user_service,
)
from howler.utils.constants import DEBUG_FORCE_REFRESH
from howler.utils.str_utils import sanitize_lucene_query

MAX_COMMENT_LEN = 5000

SUB_API = "hit"
hit_api = make_subapi_blueprint(SUB_API, api_version=1)
hit_api._doc = "Manage the different hits in the system"  # type: ignore

FIELDS = Hit.flat_fields()

logger = get_logger(__file__)

hit_helper = OdmHelper(Hit)


@generate_swagger_docs()
@hit_api.route("/", methods=["POST"])
@api_login(required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def create_hits(user: User, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs):
    """Create hits.

    Variables:
    None

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        [
            {
                ...hit
            },
            {
                ...hit
            }
        ]
    }

    Result Example:
    {
        "valid": [
            {
                ...hit
            },
            {
                ...hit
            }
        ],
        "invalid": [
            {
                "input": { ...hit },
                "error": "Id already exists"
            },
            {
                "input": { ...hit },
                "error": "Object 'HowlerData' expected a parameter named: score"
            }
        ]
    }
    """
    hits = request.json

    if hits is None:
        return bad_request(err="No hits were sent.")

    response_body: dict[str, list[Any]] = {"valid": [], "invalid": []}
    odms = []
    ignore_extra_values: bool = bool(request.args.get("ignore_extra_values", False, type=lambda v: v.lower() == "true"))
    logger.debug("ignore_extra_values = %s", ignore_extra_values)
    warnings = []
    for hit in hits:
        try:
            odm, _warnings = hit_service.convert_hit(
                hit, unique=True, user=user, ignore_extra_values=ignore_extra_values
            )

            response_body["valid"].append(odm.as_primitives())
            odms.append(odm)
            warnings.extend(_warnings)
        except HowlerException as e:
            logger.warning("%s when saving new hit!", type(e).__name__)
            logger.warning(e)
            response_body["invalid"].append({"input": hit, "error": str(e)})

    if len(response_body["invalid"]) == 0:
        if len(odms) > 0:
            for odm in odms:
                # Ensure all ids are consistent
                if odm.event is not None:
                    odm.event.id = odm.howler.id

            with post_write_service.deferred() as pending:
                written_odms = hit_service.create_hits(
                    odms, user=user, refresh="true" if DEBUG_FORCE_REFRESH else refresh
                )

            warnings.extend(pending.warnings)
            written_ids, _, skipped_warnings = ingest_service.collect_unwritten_warnings(
                odms, written_odms, label="Hit"
            )
            warnings.extend(skipped_warnings)
            response_body["valid"] = [hit for hit in response_body["valid"] if hit["howler"]["id"] in written_ids]

        response_body["warnings"] = warnings

        return created(response_body, warnings=warnings)
    else:
        err_msg = ", ".join(item["error"] for item in response_body["invalid"])

        return bad_request(response_body, err=err_msg, warnings=warnings)


@generate_swagger_docs()
@hit_api.route("/", methods=["DELETE"])
@api_login(required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def delete_hits(user: User, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs):
    """Delete hits.

    Variables:
    None

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    [
        hitId, hitId, hitId
    ]

    Result Example:
    {
     "success": True             # Deleting the hits succeded
    }
    """
    hit_ids = request.json

    if hit_ids is None:
        return bad_request(err="No hit ids were sent.")

    if "admin" not in user["type"]:
        return forbidden(err="Cannot delete hit, only admin is allowed to delete")

    hit_ids = set(hit_ids)
    non_existing_hit_ids = [hit_id for hit_id in hit_ids if not hit_service.exists(hit_id)]

    if non_existing_hit_ids:
        return not_found(err=f"Hit id(s) {', '.join(non_existing_hit_ids)} do not exist.")

    hit_service.delete_hits(hit_ids, refresh=refresh)

    return no_content()


@generate_swagger_docs()
@hit_api.route("/validate", methods=["POST"])
def validate_hits(**kwargs):
    """Validates hits.

    Variables:
    None

    Arguments:
    None

    Data Block:
    {
        [
            {
                ...hit
            },
            {
                ...hit
            }
        ]
    }

    Result Example:
    {
        "valid": [
            {
                ...hit
            },
            {
                ...hit
            }
        ],
        "invalid": [
            {
                "input": { ...hit },
                "error": "Id already exists"
            },
            {
                "input": { ...hit },
                "error": "Object 'HowlerData' expected a parameter named: score"
            }
        ]
    }
    """
    hits = request.json

    if hits is None:
        return bad_request(err="No hits were sent.")

    validation: dict[str, list[dict[str, Any]]] = {"valid": [], "invalid": []}

    for hit in hits:
        try:
            hit_service.convert_hit(hit, unique=True)
            validation["valid"].append(hit)
        except HowlerException as e:
            validation["invalid"].append({"input": hit, "error": str(e)})

    return ok(validation)


@generate_swagger_docs()
@hit_api.route("/<id>", methods=["GET"])
@api_login(audit=True, required_priv=["R"])
@add_etag(getter=hit_service.get_hit)
def get_hit(id: str, server_version: str, record: Hit | None, user: User, **kwargs):
    """Get a hit.

    Variables:
    id       => Id of the hit you would like to get

    Arguments:
    None

    Result Example:
    https://github.com/CybercentreCanada/howler-api/blob/main/howler/odm/models/hit.py
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    hit = record.as_primitives()
    if "metadata" in request.args:
        raw_metadata = request.args.get("metadata", default="", type=str)
        metadata = raw_metadata.split(",")

        if len(metadata) > 0:
            hit_service.augment_metadata(
                hit, metadata, user, fl=request.args.get("fl", type=str) or None, target_types={"hit"}
            )

    return ok(hit), server_version


@generate_swagger_docs()
@hit_api.route("/<id>/overwrite", methods=["PUT"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def overwrite_hit(
    id: str,
    user: User,
    record: Hit | None,
    server_version: str,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs,
):
    """Overwrite a hit.

    Instead of providing a list of operations to run, provide a partial hit object to overwrite many fields at once.

    Unchanged ``howler.aim`` fields may be sent back unchanged. A tier override reason may be edited on its own
    while an override is active; changing only the reason still updates the record and audit log.

    Variables:
    id       => Id of the hit you would like to update

    Arguments:
    replace => Should lists of values be replaced or merged?

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        ...hit
    }

    Result Example:
    https://github.com/CybercentreCanada/howler-api/blob/main/howler/odm/models/hit.py
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    new_fields = request.json

    if not isinstance(new_fields, dict):
        return bad_request(err="The JSON payload must be a subset of a valid Hit object.")
    new_fields = cast(dict[str, Any], new_fields)

    try:
        flattened_new_fields = cast(dict[str, Any], cast(Any, hit_service.flatten)(new_fields))
        ingest_service.validate_howler_id_unchanged(flattened_new_fields, id)

        new_hit = cast(
            dict[str, Any],
            merge(
                hit_service.flatten(record.as_primitives(), odm=Hit),
                flattened_new_fields,
                strategy=Strategy.REPLACE
                if bool(request.args.get("replace", False, type=lambda v: v.lower() == "true"))
                else Strategy.ADDITIVE,
            ),
        )
        new_hit, _ = aim_validation_service.prepare_aim_overwrite(
            record.as_primitives(), new_fields, new_hit, allow_tier_override=False
        )
        ingest_service.validate_howler_id_unchanged({"howler.id": new_hit.get("howler.id")}, id)

        if not is_classification_accessible(user, new_hit.get("classification")):
            return bad_request(err=f"Cannot set classification to {new_hit.get('classification')}")

        new_hit, new_version = hit_service.save_hit(Hit(new_hit), server_version, refresh=refresh, user=user)

        return ok(new_hit), new_version
    except HowlerValueError as e:
        return bad_request(err=e.message)


@generate_swagger_docs()
@hit_api.route("/<id>/update", methods=["PUT"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def update_hit(
    id: str,
    user: User,
    record: Hit | None,
    server_version: str,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs,
):
    """Update a hit.

    A tier override reason may be edited on its own while an override is active; changing only the reason still
    updates the record and audit log.

    Variables:
    id       => Id of the hit you would like to update

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    [
        ("SET", "howler.assignment", "user"),
        ("REMOVE", "howler.labels.generic", "some_label")
    ]

    Result Example:
    https://github.com/CybercentreCanada/howler-api/blob/main/howler/odm/models/hit.py
    """
    if not (record and is_classification_accessible(user, record.classification)):
        return not_found(err=f"Hit {id} does not exist")

    try:
        attempted_operations = cast(list[tuple[str, str, Any]], request.json)
        validate_bulk_operation_targets(attempted_operations, allow_aim_override=True)

        operations: list[OdmUpdateOperation] = []

        explanation: list[str] = []

        for operation, key, value in attempted_operations:
            operations.append(OdmUpdateOperation(operation, key, value, silent=True))
            explanation.append(f"- `{operation}` - `{key}` - `{json.dumps(value)}`")

        operations.append(
            OdmUpdateOperation(
                ESCollection.UPDATE_APPEND,
                "howler.log",
                {
                    "timestamp": "NOW",
                    "previous_version": server_version,
                    "key": "howler.log",
                    "explanation": f"Hit updated by {user.uname}\n\n" + "\n".join(explanation),
                    "new_value": "N/A",
                    "previous_value": "None",
                    "type": LogOperationType.APPENDED,
                    "user": user.uname,
                },
                silent=True,
            )
        )

        # add_etag has already confirmed that the hit exists, so a delete during this request is not handled.
        new_hit, new_version = hit_service.update_hit(
            record.howler.id, operations, user, server_version, refresh=refresh, allow_tier_override=True
        )

        return ok(new_hit), new_version
    except HowlerValueError as e:
        return bad_request(err=e.message)


@generate_swagger_docs()
@hit_api.route("/update", methods=["PUT"])
@api_login(audit=False, required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def update_by_query(user: User, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs):
    """Update a set of hits using a query.

    Variables:
    None

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        "query": "howler.id:*",
        "operations": [
            ("SET", "howler.assignment", "user"),
            ("REMOVE", "howler.labels.generic", "some_label")
        ]
    }

    Operations targeting ``classification`` or its derived ``__access_*``
    fields are rejected: bulk updates run as datastore scripts and cannot keep
    the access-control bookkeeping fields consistent.

    Result Example:
    {
        "success": True
    }
    """
    data = cast(dict[str, Any], request.json)

    try:
        query = cast(str, data["query"])
        operations: list[OdmUpdateOperation] = []

        explanation: list[str] = []
        for operation, key, value in cast(list[tuple[str, str, Any]], data["operations"]):
            operations.append(OdmUpdateOperation(operation, key, value))
            explanation.append(f"- `{operation}` - `{key}` - `{json.dumps(value)}`")

        operations.append(
            OdmUpdateOperation(
                ESCollection.UPDATE_APPEND,
                "howler.log",
                {
                    "timestamp": "NOW",
                    "explanation": f"Hit updated by {user.uname}\n\n" + "\n".join(explanation),
                    "user": user.uname,
                },
            )
        )

        # Bulk updates run as datastore scripts and bypass ODM serialization, so
        # operations on classification/access-control fields cannot be applied safely.
        validate_bulk_operation_targets(operations)

        datastore().hit.update_by_query(
            query,
            operations,
            access_control=user_service.resolve_user_access_control(user),
            refresh=refresh,
        )

        return ok({"success": True})
    except (HowlerValueError, KeyError, DataStoreException) as e:
        return bad_request(err=str(e))
    except Exception as e:
        return internal_error(err=str(e))


@generate_swagger_docs()
@hit_api.route("/user", methods=["GET"])
@api_login(audit=True, required_priv=["R"])
def get_assigned_hits(user: User, **kwargs: Any):
    """Get hits assigned to the user.

    Variables:
    None

    Arguments:
    deep_paging_id   =>   ID of the next page or * to start deep paging
    offset           =>   Offset in the results
    rows             =>   Number of results per page
    sort             =>   How to sort the results (not available in deep paging)
    fl               =>   List of fields to return
    timeout          =>   Maximum execution time (ms)

    Result Example:
    {
        [
            hit1,
            hit2
        ]
    }

    When deep_paging_id is provided, the result includes the usual search metadata and a
    tokenized next_deep_paging_id, which can be passed back to retrieve the next page.

    https://github.com/CybercentreCanada/howler-api/blob/main/howler/odm/models/hit.py
    """
    uname = user.uname
    query = f"howler.assignment:{sanitize_lucene_query(uname)}"
    access_control = user_service.resolve_user_access_control(user)

    try:
        result = hit_service.search(
            query=query,
            deep_paging_id=resolve_deep_paging_id(user, "hit", request.args.get("deep_paging_id", None), query),
            offset=request.args.get("offset", 0, type=int),  # type: ignore[union-attr]
            rows=request.args.get("rows", None, type=int),  # type: ignore[union-attr]
            sort=request.args.get("sort", None, type=str),
            fl=request.args.get("fl", None, type=str),
            timeout=request.args.get("timeout", None, type=int),
            filters=[access_control] if access_control else None,
            as_obj=False,
        )
    except InvalidScrollTokenException:
        return forbidden(err="Invalid scroll ID for this user.")

    next_scroll_id = result.get("next_deep_paging_id")
    if next_scroll_id is not None:
        result["next_deep_paging_id"] = issue_scroll_token(user, "hit", next_scroll_id, query)

    # Keep the legacy list response unless the caller explicitly opts into deep paging.
    if request.args.get("deep_paging_id") is not None:
        return ok(result)

    return ok(result["items"])


@generate_swagger_docs()
@hit_api.route("/<id>/labels/<label_set>", methods=["PUT"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def add_label(
    id: str,
    label_set: str,
    user: User,
    record: Hit | None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs,
):
    """Add labels to a hit.

    Variables:
    id          => id of the hit to add labels to
    label_set   => the label set to add to

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        "value": ["label1", "label2"],        # Label values to add
    }

    Result Example:
    {
        "success": True             # Adding the label succeeded
    }
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    if f"howler.labels.{label_set}" not in record.flat_fields():
        return not_found(err=f"Label set {label_set} does not exist")

    label_data = request.json
    if not isinstance(label_data, dict):
        return bad_request("Invalid data format")

    labels: list[str] = label_data["value"]

    if not labels or len(labels) == 0:
        return bad_request(err="Labels were not provided")

    existing_labels = record[f"howler.labels.{label_set}"]

    if not set(labels).isdisjoint(set(existing_labels)):
        return bad_request(err=f"Cannot add duplicate labels: {set(labels) & set(existing_labels)}")

    # add_etag has already confirmed that the hit exists, so a delete during this request is not handled.
    hit_service.update_hit(
        id,
        [hit_helper.list_add(f"howler.labels.{label_set}", label) for label in labels],
        user=user,
        version=server_version,
        refresh="true" if DEBUG_FORCE_REFRESH else refresh,
        cause="add_label",
    )

    hit, version = hit_service.get_hit(id, as_odm=False, version=True)

    return ok(hit), version


@generate_swagger_docs()
@hit_api.route("/<id>/labels/<label_set>", methods=["DELETE"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
@parse_parameters(refresh=parse_refresh)
def remove_labels(
    id: str,
    label_set: str,
    user: User,
    record: Hit | None,
    server_version: str | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs,
):
    """Remove labels from a hit.

    Variables:
    id          => id of the hit to remove labels from
    label_set   => label_set the label set to remove from

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        "value": ["label1", "label2"],        # Label values to remove
    }

    Result Example:
    {
        "success": True             # Removing the labels succeeded
    }
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    if f"howler.labels.{label_set}" not in record.flat_fields():
        return not_found(err=f"Label set {label_set} does not exist")

    label_data = request.json
    if not isinstance(label_data, dict):
        return bad_request("Invalid data format")

    labels: list[str] = label_data["value"]

    if not labels or len(labels) == 0:
        return bad_request(err="Labels were not provided")

    # add_etag has already confirmed that the hit exists, so a delete during this request is not handled.
    hit_service.update_hit(
        id,
        [hit_helper.list_remove(f"howler.labels.{label_set}", label) for label in labels],
        user=user,
        version=server_version,
        refresh="true" if DEBUG_FORCE_REFRESH else refresh,
        cause="remove_label",
    )

    hit, version = hit_service.get_hit(id, as_odm=False, version=True)

    return ok(hit), version


@generate_swagger_docs()
@hit_api.route("/<id>/transition", methods=["POST"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=True)
@parse_parameters(refresh=parse_refresh)
def transition(
    id: str,
    user: User,
    record: Hit | None,
    server_version: str,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs: Any,
):
    """Transition a hit

    Variables:
    id          => id of the hit to transition

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        "transition": "release",        # Transition to execute
        "data": {},                 # Optional data used by the transition
    }

    Result Example:
    {
        ...hit            # The new data for the hit
    }
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    transition_data = request.json
    if not isinstance(transition_data, dict):
        return bad_request(err="Invalid data format")
    transition_data = cast(dict[str, Any], transition_data)

    transition = transition_data["transition"]
    transition_args = transition_data.get("data", {})
    if not isinstance(transition_args, dict):
        return bad_request(err="Invalid transition data")
    transition_args = cast(dict[str, Any], transition_args)
    # Automated status belongs to the action dispatcher, not request data.
    transition_args = {key: value for key, value in transition_args.items() if key != "automated"}
    kwargs.pop("automated", None)

    version: str | None = None
    if "If-Match" in request.headers:
        version = request.headers["If-Match"]
    else:
        logger.warning("User is mising version - no If-Match header in request.")
        version = server_version

    try:
        if transition not in HitStatusTransition.list():
            return bad_request(
                f"Transition '{transition}' not supported. Please use one of the following: "
                f"{HitStatusTransition.list()}"
            )

        # add_etag has already confirmed that the hit exists, so a delete during this request is not handled.
        hit, version = hit_service.transition_hit(
            id, transition, **kwargs, **transition_args, user=user, version=version, refresh=refresh
        )
    except (WorkflowException, DataStoreException, InvalidDataException) as e:
        return bad_request(err=str(e))
    except VersionConflictException as e:
        return conflict(err=str(e))
    except HowlerException as e:
        return internal_error(err=str(e))

    return ok(hit), version


@generate_swagger_docs()
@hit_api.route("/<id>/comments/<comment_id>", methods=["GET"])
@api_login(audit=False, required_priv=["R"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
def get_comment(
    id: str,
    comment_id: str,
    record: Hit | None,
    server_version: str,
    **kwargs,
):
    """Get a comment associated with a particular hit

    Variables:
    id          => id of the hit corresponding to the comment
    comment_id  => the id of the comment to get

    Optional Arguments:
    None

    Result Example:
    See: https://github.com/CybercentreCanada/howler-api/blob/main/howler/odm/models/howler_data.py#L17
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    comment: Comment | None = next((c for c in record.howler.comment if c.id == comment_id), None)

    if not comment:
        return not_found(err=f"Comment {comment_id} does not exist")

    return ok(comment), server_version


@generate_swagger_docs()
@hit_api.route("/<id>/comments", methods=["POST"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
def add_comment(id: str, user: User, record: Hit | None, server_version: str | None = None, **kwargs):
    """Add a comment

    Variables:
    id  => id of the hit to add a comment to

    Optional Arguments:
    None

    Data Block:
    {
        value: "New comment value"
    }

    Result Example:
    {
        ...hit            # The new data for the hit
    }
    """
    comment_data = request.json
    if not isinstance(comment_data, dict):
        return bad_request(err="Invalid data format")

    comment_value = comment_data.get("value", None)

    if not comment_value:
        return bad_request(err="Value cannot be empty.")

    if len(comment_value) > MAX_COMMENT_LEN:
        return bad_request(err="Comment is too long.")

    if not record:
        return not_found(err=f"Hit {id} does not exist")

    try:
        # add_etag has already confirmed that the hit exists, so a delete during this request is not handled.
        hit_service.update_hit(
            id,
            [
                hit_helper.list_add(
                    "howler.comment",
                    Comment({"user": user.uname, "value": comment_value}),
                    explanation=f"Added a comment:\n\n{comment_value}",
                    if_missing=True,
                ),
            ],
            user=user,
            version=server_version,
        )
    except DataStoreException as e:
        return bad_request(err=str(e))

    hit, version = hit_service.get_hit(id, as_odm=True, version=True)

    return ok(hit), version


@generate_swagger_docs()
@hit_api.route("/<id>/comments/<comment_id>", methods=["PUT"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
def edit_comment(id: str, comment_id: str, user: User, record: Hit | None, server_version: str | None = None, **kwargs):
    """Edit a comment

    Variables:
    id          => id of the hit the comment belongs to
    comment_id  => id of the comment we are editing

    Optional Arguments:
    None

    Data Block:
    {
        value: "New comment value"
    }

    Result Example:
    {
        ...hit            # The new data for the hit
    }
    """
    comment_data = request.json
    if not isinstance(comment_data, dict):
        return bad_request(err="Invalid data format")

    comment_value = comment_data.get("value", None)

    if not comment_value:
        return bad_request(err="Value cannot be empty.")

    if len(comment_value) > MAX_COMMENT_LEN:
        return bad_request(err="Comment is too long.")

    if not record:
        return not_found(err=f"Hit {id} does not exist")

    comment: Comment | None = next((c for c in record.howler.comment if c.id == comment_id), None)

    if not comment:
        return not_found(err=f"Comment {comment_id} does not exist")

    if comment.user != user["uname"]:
        return forbidden(err="Cannot edit comment that wasn't made by you.")

    new_comment = comment.as_primitives()
    new_comment["value"] = comment_value
    new_comment["modified"] = "NOW"

    diff = []
    for line in difflib.unified_diff(comment.value.split("\n"), new_comment["value"].split("\n")):
        if line[:3] not in ("+++", "---", "@@ "):
            diff.append(line)

    # add_etag has already confirmed that the hit exists, so a delete during this request is not handled.
    (new_hit, version) = hit_service.update_hit(
        id,
        [
            hit_helper.list_remove("howler.comment", comment, silent=True),
            hit_helper.list_add(
                "howler.comment",
                new_comment,
                explanation="Edited a comment. Changes:\n\n````diff\n" + "\n".join(diff) + "\n````",
            ),
        ],
        user=user,
        version=server_version,
    )

    return ok(new_hit), version


@generate_swagger_docs()
@hit_api.route("/<id>/comments", methods=["DELETE"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
def delete_comments(id: str, user: User, record: Hit | None, server_version: str | None = None, **kwargs):
    """Delete a set of comments

    Variables:
    id  => id of the hit whose comments we are deleting

    Optional Arguments:
    None

    Data Block:
    [
        ...comment_ids
    ]

    Result Example:
    {
        ...hit            # The new data for the hit
    }
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    comment_ids: list[str] = request.json or []

    if len(comment_ids) == 0:
        return bad_request(err="Supply at least one comment to delete.")
    comments = [comment for comment in record.howler.comment if comment.id in comment_ids]

    if ("admin" not in user["type"]) and any(comment for comment in comments if comment.user != user["uname"]):
        return forbidden(err="You cannot delete the comment of someone else.")

    if len(comments) != len(comment_ids):
        missing_id = next(id for id in comment_ids if not any(comment for comment in comments if comment.id == id))
        return not_found(err=f"Comment with id {missing_id} not found")

    try:
        # add_etag has already confirmed that the hit exists, so a delete during this request is not handled.
        hit_service.update_hit(
            id,
            [
                hit_helper.list_remove(
                    "howler.comment",
                    comment,
                    "Deleted a comment",
                )
                for comment in comments
            ],
            user=user,
            version=server_version,
        )

    except DataStoreException as e:
        return bad_request(err=str(e))

    new_hit, version = hit_service.get_hit(id, as_odm=False, version=True)
    return ok(new_hit), version


@generate_swagger_docs()
@hit_api.route("/<id>/comments/<comment_id>/react", methods=["PUT"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
def react_comment(id: str, comment_id: str, user: User, record: Hit | None, server_version: str, **kwargs):
    """React to a comment

    Variables:
    id          => id of the hit the comment belongs to
    comment_id  => id of the comment we are editing

    Optional Arguments:
    None

    Data Block:
    {
        type: "thumbsup"
    }

    Result Example:
    {
        ...hit            # The new data for the hit
    }
    """
    react_data: str | None = request.json
    if not isinstance(react_data, dict):
        return bad_request(err="Invalid data format")

    react_value = react_data.get("type", None)

    if not react_value:
        return bad_request(err="Type cannot be empty.")

    if not record:
        return not_found(err=f"Hit {id} does not exist")

    for comment in record.howler.comment:
        if comment.id == comment_id:
            comment["reactions"] = {
                **(comment.get("reactions") or {}),
                user.uname: react_value,
            }

    new_hit, version = hit_service.save_hit(record, version=server_version, user=user)

    return ok(new_hit), version


@generate_swagger_docs()
@hit_api.route("/<id>/comments/<comment_id>/react", methods=["DELETE"])
@api_login(audit=False, required_priv=["W"])
@add_etag(getter=hit_service.get_hit, check_if_match=False)
def remove_react_comment(id: str, comment_id: str, user: User, record: Hit | None, server_version: str, **kwargs):
    """React to a comment

    Variables:
    id          => id of the hit the comment belongs to
    comment_id  => id of the comment we are editing

    Optional Arguments:
    None

    Result Example:
    {
        ...hit            # The new data for the hit
    }
    """
    if not record:
        return not_found(err=f"Hit {id} does not exist")

    for comment in record.howler.comment:
        if comment.id == comment_id:
            reactions = comment.get("reactions") or {}
            reactions.pop(user["uname"], None)
            comment["reactions"] = {**reactions}

    new_hit, version = hit_service.save_hit(record, version=server_version, user=user)

    return ok(new_hit), version


# ---------------------------------------------------------------------------
# Deprecated bundle shim endpoints
# ---------------------------------------------------------------------------


def _deprecation_headers(response):
    """Inject deprecation headers into a Flask Response."""
    response.headers["Deprecation"] = "true"
    response.headers["Sunset"] = "2027-01-01"
    return response


@generate_swagger_docs()
@hit_api.route("/bundle", methods=["POST"])
@api_login(audit=False, required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def create_bundle(user: User, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs):
    """Create a new bundle (deprecated — creates a case instead).

    Variables:
    None

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        "bundle": {
            ...hit          # A howler hit that will be used as a template for this new bundle
        },
        "hits": [...ids]    # A list of existing howler hits to add as children to the new bundle
    }

    Result Example:
    {
        ...hit      # The created bundle (synthesized from the underlying case)
    }
    """
    from howler.services import bundle_compat_service

    data = request.json
    if not isinstance(data, dict):
        return bad_request(err="Invalid data format")

    bundle_hit: dict[str, Any] | None = data.get("bundle")
    if bundle_hit is None:
        return bad_request(err="You did not provide a bundle hit.")

    if not is_classification_accessible(user, bundle_hit.get("classification")):
        return bad_request(err=f"Invalid bundle classification {bundle_hit.get('classification')}")

    child_hits: list[str] = data.get("hits", [])
    if not child_hits:
        return bad_request(err="You did not provide any child hits.")

    child_hits = hit_service.filter_accessible_hits(user, child_hits)

    try:
        result = bundle_compat_service.create_bundle(bundle_hit, child_hits, user=user, refresh=refresh)
        return _deprecation_headers(created(result))
    except HowlerException as e:
        return bad_request(err=str(e))


@generate_swagger_docs()
@hit_api.route("/bundle/<id>", methods=["PUT"])
@api_login(audit=False, required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def update_bundle(id: str, user: User, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs):
    """Add hits to a bundle (deprecated — adds items to the underlying case).

    Variables:
    id  => The ID of the bundle to update

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    [
        ...ids
    ]

    Result Example:
    {
        ...hit      # The updated bundle (synthesized from the underlying case)
    }
    """
    from howler.services import bundle_compat_service

    hit_ids = request.json
    if not isinstance(hit_ids, list):
        return bad_request(err="Invalid data format")

    root_hit = hit_service.get_hit(id, as_odm=True)
    if not root_hit or not is_classification_accessible(user, root_hit.classification):
        return not_found(err=f"Bundle hit {id} does not exist")

    backing_case = bundle_compat_service.find_case_for_bundle(id)
    if backing_case and not is_classification_accessible(user, backing_case.classification):
        return not_found(err=f"Bundle hit {id} does not exist")

    hit_ids = hit_service.filter_accessible_hits(user, hit_ids)

    try:
        result = bundle_compat_service.add_to_bundle(id, hit_ids, refresh=refresh, user=user)
        return _deprecation_headers(ok(result))
    except bundle_compat_service.BundleConflictException as e:
        return conflict(err=str(e))
    except NotFoundException as e:
        return not_found(err=str(e))
    except HowlerException as e:
        return bad_request(err=str(e))


@generate_swagger_docs()
@hit_api.route("/bundle/<id>", methods=["DELETE"])
@api_login(audit=False, required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def remove_bundle_children(id: str, user: User, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs):
    """Remove hits from a bundle (deprecated — removes items from the underlying case).

    Variables:
    id  => The ID of the bundle to update

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    [
        ...ids OR '*'   # A list of ids to remove, or a single '*' to remove all
    ]

    Result Example:
    {
        ...hit      # The updated hit (synthesized from the underlying case)
    }
    """
    from howler.services import bundle_compat_service

    hit_ids = request.json
    if not isinstance(hit_ids, list):
        return bad_request(err="Invalid data format")

    root_hit = hit_service.get_hit(id, as_odm=True)
    if not root_hit or not is_classification_accessible(user, root_hit.classification):
        return not_found(err=f"Bundle hit {id} does not exist")

    backing_case = bundle_compat_service.find_case_for_bundle(id)
    if backing_case and not is_classification_accessible(user, backing_case.classification):
        return not_found(err=f"Bundle hit {id} does not exist")

    try:
        result = bundle_compat_service.remove_from_bundle(id, hit_ids, user=user, refresh=refresh)
        return _deprecation_headers(ok(result))
    except NotFoundException as e:
        return not_found(err=str(e))
    except HowlerException as e:
        return bad_request(err=str(e))
