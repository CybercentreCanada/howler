import logging
from unittest.mock import MagicMock, patch

from howler.cronjobs import retention
from howler.cronjobs.retention import _delete_matching_hits, execute, setup_job
from howler.odm.models.case import CaseItemTypes


class FakeHitClient:
    """In-memory Elasticsearch client supporting search_after."""

    def __init__(self, hit_ids: list[str]):
        self.hit_ids = list(hit_ids)
        self.search_calls: list[dict] = []

    def search(self, *, index, query, sort, size, _source=False, track_total_hits=False, search_after=None, **kwargs):
        self.search_calls.append(
            {
                "index": index,
                "query": query,
                "sort": sort,
                "size": size,
                "search_after": search_after,
            }
        )
        remaining = sorted(self.hit_ids)
        if search_after is not None:
            remaining = [hit_id for hit_id in remaining if hit_id > search_after[0]]

        hits = [{"_id": hit_id, "sort": [hit_id]} for hit_id in remaining[:size]]
        return {"hits": {"hits": hits}}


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
        matched = []
        seen = set()
        for hit_id, case in cases_by_hit.items():
            if hit_id in query and id(case) not in seen:
                seen.add(id(case))
                matched.append(case)
        return iter(matched)

    def fake_update_by_query(query: str, operations, *args, **kwargs):
        events.append(("update_related", query, len(operations)))
        return 1

    def fake_delete_by_query(query: str, *args, **kwargs):
        events.append(("delete_hits", query))
        for hit_id in list(datastore.hit.datastore.client.hit_ids):
            if hit_id in query:
                datastore.hit.datastore.client.hit_ids.remove(hit_id)
        return True

    def fake_commit():
        events.append(("commit", None))

    datastore.case.stream_search.side_effect = fake_case_stream
    datastore.hit.update_by_query.side_effect = fake_update_by_query
    datastore.hit.delete_by_query.side_effect = fake_delete_by_query
    datastore.hit.commit.side_effect = fake_commit
    return datastore, events


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_delete_matching_hits_walks_pages_with_search_after_and_cleans_per_page(mock_remove_case_items):
    case_p1 = MagicMock(case_id="case-p1")
    case_p1.items = [
        MagicMock(id="item-1", type=CaseItemTypes.HIT, value="hit-1"),
        MagicMock(id="event-1", type=CaseItemTypes.EVENT, value="hit-1"),
        MagicMock(id="retained", type=CaseItemTypes.HIT, value="retained-hit"),
    ]
    case_p2 = MagicMock(case_id="case-p2")
    case_p2.items = [MagicMock(id="item-3", type=CaseItemTypes.HIT, value="hit-3")]

    datastore, events = _make_datastore(
        ["hit-1", "hit-2", "hit-3"],
        cases_by_hit={"hit-1": case_p1, "hit-3": case_p2},
    )
    mock_remove_case_items.side_effect = lambda case, item_ids: events.append(("remove_case_items", case, item_ids))

    _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}", page_size=2)

    assert datastore.hit.datastore.client.hit_ids == []
    assert [call["search_after"] for call in datastore.hit.datastore.client.search_calls] == [None, ["hit-2"]]
    assert events == [
        ("case_search", "items.value:(hit-1 OR hit-2)"),
        ("remove_case_items", case_p1, ["item-1"]),
        ("update_related", "howler.related:(hit-1 OR hit-2)", 2),
        ("delete_hits", "howler.id:(hit-1 OR hit-2)"),
        ("commit", None),
        ("case_search", "items.value:(hit-3)"),
        ("remove_case_items", case_p2, ["item-3"]),
        ("update_related", "howler.related:(hit-3)", 1),
        ("delete_hits", "howler.id:(hit-3)"),
        ("commit", None),
    ]


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_delete_matching_hits_bounds_query_clauses_and_update_operations(mock_remove_case_items):
    hit_ids = [f"hit-{i:04d}" for i in range(600)]
    shared_case = MagicMock(case_id="case-shared")
    shared_case.items = [
        MagicMock(id="item-first", type=CaseItemTypes.HIT, value=hit_ids[0]),
        MagicMock(id="item-last", type=CaseItemTypes.HIT, value=hit_ids[-1]),
    ]
    datastore, events = _make_datastore(hit_ids, cases_by_hit={hit_ids[0]: shared_case, hit_ids[-1]: shared_case})
    removed: list[tuple[object, list[str]]] = []
    mock_remove_case_items.side_effect = lambda case, item_ids: removed.append((case, item_ids))

    _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}", page_size=2000)

    assert datastore.hit.datastore.client.hit_ids == []
    assert removed == [(shared_case, ["item-first", "item-last"])]

    case_queries = [payload for kind, payload, *_ in events if kind == "case_search"]
    update_ops = [args[1] for kind, *args in events if kind == "update_related"]
    delete_queries = [payload for kind, payload, *_ in events if kind == "delete_hits"]

    assert len(case_queries) == 2
    assert all(q.count(" OR ") < 500 for q in case_queries)
    assert len(update_ops) == 3
    assert all(count <= 200 for count in update_ops)
    assert len(delete_queries) == 2
    assert all(q.count(" OR ") < 500 for q in delete_queries)


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_delete_matching_hits_logs_failed_page_and_continues_to_next_page(mock_remove_case_items, caplog):
    datastore, _ = _make_datastore(["hit-1", "hit-2", "hit-3", "hit-4"])

    original_update = datastore.hit.update_by_query.side_effect
    call_count = {"update": 0}

    def failing_first_page_update(query: str, operations, *args, **kwargs):
        call_count["update"] += 1
        if call_count["update"] == 1:
            return False
        return original_update(query, operations, *args, **kwargs)

    datastore.hit.update_by_query.side_effect = failing_first_page_update

    with caplog.at_level(logging.INFO, logger=retention.logger.name):
        _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}", page_size=2)

    # Page 1 failed during cleanup so its hits were not deleted; page 2 succeeded and deleted its hits.
    assert datastore.hit.datastore.client.hit_ids == ["hit-1", "hit-2"]
    assert datastore.hit.delete_by_query.call_count == 1
    assert datastore.hit.delete_by_query.call_args.args[0] == "howler.id:(hit-3 OR hit-4)"

    error_records = [rec for rec in caplog.records if rec.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert "page 1" in error_records[0].getMessage().lower()
    assert error_records[0].exc_info is not None

    info_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.INFO]
    assert any("page 1" in msg.lower() for msg in info_messages)
    assert any("page 2" in msg.lower() and "complete" in msg.lower() for msg in info_messages)


