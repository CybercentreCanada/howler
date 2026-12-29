from unittest.mock import MagicMock

import pytest

from howler.config import CLASSIFICATION
from howler.datastore.exceptions import VersionConflictException
from howler.odm.models.annotation import Annotation
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services import annotation_queue_service
from test.utils.fake_datastore import FakeDatastore


def _hit(message: str, classification: str = CLASSIFICATION.UNRESTRICTED, target_id: str = "hit-1") -> Hit:
    hit: Hit = random_model_obj(Hit)
    hit.howler.id = target_id
    hit.message = message
    hit.classification = classification
    return hit


def _event(message: str) -> Event:
    event: Event = random_model_obj(Event)
    event.howler.id = "event-1"
    event.message = message
    return event


def _annotation(target_type: str = "hit", target_id: str = "hit-1", annotation_id: str = "ann-1") -> Annotation:
    return Annotation(
        {
            "annotation_id": annotation_id,
            "owner": "analyst",
            "created": "2026-01-01T00:00:00Z",
            "timestamp": "2026-01-01T00:00:00Z",
            "modified_by": "analyst",
            "classification": CLASSIFICATION.UNRESTRICTED,
            "value": "before",
            "link": {
                "type": target_type,
                "id": target_id,
                "field": "message",
                "ref": f"${target_type}:{target_id}:message",
            },
            "target": {"timestamp": "2026-01-01T00:00:00Z"},
            "rationale": "Captured state",
            "source": {"method": "analyst", "name": "analyst"},
            "snapshot": {"locked": True},
            "stale": False,
            "stale_checked": "2026-01-01T00:00:00Z",
        }
    )


def _stub_annotation_search(ds, *annotations: Annotation) -> None:
    documents = [
        {"_id": annotation.annotation_id, "_source": annotation.as_primitives(hidden_fields=True)}
        for annotation in annotations
    ]
    ds.annotation.name = "annotation-index"
    ds.annotation.refresh_all = MagicMock()
    ds.annotation.scan_with_retry = MagicMock(side_effect=lambda *_args, **_kwargs: iter(documents))


def test_target_updates_staleness_for_locked_annotations_and_restoration_clears_it(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("after", CLASSIFICATION.RESTRICTED))
    annotation = _annotation()
    ds.annotation.save("ann-1", annotation)
    _stub_annotation_search(ds, annotation)
    emit = MagicMock()
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", emit)
    monkeypatch.setattr(annotation_queue_service, "now_as_iso", lambda: "2026-01-01T00:01:00Z")

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    stale = ds.annotation.get("ann-1")
    assert stale.stale is True
    assert stale.stale_checked.isoformat().startswith("2026-01-01T00:01:00")
    assert stale.classification.value == CLASSIFICATION.UNRESTRICTED
    assert stale.snapshot.locked is True
    assert stale.log[-1].user == "system"
    assert emit.call_args.args[1]["action"] == "updated"

    ds.hit.save("hit-1", _hit("before", CLASSIFICATION.UNRESTRICTED))
    monkeypatch.setattr(annotation_queue_service, "now_as_iso", lambda: "2026-01-01T00:02:00Z")
    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    restored = ds.annotation.get("ann-1")
    assert restored.stale is False
    assert restored.snapshot.locked is True
    assert restored.classification.value == CLASSIFICATION.UNRESTRICTED
    assert [entry.user for entry in restored.log] == ["system", "system"]
    assert [call.args[1]["action"] for call in emit.call_args_list] == ["updated", "updated"]


def test_unchanged_annotation_keeps_its_version(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotation = _annotation()
    ds.annotation.save("ann-1", annotation)
    _stub_annotation_search(ds, annotation)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    _, original_version = ds.annotation.get("ann-1", version=True)
    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])
    _, checked_version = ds.annotation.get("ann-1", version=True)

    assert checked_version == original_version
    assert len(ds.annotation.writes) == 1


