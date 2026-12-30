from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from howler.config import CLASSIFICATION
from howler.datastore.exceptions import SearchException, VersionConflictException
from howler.odm.aim import AIM_CALCULATED_FIELDS
from howler.odm.models.analytic import Analytic
from howler.odm.models.annotation import Annotation
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services import aim_service, analytic_service, annotation_queue_service
from test.utils.fake_datastore import FakeDatastore


def _hit(message: str, classification: str = CLASSIFICATION.UNRESTRICTED, target_id: str = "hit-1") -> Hit:
    hit: Hit = random_model_obj(Hit)
    hit.howler.id = target_id
    hit.howler.aim = None
    hit.message = message
    hit.classification = classification
    return hit


def _event(message: str) -> Event:
    event: Event = random_model_obj(Event)
    event.howler.id = "event-1"
    event.howler.aim = None
    event.message = message
    return event


def _annotation(
    target_type: str = "hit",
    target_id: str = "hit-1",
    annotation_id: str = "ann-1",
    weight: float | None = None,
    efficacy: float | None = None,
    verdicts: list[dict[str, str | bool]] | None = None,
    timestamp: str = "2026-01-01T00:00:00Z",
) -> Annotation:
    data: dict[str, Any] = {
        "annotation_id": annotation_id,
        "owner": "analyst",
        "created": "2026-01-01T00:00:00Z",
        "timestamp": timestamp,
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
    if weight is not None:
        data["opinion"] = {
            "criteria": "other",
            "sentiment": "suspicious",
            "factor": "test",
            "label": "other:suspicious.test",
            "rating": {"sign": "concern" if weight > 0 else "assurance", "scale": 1},
            "confidence": 1.0,
            "weight": weight,
        }
    if efficacy is not None:
        data["efficacy"] = {"outcome": "blocked", "value": efficacy}
    if verdicts is not None:
        data["verdicts"] = verdicts

    return Annotation(data)


def _stub_annotation_search(ds, *annotations: Annotation) -> None:
    documents = [
        {"_id": annotation.annotation_id, "_source": annotation.as_primitives(hidden_fields=True)}
        for annotation in annotations
    ]
    ds.annotation.name = "annotation-index"
    ds.annotation.refresh_all = MagicMock()
    ds.annotation.scan_with_retry = MagicMock(side_effect=lambda *_args, **_kwargs: iter(documents))
    ds.analytic.stream_search = MagicMock(return_value=iter([]))
    for collection, name in ((ds.hit, "hit-index"), (ds.event, "event-index")):
        collection.name = name
        collection.scan_with_retry = MagicMock(return_value=iter([]))
        collection.stream_search = MagicMock(return_value=iter([]))


def _stub_aim_updates(monkeypatch, ds) -> None:
    def update(collection, _record_type, record_id, _current_record, calculated_aim):
        record = collection.get(record_id, as_obj=False)
        howler = record.setdefault("howler", {})
        current_aim = howler.get("aim") or {}
        if calculated_aim is None:
            changed = any(field in current_aim for field in (*AIM_CALCULATED_FIELDS, "calculated"))
            for field in (*AIM_CALCULATED_FIELDS, "calculated"):
                current_aim.pop(field, None)
            if not current_aim:
                changed = howler.pop("aim", None) is not None or changed
        else:
            changed = any(current_aim.get(field) != value for field, value in calculated_aim.items())
            if changed:
                howler["aim"] = {**current_aim, **calculated_aim, "calculated": "2026-01-01T00:01:00Z"}
        if changed:
            collection.save(record_id, record)
        return changed

    def update_many(collection, record_type, records):
        updated_ids = [
            record_id
            for record_id, record, _version, calculated_aim in records
            if update(collection, record_type, record_id, record, calculated_aim)
        ]
        return updated_ids, []

    monkeypatch.setattr(aim_service, "update_records_aim", update_many)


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


def test_worker_calculates_the_aim_worked_score_example(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(annotation_id=f"ann-{index}", weight=weight, efficacy=0.2)
        for index, weight in enumerate((31, 12, 3, -5, -8), start=1)
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["concern"] == 46
    assert aim["assurance"] == -13
    assert aim["efficacy"] == 0.2
    assert aim["score"] == pytest.approx(6.6)


def test_worker_loads_matching_analytic_profiles_once_for_a_hit_batch(monkeypatch):
    ds = FakeDatastore()
    first = _hit("before", target_id="hit-1")
    second = _hit("before", target_id="hit-2")
    first.howler.analytic = "BATCH PROFILE"
    second.howler.analytic = "batch profile"
    ds.hit.save("hit-1", first)
    ds.hit.save("hit-2", second)
    annotations = [
        _annotation(target_id="hit-1", annotation_id="ann-1", weight=4),
        _annotation(target_id="hit-2", annotation_id="ann-2", weight=4),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    analytic = Analytic(
        {
            "analytic_id": "analytic-1",
            "name": "batch profile",
            "aim_profile": {"score_thresholds": [1, 2, 3, 4, 5]},
        }
    )
    matching = MagicMock(return_value={"batch profile": [analytic]})
    monkeypatch.setattr(aim_service, "matching_analytics_by_name", matching, raising=False)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}, {"type": "hit", "id": "hit-2"}])

    assert matching.call_count == 1
    assert [record["howler"]["analytic"] for record in matching.call_args.args[0]] == ["BATCH PROFILE", "batch profile"]
    assert ds.hit.get("hit-1", as_obj=False)["howler"]["aim"]["score_tier"] == 4
    assert ds.hit.get("hit-2", as_obj=False)["howler"]["aim"]["score_tier"] == 4
    resolved = aim_service.resolve_effective_profile(
        {"howler": {"analytic": "BATCH PROFILE"}},
        matching_analytics=matching.return_value,
    )
    assert resolved.score_thresholds == [1, 2, 3, 4, 5]
    assert resolved.ambiguity_thresholds == aim_service.config.system.aim.default_profile.ambiguity_thresholds
    assert resolved.efficacy == aim_service.config.system.aim.default_profile.efficacy


