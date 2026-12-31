"""Notification model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypeAlias

from pydantic import Field

from howler.models import (
    UUID,
    Boolean,
    Date,
    HowlerESModel,
    Keyword,
    Text,
    export_model,
    matches,
    metadata,
    register_model,
)
from howler.models.fields import RELATIVE_PATH_REGEX
from howler.utils.isotime import now_as_datetime
from howler.utils.uid import get_random_id


@register_model(
    index=True,
    store=True,
    description="A notification delivered to a Howler user for a resource.",
    id_field="notification_id",
)
class BaseNotification(HowlerESModel):
    """A notification delivered to a Howler user for a resource."""

    notification_id: UUID = Field(default_factory=get_random_id)
    """A unique identifier for this notification."""
    resource_type: Keyword
    """The type of resource referenced by the notification."""
    recipient: Keyword
    """The username of the notification recipient."""
    resource_id: Keyword
    """A unique identifier for the resource."""
    sender: Keyword | None = None
    """The username that triggered the notification."""
    created: Date = Field(default_factory=now_as_datetime)
    """The time the notification was created."""
    resource_name: Keyword
    """The display name of the referenced resource."""
    read: Boolean = False
    """Whether the message has been read by recipient."""
    message: Text
    """The message displayed to the recipient."""
    url_path: Annotated[str | None, matches(RELATIVE_PATH_REGEX), metadata(optional=True)] = None
    """A UI path for the referenced resource. Must be a relative path, not a full URL."""


if TYPE_CHECKING:
    Notification: TypeAlias = BaseNotification
else:
    Notification = export_model(BaseNotification, index="notification")
