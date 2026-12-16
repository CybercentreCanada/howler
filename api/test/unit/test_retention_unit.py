import logging
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from howler.cronjobs import retention
from howler.cronjobs.retention import _delete_matching_hits, execute, setup_job
from howler.datastore.collection import ESCollection
from howler.odm.models.case import CaseItemTypes
from howler.odm.models.config import Retention, RetentionRule


class FakeHitClient:
    """In-memory Elasticsearch client supporting search_after."""

    def __init__(self, hit_ids: list[str]):
        self.hit_ids = list(hit_ids)
        self.search_after_calls: list[list[str] | None] = []

    def search(self, *, size, search_after=None, **kwargs):
        if "bool" in kwargs["query"]:
            ids = kwargs["query"]["bool"]["filter"][1]["terms"]["howler.id"]
            return {"hits": {"hits": [{"_id": key} for key in ids if key in self.hit_ids]}}
        self.search_after_calls.append(search_after)
        remaining = sorted(self.hit_ids)
        if search_after is not None:
            remaining = [hit_id for hit_id in remaining if hit_id > search_after[0]]
        return {"hits": {"hits": [{"_id": hit_id, "sort": [hit_id]} for hit_id in remaining[:size]]}}


class FakeRedis:
    """Minimal in-memory Redis double supporting SET NX EX and lock eval scripts."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.pending = set()

    def sadd(self, key, value):
        self.pending.add(value)

    def sscan_iter(self, key):
        return iter(self.pending.copy())

    def srem(self, key, value):
        self.pending.remove(value)

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def eval(self, script: str, numkeys: int, *keys_and_args):
        key, token = keys_and_args[0], keys_and_args[1]
        if "redis.call('set'" in script:
            cur = self.store.get(key)
            if cur is None:
                self.store[key] = token
                return 1
            return 1 if cur == token else 0
        if self.store.get(key) != token:
            return 0
        if "del" in script:
            self.store.pop(key, None)
        return 1


@pytest.fixture
def fake_redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(retention, "redis", client)
    monkeypatch.setattr(retention, "redis_persistent", client)
    return client


def _make_datastore(hit_ids: list[str], cases_by_hit: dict[str, MagicMock] | None = None):
    events: list[tuple[str, object]] = []
    cases_by_hit = cases_by_hit or {}

    datastore = MagicMock()
    datastore.hit.name = "howler-hit"
    datastore.hit.DEFAULT_SEARCH_FIELD = "__text__"
    datastore.hit.datastore.client = FakeHitClient(hit_ids)
    datastore.hit.with_retries.side_effect = lambda func, *args, **kwargs: func(*args, **kwargs)

    def fake_case_stream(query: str, *args, **kwargs):
        events.append(("case_search", query))
        seen: set[int] = set()
        if query == f"items.type:{CaseItemTypes.HIT}":
            return iter(
                [
                    case
                    for case in cases_by_hit.values()
                    if any(item.type == CaseItemTypes.HIT for item in case.items)
                    and id(case) not in seen
                    and not seen.add(id(case))
                ]
            )
        return iter(
            [
                case
                for hit_id, case in cases_by_hit.items()
                if hit_id in query.replace("\\", "") and id(case) not in seen and not seen.add(id(case))
            ]
        )

    def fake_delete_by_query(query, *, return_count):
        ids = query["bool"]["filter"][1]["terms"]["howler.id"]
        events.append(("delete_hits", ids))
        hits = datastore.hit.datastore.client.hit_ids
        before = len(hits)
        hits[:] = [hit_id for hit_id in hits if hit_id not in ids]
        return before - len(hits)

    datastore.case.stream_search.side_effect = fake_case_stream
    datastore.case.get.side_effect = lambda key, **kw: (
        next(c for c in cases_by_hit.values() if c.case_id == key),
        "v1",
    )
    datastore.hit.update_by_query.side_effect = lambda query, ops, *a, **kw: (
        events.append(("update_related", query, len(ops))) or 1
    )
    datastore.hit.delete_by_search_object.side_effect = fake_delete_by_query
    datastore.hit.refresh_all.side_effect = lambda: events.append(("refresh", None))
    return datastore, events


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_delete_matching_hits_walks_bounded_pages_and_cleans_before_deleting(mock_remove_case_items):
    hit_ids = [f"hit-{i:04d}" for i in range(602)]
    case_p1 = MagicMock(
        case_id="case-p1",
        items=[
            MagicMock(id="item-first", type=CaseItemTypes.HIT, value=hit_ids[0]),
            MagicMock(id="item-last", type=CaseItemTypes.HIT, value=hit_ids[599]),
            MagicMock(id="event-1", type=CaseItemTypes.EVENT, value=hit_ids[0]),
            MagicMock(id="retained", type=CaseItemTypes.HIT, value="retained-hit"),
        ],
    )
    case_p2 = MagicMock(case_id="case-p2", items=[MagicMock(id="item-p2", type=CaseItemTypes.HIT, value=hit_ids[600])])
    datastore, events = _make_datastore(
        hit_ids,
        cases_by_hit={hit_ids[0]: case_p1, hit_ids[599]: case_p1, hit_ids[600]: case_p2},
    )

    def remove(case, item_ids, **kwargs):
        events.append(("remove_case_items", case, item_ids))
        case.items = [item for item in case.items if item.id not in item_ids]

    mock_remove_case_items.side_effect = remove

    _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}", page_size=600)

    assert datastore.hit.datastore.client.hit_ids == []
    assert datastore.hit.datastore.client.search_after_calls == [None, [hit_ids[599]]]

    refresh_idx = events.index(("refresh", None))
    p1_events, p2_events = events[: refresh_idx + 1], events[refresh_idx + 1 :]
    datastore.hit.commit.assert_not_called()
    assert all(call.kwargs["refresh"] == "true" for call in datastore.hit.update_by_query.call_args_list)
    assert [e for e in p1_events if e[0] == "remove_case_items"] == [
        ("remove_case_items", case_p1, ["item-first", "item-last"])
    ]
    assert [e for e in p2_events if e[0] in ("remove_case_items", "update_related", "delete_hits", "refresh")] == [
        ("remove_case_items", case_p2, ["item-p2"]),
        ("update_related", r'howler.related:("hit\-0600" OR "hit\-0601")', 2),
        ("delete_hits", hit_ids[600:]),
        ("refresh", None),
    ]

    case_queries = [payload for kind, payload, *_ in p1_events if kind == "case_search"]
    update_ops = [args[1] for kind, *args in p1_events if kind == "update_related"]
    delete_queries = [payload for kind, payload, *_ in p1_events if kind == "delete_hits"]
    assert len(case_queries) == 2 and all(q.count(" OR ") < 500 for q in case_queries)
    assert len(update_ops) == 3 and all(count <= 200 for count in update_ops)
    assert len(delete_queries) == 2 and all(len(q) <= 500 for q in delete_queries)


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_delete_matching_hits_logs_failed_page_and_continues_to_next_page(mock_remove_case_items, caplog):
    datastore, _ = _make_datastore(["hit-1", "hit-2", "hit-3", "hit-4"])
    datastore.hit.update_by_query.side_effect = [False, 1]

    with caplog.at_level(logging.INFO, logger=retention.logger.name):
        outcome = _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}", page_size=2)

    assert datastore.hit.datastore.client.hit_ids == ["hit-1", "hit-2"]
    assert datastore.hit.delete_by_search_object.call_count == 1
    assert (outcome.status, outcome.deleted, outcome.failed_pages) == ("error", 2, 1)

    error_records = [rec for rec in caplog.records if rec.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert "page 1" in error_records[0].getMessage().lower() and error_records[0].exc_info is not None

    info_messages = [rec.getMessage().lower() for rec in caplog.records if rec.levelno == logging.INFO]
    assert any("page 1" in msg for msg in info_messages)
    assert any("page 2" in msg and "complete" in msg for msg in info_messages)


def test_execute_skips_when_lock_already_held_and_releases_on_completion(fake_redis, monkeypatch):
    fake_datastore = MagicMock(return_value=MagicMock())
    monkeypatch.setattr("howler.common.loader.datastore", fake_datastore)
    monkeypatch.setattr(retention, "_delete_matching_hits", MagicMock())
    monkeypatch.setattr(retention, "_execute_rules", MagicMock())
    monkeypatch.setattr(retention, "_remove_analytics_without_hits", MagicMock())

    fake_redis.set(retention.RETENTION_LOCK_KEY, "other-worker-token", nx=True, ex=600)
    execute()
    assert fake_datastore.call_count == 0

    fake_redis.store.clear()
    execute()
    assert fake_datastore.call_count == 1
    assert retention.RETENTION_LOCK_KEY not in fake_redis.store


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_execute_refreshes_lock_per_page_and_stops_if_lock_lost(mock_remove_case_items, fake_redis, monkeypatch):
    datastore, _ = _make_datastore(["hit-1", "hit-2", "hit-3", "hit-4"])
    original_eval = fake_redis.eval

    def steal_lock_after_first_extend(script: str, numkeys: int, *keys_and_args):
        result = original_eval(script, numkeys, *keys_and_args)
        if "expire" in script:
            fake_redis.store[retention.RETENTION_LOCK_KEY] = "stolen-by-other-worker"
        return result

    fake_redis.eval = steal_lock_after_first_extend
    monkeypatch.setattr(retention.config.system.retention, "page_size", 2)
    monkeypatch.setattr(retention.config.system.retention, "lock_ttl", 120)
    monkeypatch.setattr("howler.common.loader.datastore", lambda: datastore)
    monkeypatch.setattr(retention.config.system.retention, "rules", [])

    execute()

    assert datastore.hit.datastore.client.hit_ids == ["hit-1", "hit-2", "hit-3", "hit-4"]
    datastore.hit.update_by_query.assert_not_called()
    assert fake_redis.store[retention.RETENTION_LOCK_KEY] == "stolen-by-other-worker"


def test_setup_job_runs_only_one_worker_per_schedule_tick(fake_redis, monkeypatch):
    monkeypatch.setattr(retention, "time", lambda: 120)
    mock_execute = MagicMock()
    monkeypatch.setattr(retention, "execute", mock_execute)
    monkeypatch.setattr(retention.config.system.retention, "enabled", True)

    sched = MagicMock()
    sched.get_job.return_value = None
    setup_job(sched)
    setup_job(sched)
    assert sched.add_job.call_count == 2

    for call in sched.add_job.call_args_list:
        call.kwargs["func"]()

    assert mock_execute.call_count == 1
    monkeypatch.setattr(retention, "time", lambda: 180)
    retention._execute_scheduled()
    assert mock_execute.call_count == 2


def test_tick_key_frozen_before_redis_retry(fake_redis, monkeypatch):
    monkeypatch.setattr(retention, "time", lambda: 125)
    mock_execute = MagicMock()
    monkeypatch.setattr(retention, "execute", mock_execute)

    def delayed_retry(func, script, numkeys, key, token, ttl):
        monkeypatch.setattr(retention, "time", lambda: 185)
        assert ttl > retention.RETRY_DEADLINE + retention.MISFIRE_GRACE
        return func(script, numkeys, key, token, ttl)

    monkeypatch.setattr(retention, "retry_call", delayed_retry)
    retention._execute_scheduled()
    assert list(fake_redis.store) == [f"{retention.RETENTION_TICK_KEY}:120"]
    assert mock_execute.call_count == 1


@pytest.mark.parametrize("field,limit", [("page_size", 10000), ("query_chunk_size", 500), ("update_chunk_size", 200)])
def test_retention_limits(field, limit):
    Retention(**{field: limit})
    with pytest.raises(ValueError, match=field):
        Retention(**{field: limit + 1})


@pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}])
def test_incomplete_page_stops_before_cleanup(partial):
    ds, events = _make_datastore(["one", "two"])
    ds.hit.with_retries.side_effect = lambda func, **kw: {**func(**kw), **partial}
    result = _delete_matching_hits(ds, "*:*", page_size=1)
    assert result.status == "error" and result.deleted == 0
    assert not events
    assert ds.hit.datastore.client.search_after_calls == [None]


@pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}])
def test_incomplete_later_case_scroll_blocks_all_page_writes(partial):
    ds, _ = _make_datastore(["hit"])
    first = {"_scroll_id": "scroll", "_shards": {"successful": 1, "total": 1}, "hits": {"hits": [{"case_id": "one"}]}}
    ds.case.with_retries.side_effect = [first, {**first, "hits": {"hits": []}, **partial}, {"succeeded": True}]

    def stream(query, **kwargs):
        for row in ESCollection.scan_with_retry(ds.case, query):
            yield MagicMock(case_id=row["case_id"])

    ds.case.stream_search.side_effect = stream
    result = _delete_matching_hits(ds, "*:*")
    assert result.status == "error" and ds.case.with_retries.call_count == 3
    ds.case.get.assert_not_called()
    ds.hit.update_by_query.assert_not_called()
    ds.hit.delete_by_search_object.assert_not_called()


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_eligibility_change_during_case_scan_keeps_links(remove):
    case = MagicMock(case_id="case", items=[MagicMock(id="item", type=CaseItemTypes.HIT, value="extended")])
    ds, _ = _make_datastore(["extended", "expired"], {"extended": case})
    ds.hit.with_retries.side_effect = [
        ds.hit.datastore.client.search(size=2, query={}),
        {"hits": {"hits": [{"_id": "expired"}]}},
    ]
    result = _delete_matching_hits(ds, "howler.expiry:{* TO now}")
    assert result.deleted == 1 and ds.hit.datastore.client.hit_ids == ["extended"]
    remove.assert_not_called()
    assert "extended" not in ds.hit.update_by_query.call_args.args[0]


def test_delete_rechecks_predicate_with_literal_ids_and_counts_actual_deletions():
    ds, _ = _make_datastore(["*", "extended"])
    ds.hit.delete_by_search_object.side_effect = None
    ds.hit.delete_by_search_object.return_value = 1
    query = "howler.expiry:{* TO now}"
    outcome = _delete_matching_hits(ds, query)
    assert outcome.deleted == 1
    assert ds.hit.delete_by_search_object.call_args.args[0]["bool"]["filter"] == [
        {"query_string": {"query": query, "default_field": "__text__"}},
        {"terms": {"howler.id": ["*", "extended"]}},
    ]


def test_rule_renewal_error_stops_remaining_rules_and_analytics(fake_redis, monkeypatch):
    ds, _ = _make_datastore(["one"])
    monkeypatch.setattr("howler.common.loader.datastore", lambda: ds)
    rules = [RetentionRule(name=name, query="*:*", limit_amount=1) for name in ("first", "second")]
    monkeypatch.setattr(retention.config.system.retention, "rules", rules)
    ds.hit.with_retries.side_effect = [{"hits": {"hits": []}}, ds.hit.datastore.client.search(size=1, query={})]
    fake_redis.eval = MagicMock(side_effect=[ConnectionError(), 1])
    execute()
    assert ds.hit.with_retries.call_count == 2
    ds.hit.update_by_query.assert_not_called()
    ds.analytic.count.assert_not_called()


def test_heartbeat_renews_while_analytics_blocked(fake_redis, monkeypatch):
    ds, _ = _make_datastore([])
    monkeypatch.setattr("howler.common.loader.datastore", lambda: ds)
    monkeypatch.setattr(retention.config.system.retention, "rules", [])
    monkeypatch.setattr(retention.config.system.retention, "lock_ttl", 1)
    renewed = Event()
    original = fake_redis.eval

    def renew(*args):
        result = original(*args)
        if args[0] == retention._EXTEND_LOCK_SCRIPT:
            renewed.set()
        return result

    def blocked_search(ds):
        renewed.clear()
        assert renewed.wait(3)
        fake_redis.store[retention.RETENTION_LOCK_KEY] = "new-owner"
        return []

    fake_redis.eval = renew
    monkeypatch.setattr(retention, "_find_analytics_with_hits", blocked_search)
    execute()
    ds.analytic.delete_by_search_object.assert_not_called()
    assert fake_redis.store[retention.RETENTION_LOCK_KEY] == "new-owner"


def test_metadata_rebuilt_once_across_pages_and_retried_on_failure(fake_redis, monkeypatch):
    items = [MagicMock(id=key, type=CaseItemTypes.HIT, value=key) for key in ("a", "b")]
    case = MagicMock(case_id="case", items=items)
    ds, _ = _make_datastore(["a", "b"], {"a": case, "b": case})
    monkeypatch.setattr("howler.common.loader.datastore", lambda: ds)
    monkeypatch.setattr(retention.config.system.retention, "rules", [])
    monkeypatch.setattr(retention.config.system.retention, "page_size", 1)
    monkeypatch.setattr(retention, "_remove_analytics_without_hits", MagicMock())
    with (
        patch.object(retention.case_service, "remove_case_items") as remove,
        patch.object(retention.case_service, "refresh_case_metadata", side_effect=[RuntimeError(), None]) as rebuild,
    ):
        execute()
        assert remove.call_count == 2 and all(c.kwargs["defer_metadata"] for c in remove.call_args_list)
        assert rebuild.call_count == 1 and fake_redis.pending == {"case"}
        execute()
        assert rebuild.call_count == 2 and not fake_redis.pending


def test_execute_and_scheduled_handle_lost_set_acknowledgement(fake_redis, monkeypatch):
    monkeypatch.setattr("howler.common.loader.datastore", lambda: _make_datastore([])[0])
    monkeypatch.setattr(retention, "_delete_matching_hits", MagicMock())
    monkeypatch.setattr(retention, "_execute_rules", MagicMock())
    monkeypatch.setattr(retention, "_remove_analytics_without_hits", MagicMock())
    monkeypatch.setattr(retention, "time", lambda: 120)

    original_eval = fake_redis.eval
    attempts = {"lock": 0, "tick": 0}

    def drop_first_ack(script: str, numkeys: int, *keys_and_args):
        result = original_eval(script, numkeys, *keys_and_args)
        key = keys_and_args[0]
        if "redis.call('set'" in script:
            if key == retention.RETENTION_LOCK_KEY and attempts["lock"] == 0:
                attempts["lock"] += 1
                raise ConnectionError("lost lock reply")
            if key.startswith(retention.RETENTION_TICK_KEY) and attempts["tick"] == 0:
                attempts["tick"] += 1
                raise ConnectionError("lost tick reply")
        return result

    fake_redis.eval = drop_first_ack
    monkeypatch.setattr("time.sleep", lambda *_args: None)

    retention._execute_scheduled()

    assert attempts == {"lock": 1, "tick": 1}
    assert f"{retention.RETENTION_TICK_KEY}:120" in fake_redis.store
    assert retention.RETENTION_LOCK_KEY not in fake_redis.store

    # A different worker token must still fail to claim the already-claimed tick.
    assert fake_redis.eval(retention._ACQUIRE_LOCK_SCRIPT, 1, f"{retention.RETENTION_TICK_KEY}:120", "other", 90) == 0


def test_scheduled_tick_rejects_claim_after_deadline(fake_redis, monkeypatch):
    now = {"value": 125}
    monkeypatch.setattr(retention, "time", lambda: now["value"])
    mock_execute = MagicMock()
    monkeypatch.setattr(retention, "execute", mock_execute)

    original_eval = fake_redis.eval

    def slow_claim(script: str, numkeys: int, *keys_and_args):
        result = original_eval(script, numkeys, *keys_and_args)
        if "redis.call('set'" in script:
            ttl = keys_and_args[2]
            now["value"] = 120 + ttl
        return result

    fake_redis.eval = slow_claim
    retention._execute_scheduled()

    mock_execute.assert_not_called()
    assert f"{retention.RETENTION_TICK_KEY}:120" not in fake_redis.store


def test_lease_uses_bounded_timeout_client_and_bounded_heartbeat_join(fake_redis, monkeypatch):
    monkeypatch.setattr(retention, "_LEASE_REDIS", None)
    monkeypatch.setattr(retention, "redis", retention._DEFAULT_REDIS)
    with patch("howler.cronjobs.retention.get_client", return_value="bounded-client") as mock_get_client:
        assert retention._lease_redis() == "bounded-client"
    assert mock_get_client.call_args.kwargs["socket_timeout"] == retention.LEASE_REDIS_SOCKET_TIMEOUT

    monkeypatch.setattr(retention, "redis", fake_redis)
    monkeypatch.setattr("howler.common.loader.datastore", lambda: _make_datastore([])[0])
    monkeypatch.setattr(retention, "_delete_matching_hits", MagicMock())
    monkeypatch.setattr(retention, "_execute_rules", MagicMock())
    monkeypatch.setattr(retention, "_remove_analytics_without_hits", MagicMock())
    monkeypatch.setattr(retention, "LEASE_HEARTBEAT_JOIN_TIMEOUT", 0.05)

    release_heartbeat = Event()

    def stuck_renew(self):
        release_heartbeat.wait(2)

    monkeypatch.setattr(retention._Lease, "renew", stuck_renew)
    execute()
    release_heartbeat.set()
    assert retention.RETENTION_LOCK_KEY not in fake_redis.store


@pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}])
def test_find_analytics_with_hits_rejects_incomplete_aggregation(partial):
    ds = MagicMock()
    ds.analytic.count.return_value = {"count": 1}
    ds.hit.CUSTOM_AGG_PREFIX = "_custom_agg__"
    ds.hit._search.return_value = {
        "aggregations": {"_custom_agg__matched_analytics": {"buckets": []}},
        **partial,
    }

    assert retention._find_analytics_with_hits(ds) is None
    retention._remove_analytics_without_hits(ds)
    ds.analytic.delete_by_search_object.assert_not_called()


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_wildcard_hit_id_falls_back_to_hit_item_case_scan(mock_remove_case_items):
    case = MagicMock(
        case_id="case-wildcard",
        items=[MagicMock(id="item-wild", type=CaseItemTypes.HIT, value="*")],
    )
    ds, events = _make_datastore(["*"], {"*": case})

    outcome = _delete_matching_hits(ds, "event.created:{* TO 2020-01-01}")

    assert outcome.deleted == 1
    assert ("case_search", f"items.type:{CaseItemTypes.HIT}") in events
    mock_remove_case_items.assert_called_once()
    assert mock_remove_case_items.call_args.args[:2] == (case, ["item-wild"])


def test_delete_hit_page_deletes_version_matched_hit_when_predicate_unmatched_after_unlink():
    case = MagicMock(case_id="case-1", items=[MagicMock(id="item-1", type=CaseItemTypes.HIT, value="hit-1")])
    ds, _ = _make_datastore(["hit-1"], {"hit-1": case})
    ds.hit.ilm_config = None
    ds.hit.with_retries.side_effect = [
        {"hits": {"hits": [{"_id": "hit-1", "sort": ["hit-1"]}]}},
        {"hits": {"hits": [{"_id": "hit-1", "_seq_no": 5, "_primary_term": 1}]}},
    ]
    ds.hit.delete_by_search_object.side_effect = None
    ds.hit.delete_by_search_object.return_value = 0
    ds.hit.delete.return_value = True

    def fake_remove_case_items(case, item_ids, **kwargs):
        kwargs["updated_hit_versions"]["hit-1"] = "6---1"

    with patch("howler.cronjobs.retention.case_service.remove_case_items", side_effect=fake_remove_case_items):
        outcome = _delete_matching_hits(ds, "howler.related:case-1")

    assert outcome.deleted == 1
    ds.hit.delete.assert_called_once_with("hit-1", version="6---1")