def test_event_updates_recheck_event_annotations(monkeypatch):
    ds = FakeDatastore()
    ds.event.save("event-1", _event("after"))
    annotation = _annotation("event", "event-1")
    ds.annotation.save("ann-1", annotation)
    _stub_annotation_search(ds, annotation)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.process_targets([{"type": "event", "id": "event-1"}])

    assert ds.annotation.get("ann-1").stale is True


def test_duplicate_targets_in_a_batch_only_save_each_annotation_once(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("after"))
    annotation = _annotation()
    ds.annotation.save("ann-1", annotation)
    _stub_annotation_search(ds, annotation)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    target = {"type": "hit", "id": "hit-1"}
    annotation_queue_service.process_targets([target, target])

    assert len(ds.annotation.writes) == 2  # initial save and one write for the deduplicated target


def test_target_batches_search_with_chunked_terms_and_multiget_only_annotated_targets(monkeypatch):
    ds = FakeDatastore()
    annotations = [
        _annotation(target_id="hit-1", annotation_id="ann-1"),
        _annotation(target_id="hit-4", annotation_id="ann-4"),
    ]
    for target_id in ("hit-1", "hit-4"):
        ds.hit.save(target_id, _hit("after", target_id=target_id))
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)

    raw_documents = [
        {"_id": annotation.annotation_id, "_source": annotation.as_primitives(hidden_fields=True)}
        for annotation in annotations
    ]

    def scan_with_retry(query, **_kwargs):
        term_filters = query["bool"]["filter"]
        target_type = next(term["term"]["link.type"] for term in term_filters if "term" in term)
        target_ids = next(term["terms"]["link.id"] for term in term_filters if "terms" in term)
        return iter(
            doc
            for doc in raw_documents
            if doc["_source"]["link"]["type"] == target_type and doc["_source"]["link"]["id"] in target_ids
        )

    ds.annotation.scan_with_retry = MagicMock(side_effect=scan_with_retry)
    ds.annotation.stream_search = MagicMock(return_value=iter([]))
    ds.annotation.refresh_all = MagicMock()
    ds.annotation.name = "annotation-index"
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    ds.hit.multiget = hit_multiget
    annotation_multiget = MagicMock(wraps=ds.annotation.multiget)
    ds.annotation.multiget = annotation_multiget
    monkeypatch.setattr(annotation_queue_service, "TARGET_BATCH_SIZE", 2)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())
    targets = [{"type": "hit", "id": f"hit-{index}"} for index in range(1, 6)]

    annotation_queue_service.process_targets(targets)

    assert ds.annotation.refresh_all.call_count == 1
    assert ds.annotation.scan_with_retry.call_count == 3
    queried_ids = []
    for call_args in ds.annotation.scan_with_retry.call_args_list:
        query = call_args.kwargs["query"] if "query" in call_args.kwargs else call_args.args[0]
        filters = query["bool"]["filter"]
        assert any(term.get("term", {}).get("link.type") == "hit" for term in filters)
        target_ids = next(term["terms"]["link.id"] for term in filters if "terms" in term)
        assert len(target_ids) <= 2
        queried_ids.extend(target_ids)

    assert queried_ids == ["hit-1", "hit-2", "hit-3", "hit-4", "hit-5"]
    multiget_ids = [call.args[0] for call in hit_multiget.call_args_list]
    assert multiget_ids == [["hit-1"], ["hit-4"]]
    assert annotation_multiget.call_count == 2
    assert ds.annotation.get("ann-1").stale is True
    assert ds.annotation.get("ann-4").stale is True


def test_target_processing_isolates_failures_and_returns_only_the_failed_target(monkeypatch):
    ds = FakeDatastore()
    annotations = [
        _annotation(target_id="hit-1", annotation_id="ann-1"),
        _annotation(target_id="hit-2", annotation_id="ann-2"),
    ]
    ds.hit.save("hit-1", _hit("after", target_id="hit-1"))
    ds.hit.save("hit-2", _hit("after", target_id="hit-2"))
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    save = ds.annotation.save

    def fail_first_save(key, data, version=None, refresh=None):
        if key == "ann-1":
            raise RuntimeError("annotation write failed")
        return save(key, data, version=version, refresh=refresh)

    ds.annotation.save = fail_first_save
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())
    targets = [{"type": "hit", "id": "hit-1"}, {"type": "hit", "id": "hit-2"}]

    failed = annotation_queue_service.process_targets(targets)

    assert failed == [targets[0]]
    assert ds.annotation.get("ann-1").stale is False
    assert ds.annotation.get("ann-2").stale is True


