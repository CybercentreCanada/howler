from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from howler.datastore.howler_store import HowlerDatastore
from howler.odm.models.analytic import Analytic
from howler.odm.models.annotation import Annotation
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.log import Log
from howler.odm.randomizer import random_model_obj
from howler.services import analytic_service, annotation_queue_service, post_write_service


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


def test_worker_does_not_restore_an_override_cleared_during_recalculation(
    monkeypatch, datastore_connection: HowlerDatastore
):
    ds = datastore_connection
    record = _record("hit")
    record_id = record.howler.id
    ds.hit.save(record_id, record, refresh="wait_for")
    ds.hit.datastore.client.update(
        index=ds.hit.name,
        id=record_id,
        doc={"howler": {"aim": {"tier_override": 6, "tier_override_reason": "human override", "tier": 6}}},
        refresh="wait_for",
    )
    annotation = _annotation("hit", record_id)
    ds.annotation.save(annotation.annotation_id, annotation, refresh="wait_for")
    original_bulk = ds.hit.bulk

    def clear_override_then_apply(plan, refresh=None):
        ds.hit.datastore.client.update(
            index=ds.hit.name,
            id=record_id,
            script={"lang": "painless", "source": "ctx._source.howler.remove('aim')"},
            refresh="wait_for",
        )
        return original_bulk(plan, refresh=refresh)

    monkeypatch.setattr(ds.hit, "bulk", clear_override_then_apply)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    failed = annotation_queue_service.process_targets([{"type": "hit", "id": record_id}])

    aim = ds.hit.get(record_id, as_obj=False)["howler"]["aim"]
    assert failed == []
    assert aim.get("tier_override") is None
    assert aim.get("tier_override_reason") is None
    assert aim["tier"] == aim["calculated_tier"] == 0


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
    hit_multiget_batches = [call.args[0] for call in hit_multiget.call_args_list]
    assert all(len(batch) <= 200 for batch in hit_multiget_batches)
    assert {target_id for batch in hit_multiget_batches for target_id in batch} == {annotated_hit.howler.id}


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


def test_analytic_profile_change_is_reconciled_for_existing_hits(monkeypatch, datastore_connection: HowlerDatastore):
    ds = datastore_connection
    analytic_name = "AIM Profile Reconciliation"
    analytic = Analytic(
        {
            "analytic_id": str(uuid4()),
            "name": analytic_name,
            "owner": "admin",
            "aim_profile": None,
            "log": [],
        }
    )
    ds.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")
    hit = _record("hit")
    hit.howler.analytic = analytic_name.lower()
    ds.hit.save(hit.howler.id, hit, refresh="wait_for")
    annotation = _annotation("hit", hit.howler.id)
    ds.annotation.save(annotation.annotation_id, annotation, refresh="wait_for")
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.process_targets([{"type": "hit", "id": hit.howler.id}])
    before = ds.hit.get(hit.howler.id, as_obj=False)["howler"]["aim"]

    analytic = ds.analytic.get(analytic.analytic_id)
    analytic.aim_profile = {
        "score_thresholds": [1, 2, 3, 4, 5],
        "ambiguity_thresholds": [13, 25, 41, 58, 82],
    }
    ds.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")

    mismatches = annotation_queue_service.targets_with_stale_mismatches(
        ds,
        [annotation.as_primitives(hidden_fields=True)],
    )
    assert mismatches == [{"type": "hit", "id": hit.howler.id}]

    annotation_queue_service.process_targets(mismatches)

    recalculated = ds.hit.get(hit.howler.id, as_obj=False)["howler"]["aim"]
    assert recalculated["score"] == 4
    assert recalculated["score_tier"] == 4
    assert recalculated["profile_hash"] != before["profile_hash"]


def test_save_from_hits_preserves_analytic_profile_and_log(datastore_connection: HowlerDatastore):
    ds = datastore_connection
    profile = {"score_thresholds": [1, 2, 3, 4, 5]}
    audit_log = Log({"timestamp": "2026-01-01T00:00:00Z", "explanation": "Existing profile change", "user": "admin"})
    analytic = Analytic(
        {
            "analytic_id": str(uuid4()),
            "name": "AIM Profile Save From Hits",
            "owner": "admin",
            "contributors": [],
            "aim_profile": profile,
            "log": [audit_log],
        }
    )
    ds.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")
    hit = _record("hit")
    hit.howler.analytic = analytic.name
    user = ds.user.get("admin")

    analytic_service.save_from_hits(hit, user, refresh="wait_for")

    saved = ds.analytic.get(analytic.analytic_id, as_obj=False)
    assert saved["aim_profile"] == profile
    assert saved["log"][0]["explanation"] == "Existing profile change"