def test_worker_applies_profiles_for_more_than_the_default_search_page(monkeypatch):
    ds = FakeDatastore()
    hits = [_hit("before", target_id=f"hit-{index}") for index in range(30)]
    annotations = []
    analytics = []
    for index, hit in enumerate(hits):
        analytic_name = f"analytic{index}"
        hit.howler.analytic = analytic_name
        ds.hit.save(hit.howler.id, hit)
        annotations.append(_annotation(target_id=hit.howler.id, annotation_id=f"ann-{index}", weight=4))
        analytics.append(
            Analytic(
                {
                    "analytic_id": str(uuid4()),
                    "name": analytic_name,
                    "aim_profile": {"score_thresholds": [1, 2, 3, 4, 5]},
                }
            )
        )
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    analytic_lookup = MagicMock(return_value=iter(analytics))
    ds.analytic.stream_search = analytic_lookup
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    failed = annotation_queue_service.process_targets([{"type": "hit", "id": hit.howler.id} for hit in hits])

    assert failed == []
    assert analytic_lookup.call_count == 1
    assert '"analytic29"' in analytic_lookup.call_args.args[0]
    assert all(ds.hit.get(f"hit-{index}", as_obj=False)["howler"]["aim"]["score_tier"] == 4 for index in range(30))


def test_events_always_use_the_default_profile_even_with_a_matching_analytic():
    from howler.config import config

    analytic = Analytic(
        {
            "analytic_id": "analytic-event",
            "name": "event profile",
            "aim_profile": {
                "score_thresholds": [1, 2, 3, 4, 5],
                "ambiguity_thresholds": [13, 25, 41, 58, 82],
            },
        }
    )
    profile = aim_service.resolve_effective_profile(
        {"howler": {"analytic": "EVENT PROFILE"}},
        record_type="event",
        matching_analytics={"event profile": [analytic]},
    )

    assert profile == config.system.aim.default_profile


