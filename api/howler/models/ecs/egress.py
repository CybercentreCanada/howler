"""ECS egress field set."""

from __future__ import annotations

from howler.models import HowlerBaseModel, Keyword, register_model


@register_model(
    index=True,
    store=True,
    description="Holds information like interface number, name, vlan, and zone to classify egress traffic",
    embedded=True,
)
class Egress(HowlerBaseModel):
    """Holds information like interface number, name, vlan, and zone to classify egress traffic."""

    zone: Keyword | None = None
    """Network zone of outbound traffic"""
