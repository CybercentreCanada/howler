import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from howler.config_models import Retention
from howler.cronjobs import retention
from howler.cronjobs.retention import _delete_matching_hits, execute, setup_job
from howler.datastore.exceptions import DataStoreException
from howler.models.case import CaseItemTypes


class FakeHitClient:
    """In-memory Elasticsearch hit search supporting search_after and exact ID lookups."""

    def __init__(self, hit_ids: list[str]):
        self.hit_ids = list(hit_ids)
        self.search_after_calls: list[list[str] | None] = []
        self.id_search_calls: list[dict[str, Any]] = []

    def search(self, *, query: dict[str, Any], size: int, search_after: list[str] | None = None, **kwargs: Any):
        if "ids" in query:
            self.id_search_calls.append(query)
            return {"hits": {"hits": [{"_id": key} for key in query["ids"]["values"] if key in self.hit_ids]}}
        self.search_after_calls.append(search_after)
        remaining = [hit_id for hit_id in sorted(self.hit_ids) if search_after is None or hit_id > search_after[0]]
        return {"hits": {"hits": [{"_id": hit_id, "sort": [hit_id]} for hit_id in remaining[:size]]}}


class FakeRedis:
    """Minimal in-memory Redis double for SET NX and the token-checked lock scripts."""

    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def eval(self, script: str, numkeys: int, key: str, token: str, *args):
        if self.store.get(key) != token:
            return 0
        if "del" in script:
            self.store.pop(key)
        return 1


@pytest.fixture
def fake_redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(retention, "redis", client)
    return client


def _make_datastore(hit_ids: list[str], cases: list[MagicMock] = ()):
    events: list[Any] = []
    ds = MagicMock()
    ds.hit.DEFAULT_SEARCH_FIELD = "__text__"
    ds.hit.datastore.client = FakeHitClient(hit_ids)
    ds.hit.with_retries.side_effect = lambda func, **kwargs: func(**kwargs)

    def delete(query, **kwargs):
        ids = query["bool"]["filter"][1]["ids"]["values"]
        events.append(("delete", list(ids)))
        ds.hit.datastore.client.hit_ids = [hit_id for hit_id in ds.hit.datastore.client.hit_ids if hit_id not in ids]

    def _existing_ids(ids: list[str]) -> set[str]:
        return {key for key in ids if key in ds.hit.datastore.client.hit_ids}

    ds.hit.delete_by_search_object.side_effect = delete
    ds.hit.existing_ids.side_effect = _existing_ids
    ds.case.stream_search.side_effect = lambda query, **kw: iter(
        case for case in cases if any(f'"{item.value}"' in query.replace("\\", "") for item in case.items)
    )
    ds.case.get.side_effect = lambda key, **kw: (next(case for case in cases if case.case_id == key), "v1")
    ds.hit.update_by_query.side_effect = lambda query, ops, **kw: events.append(("related", len(ops))) or 1
    ds.annotation.delete_by_search_object.side_effect = lambda query, **kw: events.append(
        ("annotations", len(query["bool"]["filter"][1]["terms"]["link.id"]))
    )
    return ds, events


@patch.object(retention.case_service, "refresh_case_metadata")
@patch.object(retention.case_service, "remove_case_items")
def test_walks_bounded_pages_and_cleans_references_of_deleted_hits(remove, refresh):
    hit_ids = [f"hit-{i:04d}" for i in range(602)]
    case = MagicMock(
        case_id="case",
        items=[
            MagicMock(id="first", type=CaseItemTypes.HIT, value=hit_ids[0]),
            MagicMock(id="last", type=CaseItemTypes.HIT, value=hit_ids[601]),
            MagicMock(id="event", type=CaseItemTypes.EVENT, value=hit_ids[0]),
        ],
    )
    ds, events = _make_datastore(hit_ids, [case])
    remove.side_effect = lambda case, item_ids, **kw: events.append(("case", item_ids))

    outcome = _delete_matching_hits(ds, "event.created:{* TO 2020-01-01}", page_size=600)

    assert (outcome.status, outcome.deleted) == ("ok", 602)
    assert ds.hit.datastore.client.hit_ids == []
    assert ds.hit.datastore.client.search_after_calls == [None, [hit_ids[599]]]
    assert [len(e[1]) if e[0] == "delete" else e[1] for e in events] == [
        500,
        100,
        ["first"],
        200,
        200,
        200,
        200,
        200,
        200,
        2,
        ["last"],
        2,
        2,
    ]
    assert all(
        call.kwargs["defer_metadata"] and not call.kwargs["remove_backreferences"] for call in remove.call_args_list
    )
    refresh.assert_called_once_with("case")


