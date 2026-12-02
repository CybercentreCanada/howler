"""Backward-compatibility shim translating legacy bundle operations into case operations.

All public functions in this module accept the same inputs as the removed bundle
endpoints and return synthesized legacy-shaped responses so that existing callers
continue to work without modification.

.. deprecated::
    Use the ``/api/v2/case/`` endpoints directly.  These shims will be removed
    in a future release.
"""

from collections.abc import Sequence
from typing import Any, Literal

from howler.common.exceptions import HowlerException, InvalidDataException, NotFoundException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.datastore.exceptions import DataStoreException
from howler.odm.models.case import Case, CaseItemTypes
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.services import case_service, comms_service, hit_service, post_write_service


class BundleConflictException(HowlerException):
    """Raised when a duplicate child is added to a bundle."""


logger = get_logger(__file__)

DEPRECATION_MESSAGE = (
    "Bundle endpoints are deprecated and will be removed in a future release. Use /api/v2/case/ endpoints instead."
)


def find_case_for_bundle(bundle_hit_id: str) -> Case | None:
    """Return the case_id of the case that contains *bundle_hit_id* at its root.

    The lookup relies on the ``howler.related`` back-reference that
    ``case_service.append_case_item`` automatically sets on the hit.
    """
    hit = hit_service.get_hit(bundle_hit_id, as_odm=True)
    if hit is None:
        return None

    ds = datastore()
    for related_id in hit.howler.related:
        case = ds.case.get(related_id)
        if case is not None:
            # Confirm the bundle hit is present and at root level (no parent)
            if any(item.value == bundle_hit_id and item.parent is None for item in case.items):
                return case

    return None


def create_bundle(
    bundle_hit_data: dict[str, Any],
    child_hit_ids: list[str],
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = "wait_for",
    additional_records: Sequence[Hit] = (),
    additional_refresh: Literal["true", "false", "wait_for"] | None = None,
) -> dict[str, Any]:
    """Create a hit + case that together represent a legacy bundle.

    1. Ingest the root bundle hit via ``hit_service``.
    2. Create a case titled ``{analytic} - {detection}``.
    3. Append the root hit at path ``""`` (root).
    4. Append each child hit under ``hits/``.

    When *additional_records* are supplied (such as child hits created in the
    same tool-ingest request with deferred post-write hooks), their post-write
    processing is combined with the root hit into a single batch dispatch.

    Returns a synthesized legacy bundle response.
    """
    # Strip bundle-specific fields the ODM no longer recognises
    bundle_hit_data.pop("howler.is_bundle", None)
    bundle_hit_data.pop("howler.hits", None)
    bundle_hit_data.pop("howler.bundle_size", None)
    bundle_hit_data.pop("howler.bundles", None)
    if isinstance(bundle_hit_data.get("howler"), dict):
        bundle_hit_data["howler"].pop("is_bundle", None)
        bundle_hit_data["howler"].pop("hits", None)
        bundle_hit_data["howler"].pop("bundle_size", None)
        bundle_hit_data["howler"].pop("bundles", None)

    root_odm: Hit | None = None
    warnings: list[str] = []
    write_warnings: list[str] = []
    try:
        # Validate children before creating anything
        for child_id in child_hit_ids:
            child_hit = hit_service.get_hit(child_id, as_odm=True)
            if child_hit is None:
                logger.warning("Child hit %s does not exist, skipping", child_id)
                continue
            if find_case_for_bundle(child_id) is not None:
                raise InvalidDataException(
                    f"You cannot specify a bundle as a child of another bundle - {child_id} is a bundle."
                )

        odm, warnings = hit_service.convert_hit(bundle_hit_data, unique=True, ignore_extra_values=True)
        root_created, _ = hit_service.create_hit(
            odm.howler.id,
            odm,
            post_write_service.WriteContext(cause="create", user=user, records=(odm,)),
            refresh=refresh,
            defer_post_write=True,
        )
        if root_created:
            root_odm = odm

        analytic = odm.howler.analytic or "Unknown"
        detection = odm.howler.detection or "Alert"
        case_title = f"{analytic} - {detection}"

        case = case_service.create_case(
            {
                "title": case_title,
                "summary": f"Auto-created case for bundle {odm.howler.id}",
                "classification": odm.classification,
            },
            user=user,
        )

        # Root hit
        case_service.append_case_item(
            case,
            item_type="hit",
            item_value=odm.howler.id,
            item_name=f"{odm.howler.analytic} ({odm.howler.id})",
            user=user,
        )

        folder = case_service.get_parent_from_path(case, "hits", create_if_missing=True)

        for child_id in child_hit_ids:
            child_hit = hit_service.get_hit(child_id, as_odm=True)
            if child_hit is None:
                continue

            try:
                case_service.append_case_item(
                    case,
                    item_type="hit",
                    item_value=child_id,
                    item_name=f"{child_hit.howler.analytic} ({child_hit.howler.id})",
                    item_parent=folder.id if folder else None,
                )
            except (InvalidDataException, NotFoundException, DataStoreException) as exc:  # pragma: no cover
                logger.warning("Could not add child hit %s to case: %s", child_id, exc)

        case.save()
        # append_case_item persists howler.related back-references with refresh=None;
        # make both the case and hit back-references visible before running create hooks.
        datastore().hit.commit()
        comms_service.emit("cases", {"case": case.as_primitives()})
    finally:
        batch = (*additional_records, root_odm) if root_odm is not None else tuple(additional_records)
        if batch:
            effective_refresh = (
                refresh
                if not additional_records
                else (
                    refresh
                    if root_odm is not None and additional_refresh in ("true", "wait_for")
                    else additional_refresh
                )
            )
            write_warnings = post_write_service.records_written(
                "hit",
                [record.howler.id for record in batch],
                post_write_service.WriteContext(cause="create", user=user, records=batch, refresh=effective_refresh),
            )
    warnings.extend(write_warnings)

    return synthesize_bundle_response(case, odm, warnings=warnings, user=user)


