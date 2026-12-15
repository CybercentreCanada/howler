from types import SimpleNamespace
from unittest.mock import Mock

import pytest


class InMemoryPendingSet:
    def __init__(self, values: set[str] | None = None):
        self.values = set(values or ())

    def add(self, *values: str) -> None:
        self.values.update(values)

    def members(self) -> list[str]:
        return list(self.values)

    def remove(self, *values: str) -> None:
        self.values.difference_update(values)


def _hit(hit_id: str):
    return SimpleNamespace(howler=SimpleNamespace(id=hit_id))


def test_pending_correlation_set_uses_non_expiring_redis_set(monkeypatch):
    from howler.remote.datatypes import set as redis_set_module
    from howler.remote.datatypes.set import ExpiringSet
    from howler.remote.datatypes.set import Set as RedisSet

    from sentinel.services import ingest_service

    class FakeRedisClient:
        def register_script(self, _script):
            return Mock()

    hit_collection = SimpleNamespace(name="howler-hit")
    monkeypatch.setattr(ingest_service, "datastore", lambda: SimpleNamespace(hit=hit_collection))
    monkeypatch.setattr(redis_set_module, "get_client", lambda *_args: FakeRedisClient())

    pending = ingest_service._pending_correlation_set("root-hit")

    assert isinstance(pending, RedisSet)
    assert not isinstance(pending, ExpiringSet)
    assert pending.name == "sentinel-ingest-pending-correlation:howler-hit:root-hit"


def _dispatch_harness(
    monkeypatch, *, create_ids=(), correlation_ids=(), records=None, on_write=None, on_correlate=None
):
    from sentinel.services import ingest_service

    create_pending = InMemoryPendingSet(set(create_ids))
    correlation_pending = InMemoryPendingSet(set(correlation_ids))
    records = records or {}
    hit_collection = SimpleNamespace(get=Mock(side_effect=lambda hit_id, as_obj: records.get(hit_id)))
    write_calls = []
    correlation_calls = []

    monkeypatch.setattr(ingest_service, "_pending_create_set", lambda _root_id: create_pending)
    monkeypatch.setattr(ingest_service, "_pending_correlation_set", lambda _root_id: correlation_pending)
    monkeypatch.setattr(ingest_service, "datastore", lambda: SimpleNamespace(hit=hit_collection))
    monkeypatch.setattr(ingest_service, "_refresh_hit_alias", Mock())

    def record_written(record_type, record_ids, context):
        write_calls.append((record_type, list(record_ids), context))
        return on_write(record_type, list(record_ids), context) if on_write else []

    def enqueue_correlation(record_ids):
        correlation_calls.append(list(record_ids))
        if on_correlate:
            return on_correlate(list(record_ids))
        return None

    monkeypatch.setattr(ingest_service.post_write_service, "records_written", record_written)
    monkeypatch.setattr(ingest_service.correlation_service, "enqueue_for_correlation", enqueue_correlation)
    return ingest_service, create_pending, correlation_pending, write_calls, correlation_calls


def test_correlation_enqueue_failure_is_durable_and_replayed_without_create_side_effects(monkeypatch):
    from howler.services.post_write_service import CORRELATION_WARNING

    hit_id = "persisted-hit"
    hit = _hit(hit_id)

    ingest_service, create_pending, correlation_pending, write_calls, correlation_calls = _dispatch_harness(
        monkeypatch,
        create_ids=[hit_id],
        records={hit_id: hit},
        on_write=lambda _type, _ids, _context: [CORRELATION_WARNING],
    )

    first_warnings = ingest_service._dispatch_created_hits("root-hit", [])

    assert first_warnings == [CORRELATION_WARNING]
    assert create_pending.members() == []
    assert correlation_pending.members() == [hit_id]
    assert len(write_calls) == 1
    assert write_calls[0][1] == [hit_id]
    assert correlation_calls == []

    replay_warnings = ingest_service._dispatch_created_hits("root-hit", [])

    assert replay_warnings == []
    assert create_pending.members() == []
    assert correlation_pending.members() == []
    assert len(write_calls) == 1
    assert correlation_calls == [[hit_id]]


def test_repeated_correlation_failures_remain_pending(monkeypatch):
    from howler.common.exceptions import HowlerRuntimeError
    from howler.services.post_write_service import CORRELATION_WARNING

    hit_id = "persisted-hit"

    def fail_enqueue(_ids):
        raise HowlerRuntimeError("redis down")

    ingest_service, create_pending, correlation_pending, write_calls, correlation_calls = _dispatch_harness(
        monkeypatch,
        correlation_ids=[hit_id],
        records={hit_id: _hit(hit_id)},
        on_correlate=fail_enqueue,
    )

    first_warnings = ingest_service._dispatch_created_hits("root-hit", [])
    second_warnings = ingest_service._dispatch_created_hits("root-hit", [])

    assert first_warnings == second_warnings == [CORRELATION_WARNING]
    assert create_pending.members() == []
    assert correlation_pending.members() == [hit_id]
    assert write_calls == []
    assert correlation_calls == [[hit_id], [hit_id]]


