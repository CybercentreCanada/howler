"""Request model for an ownership permission update."""

from __future__ import annotations

from typing import Annotated

from howler.models import HowlerBaseModel, Keyword, one_of, register_model


@register_model(
    index=False,
    store=False,
    description="A permission entry for ownership permission updates",
    embedded=True,
)
class PermissionRequest(HowlerBaseModel):
    """A permission entry for ownership permission updates."""

    privilege: Annotated[str, one_of(["admins", "members", "owner"])]
    """The permission level to update"""
    user_id: Keyword
    """The user ID to grant or revoke for the selected privilege."""
