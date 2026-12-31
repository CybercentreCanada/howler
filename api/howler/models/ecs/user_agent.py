"""ECS user_agent field set."""

from __future__ import annotations

from howler.models import HowlerBaseModel, Keyword, register_model
from howler.models.ecs.os import OS


@register_model(index=True, store=True, description="Information about the device.", embedded=True)
class Device(HowlerBaseModel):
    """Information about the device."""

    name: Keyword | None = None
    """Name of the device."""


@register_model(
    index=True,
    store=True,
    description="The user_agent fields normally come from a browser request.",
    embedded=True,
)
class UserAgent(HowlerBaseModel):
    """The user_agent fields normally come from a browser request."""

    device: Device | None = None
    """Information about the device."""
    name: Keyword | None = None
    """Name of the user agent."""
    original: Keyword | None = None
    """Unparsed user_agent string."""
    os: OS | None = None
    """OS fields contain information about the operating system."""
    version: Keyword | None = None
    """Version of the user agent."""
