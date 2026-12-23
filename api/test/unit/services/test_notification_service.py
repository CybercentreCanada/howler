"""Unit tests for the notification service."""

from unittest.mock import MagicMock, patch

import pytest

from howler.common.exceptions import InvalidDataException, NotFoundException
from howler.datastore.exceptions import SearchException
from howler.odm.models.notification import Notification
from howler.services import notification_service


def _notification(
    notification_id: str = "0b6f8c1e-6f1c-4c55-9d3e-3c7d6a1f2b9a",
    recipient: str = "alice",
    sender: str = "bob",
    read: bool = False,
) -> Notification:
    return Notification(
        {
            "notification_id": notification_id,
            "recipient": recipient,
            "sender": sender,
            "resource_type": "analytic",
            "resource_id": "a7c2f1f0-2f43-4d2b-9b4c-2c7e9f6d1e11",
            "resource_name": "Suspicious Login",
            "message": f"{sender} commented on your analytic Suspicious Login.",
            "url_path": "/analytics/a7c2f1f0-2f43-4d2b-9b4c-2c7e9f6d1e11",
            "read": read,
        }
    )


class TestGetUserNotifications:
    """Tests for retrieving a user's notifications."""

    @patch("howler.services.notification_service.datastore")
    def test_queries_recipient_newest_first(self, mock_datastore):
        notification = {"notification_id": "n-1", "recipient": "alice", "message": "hello"}
        mock_datastore.return_value.notification.search.return_value = {
            "items": [notification],
            "offset": 5,
            "rows": 10,
            "total": 6,
        }
        mock_datastore.return_value.notification.count.return_value = {"count": 2}

        result = notification_service.get_user_notifications("alice", offset=5, rows=10)

        assert result == {"items": [notification], "offset": 5, "rows": 10, "total": 6, "unread": 2}
        mock_datastore.return_value.notification.count.assert_called_once_with(
            'recipient:"alice"', filters="read:false"
        )
        mock_datastore.return_value.notification.search.assert_called_once_with(
            'recipient:"alice"',
            as_obj=False,
            offset=5,
            rows=10,
            sort="created desc",
            track_total_hits=True,
        )

    @patch("howler.services.notification_service.datastore")
    def test_sanitizes_username_in_query(self, mock_datastore):
        mock_datastore.return_value.notification.search.return_value = {
            "items": [],
            "offset": 0,
            "rows": 25,
            "total": 0,
        }
        mock_datastore.return_value.notification.count.return_value = {"count": 0}

        notification_service.get_user_notifications('al"ice OR recipient:*')

        query = mock_datastore.return_value.notification.search.call_args.args[0]
        assert query == 'recipient:"al\\"ice OR recipient\\:\\*"'

    @patch("howler.services.notification_service.datastore")
    def test_search_failure_raises_invalid_data(self, mock_datastore):
        mock_datastore.return_value.notification.search.side_effect = SearchException("bad search")

        with pytest.raises(InvalidDataException):
            notification_service.get_user_notifications("alice")

    @patch("howler.services.notification_service.datastore")
    def test_count_failure_raises_invalid_data(self, mock_datastore):
        mock_datastore.return_value.notification.search.return_value = {
            "items": [],
            "offset": 0,
            "rows": 25,
            "total": 0,
        }
        mock_datastore.return_value.notification.count.side_effect = SearchException("bad count")

        with pytest.raises(InvalidDataException):
            notification_service.get_user_notifications("alice")