def test_hit_profile_matching_prefers_exact_case_when_analytics_differ_only_by_case(monkeypatch):
    exact_case = Analytic(
        {
            "analytic_id": "analytic-exact",
            "name": "powershell",
            "aim_profile": {"score_thresholds": [1, 2, 3, 4, 5]},
        }
    )
    other_case = Analytic(
        {
            "analytic_id": "analytic-other-case",
            "name": "PowerShell",
            "aim_profile": {"score_thresholds": [10, 20, 30, 40, 50]},
        }
    )
    record = {"howler": {"analytic": "powershell"}}
    differently_cased_record = {"howler": {"analytic": "PowerShell"}}
    monkeypatch.setattr(analytic_service, "get_matching_analytics", MagicMock(return_value=[other_case, exact_case]))

    matched_analytics = aim_service.matching_analytics_by_name([record, differently_cased_record])
    profile = aim_service.resolve_effective_profile(record, matching_analytics=matched_analytics)
    differently_cased_profile = aim_service.resolve_effective_profile(
        differently_cased_record,
        matching_analytics=matched_analytics,
    )

    assert profile.score_thresholds == [1, 2, 3, 4, 5]
    assert differently_cased_profile.score_thresholds == [10, 20, 30, 40, 50]


def test_worker_falls_back_to_default_for_an_invalid_stored_analytic_profile(monkeypatch):
    from howler.odm.models.config import AimProfile, AimSettings

    ds = FakeDatastore()
    hit = _hit("before")
    hit.howler.analytic = "invalid profile"
    ds.hit.save("hit-1", hit)
    annotation = _annotation(weight=4)
    ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, annotation)
    analytic = Analytic(
        {
            "analytic_id": "analytic-invalid",
            "name": "invalid profile",
            "aim_profile": {
                "score_thresholds": [1, 2, 3, 4],
                "ambiguity_thresholds": [13, 25, 41, 58, 82],
            },
        }
    )
    ds.analytic.stream_search.return_value = iter([analytic])
    _stub_aim_updates(monkeypatch, ds)
    new_default = AimProfile(score_thresholds=[2, 4, 6, 8, 10])
    monkeypatch.setattr(aim_service.config.system, "aim", AimSettings(default_profile=new_default))
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    failed = annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    assert failed == []
    aim = ds.hit.get("hit-1", as_obj=False)["howler"]["aim"]
    assert aim["score_tier"] == 2
    assert aim["profile_hash"] == aim_service.profile_hash(new_default)


def test_worker_retries_failed_analytic_lookup_without_changing_aim_and_still_refreshes_staleness(monkeypatch):
    ds = FakeDatastore()
    hit = _hit("changed")
    hit.howler.analytic = "target profile"
    annotation = _annotation(target_id="hit-1", weight=4)
    analytic = Analytic(
        {
            "analytic_id": "analytic-target",
            "name": "target profile",
            "aim_profile": {"score_thresholds": [1, 2, 3, 4, 5]},
        }
    )
    calculated_aim = aim_service.calculate_aim(
        [annotation], hit.as_primitives(hidden_fields=True), matching_analytics={"target profile": [analytic]}
    )
    assert calculated_aim is not None
    hit.howler.aim = {**calculated_aim, "calculated": "2026-01-01T00:00:00Z"}
    ds.hit.save("hit-1", hit)
    ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, annotation)
    ds.analytic.stream_search.side_effect = SearchException("analytic index unavailable")
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    failed = annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    assert failed == [{"type": "hit", "id": "hit-1"}]
    updated_hit = ds.hit.get("hit-1", as_obj=False)
    assert updated_hit["howler"]["aim"]["profile_hash"] == calculated_aim["profile_hash"]
    assert updated_hit["howler"]["aim"]["score_tier"] == 4
    assert ds.annotation.get(annotation.annotation_id).stale is True


def test_reconciliation_retries_hits_when_analytic_lookup_fails_and_checks_staleness(monkeypatch):
    ds = FakeDatastore()
    stale_hit = _hit("changed", target_id="hit-stale")
    stale_hit.howler.analytic = "stale analytic"
    current_hit = _hit("before", target_id="hit-current")
    current_hit.howler.analytic = "current analytic"
    stale_event = _event("changed")
    annotations = [
        _annotation(target_id="hit-stale", annotation_id="ann-stale", weight=4),
        _annotation(target_id="hit-current", annotation_id="ann-current", weight=4),
        _annotation("event", "event-1", "ann-event", weight=4),
    ]
    calculated_aim = aim_service.calculate_aim(
        [annotations[1]], current_hit.as_primitives(hidden_fields=True), matching_analytics={}
    )
    assert calculated_aim is not None
    current_hit.howler.aim = {**calculated_aim, "calculated": "2026-01-01T00:00:00Z"}
    for hit in (stale_hit, current_hit):
        ds.hit.save(hit.howler.id, hit)
    ds.event.save("event-1", stale_event)
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    ds.analytic.stream_search.side_effect = SearchException("analytic index unavailable")

    targets = annotation_queue_service.targets_with_stale_mismatches(
        ds,
        [annotation.as_primitives(hidden_fields=True) for annotation in annotations],
    )

    assert targets == [
        {"type": "hit", "id": "hit-stale"},
        {"type": "hit", "id": "hit-current"},
        {"type": "event", "id": "event-1"},
    ]