def test_failed_page_logs_and_continues(caplog):
    ds, _ = _make_datastore(["hit-1", "hit-2", "hit-3", "hit-4"])
    ds.hit.update_by_query.side_effect = [False, 1]

    with caplog.at_level(logging.INFO, logger=retention.logger.name):
        outcome = _delete_matching_hits(ds, "*:*", page_size=2)

    assert (outcome.status, outcome.deleted, outcome.failed_pages) == ("error", 4, 1)
    errors = [rec for rec in caplog.records if rec.levelno == logging.ERROR]
    assert len(errors) == 1 and "page 1" in errors[0].getMessage() and errors[0].exc_info
    assert any("Completed retention page 2" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}])
def test_incomplete_search_stops_before_any_write(partial):
    ds, events = _make_datastore(["one", "two"])
    ds.hit.with_retries.side_effect = lambda func, **kw: {**func(**kw), **partial}
    outcome = _delete_matching_hits(ds, "*:*", page_size=1)
    assert (outcome.status, outcome.deleted, events) == ("error", 0, [])


@patch.object(retention.case_service, "remove_case_items")
def test_delete_rechecks_predicate_and_skips_cleanup_for_surviving_hits(remove):
    case = MagicMock(case_id="case", items=[MagicMock(id="item", type=CaseItemTypes.HIT, value="extended")])
    ds, events = _make_datastore(["*", "extended"], [case])
    delete = ds.hit.delete_by_search_object.side_effect
    # "extended" no longer matches the predicate by the time the delete runs.
    ds.hit.delete_by_search_object.side_effect = lambda query, **kw: delete(
        {"bool": {"filter": [query["bool"]["filter"][0], {"ids": {"values": ["*"]}}]}}
    )

    outcome = _delete_matching_hits(ds, "howler.expiry:{* TO now}")

    assert outcome.deleted == 1 and ds.hit.datastore.client.hit_ids == ["extended"]
    assert ds.hit.datastore.client.id_search_calls == []
    ds.hit.existing_ids.assert_called_once_with(["*", "extended"])
    assert ds.hit.delete_by_search_object.call_args.args[0]["bool"]["filter"] == [
        {"query_string": {"query": "howler.expiry:{* TO now}", "default_field": "__text__"}},
        {"ids": {"values": ["*", "extended"]}},
    ]
    remove.assert_not_called()
    assert events[-2:] == [("related", 1), ("annotations", 1)]


@pytest.mark.parametrize("error_msg", ["Multi-get failed for index hit-000001", "Incomplete Elasticsearch multi-get"])
def test_survivor_check_failure_marks_page_failed_and_skips_cleanup(error_msg: str, caplog: pytest.LogCaptureFixture):
    ds, events = _make_datastore(["hit-1", "hit-2"])
    ds.hit.existing_ids.side_effect = DataStoreException(error_msg)

    with caplog.at_level(logging.ERROR, logger=retention.logger.name):
        outcome = _delete_matching_hits(ds, "*:*", page_size=2)

    assert (outcome.status, outcome.deleted, outcome.failed_pages) == ("error", 0, 1)
    assert events == [("delete", ["hit-1", "hit-2"])]
    assert ds.hit.datastore.client.id_search_calls == []
    assert any(error_msg in rec.getMessage() or rec.exc_info for rec in caplog.records)


