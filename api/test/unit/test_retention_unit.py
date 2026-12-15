from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from howler.cronjobs.retention import _delete_matching_hits, execute
from howler.models.case import CaseItemTypes


def test_retention_uses_utc_dates_and_precise_rule_cutoffs():
    now = datetime(2026, 1, 1, 0, 30, 0, 123456, tzinfo=timezone.utc)
    rule = SimpleNamespace(enabled=True, name="alerts", query="kind:alert", limit_unit="hours", limit_amount=1)
    with (
        patch("howler.cronjobs.retention.config") as config,
        patch("howler.cronjobs.retention.now_as_datetime", return_value=now),
        patch("howler.common.loader.datastore") as datastore,
        patch("howler.cronjobs.retention._remove_analytics_without_hits"),
    ):
        config.system.retention = SimpleNamespace(limit_unit="days", limit_amount=1, rules=[rule])
        execute()
    assert datastore.return_value.hit.delete_by_query.call_args_list == [
        call("event.created:{* TO 2025-12-31} OR howler.expiry:{* TO now}"),
        call("(kind:alert) AND event.created:{* TO 2025-12-31T23:30:00.123456Z}"),
    ]


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_delete_matching_hits_cleans_related_hits_and_case_items(mock_remove_case_items):
    datastore = MagicMock()
    expired_hit = MagicMock()
    expired_hit.howler.id = "expired-hit"
    datastore.hit.stream_search.return_value = iter([expired_hit])

    case = MagicMock()
    hit_item = MagicMock(id="hit-item", type=CaseItemTypes.HIT, value="expired-hit")
    event_item = MagicMock(id="event-item", type=CaseItemTypes.EVENT, value="expired-hit")
    retained_item = MagicMock(id="retained-item", type=CaseItemTypes.HIT, value="retained-hit")
    case.items = [hit_item, event_item, retained_item]
    datastore.case.stream_search.return_value = iter([case])

    _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}")

    mock_remove_case_items.assert_called_once_with(case, ["hit-item"])
    datastore.hit.update_by_query.assert_called_once()
    update_query, operations = datastore.hit.update_by_query.call_args.args
    assert update_query == "howler.related:(expired-hit)"
    assert len(operations) == 1
    datastore.hit.delete_by_query.assert_called_once_with("event.created:{* TO 2020-01-01}")
    datastore.hit.commit.assert_called_once_with()
