import json
from typing import Any, Literal, cast

from flask import request
from mergedeep import Strategy, merge

from howler.api import bad_request, created, forbidden, internal_error, make_subapi_blueprint, no_content, not_found, ok
from howler.api.v1.utils.etag import add_etag
from howler.api.v1.utils.params import parse_parameters, parse_refresh
from howler.common.exceptions import HowlerException, HowlerValueError
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.common.swagger import generate_swagger_docs
from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import DataStoreException
from howler.datastore.howler_store import INDEXES
from howler.datastore.operations import OdmHelper, OdmUpdateOperation
from howler.helper.search import has_access_control
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.log import LogOperationType
from howler.odm.models.user import User
from howler.security.login import api_login
from howler.security.utils import is_classification_accessible, validate_bulk_operation_targets
from howler.services import (
    aim_validation_service,
    event_service,
    hit_service,
    ingest_service,
    post_write_service,
    user_service,
)
from howler.utils.dict_utils import flatten

MAX_COMMENT_LEN = 5000
ALLOWED_INGEST_INDEXES = {"hit", "event"}

SUB_API = "ingest"
ingest_api = make_subapi_blueprint(SUB_API, api_version=2)
ingest_api._doc = "Manage the different records across indexes"  # type: ignore

FIELDS = Hit.flat_fields()

logger = get_logger(__file__)

hit_helper = OdmHelper(Hit)


