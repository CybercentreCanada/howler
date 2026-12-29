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


def _hit(message: str, classification: str = CLASSIFICATION.UNRESTRICTED) -> Hit:
    hit: Hit = random_model_obj(Hit)
    hit.howler.id = "hit-1"
    hit.message = message
    hit.classification = classification
    return hit


def _event(message: str) -> Event:
    event: Event = random_model_obj(Event)
    event.howler.id = "event-1"
    event.message = message
    return event


def _annotation(target_type: str = "hit", target_id: str = "hit-1") -> Annotation:
    return Annotation(
        {
            "annotation_id": "ann-1",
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


def test_target_updates_staleness_for_locked_annotations_and_restoration_clears_it(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("after", CLASSIFICATION.RESTRICTED))
    ds.annotation.save("ann-1", _annotation())
    ds.annotation.stream_search = MagicMock(side_effect=lambda *_args, **_kwargs: iter([{"annotation_id": "ann-1"}]))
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


def test_event_updates_recheck_event_annotations(monkeypatch):
    ds = FakeDatastore()
    ds.event.save("event-1", _event("after"))
    ds.annotation.save("ann-1", _annotation("event", "event-1"))
    ds.annotation.stream_search = MagicMock(side_effect=lambda *_args, **_kwargs: iter([{"annotation_id": "ann-1"}]))
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.process_targets([{"type": "event", "id": "event-1"}])

    assert ds.annotation.get("ann-1").stale is True


def test_duplicate_targets_in_a_batch_only_save_each_annotation_once(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("after"))
    ds.annotation.save("ann-1", _annotation())
    ds.annotation.stream_search = MagicMock(side_effect=lambda *_args, **_kwargs: iter([{"annotation_id": "ann-1"}]))
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    target = {"type": "hit", "id": "hit-1"}
    annotation_queue_service.process_targets([target, target])

    assert len(ds.annotation.writes) == 2  # initial save and one write for the deduplicated target


def test_staleness_update_retries_a_version_conflict_without_losing_concurrent_edits(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("after"))
    ds.annotation.save("ann-1", _annotation())
    ds.annotation.stream_search = MagicMock(side_effect=lambda *_args, **_kwargs: iter([{"annotation_id": "ann-1"}]))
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
    ds.annotation.save("ann-1", _annotation())
    ds.annotation.stream_search = MagicMock(side_effect=lambda *_args, **_kwargs: iter([{"annotation_id": "ann-1"}]))
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", False)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.enqueue_targets([{"type": "hit", "id": "hit-1"}])

    assert ds.annotation.get("ann-1").stale is True


def test_reconciliation_rechecks_annotations_after_query_driven_target_changes(monkeypatch):
    from howler.cronjobs import annotation_reconciliation

    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("changed by update_by_query"))
    ds.annotation.save("ann-1", _annotation())

    def stream_search(query, **_kwargs):
        if query == "*:*":
            return iter([{"link": {"type": "hit", "id": "hit-1"}}])
        return iter([{"annotation_id": "ann-1"}])

    ds.annotation.stream_search = MagicMock(side_effect=stream_search)
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", False)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_reconciliation.execute()

    refreshed = ds.annotation.get("ann-1")
    assert refreshed.stale is True
    assert refreshed.stale_checked > refreshed.created


def test_queue_worker_flushes_a_full_batch_through_the_processor(monkeypatch):
    from howler.cronjobs import annotation_queue_worker

    target_one = {"type": "hit", "id": "hit-1"}
    target_two = {"type": "event", "id": "event-1"}
    queue = MagicMock()
    queue.pop.side_effect = [target_one, target_two, KeyboardInterrupt]
    process = MagicMock()
    monkeypatch.setattr(annotation_queue_worker.config.system.annotation_queue, "enabled", True)
    monkeypatch.setattr(annotation_queue_worker, "BATCH_SIZE", 2)
    monkeypatch.setattr(annotation_queue_worker, "get_annotation_queue", lambda: queue)
    monkeypatch.setattr(annotation_queue_worker, "process_targets", process)

    with pytest.raises(KeyboardInterrupt):
        annotation_queue_worker.run_worker()

    process.assert_called_once_with([target_one, target_two])
