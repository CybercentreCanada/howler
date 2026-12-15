from typing import Any, Literal

from flask import request

from howler.api import bad_request, created, make_subapi_blueprint
from howler.api.v1.utils.params import parse_parameters, parse_refresh
from howler.common.exceptions import HowlerException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.common.swagger import generate_swagger_docs
from howler.datastore.operations import OdmHelper
from howler.models.hit import Hit
from howler.models.registry import FieldDefinition, model_registry
from howler.models.user import User
from howler.security.login import api_login
from howler.services import hit_service, ingest_service, post_write_service
from howler.utils.constants import DEBUG_FORCE_REFRESH
from howler.utils.dict_utils import flatten
from howler.utils.isotime import now_as_iso
from howler.utils.str_utils import get_parent_key
from howler.utils.uid import get_random_id

SUB_API = "tools"
tool_api = make_subapi_blueprint(SUB_API, api_version=1)
tool_api._doc = "Manage the tools"  # type: ignore

logger = get_logger(__file__)

hit_helper = OdmHelper(Hit)


@generate_swagger_docs()
@tool_api.route("/<tool_name>/hits", methods=["POST", "PUT"])
@api_login(required_priv=["W"])
@parse_parameters(refresh=parse_refresh)
def create_one_or_many_hits(tool_name: str, user: User, **kwargs):  # noqa: C901
    """Create one or many hits for a tool using field mapping.

    Variables:
    tool_name   => Name of the tool the hit is for

    Arguments:
    None

    Optional Arguments:
    refresh =>  ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.
        'wait_for' will wait for the change to be visible in search.

    Data Block:
    {
        "map": {            # For each field in the hit, list of field data will be copied to
            "source.field.in.raw.data": ["target.field.in.howler.hit.index"],
            ...
        },
        "hits": [           # List of raw hits to create the hit from
            {...},
            {...}
        ]
    }

    Result Example:
    {
        [                   # List of hits IDs/Errors created of the different hits (preserved order)
            {'id': "id1", 'error': None},
            {'id': "id2", 'error': None},
            {'id': None, 'error': "Error message"},
        ]
    }

    .. deprecated::
        Use POST /api/v1/hit/ directly with pre-mapped hit data instead.
    """
    data = request.json
    refresh = kwargs.get("refresh", None)
    if not isinstance(data, dict):
        return bad_request(err="Invalid data format")

    field_map = data.pop("map", None)
    hits = data.pop("hits", None)
    ignore_extra_values: bool = bool(request.args.get("ignore_extra_values", False, type=lambda v: v.lower() == "true"))
    logger.debug("ignore_extra_values = %s", ignore_extra_values)
    # Check data type
    if not isinstance(field_map, dict):
        return bad_request(err="Invalid: 'map' field is missing or invalid.")

    if not isinstance(hits, list):
        return bad_request(err="Invalid: 'hits' field is missing or invalid.")
    warnings = [
        "This endpoint is deprecated and will be removed in a future version. "
        "Use POST /api/v1/hit/ directly with pre-mapped hit data instead."
    ]
    # Validate field_map targets
    hit_fields = model_registry.flat_fields(Hit)
    _bundle_compat_fields = {"howler.is_bundle", "howler.hits", "howler.bundle_size", "howler.bundles"}
    for targets in field_map.values():
        for target in targets:
            if target in _bundle_compat_fields:
                continue
            # This is checking to see if the target matches one of two cases:
            # Simple fields - hit.obj.key of type str (should match)
            # Compound fields - hit.obj of type dict (should also match)
            # This allows significantly easier creation of hits, since you don't need to deconstruct every dict into
            # individual fields
            if target not in hit_fields and not any(f for f in hit_fields.keys() if get_parent_key(f) == target):
                warning = f"Invalid target field in the map: {target}"
                if ignore_extra_values:
                    warnings.append(warning)
                    # field_map.pop(target)
                else:
                    return bad_request(err=warning)

    out: list[dict[str, Any]] = []
    odms: list[Hit] = []
    bundle_id: str | None = None
    for hit in hits:
        cur_id = get_random_id()
        cur_time = now_as_iso()
        obj: dict[str, Any] = {
            "agent.type": tool_name,
            "event.created": cur_time,
            "event.id": cur_id,
            "howler.id": cur_id,
            "howler.analytic": tool_name,
            "howler.score": 0,
        }
        hit = flatten(hit)
        for source, targets in field_map.items():
            val = hit.get(source, None)
            if val is not None:
                for target in targets:
                    _val = val
                    try:
                        field_data: FieldDefinition | None = hit_fields[target]
                    except KeyError:
                        logger.debug("`%s` not in hit fields", target)
                        field_data = next(
                            (v for k, v in hit_fields.items() if get_parent_key(k) == target),
                            None,
                        )

                    if field_data is not None and field_data.multivalued:
                        if not isinstance(_val, list):
                            _val = [val]
                        obj.setdefault(target, [])
                        obj[target].extend(_val)
                    else:
                        if isinstance(val, list):
                            if not len(val):
                                continue

                            _val = val[0]

                        obj[target] = _val

        try:
            is_bundle = obj.pop("howler.is_bundle", False)
            obj.pop("howler.hits", None)
            obj.pop("howler.bundle_size", None)
            obj.pop("howler.bundles", None)

            odm, warns = hit_service.convert_hit(obj, unique=True, user=user, ignore_extra_values=ignore_extra_values)

            if is_bundle:
                if bundle_id is not None:
                    return bad_request(err="You can only specify one bundle hit!")
                bundle_id = odm.howler.id

            odms.append(odm)

            out.append(
                {
                    "id": odm.howler.id,
                    "error": None,
                    "warn": warns,
                }
            )
        except HowlerException as e:
            logger.exception("%s when saving %s!", type(e).__name__, cur_id)

            out.append({"id": None, "error": e.message or str(e)})

    # Deduplicate by hash: skip hits whose hash already exists in the datastore
    if odms:
        hashes = [odm.howler.hash for odm in odms]
        existing_hashes: dict[str, int] = datastore().hit.facet(
            "howler.hash",
            query=f"howler.hash:({' OR '.join(hashes)})",
            rows=len(hashes),
        )

        deduplicated_odms = []
        for odm in odms:
            if odm.howler.hash in existing_hashes:
                logger.warning("Hit with hash %s already exists in the DB, skipping", odm.howler.hash)
                warnings.append(f"Hit with hash {odm.howler.hash} already exists in the DB and was skipped.")
                out[:] = [entry for entry in out if entry["id"] != odm.howler.id]
            else:
                deduplicated_odms.append(odm)

        odms = deduplicated_odms

    # If there are any errors...
    if any([obj["error"] for obj in out]):
        return bad_request(out, warnings=warnings, err="No valid hits were provided")

    bundle_created = False
    if bundle_id is not None:
        # Route through bundle compat service -> creates a case
        from howler.services import bundle_compat_service

        bundle_odm = next((odm for odm in odms if odm.howler.id == bundle_id), None)
        if bundle_odm is not None:
            child_odms = [odm for odm in odms if odm.howler.id != bundle_id]
            child_refresh: Literal["true", "false", "wait_for"] | None = "true" if DEBUG_FORCE_REFRESH else refresh

            # One refresh for the whole scope, so children and root are processed as a single batch
            with post_write_service.deferred(refresh=child_refresh) as pending:
                written_children = (
                    hit_service.create_hits(child_odms, user=user, refresh=child_refresh) if child_odms else []
                )
                result = bundle_compat_service.create_bundle(
                    bundle_odm.as_primitives(),
                    [odm.howler.id for odm in written_children],
                    user=user,
                    refresh="wait_for",
                )

            warnings.extend(pending.warnings)
            _, skipped_child_ids, skipped_warnings = ingest_service.collect_unwritten_warnings(
                child_odms, written_children, label="Hit"
            )
            warnings.extend(skipped_warnings)
            if skipped_child_ids:
                out[:] = [entry for entry in out if entry.get("id") not in skipped_child_ids]
            warnings.extend(result.get("_warnings", []))
            warnings.append(bundle_compat_service.DEPRECATION_MESSAGE)

            # Replace the bundle entry in the output with the created bundle id
            for entry in out:
                if entry.get("id") == bundle_id:
                    entry["id"] = result["howler"]["id"]
                    entry["_case_id"] = result.get("_case_id")
            bundle_created = True

    if not bundle_created:
        with post_write_service.deferred() as pending:
            written_odms = hit_service.create_hits(odms, user=user, refresh="true" if DEBUG_FORCE_REFRESH else refresh)

        warnings.extend(pending.warnings)
        _, skipped_ids, skipped_warnings = ingest_service.collect_unwritten_warnings(odms, written_odms, label="Hit")
        warnings.extend(skipped_warnings)
        if skipped_ids:
            out[:] = [entry for entry in out if entry.get("id") not in skipped_ids]

    return created(out, warnings=warnings)
