"""Unit tests for the analytic service."""

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from howler.datastore.exceptions import DataStoreException, SearchException
from howler.odm.models.analytic import Analytic
from howler.odm.models.notification import Notification
from howler.services import analytic_service
from test.utils.fake_datastore import FakeDatastore

ANALYTIC_ID = "a7c2f1f0-2f43-4d2b-9b4c-2c7e9f6d1e11"


def _analytic(owner: str | None = "owner") -> Analytic:
    return Analytic({"analytic_id": ANALYTIC_ID, "name": "Suspicious Login", "owner": owner})


def test_get_matching_analytics_loads_every_match_for_a_batch_larger_than_the_default_page():
    datastore = FakeDatastore()
    analytics = [Analytic({"analytic_id": str(uuid4()), "name": f"analytic-{index}"}) for index in range(30)]
    stream_search = MagicMock(return_value=iter(analytics))
    datastore.analytic.stream_search = stream_search
    hits = [{"howler": {"analytic": analytic.name}} for analytic in analytics]

    matched = analytic_service.get_matching_analytics(hits, ds=datastore)

    assert len(matched) == 30
    assert stream_search.call_count == 1


def test_get_matching_analytics_discards_case_insensitive_substring_matches():
    datastore = FakeDatastore()
    exact = Analytic({"analytic_id": str(uuid4()), "name": "powershell"})
    same_name_other_case = Analytic({"analytic_id": str(uuid4()), "name": "PowerShell"})
    containing_name = Analytic({"analytic_id": str(uuid4()), "name": "PowerShell Behavior"})
    datastore.analytic.stream_search = MagicMock(return_value=iter([containing_name, exact, same_name_other_case]))

    matched = analytic_service.get_matching_analytics([{"howler": {"analytic": "powershell"}}], ds=datastore)

    assert [analytic.analytic_id for analytic in matched] == [exact.analytic_id, same_name_other_case.analytic_id]


def test_get_matching_analytics_keeps_metadata_fallback_but_can_propagate_search_errors():
    datastore = FakeDatastore()
    datastore.analytic.stream_search = MagicMock(side_effect=SearchException("analytic index unavailable"))
    hit = [{"howler": {"analytic": "Suspicious Login"}}]

    assert analytic_service.get_matching_analytics(hit, ds=datastore) == []
    with pytest.raises(SearchException, match="analytic index unavailable"):
        analytic_service.get_matching_analytics(hit, ds=datastore, raise_on_error=True)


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