@generate_swagger_docs()
@ingest_api.route("/<index>", methods=["POST"])
@api_login(required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def create(index: str, user: User, *, refresh: Literal["true", "false", "wait_for"] | None = None, **kwargs):  # noqa: C901
    """Create new records in a given index.

    Variables:
    index   => Index to ingest the records into

    Arguments:
    ignore_extra_values => Whether to ignore extra values not defined in the Hit model

    Data Block:
    [
        {
            ...hit
        },
        {
            ...hit
        }
    ]

    Result Example:
    {
        "ids": ["id1", "id2"],
        "warnings": []
    }
    """
    if "," in index:
        return bad_request(err="You cannot create in multiple indexes.")

    if index not in ALLOWED_INGEST_INDEXES:
        return bad_request(err="Only hit and event indexes are supported by the ingest API.")

    records = request.json

    if records is None:
        return bad_request(err="No records were sent.")

    if not isinstance(records, list):
        return bad_request(err="JSON Payload must be a list of records.")
    ignore_extra_values = request.args.get("ignore_extra_values", False, type=lambda v: v.lower() == "true")

    odms: list = []
    warnings = []
    for i, record in enumerate(records):
        try:
            odm: Hit | Event
            if index == "event":
                odm, _warnings = event_service.convert_event(
                    record, unique=True, user=user, ignore_extra_values=ignore_extra_values
                )
            else:
                odm, _warnings = hit_service.convert_hit(
                    record, unique=True, user=user, ignore_extra_values=ignore_extra_values
                )

            odms.append(odm)
            warnings.extend(_warnings)
        except HowlerException as e:
            logger.exception("Ingestion failed.")
            return bad_request(err=f"Ingestion failure on record at index {i}: {e}")

    written_odms: list[Hit] | list[Event]
    with post_write_service.deferred() as pending:
        if index == "event":
            written_odms = event_service.create_events(odms, user=user, overwrite=False, refresh=refresh)
        else:
            written_odms = hit_service.create_hits(odms, user=user, overwrite=False, refresh=refresh)

    warnings.extend(pending.warnings)
    ids = [odm.howler.id for odm in written_odms]
    _, _, skipped_warnings = ingest_service.collect_unwritten_warnings(odms, written_odms, label="Record")
    warnings.extend(skipped_warnings)

    return created(ids, warnings=warnings)


@generate_swagger_docs()
@ingest_api.route("/<indexes>", methods=["DELETE"])
@api_login(required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def delete(
    indexes: str,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs,
):
    """Delete records, optionally across multiple indexes.

    Variables:
    indexes   => Comma-separated list of indexes to remove the records from

    Arguments:
    None

    Data Block:
    {
        [
            hitId, hitId, hitId
        ]
    }

    Result Example:
    {
     "success": True             # Deleting the records succeded
    }
    """
    ids = request.json

    if ids is None:
        return bad_request(err="No hit ids were sent.")

    if "admin" not in user["type"]:
        return forbidden(err="Cannot delete hit, only administrators are permitted to delete.")

    index_list = indexes.split(",")
    if not set(index_list).issubset(ALLOWED_INGEST_INDEXES):
        return bad_request(err="Only hit and event indexes are supported by the ingest API.")

    access_controls = {
        index: user_service.resolve_user_access_control(user) if has_access_control(index) else None
        for index in index_list
    }

    ds = datastore()

    if non_existing_hit_ids := [
        id for id in ids if all(not ds[index].exists(id, access_control=access_controls[index]) for index in index_list)
    ]:
        return not_found(err=f"Record ids [{','.join(non_existing_hit_ids)}] do not exist.")

    try:
        remaining = set(ids)
        for index in index_list:
            if not remaining:
                break

            existing = [
                record_id
                for record_id in remaining
                if ds[index].exists(record_id, access_control=access_controls[index])
            ]
            if not existing:
                continue

            remaining -= set(
                ingest_service.delete_records(cast("Literal['hit', 'event']", index), existing, refresh=refresh, ds=ds)
            )
    except DataStoreException as e:
        return internal_error(err=str(e))

    return no_content()


@generate_swagger_docs()
@ingest_api.route("/<index>/validate", methods=["POST"])
def validate(index: str, **kwargs):
    """Validates records.

    Variables:
    index  => The index to validate against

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
    records = request.json

    if "," in index:
        return bad_request(err="You cannot validate across multiple indexes.")

    if records is None:
        return bad_request(err="No records were sent.")

    validation: dict[str, list[dict[str, Any]]] = {"valid": [], "invalid": []}

    for hit in records:
        try:
            if index == "event":
                event_service.convert_event(hit, unique=True)
            else:
                hit_service.convert_hit(hit, unique=True)
            validation["valid"].append(hit)
        except HowlerException as e:
            validation["invalid"].append({"input": hit, "error": str(e)})

    return ok(validation)


@generate_swagger_docs()
@ingest_api.route("/<index>/<id>/overwrite", methods=["PATCH"])
@api_login(audit=True, required_priv=["W"])
@add_etag()
@parse_parameters(refresh=parse_refresh)
def overwrite(
    index: str,
    id: str,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs,
):
    """Overwrite a record.

    Variables:
    index    => Index of the record you would like to update
    id       => Id of the record you would like to update

    Arguments:
    replace => Should lists of values be replaced or merged?

    Data Block:
    {
        ...record
    }

    Result Example:
    https://github.com/CybercentreCanada/howler-api/blob/develop/howler/odm/models/hit.py
    https://github.com/CybercentreCanada/howler-api/blob/develop/howler/odm/models/event.py
    """
    if "," in index:
        return bad_request(err="You cannot overwrite across multiple indexes.")

    if index not in ALLOWED_INGEST_INDEXES:
        return bad_request(err="Only hit and event indexes are supported by the ingest API.")

    ds = datastore()

    record, server_version = ds[index].get(id, as_obj=False, version=True)
    if not record:
        return not_found(err=f"Record {id} does not exist")

    if has_access_control(index) and not is_classification_accessible(user, record.get("classification")):
        # Generic 404 so classified records are indistinguishable from nonexistent ones
        return not_found(err=f"Record {id} does not exist")

    new_fields = request.json
    if not isinstance(new_fields, dict):
        return bad_request(err="The JSON payload must be a subset of a valid record.")
    record_data = record

    try:
        odm = INDEXES[index]
        flattened_new_fields = flatten(new_fields, odm=odm)
        ingest_service.validate_howler_id_unchanged(flattened_new_fields, id)

        # TODO: This is inefficient. We can use elastic's `update` command to just directly patch the document
        new_record = cast(
            dict[str, Any],
            merge(
                flatten(record, odm=odm),
                flattened_new_fields,
                strategy=Strategy.REPLACE
                if bool(request.args.get("replace", False, type=lambda v: v.lower() == "true"))
                else Strategy.ADDITIVE,
            ),
        )

        new_record, override_changed = aim_validation_service.prepare_aim_overwrite(
            record_data, cast(dict[str, Any], new_fields), new_record, allow_tier_override=True
        )
        if override_changed:
            howler_data = cast(dict[str, Any], record_data.get("howler") or {})
            current_aim = cast(dict[str, Any], howler_data.get("aim") or {})
            current_override = cast(int | None, current_aim.get("tier_override"))
            new_override = cast(int | None, new_record.get("howler.aim.tier_override"))
            reason = cast(str | None, new_record.get("howler.aim.tier_override_reason"))
            explanation = (
                f"Tier override cleared from {current_override}."
                if new_override is None
                else f"Tier override set to {new_override}: {reason}"
            )
            new_record.setdefault("howler.log", []).append(
                {
                    "timestamp": "NOW",
                    "previous_version": server_version,
                    "key": "howler.aim.tier_override",
                    "explanation": explanation,
                    "new_value": str(new_override) if new_override is not None else "None",
                    "previous_value": str(current_override) if current_override is not None else "None",
                    "type": LogOperationType.SET if new_override is not None else LogOperationType.REMOVED,
                    "user": user.uname,
                }
            )

        if has_access_control(index) and not is_classification_accessible(user, new_record.get("classification")):
            return bad_request(err=f"Cannot set classification to {new_record.get('classification')}")

        ingest_service.overwrite_record(
            index,
            id,
            odm(new_record) if odm else new_record,
            version=server_version,
            user=user,
            refresh=refresh,
        )

        new_record, new_version = ds[index].get(id, as_obj=False, version=True)

        return ok(new_record), new_version
    except HowlerValueError as e:
        return bad_request(err=e.message)


@generate_swagger_docs()
@ingest_api.route("/<indexes>/update", methods=["PUT"])
@api_login(audit=True, required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def update_by_query(
    indexes: str,
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    **kwargs,
):
    """Update a set of records using a query.

    Variables:
    indexes => Comma-separated list of indexes to update

    Arguments:
    None

    Data Block:
    {
        "query": "howler.id:*",
        "operations": [
            ("SET", "howler.assignment", "user"),
            ("REMOVE", "howler.labels.generic", "some_label")
        ]
    }

    Operations targeting ``classification`` or its derived ``__access_*``
    fields, or ``howler.id``, are rejected: bulk updates run as datastore scripts
    and cannot keep the access-control bookkeeping fields consistent or preserve
    the record's identity.

    Result Example:
    {
        "success": True
    }
    """
    index_list = indexes.split(",")
    if not set(index_list).issubset(ALLOWED_INGEST_INDEXES):
        return bad_request(err="Only hit and event indexes are supported by the ingest API.")

    data = cast(dict[str, Any], request.json)

    try:
        query = cast(str, data["query"])
        operations: list[OdmUpdateOperation] = []

        explanation: list[str] = []
        for operation, key, value in cast(list[tuple[str, str, Any]], data["operations"]):
            # Just using this for validation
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

        ds = datastore()

        results = []
        for index in index_list:
            results.append(
                ds[index].update_by_query(
                    query,
                    operations,
                    access_control=user_service.resolve_user_access_control(user)
                    if has_access_control(index)
                    else None,
                    refresh=refresh,
                )
            )

        return ok({"success": all(results)})
    except (HowlerValueError, KeyError, DataStoreException) as e:
        return bad_request(err=str(e))
    except Exception as e:  # pragma: no cover
        return internal_error(err=str(e))