def test_replay_batches_existing_correlation_and_new_create_ids_separately(monkeypatch):
    existing_id, new_id = "existing-correlation", "new-create"
    ingest_service, create_pending, correlation_pending, write_calls, correlation_calls = _dispatch_harness(
        monkeypatch,
        create_ids=[new_id],
        correlation_ids=[existing_id],
        records={existing_id: _hit(existing_id), new_id: _hit(new_id)},
    )

    warnings = ingest_service._dispatch_created_hits("root-hit", [_hit(new_id)])

    assert warnings == []
    assert create_pending.members() == []
    assert correlation_pending.members() == []
    assert correlation_calls == [[existing_id]]
    assert [record_ids for _, record_ids, _ in write_calls] == [[new_id]]


def test_concurrently_added_correlation_id_is_not_acknowledged_with_dispatch_snapshot(monkeypatch):
    hit_id, concurrently_added_id = "dispatch-hit", "arrived-during-dispatch"
    harness = {}

    def add_during_correlation(_record_ids):
        harness["correlation_pending"].add(concurrently_added_id)

    ingest_service, _, correlation_pending, _, _ = _dispatch_harness(
        monkeypatch,
        correlation_ids=[hit_id],
        records={hit_id: _hit(hit_id)},
        on_correlate=add_during_correlation,
    )
    harness["correlation_pending"] = correlation_pending

    warnings = ingest_service._dispatch_created_hits("root-hit", [])

    assert warnings == []
    assert correlation_pending.members() == [concurrently_added_id]


def test_crash_after_enqueue_before_acknowledgement_retries_at_least_once(monkeypatch):
    hit_id = "correlation-crash-boundary"
    enqueue_attempts = 0
    crash_once = True

    def enqueue_then_crash(_record_ids):
        nonlocal enqueue_attempts, crash_once
        enqueue_attempts += 1
        if crash_once:
            crash_once = False
            raise RuntimeError("simulated crash before durable acknowledgement")

    ingest_service, create_pending, correlation_pending, _, _ = _dispatch_harness(
        monkeypatch,
        correlation_ids=[hit_id],
        records={hit_id: _hit(hit_id)},
        on_correlate=enqueue_then_crash,
    )

    with pytest.raises(RuntimeError, match="simulated crash"):
        ingest_service._dispatch_created_hits("root-hit", [])
    assert correlation_pending.members() == [hit_id]

    assert ingest_service._dispatch_created_hits("root-hit", []) == []
    assert enqueue_attempts == 2
    assert create_pending.members() == []
    assert correlation_pending.members() == []


def test_crash_before_correlation_marker_replays_create_hook_at_least_once(monkeypatch):
    from howler.services.post_write_service import CORRELATION_WARNING

    hit_id = "create-marker-crash-boundary"
    hook_calls = []
    attempts = 0

    def warn_first_then_succeed(_type, ids, _context):
        nonlocal attempts
        attempts += 1
        hook_calls.append(ids)
        return [CORRELATION_WARNING] if attempts == 1 else []

    ingest_service, create_pending, correlation_pending, _, _ = _dispatch_harness(
        monkeypatch,
        create_ids=[hit_id],
        records={hit_id: _hit(hit_id)},
        on_write=warn_first_then_succeed,
    )
    original_add = correlation_pending.add

    def crash_before_marker(*_ids):
        raise RuntimeError("simulated crash before phase marker")

    monkeypatch.setattr(correlation_pending, "add", crash_before_marker)

    with pytest.raises(RuntimeError, match="phase marker"):
        ingest_service._dispatch_created_hits("root-hit", [])
    assert create_pending.members() == [hit_id]
    assert correlation_pending.members() == []
    assert hook_calls == [[hit_id]]

    monkeypatch.setattr(correlation_pending, "add", original_add)
    assert ingest_service._dispatch_created_hits("root-hit", []) == []
    assert create_pending.members() == []
    assert correlation_pending.members() == []
    assert hook_calls == [[hit_id], [hit_id]]


def test_correlation_marker_recovers_crash_before_create_marker_removal(monkeypatch):
    hit_id = "overlapping-pending-state"
    ingest_service, create_pending, correlation_pending, write_calls, correlation_calls = _dispatch_harness(
        monkeypatch,
        create_ids=[hit_id],
        correlation_ids=[hit_id],
        records={hit_id: _hit(hit_id)},
    )

    warnings = ingest_service._dispatch_created_hits("root-hit", [])

    assert warnings == []
    assert create_pending.members() == []
    assert correlation_pending.members() == []
    assert write_calls == []
    assert correlation_calls == [[hit_id]]


