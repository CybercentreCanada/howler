import logging
from unittest.mock import MagicMock, patch

import pytest

from howler.cronjobs import retention
from howler.cronjobs.retention import _delete_matching_hits, execute, setup_job
from howler.odm.models.case import CaseItemTypes


class FakeHitClient:
    """In-memory Elasticsearch client supporting search_after."""

    def __init__(self, hit_ids: list[str]):
        self.hit_ids = list(hit_ids)
        self.search_after_calls: list[list[str] | None] = []

    def search(self, *, size, search_after=None, **kwargs):
        self.search_after_calls.append(search_after)
        remaining = sorted(self.hit_ids)
        if search_after is not None:
            remaining = [hit_id for hit_id in remaining if hit_id > search_after[0]]
        return {"hits": {"hits": [{"_id": hit_id, "sort": [hit_id]} for hit_id in remaining[:size]]}}


class FakeRedis:
    """Minimal in-memory Redis double supporting SET NX EX and lock eval scripts."""

    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def eval(self, script: str, numkeys: int, *keys_and_args):
        key, token = keys_and_args[0], keys_and_args[1]
        if self.store.get(key) != token:
            return 0
        if "del" in script:
            self.store.pop(key, None)
        return 1


@pytest.fixture
def fake_redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(retention, "redis", client)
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
        return iter(
            [
                case
                for hit_id, case in cases_by_hit.items()
                if hit_id in query and id(case) not in seen and not seen.add(id(case))
            ]
        )

    def fake_delete_by_query(query: str, *args, **kwargs):
        events.append(("delete_hits", query))
        datastore.hit.datastore.client.hit_ids[:] = [
            hit_id for hit_id in datastore.hit.datastore.client.hit_ids if hit_id not in query
        ]
        return True

    datastore.case.stream_search.side_effect = fake_case_stream
    datastore.hit.update_by_query.side_effect = lambda query, ops, *a, **kw: (
        events.append(("update_related", query, len(ops))) or 1
    )
    datastore.hit.delete_by_query.side_effect = fake_delete_by_query
    datastore.hit.commit.side_effect = lambda: events.append(("commit", None))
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
    mock_remove_case_items.side_effect = lambda case, item_ids: events.append(("remove_case_items", case, item_ids))

    _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}", page_size=600)

    assert datastore.hit.datastore.client.hit_ids == []
    assert datastore.hit.datastore.client.search_after_calls == [None, [hit_ids[599]]]

    commit_idx = events.index(("commit", None))
    p1_events, p2_events = events[: commit_idx + 1], events[commit_idx + 1 :]
    assert [e for e in p1_events if e[0] == "remove_case_items"] == [
        ("remove_case_items", case_p1, ["item-first", "item-last"])
    ]
    assert [e for e in p2_events if e[0] in ("remove_case_items", "update_related", "delete_hits", "commit")] == [
        ("remove_case_items", case_p2, ["item-p2"]),
        ("update_related", "howler.related:(hit-0600 OR hit-0601)", 2),
        ("delete_hits", "howler.id:(hit-0600 OR hit-0601)"),
        ("commit", None),
    ]

    case_queries = [payload for kind, payload, *_ in p1_events if kind == "case_search"]
    update_ops = [args[1] for kind, *args in p1_events if kind == "update_related"]
    delete_queries = [payload for kind, payload, *_ in p1_events if kind == "delete_hits"]
    assert len(case_queries) == 2 and all(q.count(" OR ") < 500 for q in case_queries)
    assert len(update_ops) == 3 and all(count <= 200 for count in update_ops)
    assert len(delete_queries) == 2 and all(q.count(" OR ") < 500 for q in delete_queries)


@patch("howler.cronjobs.retention.case_service.remove_case_items")
def test_delete_matching_hits_logs_failed_page_and_continues_to_next_page(mock_remove_case_items, caplog):
    datastore, _ = _make_datastore(["hit-1", "hit-2", "hit-3", "hit-4"])
    datastore.hit.update_by_query.side_effect = [False, 1]

    with caplog.at_level(logging.INFO, logger=retention.logger.name):
        _delete_matching_hits(datastore, "event.created:{* TO 2020-01-01}", page_size=2)

    assert datastore.hit.datastore.client.hit_ids == ["hit-1", "hit-2"]
    assert datastore.hit.delete_by_query.call_count == 1
    assert datastore.hit.delete_by_query.call_args.args[0] == "howler.id:(hit-3 OR hit-4)"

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

    assert datastore.hit.datastore.client.hit_ids == ["hit-3", "hit-4"]
    assert fake_redis.store[retention.RETENTION_LOCK_KEY] == "stolen-by-other-worker"


def test_setup_job_runs_only_one_worker_per_schedule_tick(fake_redis, monkeypatch):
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
