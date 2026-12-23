import chevron

from howler.actions.models import ActionArguments, ActionDescription, ActionSpecification, ActionStep, NonEmptyStr
from howler.common.exceptions import ForbiddenException, InvalidDataException, NotFoundException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import CLASSIFICATION
from howler.datastore.exceptions import DataStoreException, VersionConflictException
from howler.odm.models.action import VALID_TRIGGERS
from howler.odm.models.case import CaseItem, CaseItemTypes
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import case_service, comms_service

logger = get_logger(__file__)

OPERATION_ID = "add_to_case"
DEFAULT_DESTINATION = "related/{{howler.analytic}} ({{howler.id}})"


class AddToCaseArguments(ActionArguments):
    """Arguments of the add_to_case operation."""

    case_id: NonEmptyStr
    destination: NonEmptyStr = DEFAULT_DESTINATION


def execute(  # noqa: C901
    query: str,
    case_id: str | None = None,
    destination: str = DEFAULT_DESTINATION,
    user: User | None = None,
    **kwargs,
):
    """Add matching alerts to a given case.

    Args:
        query (str): The query on which to apply this automation.
        case_id (str): The ID of the case to add the alerts to.
        destination (str): A Mustache-compatible template string for the case path at which each
            alert will be placed, in the form "path/to/parent/name". The hit's fields are
            available as template variables. Defaults to "related/{{howler.analytic}} ({{howler.id}})".
    """
    if not case_id:
        return [
            {
                "query": query,
                "outcome": "error",
                "title": "Missing Case ID",
                "message": "A case_id must be provided.",
            }
        ]

    ds = datastore()

    case, version = case_service.get_case(case_id, as_odm=True, version=True, user=user)
    if not case:
        return [
            {
                "query": query,
                "outcome": "error",
                "title": "Case Not Found",
                "message": f"No case with ID '{case_id}' exists.",
            }
        ]

    hits = ds.hit.search(query, rows=1000)["items"]

    if not hits:
        return [
            {
                "query": query,
                "outcome": "skipped",
                "title": "No Matching Hits",
                "message": "No hits matched the query, so the action was skipped.",
            }
        ]

    report = []
    skipped: list[str] = []
    added: list[str] = []
    original_item_count = len(case.items)
    seen_hit_values = {item.value for item in case.items if item.type == CaseItemTypes.HIT}
    pending_items: list[CaseItem] = []

    for hit in hits:
        hit_id = hit.howler.id
        if hit_id in seen_hit_values:
            skipped.append(f"{hit_id}: Item {hit_id} already exists in case {case.case_id}")
            continue
        if not is_classification_accessible(user, hit.classification) or not CLASSIFICATION.is_accessible(
            case.classification, hit.classification
        ):
            skipped.append(f"{hit_id}: Cannot add hit at classification {hit.classification} to case")
            continue

        rendered_destination = chevron.render(destination, hit.as_primitives())
        try:
            item_path, name = rendered_destination.rsplit("/", maxsplit=1)
        except ValueError:
            item_path = None
            name = rendered_destination

        try:
            parent = case_service.get_parent_from_path(case, item_path, create_if_missing=True, user=user)
            pending_items.append(
                CaseItem(
                    {
                        "type": CaseItemTypes.HIT,
                        "value": hit_id,
                        "name": name,
                        "parent": parent.id if parent else None,
                    }
                )
            )
            seen_hit_values.add(hit_id)
            added.append(hit_id)
        except (InvalidDataException, NotFoundException, ForbiddenException) as e:  # pragma: no cover
            skipped.append(f"{hit_id}: {e}")
        except Exception as e:  # pragma: no cover
            skipped.append(f"{hit_id}: {e}")

    if pending_items:
        try:
            case_service.append_hits(case, pending_items, user=user, refresh=True)
        except (InvalidDataException, NotFoundException, ForbiddenException, DataStoreException) as e:
            logger.exception("Exception appending hits to case:")
            return [
                {
                    "query": query,
                    "outcome": "error",
                    "title": "Case update failed",
                    "message": str(e),
                }
            ]

    if len(case.items) != original_item_count:
        try:
            new_version = case.save(refresh="wait_for", version=version)
        except (DataStoreException, VersionConflictException):
            logger.exception("Exception on save:")
            return [
                {
                    "query": query,
                    "outcome": "error",
                    "title": "Case update failed",
                    "message": "There was a datastore error or version conflict when updating the case.",
                }
            ]
        comms_service.emit("cases", {"case": case.as_primitives(), "version": new_version})

    if added:
        report.append(
            {
                "query": f"howler.id:({' OR '.join(added)})",
                "outcome": "success",
                "title": "Added to Case",
                "message": f"{len(added)} alert(s) successfully added to case '{case_id}'.",
            }
        )

    if skipped:
        report.append(
            {
                "query": query,
                "outcome": "skipped",
                "title": "Skipped Alerts",
                "message": f"{len(skipped)} alert(s) could not be added: {'; '.join(skipped)}",
            }
        )

    return report


def specification() -> ActionSpecification:
    """Specify various properties of the action, such as title, descriptions, permissions and input steps."""
    return ActionSpecification(
        id=OPERATION_ID,
        title="Add to Case",
        priority=9,
        i18n_key=f"operations.{OPERATION_ID}",
        description=ActionDescription(short="Add matching alerts to a case", long=execute.__doc__),
        roles=["automation_basic"],
        steps=[ActionStep(args={"case_id": [], "destination": []})],
        triggers=VALID_TRIGGERS,
        arguments=AddToCaseArguments,
    )