def test_aim_update_skips_when_only_the_calculated_timestamp_would_change(monkeypatch):
    from howler.odm.models.config import AimProfile, AimSettings

    ds = FakeDatastore()
    update_records_aim = aim_service.update_records_aim
    monkeypatch.setattr(
        aim_service.config.system,
        "aim",
        AimSettings(
            default_profile=AimProfile(
                score_thresholds=[1, 2, 3, 4, 5],
                ambiguity_thresholds=[1, 2, 3, 4, 5],
            )
        ),
    )
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(annotation_id="ann-positive", weight=4),
        _annotation(annotation_id="ann-negative", weight=-1),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    record, original_version = ds.hit.get("hit-1", as_obj=False, version=True)
    aim = record["howler"]["aim"]
    calculated_aim = {field: aim[field] for field in AIM_CALCULATED_FIELDS}
    original_write_count = len(ds.hit.writes)
    monkeypatch.setattr(aim_service, "update_records_aim", update_records_aim)

    updated_ids, failed_ids = aim_service.update_records_aim(
        ds.hit, "hit", [aim_service.AimUpdate("hit-1", record, original_version, calculated_aim)]
    )

    _, checked_version = ds.hit.get("hit-1", as_obj=False, version=True)
    assert updated_ids == []
    assert failed_ids == []
    assert checked_version == original_version
    assert len(ds.hit.writes) == original_write_count


def test_override_only_aim_block_is_current_when_no_annotation_counts():
    record = {
        "howler": {
            "aim": {"tier_override": 6, "tier_override_reason": "human override", "tier": 6},
        }
    }

    assert aim_service.aim_matches_calculation(record, None)


def test_worker_calculates_the_aim_worked_ambiguity_example(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(annotation_id="ann-concern", weight=50),
        _annotation(annotation_id="ann-assurance", weight=-30),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["ambiguity"] == 30
    assert aim["efficacy"] == 1.0


def test_worker_weights_only_current_verdicts_and_counts_the_author_support(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(
            annotation_id="ann-voted",
            weight=12,
            verdicts=[
                {"vote": "support", "voter": "peer-1", "outdated": False},
                {"vote": "refute", "voter": "peer-2", "outdated": False},
                {"vote": "refute", "voter": "peer-3", "outdated": True},
            ],
        ),
        _annotation(annotation_id="ann-author", weight=-6),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["concern"] == 8
    assert aim["assurance"] == -6
    assert aim["score"] == 2
    assert aim["count"] == 2


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("latest", 0.8), ("min", 0.2), ("max", 0.8), ("product", 0.08)],
)
def test_worker_combines_eligible_efficacy_values_by_profile_mode(monkeypatch, mode, expected):
    from howler.odm.models.config import AimProfile, AimSettings

    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(annotation_id=f"ann-{value}", weight=1, efficacy=value, timestamp=f"2026-01-0{index}T00:00:00Z")
        for index, value in enumerate((0.2, 0.5, 0.8), start=1)
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(aim_service.config.system, "aim", AimSettings(default_profile=AimProfile(efficacy=mode)))

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["efficacy"] == pytest.approx(expected)


