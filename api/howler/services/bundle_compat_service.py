"""Backward-compatibility shim translating legacy bundle operations into case operations.

All public functions in this module accept the same inputs as the removed bundle
endpoints and return synthesized legacy-shaped responses so that existing callers
continue to work without modification.

.. deprecated::
    Use the ``/api/v2/case/`` endpoints directly.  These shims will be removed
    in a future release.
"""

from typing import Any, Literal

from howler.common.exceptions import HowlerException, InvalidDataException, NotFoundException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.datastore.exceptions import DataStoreException
from howler.odm.models.case import Case, CaseItem, CaseItemTypes
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.services import case_service, comms_service, hit_service, post_write_service


class BundleConflictException(HowlerException):
    """Raised when a duplicate child is added to a bundle."""


logger = get_logger(__file__)

DEPRECATION_MESSAGE = (
    "Bundle endpoints are deprecated and will be removed in a future release. Use /api/v2/case/ endpoints instead."
)


def _find_bundle_case(hit_id: str, hit: Hit, cases_by_id: dict[str, Case]) -> Case | None:
    """Return the backing case when *hit* is at root level (no parent) in one of its related cases."""
    for related_id in hit.howler.related:
        case = cases_by_id.get(related_id)
        if case is not None and any(item.value == hit_id and item.parent is None for item in case.items):
            return case
    return None


def _load_hits_and_related_cases(
    hit_ids: list[str],
) -> tuple[dict[str, Hit], dict[str, Case], dict[str, tuple[Hit, str]]]:
    """Batch-load hits, versions, and all cases referenced by their ``howler.related`` lists."""
    unique_hit_ids = list(dict.fromkeys(hit_ids))
    if not unique_hit_ids:
        return {}, {}, {}

    ds = datastore()
    hits_with_versions = ds.hit.multiget(unique_hit_ids, error_on_missing=False, version=True)
    hits_by_id = {hit_id: pair[0] for hit_id, pair in hits_with_versions.items()}
    related_case_ids = list(
        dict.fromkeys(related_id for hit in hits_by_id.values() for related_id in hit.howler.related)
    )
    cases_by_id: dict[str, Case] = (
        ds.case.multiget(related_case_ids, as_dictionary=True, as_obj=True, error_on_missing=False)
        if related_case_ids
        else {}
    )
    return hits_by_id, cases_by_id, hits_with_versions


def find_case_for_bundle(bundle_hit_id: str) -> Case | None:
    """Return the case_id of the case that contains *bundle_hit_id* at its root.

    The lookup relies on the ``howler.related`` back-reference that
    ``case_service.append_case_item`` automatically sets on the hit.
    """
    hit = hit_service.get_hit(bundle_hit_id, as_odm=True)
    if hit is None:
        return None

    related_ids = list(dict.fromkeys(hit.howler.related))
    if not related_ids:
        return None

    cases_by_id: dict[str, Case] = datastore().case.multiget(
        related_ids, as_dictionary=True, as_obj=True, error_on_missing=False
    )
    return _find_bundle_case(bundle_hit_id, hit, cases_by_id)


def create_bundle(
    bundle_hit_data: dict[str, Any],
    child_hit_ids: list[str],
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None = "wait_for",
) -> dict[str, Any]:
    """Create a hit + case that together represent a legacy bundle.

    1. Ingest the root bundle hit via ``hit_service``.
    2. Create a case titled ``{analytic} - {detection}``.
    3. Append the root hit at path ``""`` (root).
    4. Append each child hit under ``hits/``.

    Post-write processing for the root hit runs once the case exists, or is left to an enclosing
    ``post_write_service.deferred`` scope.

    Args:
        bundle_hit_data: Raw hit dictionary used as the template for the root bundle hit.
        child_hit_ids: IDs of existing hits to attach under ``hits/``.
        user: Acting user for hit/case creation and post-write processing.
        refresh: Datastore refresh strategy applied to the root hit write and post-write hooks.

    Returns:
        A synthesized legacy bundle response.
    """
    with post_write_service.deferred() as pending:
        case, odm, warnings = _create_bundle_case(bundle_hit_data, child_hit_ids, user, refresh)

    return synthesize_bundle_response(case, odm, warnings=[*warnings, *pending.warnings], user=user)


def _create_bundle_case(
    bundle_hit_data: dict[str, Any],
    child_hit_ids: list[str],
    user: User,
    refresh: Literal["true", "false", "wait_for"] | None,
) -> tuple[Case, Hit, list[str]]:
    """Validate children, create the root hit and backing case, and commit back-references."""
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

    # Validate children before creating anything
    child_hits_by_id, related_cases_by_id, child_hits_with_versions = _load_hits_and_related_cases(child_hit_ids)
    for child_id in child_hit_ids:
        child_hit = child_hits_by_id.get(child_id)
        if child_hit is None:
            logger.warning("Child hit %s does not exist, skipping", child_id)
            continue
        if _find_bundle_case(child_id, child_hit, related_cases_by_id) is not None:
            raise InvalidDataException(
                f"You cannot specify a bundle as a child of another bundle - {child_id} is a bundle."
            )

    odm, warnings = hit_service.convert_hit(bundle_hit_data, unique=True, ignore_extra_values=True)
    hit_service.create_hit(odm.howler.id, odm, user=user, refresh=refresh)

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

    seen_child_ids = {item.value for item in case.items if item.type == CaseItemTypes.HIT}
    child_items: list[CaseItem] = []
    for child_id in child_hit_ids:
        child_hit = child_hits_by_id.get(child_id)
        if child_hit is None or child_id in seen_child_ids:
            continue

        seen_child_ids.add(child_id)
        child_items.append(
            CaseItem(
                {
                    "type": CaseItemTypes.HIT,
                    "value": child_id,
                    "name": f"{child_hit.howler.analytic} ({child_hit.howler.id})",
                    "parent": folder.id if folder else None,
                }
            )
        )

    if child_items:
        try:
            case_service.append_hits(
                case,
                child_items,
                user=user,
                refresh=False,
                preloaded_hits=child_hits_with_versions,
            )
        except (InvalidDataException, NotFoundException, DataStoreException) as exc:  # pragma: no cover
            logger.warning("Could not add child hits to case %s: %s", case.case_id, exc)

    new_version = case.save()
    datastore().hit.commit()
    comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})
    return case, odm, warnings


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

    child_hits_by_id, related_cases_by_id, child_hits_with_versions = _load_hits_and_related_cases(hit_ids)
    for hit_id in hit_ids:
        child_hit = child_hits_by_id.get(hit_id)
        if child_hit is not None and _find_bundle_case(hit_id, child_hit, related_cases_by_id) is not None:
            raise InvalidDataException(
                f"You cannot specify a bundle as a child of another bundle - {hit_id} is a bundle."
            )

    child_items: list[CaseItem] = []
    for hit_id in hit_ids:
        if hit_id not in child_hits_by_id:  # pragma: no cover
            logger.warning("Hit %s does not exist, skipping", hit_id)
            continue

        child_items.append(CaseItem({"type": CaseItemTypes.HIT, "value": hit_id}))

    if child_items:
        case_service.append_hits(
            case,
            child_items,
            refresh=refresh not in (None, "false"),
            preloaded_hits=child_hits_with_versions,
        )

    new_version = case.save(refresh=refresh)
    comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})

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