class FakeRedis:
    """Minimal in-memory Redis double supporting SET NX EX and lock eval scripts."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.set_calls: list[tuple] = []
        self.eval_calls: list[tuple] = []

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
        self.set_calls.append((key, value, nx, ex))
        if nx and key in self.store:
            return False
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    def eval(self, script: str, numkeys: int, *keys_and_args):
        self.eval_calls.append((script, numkeys, *keys_and_args))
        key = keys_and_args[0]
        token = keys_and_args[1]
        if self.store.get(key) != token:
            return 0
        if "expire" in script:
            self.ttls[key] = int(keys_and_args[2])
            return 1
        if "del" in script:
            self.store.pop(key, None)
            self.ttls.pop(key, None)
            return 1
        return 0


def test_execute_skips_when_lock_already_held_and_releases_on_completion(monkeypatch):
    fake_redis = FakeRedis()
    fake_datastore = MagicMock()
    datastore_calls = {"count": 0}

    def fake_datastore_factory():
        datastore_calls["count"] += 1
        return fake_datastore

    monkeypatch.setattr(retention, "redis", fake_redis)
    monkeypatch.setattr("howler.common.loader.datastore", fake_datastore_factory)
    monkeypatch.setattr(retention, "_delete_matching_hits", MagicMock())
    monkeypatch.setattr(retention, "_execute_rules", MagicMock())
    monkeypatch.setattr(retention, "_remove_analytics_without_hits", MagicMock())

    # Simulate another worker holding the lock.
    fake_redis.set(retention.RETENTION_LOCK_KEY, "other-worker-token", nx=True, ex=600)
    execute()
    assert datastore_calls["count"] == 0

    # Once released, this worker acquires the lock, runs, and releases it afterwards.
    fake_redis.store.clear()
    execute()
    assert datastore_calls["count"] == 1
    assert retention.RETENTION_LOCK_KEY not in fake_redis.store


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_execute_refreshes_lock_per_page_and_stops_if_lock_lost(mock_remove_case_items, monkeypatch):
    fake_redis = FakeRedis()
    datastore, _ = _make_datastore(["hit-1", "hit-2", "hit-3", "hit-4"])

    # Simulate the lock being lost to another worker right after page 1 refreshes it.
    original_eval = fake_redis.eval

    def steal_lock_after_first_extend(script: str, numkeys: int, *keys_and_args):
        result = original_eval(script, numkeys, *keys_and_args)
        if "expire" in script:
            fake_redis.store[retention.RETENTION_LOCK_KEY] = "stolen-by-other-worker"
        return result

    fake_redis.eval = steal_lock_after_first_extend

    monkeypatch.setattr(retention, "redis", fake_redis)
    monkeypatch.setattr(retention, "RETENTION_PAGE_SIZE", 2)
    monkeypatch.setattr("howler.common.loader.datastore", lambda: datastore)
    monkeypatch.setattr(retention.config.system.retention, "rules", [])

    execute()

    # Page 1 was deleted, then page 2 detected lock loss and stopped without deleting hit-3/hit-4.
    assert datastore.hit.datastore.client.hit_ids == ["hit-3", "hit-4"]
    # Another worker's lock token must NOT be deleted on exit.
    assert fake_redis.store[retention.RETENTION_LOCK_KEY] == "stolen-by-other-worker"


def test_setup_job_runs_only_one_worker_per_schedule_tick(monkeypatch):
    fake_redis = FakeRedis()
    execute_calls = {"count": 0}

    def fake_execute():
        execute_calls["count"] += 1

    monkeypatch.setattr(retention, "redis", fake_redis)
    monkeypatch.setattr(retention, "execute", fake_execute)
    monkeypatch.setattr(retention.config.system.retention, "enabled", True)

    registered_funcs = []

    def make_scheduler():
        sched = MagicMock()
        sched.get_job.return_value = None
        sched.add_job.side_effect = lambda **kwargs: registered_funcs.append(kwargs["func"])
        return sched

    setup_job(make_scheduler())
    setup_job(make_scheduler())
    assert len(registered_funcs) == 2

    # Worker 1 fires and finishes quickly; Worker 2 fires slightly later on the same tick.
    registered_funcs[0]()
    registered_funcs[1]()

    assert execute_calls["count"] == 1
