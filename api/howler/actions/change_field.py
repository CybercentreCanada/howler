from typing import Annotated, Any

from howler.actions.models import ActionArguments, ActionDescription, ActionSpecification, ActionStep, one_of
from howler.common.loader import datastore
from howler.datastore.operations import OdmHelper
from howler.models.action import VALID_TRIGGERS
from howler.models.hit import Hit
from howler.models.registry import model_registry

OPERATION_ID = "change_field"


def _hit_fields() -> list[str]:
    return list(model_registry.flat_fields(Hit))


class ChangeFieldArguments(ActionArguments):
    """Arguments of the change_field operation."""

    field: Annotated[str, one_of("field", _hit_fields)]
    value: Any


def execute(query: str, field: str, value: str, **kwargs):
    """Change one of the fields of a hit

    Args:
        query (str): The query to run this action on
        field (str): The field to update.
        value (str): The value to set it to. Must be a string.
    """
    ds = datastore()
    if field not in model_registry.flat_fields(Hit):
        return [
            {
                "query": query,
                "outcome": "error",
                "title": "Invalid field",
                "message": (f"Field '{field}' does not exist. You must pick a valid entry from the howler index."),
            }
        ]

    report = []

    try:
        ds.hit.update_by_query(
            query,
            [OdmHelper(Hit).update(field, value)],
        )

        report.append(
            {
                "query": query,
                "outcome": "success",
                "title": "Executed Successfully",
                "message": f"Field '{field}' updated to value '{value}' for all matching hits.",
            }
        )
    except Exception as e:
        report.append(
            {
                "query": query,
                "outcome": "error",
                "title": "Failed to Execute",
                "message": str(e),
            }
        )

    return report


def specification() -> ActionSpecification:
    """Specify various properties of the action, such as title, descriptions, permissions and input steps."""
    return ActionSpecification(
        id=OPERATION_ID,
        title="Change Field",
        i18n_key=f"operations.{OPERATION_ID}",
        description=ActionDescription(short="Change one of the fields of a hit", long=execute.__doc__),
        roles=["automation_advanced", "actionrunner_advanced", "admin"],
        steps=[ActionStep(args={"field": [], "value": []}, options={"field": _hit_fields()})],
        triggers=VALID_TRIGGERS,
        arguments=ChangeFieldArguments,
    )