def test_execute_skips_when_lock_held_and_releases_on_completion(fake_redis, monkeypatch):
    datastore = MagicMock()
    monkeypatch.setattr("howler.common.loader.datastore", datastore)
    for name in ("_delete_matching_hits", "_execute_rules", "_remove_analytics_without_hits"):
        monkeypatch.setattr(retention, name, MagicMock())

    fake_redis.set(retention.RETENTION_LOCK_KEY, "other-worker")
    execute()
    datastore.assert_not_called()

    fake_redis.store.clear()
    execute()
    datastore.assert_called_once()
    assert retention.RETENTION_LOCK_KEY not in fake_redis.store


def test_execute_stops_when_lock_lost(fake_redis, monkeypatch):
    ds, events = _make_datastore(["hit-1", "hit-2"])
    monkeypatch.setattr("howler.common.loader.datastore", lambda: ds)
    monkeypatch.setattr(retention.config.system.retention, "rules", [])
    fake_redis.eval = MagicMock(return_value=0)

    execute()

    assert events == []
    ds.analytic.count.assert_not_called()


def test_runs_once_per_schedule_tick(fake_redis, monkeypatch):
    monkeypatch.setattr(retention, "time", lambda: 125)
    mock_execute = MagicMock()
    monkeypatch.setattr(retention, "execute", mock_execute)
    monkeypatch.setattr(retention.config.system.retention, "enabled", True)

    sched = MagicMock()
    sched.get_job.return_value = None
    setup_job(sched)
    setup_job(sched)
    for call in sched.add_job.call_args_list:
        call.kwargs["func"]()
    assert mock_execute.call_count == 1
    assert list(fake_redis.store) == [f"{retention.RETENTION_TICK_KEY}:120"]

    monkeypatch.setattr(retention, "time", lambda: 180)
    retention._execute_scheduled()
    assert mock_execute.call_count == 2


@pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}])
def test_incomplete_aggregation_skips_analytics_cleanup(partial):
    ds = MagicMock()
    ds.analytic.count.return_value = {"count": 1}
    ds.hit.CUSTOM_AGG_PREFIX = "agg_"
    ds.hit._search.return_value = {"aggregations": {"agg_matched_analytics": {"buckets": []}}, **partial}

    retention._remove_analytics_without_hits(ds)

    ds.analytic.delete_by_search_object.assert_not_called()


def test_retention_uses_utc_dates_and_precise_rule_cutoffs(fake_redis, monkeypatch):
    now = datetime(2026, 1, 1, 0, 30, 0, 123456, tzinfo=timezone.utc)
    rule = SimpleNamespace(enabled=True, name="alerts", query="kind:alert", limit_unit="hours", limit_amount=1)
    delete = MagicMock(return_value=retention._Outcome())
    monkeypatch.setattr(retention, "_delete_matching_hits", delete)
    monkeypatch.setattr(retention, "_remove_analytics_without_hits", MagicMock())
    with (
        patch("howler.cronjobs.retention.config") as config,
        patch("howler.cronjobs.retention.now_as_datetime", return_value=now),
        patch("howler.common.loader.datastore"),
    ):
        config.system.retention = SimpleNamespace(limit_unit="days", limit_amount=1, rules=[rule])
        execute()
    assert [c.args[1] for c in delete.call_args_list] == [
        "event.created:{* TO 2025-12-31} OR howler.expiry:{* TO now}",
        "(kind:alert) AND event.created:{* TO 2025-12-31T23:30:00.123456Z}",
    ]


def test_page_size_bounds():
    Retention(page_size=10000)
    for bad in (0, 10001):
        with pytest.raises(ValueError, match="page_size"):
            Retention(page_size=bad)