def test_worker_uses_efficacy_from_annotations_without_opinions(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(annotation_id="ann-opinion", weight=25),
        _annotation(annotation_id="ann-efficacy", efficacy=0.2),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["efficacy"] == 0.2
    assert aim["score"] == 5
    assert aim["count"] == 1


def test_worker_does_not_create_aim_for_efficacy_only_annotations(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotation = _annotation(efficacy=0.2)
    ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, annotation)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    assert ds.hit.get("hit-1", as_obj=False)["howler"].get("aim") is None


def test_worker_excludes_efficacy_when_verdict_ratio_is_below_one_half(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(
            annotation_id="ann-eligible",
            weight=1,
            efficacy=0.2,
            verdicts=[{"vote": "refute", "voter": "peer-1", "outdated": False}],
        ),
        _annotation(
            annotation_id="ann-ineligible",
            weight=1,
            efficacy=0.8,
            verdicts=[
                {"vote": "refute", "voter": "peer-1", "outdated": False},
                {"vote": "refute", "voter": "peer-2", "outdated": False},
            ],
        ),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["efficacy"] == 0.2


@pytest.mark.parametrize(
    "score, expected_tier",
    [(-1, 0), (9, 0), (10, 1), (20, 2), (30, 3), (40, 4), (50, 5)],
)
def test_worker_maps_score_threshold_boundaries_to_tiers(monkeypatch, score, expected_tier):
    from howler.odm.models.config import AimProfile, AimSettings

    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotation = _annotation(weight=score)
    ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, annotation)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(
        aim_service.config.system,
        "aim",
        AimSettings(
            default_profile=AimProfile(score_thresholds=[10, 20, 30, 40, 50], ambiguity_thresholds=[5, 15, 25, 35, 45])
        ),
    )

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["score_tier"] == expected_tier
    assert aim["tier"] == expected_tier


@pytest.mark.parametrize("value, expected_tier", [(5, 1), (15, 2), (25, 3), (35, 4), (45, 5)])
def test_worker_maps_ambiguity_threshold_boundaries_to_tiers(monkeypatch, value, expected_tier):
    from howler.odm.models.config import AimProfile, AimSettings

    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(annotation_id="ann-concern", weight=value),
        _annotation(annotation_id="ann-assurance", weight=-value),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(
        aim_service.config.system,
        "aim",
        AimSettings(
            default_profile=AimProfile(score_thresholds=[10, 20, 30, 40, 50], ambiguity_thresholds=[5, 15, 25, 35, 45])
        ),
    )

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["ambiguity"] == value
    assert aim["ambiguity_tier"] == expected_tier


def test_worker_uses_the_higher_of_score_and_ambiguity_tiers(monkeypatch):
    from howler.odm.models.config import AimProfile, AimSettings

    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("before"))
    annotations = [
        _annotation(annotation_id="ann-concern", weight=35),
        _annotation(annotation_id="ann-assurance", weight=-25),
    ]
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(
        aim_service.config.system,
        "aim",
        AimSettings(
            default_profile=AimProfile(score_thresholds=[10, 20, 30, 40, 50], ambiguity_thresholds=[5, 15, 25, 35, 45])
        ),
    )

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])

    aim = ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")
    assert aim["score"] == 10
    assert aim["score_tier"] == 1
    assert aim["ambiguity"] == 25
    assert aim["ambiguity_tier"] == 3
    assert aim["calculated_tier"] == 3
    assert aim["tier"] == 3


def test_howler_score_is_deprecated_in_hit_and_event_models():
    hit_score = Hit.flat_fields()["howler.score"]
    event_score = Event.flat_fields()["howler.score"]

    assert hit_score.deprecated is True
    assert event_score.deprecated is True
    assert hit_score.deprecated_description == "Use howler.aim.score instead."
    assert event_score.deprecated_description == "Use howler.aim.score instead."