def test_absent_pending_records_are_not_dispatched(monkeypatch):
    ingest_service, create_pending, correlation_pending, write_calls, correlation_calls = _dispatch_harness(
        monkeypatch, create_ids=["not-written"], correlation_ids=["deleted"]
    )

    warnings = ingest_service._dispatch_created_hits("root-hit", [])

    assert warnings == []
    assert write_calls == []
    assert correlation_calls == []
    assert create_pending.members() == []
    assert correlation_pending.members() == []


def test_create_response_contains_correlation_warning(monkeypatch):
    from howler.services.post_write_service import CORRELATION_WARNING

    from sentinel.services import ingest_service

    root_hit = SimpleNamespace(
        howler=SimpleNamespace(id="root-hit"),
        organization=SimpleNamespace(name="Example Org"),
    )
    case = SimpleNamespace(case_id="case-id", as_primitives=lambda: {})
    monkeypatch.setattr(ingest_service, "_create_mapped_hit", lambda *_args: root_hit)
    monkeypatch.setattr(ingest_service, "_refresh_hit_alias", Mock())
    monkeypatch.setattr(ingest_service, "_ensure_incident_case", lambda *_args, **_kwargs: (case, None, None))
    monkeypatch.setattr(ingest_service, "_reconcile_alerts", lambda *_args: (None, None, []))
    monkeypatch.setattr(ingest_service, "_save_reconciled_case", lambda *_args: (case, None, []))
    monkeypatch.setattr(ingest_service, "datastore", lambda: SimpleNamespace(case=SimpleNamespace(commit=Mock())))
    monkeypatch.setattr(ingest_service, "_dispatch_created_hits", lambda *_args: [CORRELATION_WARNING])
    monkeypatch.setattr(ingest_service, "_case_descendants", lambda *_args: [])
    monkeypatch.setattr(ingest_service, "_case_record_ids", lambda _descendants: ([], []))
    monkeypatch.setattr(ingest_service.comms_service, "emit", Mock())

    body, status = ingest_service._create_new_incident({}, {"alerts": []}, "tenant", "incident", "source", {})

    assert status == 201
    assert body["success"] is True
    assert body["warnings"] == [CORRELATION_WARNING]


def test_replay_response_contains_correlation_warning(monkeypatch):
    from howler.services.post_write_service import CORRELATION_WARNING

    from sentinel.services import ingest_service

    case = SimpleNamespace(case_id="case-id")
    existing_hit = SimpleNamespace(
        howler=SimpleNamespace(id="root-hit", related=["case-id"]),
        organization=SimpleNamespace(name="Example Org"),
    )
    hit_collection = SimpleNamespace(get=Mock(return_value=existing_hit))
    monkeypatch.setattr(ingest_service, "datastore", lambda: SimpleNamespace(hit=hit_collection))
    monkeypatch.setattr(ingest_service, "_ensure_incident_case", lambda *_args: (case, None, False))
    monkeypatch.setattr(ingest_service, "_refresh_hit_alias", Mock())
    monkeypatch.setattr(ingest_service, "_case_descendants", lambda *_args: [])
    monkeypatch.setattr(ingest_service, "_dispatch_created_hits", lambda *_args: [CORRELATION_WARNING])
    monkeypatch.setattr(ingest_service, "_case_record_ids", lambda _descendants: ([], []))

    body, status = ingest_service._update_existing_incident(existing_hit, {}, None, "tenant", "incident", "source", {})

    assert status == 200
    assert body["updated"] is True
    assert body["warnings"] == [CORRELATION_WARNING]


@pytest.mark.parametrize("status_code", [200, 201])
def test_ingestion_route_exposes_warning_without_changing_success_status(monkeypatch, status_code):
    from flask import Flask

    from sentinel.config import config
    from sentinel.routes.ingest import sentinel_api
    from sentinel.services import ingest_service

    warning = "Correlation processing could not be scheduled."
    monkeypatch.setattr(config.auth, "link_key", "correlation-retry-test-key")
    monkeypatch.setattr(config, "tenant_mapping", {"tenant-id": "Example Org"})
    monkeypatch.setattr(
        ingest_service,
        "ingest_incident",
        lambda *_args: ({"success": True, "warnings": [warning]}, status_code),
    )
    app = Flask("sentinel-correlation-warning-test")
    app.config.update(SECRET_KEY="test", TESTING=True)
    app.register_blueprint(sentinel_api)

    response = app.test_client().post(
        "/api/v1/sentinel/ingest",
        json={"tenantId": "tenant-id"},
        headers={"Authorization": "Basic correlation-retry-test-key"},
    )

    assert response.status_code == status_code
    assert response.json["api_warning"] == [warning]
    assert "warnings" not in response.json["api_response"]
