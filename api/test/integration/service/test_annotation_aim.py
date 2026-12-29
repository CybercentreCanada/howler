from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from howler.datastore.howler_store import HowlerDatastore
from howler.odm.models.annotation import Annotation
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services import annotation_queue_service, post_write_service


def _record(record_type: str) -> Hit | Event:
    record: Hit | Event = random_model_obj(Hit if record_type == "hit" else Event)
    record.howler.id = str(uuid4())
    record.howler.aim = None
    record.message = "before"
    return record


def _annotation(record_type: str, record_id: str) -> Annotation:
    return Annotation(
        {
            "annotation_id": str(uuid4()),
            "owner": "analyst",
            "created": "2026-01-01T00:00:00Z",
            "timestamp": "2026-01-01T00:00:00Z",
            "modified_by": "analyst",
            "classification": "U",
            "value": "before",
            "link": {
                "type": record_type,
                "id": record_id,
                "field": "message",
                "ref": f"${record_type}:{record_id}:message",
            },
            "target": {"timestamp": "2026-01-01T00:00:00Z"},
            "opinion": {
                "criteria": "other",
                "sentiment": "suspicious",
                "factor": "test",
                "label": "other:suspicious.test",
                "rating": {"sign": "concern", "scale": 2},
                "confidence": 1.0,
                "weight": 4,
            },
            "source": {"method": "analyst", "name": "analyst"},
            "snapshot": {"locked": False},
            "stale": False,
        }
    )


@pytest.mark.parametrize("record_type", ["hit", "event"])
def test_worker_partially_updates_aim_without_overwriting_other_fields_or_requeueing(
    monkeypatch, datastore_connection: HowlerDatastore, record_type: str
):
    ds = datastore_connection
    record = _record(record_type)
    record_id = record.howler.id
    collection = ds.hit if record_type == "hit" else ds.event
    collection.save(record_id, record, refresh="wait_for")
    annotation = _annotation(record_type, record_id)
    ds.annotation.save(annotation.annotation_id, annotation, refresh="wait_for")

    original_bulk = collection.bulk

    def update_concurrently_then_apply(plan, refresh=None):
        concurrent_update, _version = collection.update(
            record_id,
            [(collection.UPDATE_SET, "message", "concurrent analyst edit")],
            refresh="wait_for",
        )
        assert concurrent_update is True
        collection.datastore.client.update(
            index=collection.name,
            id=record_id,
            doc={"howler": {"aim": {"tier_override": 6, "tier_override_reason": "human override", "tier": 6}}},
            refresh="wait_for",
        )
        return original_bulk(plan, refresh=refresh)

    emit = MagicMock()
    record_written = MagicMock()
    enqueue_targets = MagicMock()
    monkeypatch.setattr(collection, "bulk", update_concurrently_then_apply)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", emit)
    monkeypatch.setattr(post_write_service, "record_written", record_written)
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", enqueue_targets)

    failed = annotation_queue_service.process_targets([{"type": record_type, "id": record_id}])

    updated = collection.get(record_id, as_obj=False)
    assert failed == []
    assert updated["message"] == "concurrent analyst edit"
    assert updated["howler"]["aim"]["score"] == 4
    assert updated["howler"]["aim"]["calculated_tier"] == 0
    assert updated["howler"]["aim"]["tier_override"] == 6
    assert updated["howler"]["aim"]["tier"] == 6
    assert updated["howler"]["aim"]["count"] == 1
    assert record_written.call_count == 0
    assert enqueue_targets.call_count == 0
    assert emit.call_args.args[0] == ("hits" if record_type == "hit" else "events")
    assert emit.call_args.args[1]["version"]
    emitted_record = emit.call_args.args[1]["hit" if record_type == "hit" else "event"]
    assert emitted_record["message"] == "concurrent analyst edit"
    assert emitted_record["howler"]["aim"]["score"] == 4
    assert emitted_record["howler"]["aim"]["calculated_tier"] == 0
    assert emitted_record["howler"]["aim"]["tier"] == 6


def test_worker_clears_the_aim_block_after_the_last_annotation_is_deleted(
    monkeypatch, datastore_connection: HowlerDatastore
):
    ds = datastore_connection
    annotated_hit = _record("hit")
    unannotated_hit = _record("hit")
    ds.hit.save(annotated_hit.howler.id, annotated_hit, refresh="wait_for")
    ds.hit.save(unannotated_hit.howler.id, unannotated_hit, refresh="wait_for")
    annotation = _annotation("hit", annotated_hit.howler.id)
    ds.annotation.save(annotation.annotation_id, annotation, refresh="wait_for")
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    annotation_queue_service.process_targets([{"type": "hit", "id": annotated_hit.howler.id}])
    assert ds.hit.get(annotated_hit.howler.id, as_obj=False)["howler"]["aim"]["count"] == 1

    ds.annotation.delete(annotation.annotation_id, refresh="wait_for")
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    monkeypatch.setattr(ds.hit, "multiget", hit_multiget)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    failed = annotation_queue_service.process_targets(
        [
            {"type": "hit", "id": annotated_hit.howler.id},
            {"type": "hit", "id": unannotated_hit.howler.id},
        ]
    )

    updated = ds.hit.get(annotated_hit.howler.id, as_obj=False)
    assert failed == []
    assert updated["howler"].get("aim") is None
    assert [call.args[0] for call in hit_multiget.call_args_list] == [
        [annotated_hit.howler.id],
        [annotated_hit.howler.id],
    ]


def test_worker_keeps_manual_tier_when_clearing_calculated_aim_fields(
    monkeypatch, datastore_connection: HowlerDatastore
):
    ds = datastore_connection
    hit = _record("hit")
    ds.hit.save(hit.howler.id, hit, refresh="wait_for")
    annotation = _annotation("hit", hit.howler.id)
    ds.annotation.save(annotation.annotation_id, annotation, refresh="wait_for")
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    annotation_queue_service.process_targets([{"type": "hit", "id": hit.howler.id}])
    ds.hit.datastore.client.update(
        index=ds.hit.name,
        id=hit.howler.id,
        doc={"howler": {"aim": {"tier_override": 6, "tier_override_reason": "human override", "tier": 6}}},
        refresh="wait_for",
    )
    ds.annotation.delete(annotation.annotation_id, refresh="wait_for")

    annotation_queue_service.process_targets([{"type": "hit", "id": hit.howler.id}])

    stored = ds.hit.get(hit.howler.id, as_obj=False)["howler"]["aim"]
    assert stored == {"tier_override": 6, "tier_override_reason": "human override", "tier": 6}