def test_worker_removes_aim_after_last_annotation_is_deleted_without_loading_unannotated_hits(monkeypatch):
    ds = FakeDatastore()
    ds.hit.save("hit-1", _hit("annotated"))
    ds.hit.save("hit-2", _hit("never annotated", target_id="hit-2"))
    annotation = _annotation(weight=4)
    ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, annotation)
    _stub_aim_updates(monkeypatch, ds)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", MagicMock())

    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}])
    assert ds.hit.get("hit-1", as_obj=False)["howler"].get("aim")["count"] == 1

    ds.annotation.delete("ann-1")
    _stub_annotation_search(ds)
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    ds.hit.multiget = hit_multiget

    def scan_aim_candidates(query, **_kwargs):
        target_ids = query["bool"]["filter"][0]["ids"]["values"]
        return iter(
            {"_id": target_id, "_source": {"howler": {"aim": {"count": 1}}}}
            for target_id in target_ids
            if (aim := ds.hit.get(target_id, as_obj=False)["howler"].get("aim")) and aim.get("count")
        )

    ds.hit.scan_with_retry = MagicMock(side_effect=scan_aim_candidates)
    annotation_queue_service.process_targets([{"type": "hit", "id": "hit-1"}, {"type": "hit", "id": "hit-2"}])

    assert ds.hit.get("hit-1", as_obj=False)["howler"].get("aim") is None
    assert ds.hit.get("hit-2", as_obj=False)["howler"].get("aim") is None
    hit_multiget_batches = [call.args[0] for call in hit_multiget.call_args_list]
    assert hit_multiget_batches
    assert all(len(batch) <= 200 for batch in hit_multiget_batches)
    assert {target_id for batch in hit_multiget_batches for target_id in batch} == {"hit-1"}
    query = ds.hit.scan_with_retry.call_args.kwargs["query"]
    assert {"exists": {"field": "howler.aim.count"}} in query["bool"]["filter"]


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
    ds.hit.name = "hit-index"
    ds.analytic.stream_search = MagicMock(return_value=iter([]))
    ds.hit.scan_with_retry = MagicMock(return_value=iter([]))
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
    assert all(len(batch) <= 2 for batch in multiget_ids)
    assert {target_id for batch in multiget_ids for target_id in batch} == {"hit-1", "hit-4"}
    annotation_batches = [call.args[0] for call in annotation_multiget.call_args_list]
    assert all(len(batch) <= 200 for batch in annotation_batches)
    assert {annotation_id for batch in annotation_batches for annotation_id in batch} == {"ann-1", "ann-4"}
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
    _stub_annotation_search(ds, *annotations)
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    ds.hit.multiget = hit_multiget
    enqueue = MagicMock()
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_reconciliation, "enqueue_targets", enqueue)

    annotation_reconciliation.execute()

    enqueue.assert_called_once_with([{"type": "hit", "id": "hit-1"}])
    hit_multiget_batches = [call.args[0] for call in hit_multiget.call_args_list]
    assert all(len(batch) <= 200 for batch in hit_multiget_batches)
    assert {target_id for batch in hit_multiget_batches for target_id in batch} == {"hit-1", "hit-2"}
    streamed_fields = stream_search.call_args.kwargs
    assert {"link.field", "link.start", "link.end", "value", "stale"}.issubset(set(streamed_fields["fl"].split(",")))


def test_reconciliation_enqueues_profile_hash_mismatches(monkeypatch):
    from howler.cronjobs import annotation_reconciliation
    from howler.odm.models.config import AimProfile, AimSettings

    ds = FakeDatastore()
    hit = _hit("before")
    annotation = _annotation(weight=1)
    calculated_aim = aim_service.calculate_aim(
        [annotation], hit.as_primitives(hidden_fields=True), matching_analytics={}
    )
    assert calculated_aim is not None
    hit.howler.aim = {**calculated_aim, "calculated": "2026-01-01T00:00:00Z"}
    ds.hit.save("hit-1", hit)
    ds.annotation.save(annotation.annotation_id, annotation)
    ds.annotation.stream_search = MagicMock(return_value=iter([annotation.as_primitives(hidden_fields=True)]))
    _stub_annotation_search(ds, annotation)
    enqueue = MagicMock()
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_reconciliation, "enqueue_targets", enqueue)
    monkeypatch.setattr(
        aim_service.config.system,
        "aim",
        AimSettings(default_profile=AimProfile(score_thresholds=[14, 25, 41, 58, 82])),
    )

    annotation_reconciliation.execute()

    enqueue.assert_called_once_with([{"type": "hit", "id": "hit-1"}])