def test_target_deduplication_preserves_the_highest_retry_count(monkeypatch):
    ds = FakeDatastore()
    ds.annotation.refresh_all = MagicMock(side_effect=RuntimeError("index unavailable"))
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    target_without_attempts = {"type": "hit", "id": "hit-1"}
    target_with_attempts = {"type": "hit", "id": "hit-1", "attempts": 2}

    failed = annotation_queue_service.process_targets([target_with_attempts, target_without_attempts])

    assert failed == [target_with_attempts]


def test_staleness_update_retries_a_version_conflict_without_losing_concurrent_edits(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("after"))
    annotation = _annotation()
    ds.annotation.save("ann-1", annotation)
    _stub_annotation_search(ds, annotation)
    save = ds.annotation.save
    conflict = True

    def conflict_once(key, data, version=None, refresh=None):
        nonlocal conflict
        if conflict:
            conflict = False
            concurrent_edit = ds.annotation.get(key)
            concurrent_edit.rationale = "Concurrent change"
            save(key, concurrent_edit, version=version)
            raise VersionConflictException("another writer saved first")
        return save(key, data, version=version, refresh=refresh)

    ds.annotation.save = conflict_once
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    updated = ds.annotation.get("ann-1")
    assert updated.stale is True
    assert updated.rationale == "Concurrent change"


def test_enqueue_targets_pushes_distinct_targets_to_the_enabled_queue(monkeypatch):
    queue = MagicMock()
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", True)
    monkeypatch.setattr(annotation_queue_service, "get_annotation_queue", lambda: queue)
    target = {"type": "event", "id": "event-1"}

    annotation_queue_service.enqueue_targets([target, target])

    queue.push.assert_called_once_with(target)


def test_disabled_queue_processes_staleness_before_returning(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("after"))
    annotation = _annotation()
    ds.annotation.save("ann-1", annotation)
    _stub_annotation_search(ds, annotation)
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", False)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.enqueue_targets([{"type": "hit", "id": "hit-1"}])

    assert ds.annotation.get("ann-1").stale is True


def test_reconciliation_rechecks_annotations_after_query_driven_target_changes(monkeypatch):
    from howler.cronjobs import annotation_reconciliation

    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("changed by update_by_query"))
    annotation = _annotation()
    ds.annotation.save("ann-1", annotation)
    ds.annotation.name = "annotation-index"
    ds.annotation.refresh_all = MagicMock()
    ds.annotation.stream_search = MagicMock(return_value=iter([annotation.as_primitives(hidden_fields=True)]))
    _stub_annotation_search(ds, annotation)
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", False)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_reconciliation.execute()

    refreshed = ds.annotation.get("ann-1")
    assert refreshed.stale is True
    assert refreshed.stale_checked > refreshed.created


def test_reconciliation_enqueues_only_targets_with_stale_mismatches(monkeypatch):
    from howler.cronjobs import annotation_reconciliation

    ds = FakeDatastore()
    annotations = [
        _annotation(target_id="hit-1", annotation_id="ann-1"),
        _annotation(target_id="hit-2", annotation_id="ann-2"),
    ]
    ds.hit.save("hit-1", _hit("changed"))
    ds.hit.save("hit-2", _hit("before", target_id="hit-2"))
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    stream_search = MagicMock(
        return_value=iter(annotation.as_primitives(hidden_fields=True) for annotation in annotations)
    )
    ds.annotation.stream_search = stream_search
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    ds.hit.multiget = hit_multiget
    enqueue = MagicMock()
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_reconciliation, "enqueue_targets", enqueue)

    annotation_reconciliation.execute()

    enqueue.assert_called_once_with([{"type": "hit", "id": "hit-1"}])
    assert hit_multiget.call_count == 1
    assert hit_multiget.call_args.args[0] == ["hit-1", "hit-2"]
    streamed_fields = stream_search.call_args.kwargs
    assert {"link.field", "link.start", "link.end", "value", "stale"}.issubset(set(streamed_fields["fl"].split(",")))


