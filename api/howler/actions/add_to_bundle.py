"""Deprecated add_to_bundle action — delegates to add_to_case via bundle_compat_service."""

from howler.actions import check_hit_limit
from howler.actions.models import ActionArguments, ActionDescription, ActionSpecification, ActionStep, NonEmptyStr
from howler.common.exceptions import NotFoundException
from howler.common.loader import datastore
from howler.config import CLASSIFICATION
from howler.odm.models.action import VALID_TRIGGERS
from howler.odm.models.case import CaseItem, CaseItemTypes
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import bundle_compat_service, case_service, comms_service
from howler.utils.str_utils import sanitize_lucene_query

OPERATION_ID = "add_to_bundle"
MAX_HITS_BASIC = 10
MAX_HITS_ADVANCED = 1000
SKIP_CENTRAL_LIMIT = True  # This operation transforms the query, handles limit check locally


class AddToBundleArguments(ActionArguments):
    """Arguments of the add_to_bundle operation."""

    bundle_id: NonEmptyStr


def execute(query: str, bundle_id: str | None = None, user: User | None = None, **kwargs):  # noqa: C901
    """Add a set of hits matching the query to the specified bundle (deprecated — uses cases).

    Args:
        query (str): The query containing the matching hits
        bundle_id (str): The ``howler.id`` of the bundle to add the hits to.
    """
    report = []

    if not bundle_id:
        return [
            {
                "query": query,
                "outcome": "error",
                "title": "Invalid Bundle ID",
                "message": "Bundle ID cannot be empty.",
            }
        ]

    try:
        case = bundle_compat_service.find_case_for_bundle(bundle_id)
        if case is None:
            report.append(
                {
                    "query": query,
                    "outcome": "error",
                    "title": "Invalid Bundle",
                    "message": f"Either a hit with ID {bundle_id} does not exist, or it has no associated case.",
                }
            )
            return report

        ds = datastore()

        # Check hit limit against the query before searching
        if user:
            limit_error = check_hit_limit(query, user, MAX_HITS_BASIC, MAX_HITS_ADVANCED)
            if limit_error:
                return [limit_error]

        matching_hits = ds.hit.search(query, rows=MAX_HITS_ADVANCED)["items"]

        if not matching_hits:
            report.append(
                {
                    "query": query,
                    "outcome": "skipped",
                    "title": "No Matching Hits",
                    "message": "There were no hits matching this query.",
                }
            )
            return report

        original_item_count = len(case.items)
        folder = case_service.get_parent_from_path(case, "hits", create_if_missing=True, user=user)

        added: list[str] = []
        skipped: list[str] = []
        seen_hit_values = {item.value for item in case.items if item.type == CaseItemTypes.HIT}
        pending_items: list[CaseItem] = []
        for hit in matching_hits:
            hit_id = hit.howler.id
            if (
                hit_id in seen_hit_values
                or not is_classification_accessible(user, hit.classification)
                or not CLASSIFICATION.is_accessible(case.classification, hit.classification)
            ):
                skipped.append(hit_id)
                continue

            seen_hit_values.add(hit_id)
            pending_items.append(
                CaseItem(
                    {
                        "type": CaseItemTypes.HIT,
                        "value": hit_id,
                        "name": f"{hit.howler.analytic} ({hit_id})",
                        "parent": folder.id if folder else None,
                    }
                )
            )
            added.append(hit_id)

        if pending_items:
            case_service.append_hits(case, pending_items, user=user, refresh=True)

        if len(case.items) != original_item_count:
            new_version = case.save(refresh="wait_for")
            comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})

        if skipped:
            report.append(
                {
                    "query": f"howler.id:({' OR '.join(sanitize_lucene_query(h) for h in skipped)})",
                    "outcome": "skipped",
                    "title": "Skipped Hits",
                    "message": "These hits could not be added (already present or invalid).",
                }
            )

        if added:
            report.append(
                {
                    "query": f"howler.id:({' OR '.join(sanitize_lucene_query(h) for h in added)})",
                    "outcome": "success",
                    "title": "Executed Successfully",
                    "message": "The specified bundle has had all matching hits added.",
                }
            )

    except NotFoundException as e:
        report.append(
            {
                "query": query,
                "outcome": "error",
                "title": "Failed to Execute",
                "message": str(e),
            }
        )
    except Exception as e:
        report.append(
            {
                "query": query,
                "outcome": "error",
                "title": "Failed to Execute",
                "message": f"Unknown exception occurred: {str(e)}",
            }
        )

    return report


def specification() -> ActionSpecification:
    """Specify various properties of the action, such as title, descriptions, permissions and input steps."""
    return ActionSpecification(
        id=OPERATION_ID,
        title="Add to Bundle (Deprecated)",
        priority=6,
        i18n_key=f"operations.{OPERATION_ID}",
        description=ActionDescription(
            short="Add a set of hits to a bundle (deprecated — uses cases)", long=execute.__doc__
        ),
        roles=["automation_basic", "actionrunner_basic"],
        steps=[ActionStep(args={"bundle_id": []})],
        triggers=VALID_TRIGGERS,
        arguments=AddToBundleArguments,
    )