def test_reconciliation_finds_missing_and_outdated_aim_with_batched_reads(monkeypatch):
    from howler.odm.models.config import AimProfile, AimSettings

    annotations = [
        _annotation(target_id="hit-1", annotation_id="ann-1", weight=4),
        _annotation(target_id="hit-2", annotation_id="ann-2", weight=4),
        _annotation(target_id="hit-2", annotation_id="ann-2-assurance", weight=-1),
        _annotation(target_id="hit-3", annotation_id="ann-3", weight=4),
    ]
    ds = FakeDatastore()
    records = [_hit("before", target_id=f"hit-{index}") for index in range(1, 4)]
    monkeypatch.setattr(
        aim_service.config.system,
        "aim",
        AimSettings(
            default_profile=AimProfile(
                score_thresholds=[1, 2, 3, 4, 5],
                ambiguity_thresholds=[1, 2, 3, 4, 5],
            )
        ),
    )
    expected_aim = aim_service.calculate_aim(
        annotations[1:3], records[1].as_primitives(hidden_fields=True), matching_analytics={}
    )
    assert expected_aim is not None
    records[1].howler.aim = {**expected_aim, "calculated": "2026-01-01T00:00:00Z"}
    records[2].howler.aim = {
        **expected_aim,
        "score": expected_aim["score"] + 100,
        "calculated": "2026-01-01T00:00:00Z",
    }
    for record in records:
        ds.hit.save(record.howler.id, record)
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)
    _stub_annotation_search(ds, *annotations)
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    annotation_multiget = MagicMock(wraps=ds.annotation.multiget)
    ds.hit.multiget = hit_multiget
    ds.annotation.multiget = annotation_multiget

    targets = annotation_queue_service.targets_with_stale_mismatches(
        ds,
        [annotation.as_primitives(hidden_fields=True) for annotation in annotations],
    )

    assert targets == [{"type": "hit", "id": "hit-1"}, {"type": "hit", "id": "hit-3"}]
    hit_multiget_batches = [call.args[0] for call in hit_multiget.call_args_list]
    annotation_multiget_batches = [call.args[0] for call in annotation_multiget.call_args_list]
    assert all(len(batch) <= 200 for batch in hit_multiget_batches + annotation_multiget_batches)
    assert {target_id for batch in hit_multiget_batches for target_id in batch} == {"hit-1", "hit-2", "hit-3"}
    assert {annotation_id for batch in annotation_multiget_batches for annotation_id in batch} == {
        "ann-1",
        "ann-2",
        "ann-2-assurance",
        "ann-3",
    }
    assert len(ds.hit.writes) == len(records)
    assert len(ds.annotation.writes) == len(annotations)


def test_reconciliation_finds_aim_blocks_after_all_linked_annotations_are_removed(monkeypatch):
    from howler.cronjobs import annotation_reconciliation

    ds = FakeDatastore()
    hit = _hit("before")
    annotation = _annotation(weight=4)
    calculated_aim = aim_service.calculate_aim(
        [annotation], hit.as_primitives(hidden_fields=True), matching_analytics={}
    )
    assert calculated_aim is not None
    hit.howler.aim = {**calculated_aim, "calculated": "2026-01-01T00:00:00Z"}
    ds.hit.save("hit-1", hit)
    ds.annotation.stream_search = MagicMock(return_value=iter([]))
    _stub_annotation_search(ds)
    ds.hit.stream_search = MagicMock(return_value=iter([hit.as_primitives(hidden_fields=True)]))
    hit_multiget = MagicMock(wraps=ds.hit.multiget)
    ds.hit.multiget = hit_multiget
    enqueue = MagicMock()
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: ds)
    monkeypatch.setattr(annotation_reconciliation, "enqueue_targets", enqueue)

    annotation_reconciliation.execute()

    enqueue.assert_called_once_with([{"type": "hit", "id": "hit-1"}])
    assert [call.args[0] for call in hit_multiget.call_args_list] == [["hit-1"]]
    assert len(ds.hit.writes) == 1


def test_reconciliation_sends_bounded_stream_batches_to_the_mismatch_check(monkeypatch):
    from howler.cronjobs import annotation_reconciliation

    ds = FakeDatastore()
    rows = [{"link": {"type": "hit", "id": f"hit-{index}"}, "value": "before", "stale": False} for index in range(3)]
    stream_search = MagicMock(return_value=iter(rows))
    ds.annotation.stream_search = stream_search
    ds.hit.stream_search = MagicMock(return_value=iter([]))
    ds.event.stream_search = MagicMock(return_value=iter([]))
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
