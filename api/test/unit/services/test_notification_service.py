"""Unit tests for the notification service."""

from unittest.mock import patch

import pytest

from howler.common.exceptions import InvalidDataException, NotFoundException
from howler.datastore.exceptions import SearchException
from howler.models.notification import Notification
from howler.services import notification_service
from test.utils.fake_datastore import FakeDatastore


def _notification(
    notification_id: str = "0b6f8c1e-6f1c-4c55-9d3e-3c7d6a1f2b9a",
    recipient: str = "alice",
    sender: str = "bob",
    read: bool = False,
) -> Notification:
    return Notification.model_validate(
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


@pytest.fixture
def fake_ds():
    ds = FakeDatastore()
    with patch("howler.services.notification_service.datastore", return_value=ds):
        yield ds


def _stored(ds: FakeDatastore, **fields) -> Notification:
    notification = _notification(**fields)
    ds.notification.save(notification.notification_id, notification)
    ds.notification.writes.clear()
    return notification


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

    @pytest.mark.parametrize("read", [True, False], ids=["read", "unread"])
    def test_changes_read_state(self, fake_ds, read):
        stored = _stored(fake_ds, read=not read)

        result = notification_service.mark_notification_read(stored.notification_id, "alice", read=read)

        assert result.read is read
        assert fake_ds.notification.get(stored.notification_id).read is read
        assert [write.refresh for write in fake_ds.notification.writes] == ["wait_for"]

    @pytest.mark.parametrize("read", [True, False], ids=["read", "unread"])
    def test_unchanged_state_is_not_saved(self, fake_ds, read):
        stored = _stored(fake_ds, read=read)

        result = notification_service.mark_notification_read(stored.notification_id, "alice", read=read)

        assert result.read is read
        assert fake_ds.notification.writes == []

    @pytest.mark.parametrize("recipient", [None, "bob"], ids=["missing", "foreign"])
    def test_missing_or_foreign_notification_raises_not_found(self, fake_ds, recipient):
        notification_id = _stored(fake_ds, recipient=recipient).notification_id if recipient else "n-1"

        with pytest.raises(NotFoundException):
            notification_service.mark_notification_read(notification_id, "alice")

        assert fake_ds.notification.writes == []


class TestDeleteNotification:
    """Tests for deleting a notification."""

    def test_deletes_own_notification(self, fake_ds):
        stored = _stored(fake_ds)

        notification_service.delete_notification(stored.notification_id, "alice")

        assert fake_ds.notification.get(stored.notification_id) is None

    def test_missing_notification_raises_not_found(self, fake_ds):
        with pytest.raises(NotFoundException):
            notification_service.delete_notification("n-1", "alice")

    def test_foreign_notification_is_kept(self, fake_ds):
        stored = _stored(fake_ds, recipient="bob")

        with pytest.raises(NotFoundException):
            notification_service.delete_notification(stored.notification_id, "alice")

        assert fake_ds.notification.get(stored.notification_id) is not None


@patch("howler.services.notification_service.comms_service")
class TestCreateNotification:
    """Tests for creating notifications."""

    @pytest.mark.parametrize("sender", ["analyst", None], ids=["from-another-user", "senderless"])
    def test_saves_and_emits_notification(self, mock_comms, fake_ds, sender):
        notification = _notification(recipient="owner", sender=sender)

        result = notification_service.create_notification(notification)

        assert result is notification
        saved = fake_ds.notification.get(notification.notification_id)
        assert saved.as_primitives() == notification.as_primitives()
        mock_comms.emit.assert_called_once_with("notification", notification.as_primitives())

    def test_skips_self_notification(self, mock_comms, fake_ds):
        result = notification_service.create_notification(_notification(recipient="owner", sender="owner"))

        assert result is None
        assert fake_ds.notification.writes == []
        mock_comms.emit.assert_not_called()