def add_to_bundle(
    bundle_id: str,
    hit_ids: list[str],
    refresh: Literal["true", "false", "wait_for"] | None = "wait_for",
    user: User | None = None,
) -> dict[str, Any]:
    """Add hits to an existing bundle (case).

    Finds the case associated with *bundle_id*, then appends each hit under
    ``hits/``.  If the hit exists but is not yet a bundle (no backing case),
    a case is created on the fly — matching develop's convert-to-bundle
    behaviour.
    """
    root_hit = hit_service.get_hit(bundle_id, as_odm=True)
    if root_hit is None:
        raise NotFoundException(f"Bundle hit {bundle_id} does not exist")

    case = find_case_for_bundle(bundle_id)

    # develop: PUT on a plain hit converts it into a bundle by creating a case
    if case is None:
        analytic = root_hit.howler.analytic or "Unknown"
        detection = root_hit.howler.detection or "Alert"
        case = case_service.create_case(
            {
                "title": f"{analytic} - {detection}",
                "summary": f"Auto-created case for bundle {bundle_id}",
                "classification": root_hit.classification,
            },
        )
        case_service.append_case_item(case, item_type="hit", item_value=bundle_id)

    existing_values = {item.value for item in case.items}
    for hit_id in hit_ids:
        if hit_id in existing_values:
            raise BundleConflictException(f"The hit {hit_id} is already in the bundle {bundle_id}.")
        if find_case_for_bundle(hit_id) is not None:
            raise InvalidDataException(
                f"You cannot specify a bundle as a child of another bundle - {hit_id} is a bundle."
            )

    for hit_id in hit_ids:
        child_hit = hit_service.get_hit(hit_id, as_odm=True)
        if child_hit is None:  # pragma: no cover
            logger.warning("Hit %s does not exist, skipping", hit_id)
            continue

        case_service.append_case_item(case, item_type="hit", item_value=hit_id)

    case.save(refresh=refresh)
    comms_service.emit("cases", {"case": case.as_primitives()})

    return synthesize_bundle_response(case, root_hit, user=user)


def remove_from_bundle(
    bundle_id: str,
    hit_ids: list[str],
    refresh: Literal["true", "false", "wait_for"] | None = "wait_for",
    user: User | None = None,
) -> dict[str, Any]:
    """Remove hits from an existing bundle (case).

    If *hit_ids* is ``["*"]``, all child hits (everything except the root) are
    removed.
    """
    root_hit = hit_service.get_hit(bundle_id, as_odm=True)
    if root_hit is None:
        raise NotFoundException(f"Bundle hit {bundle_id} does not exist")

    _case = find_case_for_bundle(bundle_id)
    if _case is None:
        # Hit exists but is not a bundle — match develop's "must be a bundle" error
        raise InvalidDataException("The specified hit must be a bundle.")

    case: Case | None = datastore().case.get(_case.case_id)
    if case is None:
        raise NotFoundException(f"Case {_case.case_id} not found")

    if hit_ids == ["*"]:
        values_to_remove = [item.value for item in case.items if item.value != bundle_id]
    else:
        values_to_remove = [hid for hid in hit_ids if hid != bundle_id]

    if user is not None:
        values_to_remove = hit_service.filter_accessible_hits(user, values_to_remove)

    if values_to_remove:
        # Filter to only values that actually exist in the case
        existing_values = [item.value for item in case.items]
        values_to_remove = [v for v in values_to_remove if v in existing_values]

        if values_to_remove:
            item_ids_to_remove = [item.id for item in case.items if item.value in values_to_remove]
            # force=True is required when removing all children via wildcard because the "hits/" folder
            # item is included in the removal set and may still have children at removal time.
            use_force = hit_ids == ["*"]
            case_service.remove_case_items(_case, item_ids_to_remove, force=use_force, refresh=refresh)

    updated_case: Case | None = datastore().case.get(_case.case_id)
    if updated_case is None:  # pragma: no cover
        raise NotFoundException(f"Case {_case.case_id} not found")

    return synthesize_bundle_response(updated_case, root_hit, user=user)


def synthesize_bundle_response(
    case: Case,
    root_hit: Hit,
    warnings: list[str] | None = None,
    user: User | None = None,
) -> dict[str, Any]:
    """Build a legacy bundle-shaped response from a case and its root hit.

    The returned dict looks like the old bundle hit with synthetic
    ``is_bundle``, ``hits``, and ``bundle_size`` fields injected into
    ``howler``.
    """
    child_ids = [
        item.value for item in case.items if item.type == CaseItemTypes.HIT and item.value != root_hit.howler.id
    ]
    if user is not None:
        child_ids = hit_service.filter_accessible_hits(user, child_ids)

    hit_data = root_hit.as_primitives()
    hit_data["howler"]["is_bundle"] = len(child_ids) > 0
    hit_data["howler"]["hits"] = child_ids
    hit_data["howler"]["bundle_size"] = len(child_ids)
    hit_data["_deprecation"] = DEPRECATION_MESSAGE
    hit_data["_case_id"] = case.case_id

    if warnings:
        hit_data["_warnings"] = warnings

    return hit_data
