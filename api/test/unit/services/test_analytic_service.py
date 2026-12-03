"""Unit tests for the analytic service."""

from unittest.mock import patch

import pytest

from howler.datastore.exceptions import DataStoreException
from howler.odm.models.analytic import Analytic
from howler.odm.models.notification import Notification
from howler.services import analytic_service

ANALYTIC_ID = "a7c2f1f0-2f43-4d2b-9b4c-2c7e9f6d1e11"


def _analytic(owner: str | None = "owner") -> Analytic:
    return Analytic({"analytic_id": ANALYTIC_ID, "name": "Suspicious Login", "owner": owner})


class TestNotifyOwnerOfComment:
    """Tests for notifying an analytic's owner of a new comment."""

    @patch("howler.services.analytic_service.notification_service")
    def test_notifies_owner(self, mock_notification_service):
        result = analytic_service.notify_owner_of_comment(_analytic(), "analyst")

        assert result is mock_notification_service.create_notification.return_value
        mock_notification_service.create_notification.assert_called_once()
        notification: Notification = mock_notification_service.create_notification.call_args.args[0]
        assert notification.recipient == "owner"
        assert notification.sender == "analyst"
        assert notification.resource_type == "analytic"
        assert notification.resource_id == ANALYTIC_ID
        assert notification.resource_name == "Suspicious Login"
        assert notification.message == "analyst commented on your analytic Suspicious Login."
        assert notification.url_path == f"/analytics/{ANALYTIC_ID}"

    @patch("howler.services.analytic_service.notification_service")
    def test_skips_analytic_without_owner(self, mock_notification_service):
        assert analytic_service.notify_owner_of_comment(_analytic(owner=None), "analyst") is None
        mock_notification_service.create_notification.assert_not_called()

    @pytest.mark.parametrize("error", [DataStoreException("save failed"), RuntimeError("unexpected")])
    @patch("howler.services.analytic_service.notification_service")
    def test_logs_and_swallows_failures(self, mock_notification_service, error: Exception):
        mock_notification_service.create_notification.side_effect = error

        with patch.object(analytic_service.logger, "exception") as mock_log:
            assert analytic_service.notify_owner_of_comment(_analytic(), "analyst") is None

        mock_log.assert_called_once()
