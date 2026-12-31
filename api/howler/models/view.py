"""View model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypeAlias

from pydantic import Field

from howler.models import (
    UUID,
    Boolean,
    CaseInsensitiveKeyword,
    HowlerBaseModel,
    HowlerESModel,
    Integer,
    Keyword,
    export_model,
    metadata,
    one_of,
    register_model,
)
from howler.models.ownership import Ownership
from howler.utils.uid import get_random_id

DEFAULT_INDEXES = ["hit"]


@register_model(
    index=True, store=True, description="The field and width of a column to display in a grid view.", embedded=True
)
class GridColumn(HowlerBaseModel):
    """The field and width of a column to display in a grid view."""

    field: Keyword
    """The field key for this column."""
    width: Integer | None = None
    """The width of this column in pixels."""


@register_model(index=True, store=True, description="Additional View Settings", embedded=True)
class Settings(HowlerBaseModel):
    """Additional View Settings."""

    advance_on_triage: Boolean = False
    """Should the user advance to the next alert when triage is complete?"""
    display: Annotated[str | None, one_of(["list", "grid"]), metadata(optional=True)] = None
    """The layout to use when opening this view"""
    columns: list[Annotated[GridColumn, metadata(description="The columns to display in this view.")]] | None = None


@register_model(index=True, store=True, description="Model of views", id_field="view_id")
class BaseView(Ownership, HowlerESModel):
    """Model of views."""

    view_id: UUID = Field(default_factory=get_random_id)
    """A UUID for this view"""
    indexes: list[Keyword] = DEFAULT_INDEXES
    """What indexes this view applies to."""
    title: CaseInsensitiveKeyword
    """The name of this view."""
    query: CaseInsensitiveKeyword
    """The query to run in this view."""
    sort: CaseInsensitiveKeyword | None = None
    """The sorting to use with this view."""
    span: Keyword | None = None
    """The time span to use by default when opening this view"""
    type: Annotated[str, one_of(["personal", "global", "readonly"])]
    """The type of view"""
    settings: Annotated[Settings, metadata(default={"advance_on_triage": False})]
    """Additional View Settings"""


if TYPE_CHECKING:
    View: TypeAlias = BaseView
else:
    View = export_model(BaseView, index="view")
