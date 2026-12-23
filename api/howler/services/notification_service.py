from typing import Any

from howler.common.exceptions import InvalidDataException, NotFoundException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.datastore.exceptions import SearchException
from howler.odm.models.notification import Notification
from howler.services import comms_service
from howler.utils.str_utils import sanitize_lucene_query

logger = get_logger(__file__)


def create_notification(notification: Notification) -> Notification | None:
    """Persist and emit a notification, skipping notifications users would send to themselves."""
    if notification.sender and notification.recipient == notification.sender:
        return None

    datastore().notification.save(notification.notification_id, notification)
    comms_service.emit("notification", notification.as_primitives())
    return notification


def get_user_notifications(username: str, offset: int = 0, rows: int = 25) -> dict[str, Any]:
    """Return a page of the user's notifications, newest first."""
    query = f'recipient:"{sanitize_lucene_query(username)}"'
    try:
        result = datastore().notification.search(
            query,
            as_obj=False,
            offset=offset,
            rows=rows,
            sort="created desc",
            track_total_hits=True,
        )
        unread = datastore().notification.count(query, filters="read:false")["count"]
    except SearchException as error:
        logger.exception("Unable to retrieve notifications for %s", username)
        raise InvalidDataException(str(error)) from error

    return {
        **result,
        "unread": unread,
    }


def _get_user_notification(notification_id: str, username: str) -> Notification:
    """Return a notification owned by the user, hiding notifications that belong to other users."""
    notification = datastore().notification.get(notification_id)
    if not notification or notification.recipient != username:
        raise NotFoundException(f"Notification {notification_id} does not exist.")

    return notification


def mark_notification_read(notification_id: str, username: str, read: bool = True) -> Notification:
    """Mark one of the user's notifications as read or unread and return the updated notification."""
    notification = _get_user_notification(notification_id, username)
    if notification.read == read:
        return notification

    notification.read = read
    datastore().notification.save(notification.notification_id, notification, refresh="wait_for")

    return notification


def delete_notification(notification_id: str, username: str) -> None:
    """Delete one of the user's notifications."""
    _get_user_notification(notification_id, username)

    datastore().notification.delete(notification_id)