def test_reconciliation_sends_bounded_stream_batches_to_the_mismatch_check(monkeypatch):
    from howler.cronjobs import annotation_reconciliation

    ds = FakeDatastore()
    rows = [{"link": {"type": "hit", "id": f"hit-{index}"}, "value": "before", "stale": False} for index in range(3)]
    stream_search = MagicMock(return_value=iter(rows))
    ds.annotation.stream_search = stream_search
    observed_batch_sizes = []
    check_batch = MagicMock(side_effect=lambda _ds, batch: observed_batch_sizes.append(len(batch)) or [])
    monkeypatch.setattr(annotation_reconciliation, "RECONCILIATION_BATCH_SIZE", 2)
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_reconciliation, "targets_with_stale_mismatches", check_batch)
    monkeypatch.setattr(annotation_reconciliation, "enqueue_targets", MagicMock())

    annotation_reconciliation.execute()

    assert observed_batch_sizes == [2, 1]


def test_queue_worker_flushes_a_full_batch_through_the_processor(monkeypatch):
    from howler.cronjobs import annotation_queue_worker

    target_one = {"type": "hit", "id": "hit-1"}
    target_two = {"type": "event", "id": "event-1"}
    queue = MagicMock()
    queue.pop.side_effect = [target_one, target_two, KeyboardInterrupt]
    process = MagicMock(return_value=[])
    monkeypatch.setattr(annotation_queue_worker.config.system.annotation_queue, "enabled", True)
    monkeypatch.setattr(annotation_queue_worker, "BATCH_SIZE", 2)
    monkeypatch.setattr(annotation_queue_worker, "get_annotation_queue", lambda: queue)
    monkeypatch.setattr(annotation_queue_worker, "process_targets", process)

    with pytest.raises(KeyboardInterrupt):
        annotation_queue_worker.run_worker()

    process.assert_called_once_with([target_one, target_two])


def test_queue_worker_requeues_only_failed_targets_with_an_attempt_count(monkeypatch):
    from howler.cronjobs import annotation_queue_worker

    target_one = {"type": "hit", "id": "hit-1"}
    target_two = {"type": "event", "id": "event-1"}
    queue = MagicMock()
    queue.pop.side_effect = [target_one, target_two, KeyboardInterrupt]
    process = MagicMock(return_value=[target_one])
    monkeypatch.setattr(annotation_queue_worker.config.system.annotation_queue, "enabled", True)
    monkeypatch.setattr(annotation_queue_worker, "BATCH_SIZE", 2)
    monkeypatch.setattr(annotation_queue_worker, "get_annotation_queue", lambda: queue)
    monkeypatch.setattr(annotation_queue_worker, "process_targets", process)

    with pytest.raises(KeyboardInterrupt):
        annotation_queue_worker.run_worker()

    queue.push.assert_called_once_with({"type": "hit", "id": "hit-1", "attempts": 1})


def test_queue_worker_drops_a_target_after_its_bounded_attempts(monkeypatch, caplog):
    from howler.cronjobs import annotation_queue_worker

    target = {"type": "hit", "id": "hit-1", "attempts": 2}
    queue = MagicMock()
    queue.pop.side_effect = [target, KeyboardInterrupt]
    process = MagicMock(return_value=[target])
    monkeypatch.setattr(annotation_queue_worker.config.system.annotation_queue, "enabled", True)
    monkeypatch.setattr(annotation_queue_worker, "BATCH_SIZE", 1)
    monkeypatch.setattr(annotation_queue_worker, "get_annotation_queue", lambda: queue)
    monkeypatch.setattr(annotation_queue_worker, "process_targets", process)

    with pytest.raises(KeyboardInterrupt):
        annotation_queue_worker.run_worker()

    queue.push.assert_not_called()
    assert "dropping target" in caplog.text.casefold()