class TestMarkNotificationRead:
    """Tests for marking a notification as read or unread."""

    @patch("howler.services.notification_service.datastore")
    def test_marks_unread_notification_read(self, mock_datastore):
        collection = mock_datastore.return_value.notification
        stored = _notification(read=False)
        collection.get.return_value = stored

        result = notification_service.mark_notification_read(stored.notification_id, "alice")

        assert result is stored
        assert result.read is True
        collection.save.assert_called_once_with(stored.notification_id, stored, refresh="wait_for")

    @patch("howler.services.notification_service.datastore")
    def test_already_read_notification_is_not_updated(self, mock_datastore):
        collection = mock_datastore.return_value.notification
        stored = _notification(read=True)
        collection.get.return_value = stored

        result = notification_service.mark_notification_read(stored.notification_id, "alice")

        assert result.read is True
        collection.save.assert_not_called()

    @patch("howler.services.notification_service.datastore")
    def test_marks_read_notification_unread(self, mock_datastore):
        collection = mock_datastore.return_value.notification
        stored = _notification(read=True)
        collection.get.return_value = stored

        result = notification_service.mark_notification_read(stored.notification_id, "alice", read=False)

        assert result is stored
        assert result.read is False
        collection.save.assert_called_once_with(stored.notification_id, stored, refresh="wait_for")

    @patch("howler.services.notification_service.datastore")
    def test_already_unread_notification_is_not_updated(self, mock_datastore):
        collection = mock_datastore.return_value.notification
        stored = _notification(read=False)
        collection.get.return_value = stored

        result = notification_service.mark_notification_read(stored.notification_id, "alice", read=False)

        assert result.read is False
        collection.save.assert_not_called()

    @pytest.mark.parametrize("stored", [None, _notification(recipient="bob", read=False)], ids=["missing", "foreign"])
    @patch("howler.services.notification_service.datastore")
    def test_missing_or_foreign_notification_raises_not_found(self, mock_datastore, stored):
        collection = mock_datastore.return_value.notification
        collection.get.return_value = stored

        with pytest.raises(NotFoundException):
            notification_service.mark_notification_read("n-1", "alice")
        collection.save.assert_not_called()


class TestDeleteNotification:
    """Tests for deleting a notification."""

    @patch("howler.services.notification_service.datastore")
    def test_deletes_own_notification(self, mock_datastore):
        collection = mock_datastore.return_value.notification
        stored = _notification(recipient="alice")
        collection.get.return_value = stored

        notification_service.delete_notification(stored.notification_id, "alice")

        collection.delete.assert_called_once_with(stored.notification_id)

    @pytest.mark.parametrize("stored", [None, _notification(recipient="bob")], ids=["missing", "foreign"])
    @patch("howler.services.notification_service.datastore")
    def test_missing_or_foreign_notification_raises_not_found(self, mock_datastore, stored):
        collection = mock_datastore.return_value.notification
        collection.get.return_value = stored

        with pytest.raises(NotFoundException):
            notification_service.delete_notification("n-1", "alice")
        collection.delete.assert_not_called()


class TestCreateNotification:
    """Tests for creating notifications."""

    @patch("howler.services.notification_service.comms_service")
    @patch("howler.services.notification_service.datastore")
    def test_saves_and_emits_senderless_notification(self, mock_datastore, mock_comms):
        notification = _notification(recipient="alice", sender=None)

        result = notification_service.create_notification(notification)

        assert result is notification
        mock_datastore.return_value.notification.save.assert_called_once_with(
            notification.notification_id, notification
        )
        mock_comms.emit.assert_called_once_with("notification", notification.as_primitives())

    @patch("howler.services.notification_service.comms_service")
    @patch("howler.services.notification_service.datastore")
    def test_skips_self_notification(self, mock_datastore, mock_comms):
        result = notification_service.create_notification(_notification(recipient="owner", sender="owner"))

        assert result is None
        mock_datastore.return_value.notification.save.assert_not_called()
        mock_comms.emit.assert_not_called()

    @patch("howler.services.notification_service.comms_service")
    @patch("howler.services.notification_service.datastore")
    def test_saves_and_emits_notification(self, mock_datastore, mock_comms):
        datastore_instance: MagicMock = mock_datastore.return_value
        notification = _notification(recipient="owner", sender="analyst")

        result = notification_service.create_notification(notification)

        assert result is notification
        datastore_instance.notification.save.assert_called_once_with(notification.notification_id, notification)
        mock_comms.emit.assert_called_once_with("notification", notification.as_primitives())
