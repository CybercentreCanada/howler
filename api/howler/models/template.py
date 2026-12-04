"""Template model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypeAlias

from pydantic import Field

from howler.models import UUID, CaseInsensitiveKeyword, HowlerESModel, Keyword, export_model, one_of, register_model
from howler.utils.uid import get_random_id


@register_model(index=True, store=True, description="Model of templates", id_field="template_id")
class BaseTemplate(HowlerESModel):
    """Model of templates."""

    template_id: UUID = Field(default_factory=get_random_id)
    """A UUID for this template"""
    analytic: CaseInsensitiveKeyword
    """The analytic which this template applies to."""
    detection: CaseInsensitiveKeyword | None = None
    """The detection which this template applies to."""
    type: Annotated[str, one_of(["personal", "global"])]
    """The type of template - personal or global?"""
    owner: Keyword | None = None
    """The person to whom this template belongs. Applies to personal templates only."""
    keys: list[Keyword] = []
    """The list of fields to show when this template is used."""


if TYPE_CHECKING:
    Template: TypeAlias = BaseTemplate
else:
    Template = export_model(BaseTemplate, index="template")