@patch.object(retention.case_service, "refresh_case_metadata")
@patch.object(retention.case_service, "remove_case_items")
def test_partial_chunk_delete_failure_cleans_confirmed_ids(remove, refresh):
    hit_ids = [f"hit-{i:04d}" for i in range(502)]
    case = MagicMock(
        case_id="case",
        items=[MagicMock(id="first", type=CaseItemTypes.HIT, value=hit_ids[0])],
    )
    ds, events = _make_datastore(hit_ids, [case])
    real_delete = ds.hit.delete_by_search_object.side_effect
    calls = 0

    def delete_second_chunk_fails(query, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("chunk 2 failed")
        return real_delete(query, **kwargs)

    ds.hit.delete_by_search_object.side_effect = delete_second_chunk_fails
    remove.side_effect = lambda case, item_ids, **kw: events.append(("case", item_ids))

    outcome = _delete_matching_hits(ds, "*:*", page_size=600)

    assert (outcome.status, outcome.deleted, outcome.failed_pages) == ("error", 500, 1)
    assert ("case", ["first"]) in events
    assert sum(count for kind, count in events if kind == "related") == 500
    refresh.assert_called_once_with("case")


@patch.object(retention.case_service, "refresh_case_metadata")
@patch.object(retention.case_service, "remove_case_items")
def test_metadata_rebuild_skips_after_abort_and_reports_failures(remove, refresh):
    case = MagicMock(case_id="case", items=[MagicMock(id="item-1", type=CaseItemTypes.HIT, value="hit-1")])
    ds, _ = _make_datastore(["hit-1", "hit-2"], [case])

    # Lock held for page 1, lost before page 2 -> no metadata rebuild after abort.
    checks = iter([True, False])
    outcome = _delete_matching_hits(ds, "*:*", page_size=1, holds_lock=lambda: next(checks))
    assert outcome.status == "aborted"
    refresh.assert_not_called()

    # Lock held through pages, but refresh_case_metadata fails -> outcome reports error.
    ds, _ = _make_datastore(["hit-1"], [case])
    refresh.side_effect = RuntimeError("save conflict")
    outcome = _delete_matching_hits(ds, "*:*", page_size=1, holds_lock=lambda: True)
    assert (outcome.status, outcome.failed_cases) == ("error", 1)


def test_execute_aborts_rules_and_analytics_when_lock_renewal_raises(fake_redis, monkeypatch):
    ds, events = _make_datastore(["hit-1"])
    monkeypatch.setattr("howler.common.loader.datastore", lambda: ds)
    rule = MagicMock(name="r1", enabled=True, query="*:*", limit_unit="days", limit_amount=1)
    monkeypatch.setattr(retention.config.system.retention, "rules", [rule])
    fake_redis.eval = MagicMock(side_effect=RuntimeError("redis down"))

    execute()

    assert events == []
    ds.analytic.count.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        {"_shards": {"total": 2, "successful": 1, "skipped": 0, "failed": 1}, "hits": {"hits": []}},
        {"_shards": {"total": 3, "successful": 2, "skipped": 1, "failed": 1}, "hits": {"hits": []}},
        {"timed_out": True, "_shards": {"total": 2, "successful": 2, "skipped": 0, "failed": 0}, "hits": {"hits": []}},
    ],
)
def test_scan_with_retry_raises_on_failed_shards_or_timeout_with_empty_hits(response):
    from howler.datastore.collection import ESCollection
    from howler.datastore.exceptions import HowlerScanError

    col = ESCollection.__new__(ESCollection)
    col.datastore = MagicMock()
    col.max_attempts = 1
    col.datastore.client.search.return_value = {"_scroll_id": "scroll-1", **response}
    col.datastore.client.clear_scroll.return_value = {"succeeded": True}

    with pytest.raises(HowlerScanError):
        list(col.scan_with_retry(query={"match_all": {}}, index="case"))


def test_remove_case_items_skips_backreference_lookup_when_disabled(monkeypatch):
    from howler.services import case_service

    ds = MagicMock()
    monkeypatch.setattr(case_service, "datastore", lambda: ds)
    monkeypatch.setattr(case_service, "comms_service", MagicMock())
    monkeypatch.setattr(case_service, "is_classification_accessible", lambda user, c: True)

    item = MagicMock(id="item-1", type=CaseItemTypes.HIT, value="hit-1", classification="TLP:CLEAR", parent=None)
    case = MagicMock(case_id="case-1", items=[item])
    case.save.return_value = True

    case_service.remove_case_items(case, ["item-1"], version="v1", defer_metadata=True, remove_backreferences=False)

    ds.__getitem__.assert_not_called()
    assert case.items == []
