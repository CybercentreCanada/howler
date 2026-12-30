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


OVERRIDE = {"tier_override": 6, "tier_override_reason": "human override", "tier": 6}


@pytest.fixture
def emit(monkeypatch):
    emit = MagicMock()
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", emit)
    return emit


@pytest.fixture
def ds(monkeypatch, datastore_connection: HowlerDatastore, emit):
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: datastore_connection)
    return datastore_connection


def _save_annotated(ds: HowlerDatastore, record_type: str = "hit", **howler) -> tuple[str, Annotation]:
    record = _record(record_type)
    for field, value in howler.items():
        setattr(record.howler, field, value)
    ds[record_type].save(record.howler.id, record, refresh="wait_for")
    annotation = _annotation(record_type, record.howler.id)
    ds.annotation.save(annotation.annotation_id, annotation, refresh="wait_for")
    return record.howler.id, annotation


def _update_source(collection, record_id: str, **kwargs) -> None:
    collection.datastore.client.update(index=collection.name, id=record_id, refresh="wait_for", **kwargs)


def _stored_aim(ds: HowlerDatastore, hit_id: str):
    return ds.hit.get(hit_id, as_obj=False)["howler"].get("aim")


@pytest.mark.parametrize("record_type", ["hit", "event"])
def test_worker_partially_updates_aim_without_overwriting_other_fields_or_requeueing(
    monkeypatch, ds: HowlerDatastore, emit, record_type: str
):
    record_id, _ = _save_annotated(ds, record_type)
    collection = ds[record_type]
    original_bulk = collection.bulk

    def update_concurrently_then_apply(plan, refresh=None):
        _update_source(collection, record_id, doc={"message": "concurrent analyst edit", "howler": {"aim": OVERRIDE}})
        return original_bulk(plan, refresh=refresh)

    record_written, enqueue_targets = MagicMock(), MagicMock()
    monkeypatch.setattr(collection, "bulk", update_concurrently_then_apply)
    monkeypatch.setattr(post_write_service, "record_written", record_written)
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", enqueue_targets)

    assert annotation_queue_service.process_targets([{"type": record_type, "id": record_id}]) == []

    record_written.assert_not_called()
    enqueue_targets.assert_not_called()
    event_name, payload = emit.call_args.args
    assert event_name == f"{record_type}s"
    assert payload["version"]
    for updated in (collection.get(record_id, as_obj=False), payload[record_type]):
        assert updated["message"] == "concurrent analyst edit"
        assert updated["howler"]["aim"].items() >= {"score": 4, "calculated_tier": 0, "count": 1, **OVERRIDE}.items()


def test_worker_does_not_restore_an_override_cleared_during_recalculation(monkeypatch, ds: HowlerDatastore):
    hit_id, _ = _save_annotated(ds)
    _update_source(ds.hit, hit_id, doc={"howler": {"aim": OVERRIDE}})
    original_bulk = ds.hit.bulk

    def clear_override_then_apply(plan, refresh=None):
        _update_source(ds.hit, hit_id, script={"lang": "painless", "source": "ctx._source.howler.remove('aim')"})
        return original_bulk(plan, refresh=refresh)

    monkeypatch.setattr(ds.hit, "bulk", clear_override_then_apply)

    assert annotation_queue_service.process_targets([{"type": "hit", "id": hit_id}]) == []

    aim = _stored_aim(ds, hit_id)
    assert aim.get("tier_override") is None
    assert aim.get("tier_override_reason") is None
    assert aim["tier"] == aim["calculated_tier"] == 0


def test_worker_clears_the_aim_block_after_the_last_annotation_is_deleted(monkeypatch, ds: HowlerDatastore):
    unannotated_hit = _record("hit")
    ds.hit.save(unannotated_hit.howler.id, unannotated_hit, refresh="wait_for")
    hit_id, annotation = _save_annotated(ds)
    targets = [{"type": "hit", "id": hit_id}, {"type": "hit", "id": unannotated_hit.howler.id}]
    annotation_queue_service.process_targets(targets)
    assert _stored_aim(ds, hit_id)["count"] == 1

    ds.annotation.delete(annotation.annotation_id, refresh="wait_for")
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    monkeypatch.setattr(ds.hit, "multiget", hit_multiget)

    assert annotation_queue_service.process_targets(targets) == []
    assert _stored_aim(ds, hit_id) is None
    # Records without annotations or an AIM block are never loaded.
    assert {target_id for call in hit_multiget.call_args_list for target_id in call.args[0]} == {hit_id}


def test_worker_keeps_manual_tier_when_clearing_calculated_aim_fields(ds: HowlerDatastore):
    hit_id, annotation = _save_annotated(ds)
    annotation_queue_service.process_targets([{"type": "hit", "id": hit_id}])
    _update_source(ds.hit, hit_id, doc={"howler": {"aim": OVERRIDE}})
    ds.annotation.delete(annotation.annotation_id, refresh="wait_for")

    annotation_queue_service.process_targets([{"type": "hit", "id": hit_id}])

    assert _stored_aim(ds, hit_id) == OVERRIDE


def test_analytic_profile_change_is_reconciled_for_existing_hits(ds: HowlerDatastore):
    name = "AIM Profile Reconciliation"
    analytic = Analytic({"analytic_id": str(uuid4()), "name": name, "owner": "admin"})
    ds.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")
    hit_id, annotation = _save_annotated(ds, analytic=name.lower())
    annotation_queue_service.process_targets([{"type": "hit", "id": hit_id}])
    before = _stored_aim(ds, hit_id)

    analytic.aim_profile = {"score_thresholds": [1, 2, 3, 4, 5]}
    ds.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")

    mismatches = annotation_queue_service.targets_with_stale_mismatches(
        ds, [annotation.as_primitives(hidden_fields=True)]
    )
    assert mismatches == [{"type": "hit", "id": hit_id}]
    annotation_queue_service.process_targets(mismatches)

    recalculated = _stored_aim(ds, hit_id)
    assert recalculated["score"] == recalculated["score_tier"] == 4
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
