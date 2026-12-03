"""ECS group field set."""

from __future__ import annotations

from howler.models import HowlerBaseModel, Keyword, register_model


@register_model(
    index=True,
    store=True,
    description="The group fields are meant to represent groups that are relevant to the event.",
    embedded=True,
)
class Group(HowlerBaseModel):
    """The group fields are meant to represent groups that are relevant to the event."""

    domain: Keyword | None = None
    """Name of the directory the group is a member of."""
    id: Keyword | None = None
    """Unique identifier for the group on the system/platform."""
    name: Keyword | None = None
    """Name of the group."""


@register_model(index=True, store=True, description="Shorter representation of a group.", embedded=True)
class ShortGroup(HowlerBaseModel):
    """Shorter representation of a group."""

    id: Keyword | None = None
    """Unique identifier for the group on the system/platform."""
    name: Keyword | None = None
    """Name of the group."""
