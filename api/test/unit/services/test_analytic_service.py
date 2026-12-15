"""Unit tests for the analytic service."""

from unittest.mock import MagicMock, patch

import pytest

from howler.datastore.exceptions import DataStoreException
from howler.models import construct_partial
from howler.models.analytic import Analytic
from howler.models.hit import Hit
from howler.models.notification import Notification
from howler.models.user import User
from howler.services import analytic_service

ANALYTIC_ID = "a7c2f1f0-2f43-4d2b-9b4c-2c7e9f6d1e11"


def _analytic(owner: str | None = "owner") -> Analytic:
    return Analytic.model_validate({"analytic_id": ANALYTIC_ID, "name": "Suspicious Login", "owner": owner})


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


def test_save_from_hits_builds_an_analytic_from_detection_metadata():
    hit = construct_partial(Hit, {"howler": {"analytic": "New Analytic", "detection": "New Detection"}})
    user = User.model_validate({"uname": "analyst", "name": "Analyst", "password": "hash"})
    storage = MagicMock()
    storage.analytic.search.return_value = {"items": []}

    with patch.object(analytic_service, "datastore", return_value=storage):
        analytic_service.save_from_hits([hit], user)
        assert analytic_service.get_matching_analytics([hit]) == []

    assert storage.analytic.search.call_args.args[0] == 'name:("New Analytic")'

    plan = storage.analytic.get_bulk_plan.return_value
    action_id, analytic = plan.add_index_operation.call_args.args
    assert action_id == analytic.analytic_id
    assert analytic.name == "New Analytic"
    assert analytic.owner == "analyst"
    assert analytic.detections == ["New Detection"]
    assert analytic.triage_settings.valid_assessments
    storage.analytic.bulk.assert_called_once_with(plan, refresh=None)
