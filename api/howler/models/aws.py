"""AWS provider fields."""

from __future__ import annotations

from howler.models import HowlerBaseModel, Keyword, register_model


@register_model(index=True, store=True, description="Cloud account information.", embedded=True)
class Account(HowlerBaseModel):
    """Cloud account information."""

    id: Keyword | None = None
    """The ID of the AWS Account."""
    name: Keyword | None = None
    """The name of the AWS Account."""


@register_model(index=True, store=True, description="Organization information.", embedded=True)
class Organization(HowlerBaseModel):
    """Organization information."""

    id: Keyword | None = None
    """The ID of the AWS Organization."""
    organizational_unit: Keyword | None = None
    """The Organizational Unit the Account belongs to."""


@register_model(index=True, store=True, description="Fields related to AWS.", embedded=True)
class AWS(HowlerBaseModel):
    """Fields related to AWS."""

    account: Account | None = None
    """AWS account information."""
    organization: Organization | None = None
    """Organization information."""
