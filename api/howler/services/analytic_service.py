import json
from typing import Any, Literal, cast, overload

from pydantic import ValidationError

from howler.common.exceptions import HowlerValueError
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import config
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.operations import OdmUpdateOperation
from howler.odm.models.analytic import Analytic, TriageOptions
from howler.odm.models.config import AimProfile
from howler.odm.models.hit import Hit
from howler.odm.models.howler_data import Assessment
from howler.odm.models.log import Log
from howler.odm.models.notification import Notification
from howler.odm.models.user import User
from howler.services import notification_service
from howler.utils.isotime import now_as_iso
from howler.utils.str_utils import sanitize_lucene_query

logger = get_logger(__file__)


def does_analytic_exist(analytic_id: str) -> bool:
    """Returns true if the analytic_id is already in use."""
    return datastore().analytic.exists(analytic_id)


@overload
def get_analytic(
    id: str, as_odm: Literal[True], version: Literal[True]
) -> tuple[Analytic, str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_analytic(
    id: str, as_odm: Literal[True], version: Literal[False]
) -> Analytic: ...  # codeql[py/ineffectual-statement]


@overload
def get_analytic(id: str, as_odm: Literal[True]) -> Analytic: ...  # codeql[py/ineffectual-statement]


@overload
def get_analytic(id: str) -> Analytic: ...  # codeql[py/ineffectual-statement]


@overload
def get_analytic(
    id: str, as_odm: Literal[False], version: Literal[True]
) -> tuple[dict[str, Any], str]: ...  # codeql[py/ineffectual-statement]


@overload
def get_analytic(
    id: str, as_odm: Literal[False], version: Literal[False]
) -> dict[str, Any]: ...  # codeql[py/ineffectual-statement]


@overload
def get_analytic(id: str, as_odm: Literal[False]) -> dict[str, Any]: ...  # codeql[py/ineffectual-statement]


def get_analytic(
    id: str,
    as_odm=False,
    version=False,
):
    """Return analytic object as either an ODM or Dict"""
    return datastore().analytic.get(key=id, as_obj=as_odm, version=version)


def get_analytic_for_etag(
    id: str,
    *,
    as_odm: Literal[True],
    version: Literal[True],
    user: User | None = None,
) -> tuple[Analytic | None, str | None]:
    """Fetch an analytic and its version for the ETag decorator.

    Args:
        id: Analytic ID.
        as_odm: Required by the ETag getter contract.
        version: Required by the ETag getter contract.
        user: Authenticated caller, unused for analytics.
    """
    del as_odm, version, user
    return datastore().analytic.get(key=id, as_obj=True, version=True)


def update_analytic(
    analytic_id: str,
    operations: list[OdmUpdateOperation],
):
    """Update one or more properties of an analytic in the database."""
    storage = datastore()

    result = storage.analytic.update(analytic_id, operations)

    return result


def merge_aim_profile(
    current_override: dict[str, Any] | None,
    requested_override: Any,
) -> dict[str, Any] | None:
    """Merge partial override fields and validate the resulting effective profile.

    Args:
        current_override: Previously stored partial analytic override.
        requested_override: Partial update, or None to clear all overrides.

    Raises:
        HowlerValueError: If the update is not an object or its merged profile is invalid.
    """
    merged_override = _merge_aim_profile_values(current_override, requested_override)

    effective_profile = config.system.aim.default_profile.model_dump(mode="python")
    effective_profile.update(merged_override or {})
    try:
        AimProfile.model_validate(effective_profile)
    except ValidationError as exc:
        raise HowlerValueError(f"aim_profile: {exc}") from exc

    return merged_override or None


def _merge_aim_profile_values(
    current_override: dict[str, Any] | None,
    requested_override: Any,
) -> dict[str, Any] | None:
    """Apply a partial profile update without validating the effective profile."""
    if requested_override is None:
        return None
    if not isinstance(requested_override, dict):
        raise HowlerValueError("aim_profile: must be an object or null")

    requested_values = cast(dict[str, Any], requested_override)
    valid_fields = set(cast(dict[str, Any], AimProfile.model_fields))
    unknown_fields = set(requested_values) - valid_fields
    if unknown_fields:
        field = sorted(unknown_fields)[0]
        raise HowlerValueError(f"aim_profile.{field}: unknown field")

    merged_override = {
        field: value for field, value in (current_override or {}).items() if field in valid_fields and value is not None
    }
    for field, value in requested_values.items():
        if value is None:
            merged_override.pop(field, None)
        else:
            merged_override[field] = value
    return merged_override or None


def aim_profile_override_would_change(
    current_override: dict[str, Any] | None,
    requested_override: Any,
) -> bool:
    """Report whether a partial update changes an analytic's stored profile override.

    Args:
        current_override: Previously stored partial analytic override.
        requested_override: Partial update, or None to clear all overrides.
    """
    current_values = {key: value for key, value in (current_override or {}).items() if value is not None}
    try:
        merged_override = _merge_aim_profile_values(current_override, requested_override)
    except HowlerValueError:
        return True
    return (merged_override or {}) != current_values


def can_update_aim_profile(analytic: Analytic, user: User, requested_override: Any) -> bool:
    """Check whether a user may change the analytic's AIM profile override.

    Args:
        analytic: Analytic whose current profile and ownership are checked.
        user: Authenticated requester.
        requested_override: Requested partial AIM profile update.

    Returns:
        Whether the request is a no-op or the requester is an owner, contributor, or admin.
    """
    current_override = analytic.aim_profile.as_primitives() if analytic.aim_profile is not None else None
    if not aim_profile_override_would_change(current_override, requested_override):
        return True
    return user.uname == analytic.owner or user.uname in analytic.contributors or "admin" in user.type


def update_analytic_from_request(
    analytic: Analytic,
    update: dict[str, Any],
    user: User,
    version: str,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[Analytic, str]:
    """Apply supported analytic PUT fields, audit changes and save optimistically.

    Args:
        analytic: Analytic fetched with the current datastore version.
        update: JSON object submitted to the existing analytic PUT route.
        user: Authenticated user making the change.
        version: Current datastore version used to protect the save.
        refresh: Datastore refresh policy.
    """
    values = analytic.as_primitives()
    changes: list[tuple[str, Any, Any]] = []

    if "description" in update and update["description"] != analytic.description:
        values["description"] = update["description"]
        changes.append(("description", analytic.description, update["description"]))

    if "triage_settings" in update:
        triage_updates = update["triage_settings"]
        if not isinstance(triage_updates, dict):
            raise HowlerValueError("triage_settings: must be an object")

        current_triage = analytic.triage_settings.as_primitives() if analytic.triage_settings is not None else {}
        updated_triage = TriageOptions({**current_triage, **triage_updates})
        triage_values = updated_triage.as_primitives()
        if triage_values != current_triage:
            values["triage_settings"] = triage_values
            changes.append(("triage_settings", current_triage, triage_values))

    if "aim_profile" in update:
        current_override = analytic.aim_profile.as_primitives() if analytic.aim_profile is not None else None
        if aim_profile_override_would_change(current_override, update["aim_profile"]):
            updated_override = merge_aim_profile(current_override, update["aim_profile"])
            values["aim_profile"] = updated_override
            changes.append(("aim_profile", current_override, updated_override))

    if not changes:
        return analytic, version

    timestamp = now_as_iso()
    logs = list(values.get("log") or [])
    for key, previous_value, new_value in changes:
        logs.append(
            Log(
                {
                    "timestamp": timestamp,
                    "key": key,
                    "previous_value": json.dumps(previous_value, sort_keys=True),
                    "new_value": json.dumps(new_value, sort_keys=True),
                    "previous_version": version,
                    "type": "set",
                    "explanation": f"Updated analytic {key}",
                    "user": user.uname,
                }
            ).as_primitives()
        )
    values["log"] = logs

    updated_analytic = Analytic(values)
    new_version = datastore().analytic.save(
        updated_analytic.analytic_id,
        updated_analytic,
        version=version,
        refresh=refresh,
    )
    return updated_analytic, new_version


def notify_owner_of_comment(analytic: Analytic, commenter: str) -> Notification | None:
    """Notify the analytic's owner of a new comment.

    Failures are logged rather than raised, so a saved comment is never reported as failed.
    """
    if not analytic.owner:
        return None

    try:
        return notification_service.create_notification(
            Notification(
                {
                    "recipient": analytic.owner,
                    "sender": commenter,
                    "resource_type": "analytic",
                    "resource_id": analytic.analytic_id,
                    "resource_name": analytic.name,
                    "message": f"{commenter} commented on your analytic {analytic.name}.",
                    "url_path": f"/analytics/{analytic.analytic_id}",
                }
            )
        )
    except Exception:
        logger.exception("Unable to notify %s of a comment on analytic %s", analytic.owner, analytic.analytic_id)
        return None


def get_matching_analytics(
    hits: list[Hit] | list[dict[str, Any]],
    ds: HowlerDatastore | None = None,
    *,
    raise_on_error: bool = False,
) -> list[Analytic]:
    """Get a list of matching analytics for the given list of hits.

    Args:
        hits (Union[list[Hit], list[dict[str, Any]]]): A list of Hit objects or dictionaries representing hits.
        ds: Optional datastore override for callers already processing a batch.
        raise_on_error: Propagate search failures instead of returning an empty list.
    Returns:
        list[Analytic]: A list of Analytic objects that match the analytics referenced in the hits.
    """
    if len(hits) < 1:
        return []

    storage = ds if ds is not None else datastore()

    analytic_names: set[str] = set()
    normalized_analytic_names: set[str] = set()
    for hit in hits:
        name = cast(str, hit["howler"]["analytic"])
        analytic_names.add(f'"{sanitize_lucene_query(name)}"')
        normalized_analytic_names.add(name.lower())

    try:
        existing_analytics = list(storage.analytic.stream_search(f"name:({' OR '.join(analytic_names)})", as_obj=True))
    except Exception:
        if raise_on_error:
            raise
        logger.exception("Exception on analytic matching")
        return []

    return [analytic for analytic in existing_analytics if analytic.name.lower() in normalized_analytic_names]


def save_from_hits(
    hits: Hit | list[Hit],
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = None,
):
    """Save updates to analytics based on new hits that have been created

    Args:
        hits (Hit | list[Hit]): The newly created hit(s) to use to update the analytic entry/entries
        refresh (Literal["true", "false", "wait_for"] | None): Refresh strategy used when saving analytics.
    """
    storage = datastore()

    if isinstance(hits, Hit):
        hits = [hits]

    # group by analytics for bulk update
    hits_by_analytic: dict[str, list[Hit]] = {}
    for hit in hits:
        hits_by_analytic.setdefault(hit.howler.analytic, []).append(hit)

    analytics = []
    for analytic_name, hit_group in hits_by_analytic.items():
        analytic_update = _get_analytic_updates_from_hit_group(analytic_name, hit_group, user)
        if analytic_update:
            analytics.append(analytic_update)

    if analytics:
        bulk_plan = storage.analytic.get_bulk_plan()
        for analytic in analytics:
            bulk_plan.add_index_operation(analytic.analytic_id, analytic)

        storage.analytic.bulk(bulk_plan, refresh=refresh)


def _get_analytic_updates_from_hit_group(analytic_name: str, hit_group: list[Hit], user: User) -> Analytic | None:
    """Get the new or modified analytic object that should be saved or None if no changes"""
    storage = datastore()

    save = False
    existing_analytics: list[Analytic] = storage.analytic.search(f'name:"{sanitize_lucene_query(analytic_name)}"')[
        "items"
    ]
    if len(existing_analytics) > 0:
        analytic: Analytic = existing_analytics[0]

        if not analytic.owner:
            save = True
            analytic.owner = user.uname

        if user["uname"] not in analytic.contributors:
            analytic.contributors.append(user.uname)
            save = True

        hit_bundle_detections = [hit.howler.detection for hit in hit_group if hit.howler.detection]

        if hit_bundle_detections:
            detection_filter_list = [d.lower() for d in hit_bundle_detections]
            updated_detections = [d for d in analytic.detections if d.lower() not in detection_filter_list]
            updated_detections.extend(hit_bundle_detections)

            new_detections = sorted(updated_detections)

            if new_detections != analytic.as_primitives()["detections"]:
                save = True
                analytic.detections = new_detections

        if len(existing_analytics) > 1:
            logger.warning("Duplicate analytics detected! Removing duplicates...")
            for duplicate in existing_analytics[1:]:
                storage.analytic.delete(duplicate.analytic_id)

    else:
        save = True
        analytic = Analytic(
            {
                "name": analytic_name,
                "owner": user["uname"],
                "contributors": [user["uname"]],
                "detections": [hit.howler.detection for hit in hit_group if hit.howler.detection],
                "description": "Placeholder Description - Défaut Description",
                "triage_settings": {
                    "valid_assessments": Assessment.list(),
                    "skip_rationale": False,
                },
            }
        )

    if save:
        return analytic
    return None
