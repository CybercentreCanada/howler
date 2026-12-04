"""Action model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypeAlias

from pydantic import Field

from howler.models import (
    UUID,
    CaseInsensitiveKeyword,
    HowlerBaseModel,
    HowlerESModel,
    Keyword,
    export_model,
    one_of,
    register_model,
)
from howler.models.ownership import Ownership
from howler.utils.uid import get_random_id

VALID_TRIGGERS = ["create", "demote", "promote", "add_label", "remove_label"]


@register_model(index=True, store=True, description="Model of action operations", embedded=True)
class Operation(HowlerBaseModel):
    """Model of action operations."""

    operation_id: Keyword
    """The ID of the action."""
    data_json: Keyword | None = None
    """The data necessary to execute the action, in raw JSON format."""


@register_model(index=True, store=True, description="Model of actions", id_field="action_id")
class BaseAction(Ownership, HowlerESModel):
    """Model of actions."""

    action_id: UUID = Field(default_factory=get_random_id)
    """A UUID for this action"""
    name: CaseInsensitiveKeyword
    """The name of the action."""
    query: CaseInsensitiveKeyword
    """The query this action is run against."""
    triggers: list[Annotated[str, one_of(VALID_TRIGGERS)]] = []
    """A list of events for which trigger this action"""
    operations: list[Operation] = []
    """A list of the operations this action consists of."""


if TYPE_CHECKING:
    Action: TypeAlias = BaseAction
else:
    Action = export_model(BaseAction, index="action")
