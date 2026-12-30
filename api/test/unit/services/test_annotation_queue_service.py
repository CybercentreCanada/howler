from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from howler.config import CLASSIFICATION
from howler.cronjobs import annotation_queue_worker, annotation_reconciliation
from howler.datastore.exceptions import SearchException, VersionConflictException
from howler.odm.aim import AIM_CALCULATED_FIELDS
from howler.odm.models.analytic import Analytic
from howler.odm.models.annotation import Annotation
from howler.odm.models.config import AimProfile, AimSettings
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services import aim_service, analytic_service, annotation_queue_service
from howler.services.aim_service import update_records_aim
from test.utils.fake_datastore import FakeDatastore

HIT_1 = {"type": "hit", "id": "hit-1"}
HIT_2 = {"type": "hit", "id": "hit-2"}
EVENT_1 = {"type": "event", "id": "event-1"}


def _hit(message: str = "before", target_id: str = "hit-1", analytic: str | None = None) -> Hit:
    hit: Hit = random_model_obj(Hit)
    hit.howler.id = target_id
    hit.howler.aim = None
    hit.message = message
    hit.classification = CLASSIFICATION.UNRESTRICTED
    if analytic:
        hit.howler.analytic = analytic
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
        "verdicts": verdicts or [],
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

    return Annotation(data)


def _analytic(name: str, thresholds: list[float]) -> Analytic:
    return Analytic({"analytic_id": str(uuid4()), "name": name, "aim_profile": {"score_thresholds": thresholds}})


def _primitives(*annotations: Annotation) -> list[dict[str, Any]]:
    return [annotation.as_primitives(hidden_fields=True) for annotation in annotations]


def _replace_aim(collection, _record_type, records):
    """Stand in for the scripted bulk update, which the fake datastore does not support."""
    for record_id, _record, _version, calculated_aim in records:
        record = collection.get(record_id, as_obj=False)
        record["howler"]["aim"] = calculated_aim and {**calculated_aim, "calculated": "2026-01-01T00:01:00Z"}
        collection.save(record_id, record)
    return [update.record_id for update in records], []


@pytest.fixture
def emit(monkeypatch):
    emit = MagicMock()
    monkeypatch.setattr(annotation_queue_service.comms_service, "emit", emit)
    return emit


@pytest.fixture
def ds(monkeypatch, emit):
    ds = FakeDatastore()
    for module in (annotation_queue_service, annotation_reconciliation):
        monkeypatch.setattr(module, "datastore", lambda: ds)
    monkeypatch.setattr(aim_service, "update_records_aim", _replace_aim)
    return ds


@pytest.fixture
def reconciled(monkeypatch, ds):
    """Capture the targets that reconciliation enqueues."""
    enqueue = MagicMock()
    monkeypatch.setattr(annotation_reconciliation, "enqueue_targets", enqueue)
    return enqueue


def _seed(ds, *annotations: Annotation, records: tuple[Hit | Event, ...] = ()) -> None:
    """Save records and annotations, and make annotation searches return every annotation."""
    for record in records:
        (ds.hit if isinstance(record, Hit) else ds.event).save(record.howler.id, record)
    for annotation in annotations:
        ds.annotation.save(annotation.annotation_id, annotation)

    documents = [{"_id": row["annotation_id"], "_source": row} for row in _primitives(*annotations)]
    ds.annotation.refresh_all = MagicMock()
    ds.annotation.scan_with_retry = MagicMock(side_effect=lambda *_args, **_kwargs: iter(documents))
    ds.annotation.stream_search = MagicMock(return_value=iter(_primitives(*annotations)))
    ds.annotation.name = "annotation-index"
    ds.analytic.stream_search = MagicMock(return_value=iter([]))
    for collection, name in ((ds.hit, "hit-index"), (ds.event, "event-index")):
        collection.name = name
        collection.scan_with_retry = MagicMock(return_value=iter([]))
        collection.stream_search = MagicMock(return_value=iter([]))


def _use_profile(monkeypatch, **fields) -> AimProfile:
    profile = AimProfile(**fields)
    monkeypatch.setattr(aim_service.config.system, "aim", AimSettings(default_profile=profile))
    return profile


def _stored_aim(ds, hit_id: str = "hit-1") -> dict[str, Any] | None:
    return ds.hit.get(hit_id, as_obj=False)["howler"].get("aim")


def _calculate_aim(ds, *annotation_fields: dict[str, Any]) -> dict[str, Any] | None:
    annotations = [
        _annotation(annotation_id=f"ann-{index}", **fields) for index, fields in enumerate(annotation_fields)
    ]
    _seed(ds, *annotations, records=(_hit(),))
    annotation_queue_service.process_targets([HIT_1])
    return _stored_aim(ds)


def _batches(multiget: MagicMock, limit: int = 200) -> set[str]:
    """Return every ID that was read, checking that each read was bounded."""
    batches = [call.args[0] for call in multiget.call_args_list]
    assert all(len(batch) <= limit for batch in batches)
    return {record_id for batch in batches for record_id in batch}


def test_target_updates_staleness_for_locked_annotations_and_restoration_clears_it(monkeypatch, ds, emit):
    changed_hit = _hit("after")
    changed_hit.classification = CLASSIFICATION.RESTRICTED
    _seed(ds, _annotation(), records=(changed_hit,))
    monkeypatch.setattr(annotation_queue_service, "now_as_iso", lambda: "2026-01-01T00:01:00Z")

    annotation_queue_service.process_targets([HIT_1])

    stale = ds.annotation.get("ann-1")
    assert stale.stale is True
    assert stale.stale_checked.isoformat().startswith("2026-01-01T00:01:00")
    assert stale.classification.value == CLASSIFICATION.UNRESTRICTED
    assert stale.snapshot.locked is True

    ds.hit.save("hit-1", _hit("before"))
    annotation_queue_service.process_targets([HIT_1])

    restored = ds.annotation.get("ann-1")
    assert restored.stale is False
    assert restored.snapshot.locked is True
    assert restored.classification.value == CLASSIFICATION.UNRESTRICTED
    assert [entry.user for entry in restored.log] == ["system", "system"]
    assert [call.args[1]["action"] for call in emit.call_args_list] == ["updated", "updated"]


def _vote(vote: str, voter: str, outdated: bool = False) -> dict[str, str | bool]:
    return {"vote": vote, "voter": voter, "outdated": outdated}


@pytest.mark.parametrize(
    ("annotation_fields", "expected"),
    [
        pytest.param(
            [{"weight": weight, "efficacy": 0.2} for weight in (31, 12, 3, -5, -8)],
            {"concern": 46, "assurance": -13, "efficacy": 0.2, "score": pytest.approx(6.6)},
            id="worked-score-example",
        ),
        pytest.param(
            [{"weight": 50}, {"weight": -30}], {"ambiguity": 30, "efficacy": 1.0}, id="worked-ambiguity-example"
        ),
        pytest.param(
            [
                {"weight": 12, "verdicts": [_vote("support", "a"), _vote("refute", "b"), _vote("refute", "c", True)]},
                {"weight": -6},
            ],
            {"concern": 8, "assurance": -6, "score": 2, "count": 2},
            id="only-current-verdicts-and-author-support-count",
        ),
        pytest.param(
            [{"weight": 25}, {"efficacy": 0.2}],
            {"efficacy": 0.2, "score": 5, "count": 1},
            id="efficacy-without-an-opinion-counts",
        ),
        pytest.param(
            [
                {"weight": 1, "efficacy": 0.2, "verdicts": [_vote("refute", "a")]},
                {"weight": 1, "efficacy": 0.8, "verdicts": [_vote("refute", "a"), _vote("refute", "b")]},
            ],
            {"efficacy": 0.2},
            id="efficacy-is-excluded-below-half-support",
        ),
    ],
)
def test_worker_calculates_aim(ds, annotation_fields, expected):
    aim = _calculate_aim(ds, *annotation_fields)

    assert {field: aim[field] for field in expected} == expected


def test_worker_does_not_create_aim_for_efficacy_only_annotations(ds):
    assert _calculate_aim(ds, {"efficacy": 0.2}) is None


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("latest", 0.8), ("min", 0.2), ("max", 0.8), ("product", 0.08)],
)
def test_worker_combines_eligible_efficacy_values_by_profile_mode(monkeypatch, ds, mode, expected):
    _use_profile(monkeypatch, efficacy=mode)

    aim = _calculate_aim(
        ds,
        *(
            {"weight": 1, "efficacy": value, "timestamp": f"2026-01-0{day}T00:00:00Z"}
            for day, value in enumerate((0.2, 0.5, 0.8), start=1)
        ),
    )

    assert aim["efficacy"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("weights", "expected"),
    [
        *(
            ([score], {"score_tier": tier, "tier": tier})
            for score, tier in [(-1, 0), (9, 0), (10, 1), (20, 2), (30, 3), (40, 4), (50, 5)]
        ),
        *(
            ([value, -value], {"ambiguity": value, "ambiguity_tier": tier})
            for value, tier in [(5, 1), (15, 2), (25, 3), (35, 4), (45, 5)]
        ),
        # The higher of the score and ambiguity tiers wins.
        (
            [35, -25],
            {"score": 10, "score_tier": 1, "ambiguity": 25, "ambiguity_tier": 3, "calculated_tier": 3, "tier": 3},
        ),
    ],
)
def test_worker_maps_threshold_boundaries_to_tiers(monkeypatch, ds, weights, expected):
    _use_profile(monkeypatch, score_thresholds=[10, 20, 30, 40, 50], ambiguity_thresholds=[5, 15, 25, 35, 45])

    aim = _calculate_aim(ds, *({"weight": weight} for weight in weights))

    assert {field: aim[field] for field in expected} == expected


def test_worker_loads_matching_analytic_profiles_once_for_a_hit_batch(monkeypatch, ds):
    _seed(
        ds,
        _annotation(target_id="hit-1", annotation_id="ann-1", weight=4),
        _annotation(target_id="hit-2", annotation_id="ann-2", weight=4),
        records=(_hit(analytic="BATCH PROFILE"), _hit(target_id="hit-2", analytic="batch profile")),
    )
    matching = MagicMock(return_value={"batch profile": [_analytic("batch profile", [1, 2, 3, 4, 5])]})
    monkeypatch.setattr(aim_service, "matching_analytics_by_name", matching)

    annotation_queue_service.process_targets([HIT_1, HIT_2])

    assert matching.call_count == 1
    assert [record["howler"]["analytic"] for record in matching.call_args.args[0]] == ["BATCH PROFILE", "batch profile"]
    assert [_stored_aim(ds, hit_id)["score_tier"] for hit_id in ("hit-1", "hit-2")] == [4, 4]
    resolved = aim_service.resolve_effective_profile(
        {"howler": {"analytic": "BATCH PROFILE"}}, matching_analytics=matching.return_value
    )
    default_profile = aim_service.config.system.aim.default_profile
    assert resolved == default_profile.model_copy(update={"score_thresholds": [1, 2, 3, 4, 5]})


def test_worker_applies_profiles_for_more_than_the_default_search_page(ds):
    hits = [_hit(target_id=f"hit-{index}", analytic=f"analytic{index}") for index in range(30)]
    annotations = [_annotation(target_id=hit.howler.id, annotation_id=f"ann-{hit.howler.id}", weight=4) for hit in hits]
    _seed(ds, *annotations, records=tuple(hits))
    ds.analytic.stream_search.return_value = iter([_analytic(hit.howler.analytic, [1, 2, 3, 4, 5]) for hit in hits])

    failed = annotation_queue_service.process_targets([{"type": "hit", "id": hit.howler.id} for hit in hits])

    assert failed == []
    assert ds.analytic.stream_search.call_count == 1
    assert '"analytic29"' in ds.analytic.stream_search.call_args.args[0]
    assert all(_stored_aim(ds, hit.howler.id)["score_tier"] == 4 for hit in hits)


def test_events_always_use_the_default_profile_even_with_a_matching_analytic():
    profile = aim_service.resolve_effective_profile(
        {"howler": {"analytic": "EVENT PROFILE"}},
        record_type="event",
        matching_analytics={"event profile": [_analytic("event profile", [1, 2, 3, 4, 5])]},
    )

    assert profile == aim_service.config.system.aim.default_profile


def test_hit_profile_matching_prefers_exact_case_when_analytics_differ_only_by_case(monkeypatch):
    thresholds = {"PowerShell": [10, 20, 30, 40, 50], "powershell": [1, 2, 3, 4, 5]}
    analytics = [_analytic(name, values) for name, values in thresholds.items()]
    monkeypatch.setattr(analytic_service, "get_matching_analytics", MagicMock(return_value=analytics))
    records = [{"howler": {"analytic": name}} for name in thresholds]

    matched = aim_service.matching_analytics_by_name(records)

    for record, expected in zip(records, thresholds.values()):
        profile = aim_service.resolve_effective_profile(record, matching_analytics=matched)
        assert profile.score_thresholds == expected


def test_worker_falls_back_to_default_for_an_invalid_stored_analytic_profile(monkeypatch, ds):
    _seed(ds, _annotation(weight=4), records=(_hit(analytic="invalid profile"),))
    ds.analytic.stream_search.return_value = iter([_analytic("invalid profile", [1, 2, 3, 4])])
    default_profile = _use_profile(monkeypatch, score_thresholds=[2, 4, 6, 8, 10])

    assert annotation_queue_service.process_targets([HIT_1]) == []

    aim = _stored_aim(ds)
    assert aim["score_tier"] == 2
    assert aim["profile_hash"] == aim_service.profile_hash(default_profile)


def _store_calculated_aim(hit: Hit, *annotations: Annotation, matching_analytics=None, **overrides) -> dict[str, Any]:
    """Give a hit the AIM block that the worker would calculate from its annotations."""
    calculated_aim = aim_service.calculate_aim(
        annotations, hit.as_primitives(hidden_fields=True), matching_analytics=matching_analytics or {}
    )
    assert calculated_aim is not None
    hit.howler.aim = {**calculated_aim, "calculated": "2026-01-01T00:00:00Z", **overrides}
    return calculated_aim


def test_worker_retries_failed_analytic_lookup_without_changing_aim_and_still_refreshes_staleness(ds):
    hit = _hit("changed", analytic="target profile")
    annotation = _annotation(weight=4)
    analytics = {"target profile": [_analytic("target profile", [1, 2, 3, 4, 5])]}
    calculated_aim = _store_calculated_aim(hit, annotation, matching_analytics=analytics)
    _seed(ds, annotation, records=(hit,))
    ds.analytic.stream_search.side_effect = SearchException("analytic index unavailable")

    assert annotation_queue_service.process_targets([HIT_1]) == [HIT_1]

    aim = _stored_aim(ds)
    assert aim["profile_hash"] == calculated_aim["profile_hash"]
    assert aim["score_tier"] == 4
    assert ds.annotation.get("ann-1").stale is True


def test_reconciliation_retries_hits_when_analytic_lookup_fails_and_checks_staleness(ds):
    current_hit = _hit(target_id="hit-2", analytic="current analytic")
    annotations = [
        _annotation(annotation_id="ann-stale", weight=4),
        _annotation(target_id="hit-2", annotation_id="ann-current", weight=4),
        _annotation("event", "event-1", "ann-event", weight=4),
    ]
    _store_calculated_aim(current_hit, annotations[1])
    _seed(ds, *annotations, records=(_hit("changed", analytic="stale analytic"), current_hit, _event("changed")))
    ds.analytic.stream_search.side_effect = SearchException("analytic index unavailable")

    targets = annotation_queue_service.targets_with_stale_mismatches(ds, _primitives(*annotations))

    assert targets == [HIT_1, HIT_2, EVENT_1]


def test_aim_update_skips_when_only_the_calculated_timestamp_would_change(ds):
    aim = _calculate_aim(ds, {"weight": 4}, {"weight": -1})
    record, original_version = ds.hit.get("hit-1", as_obj=False, version=True)
    calculated_aim = {field: aim[field] for field in AIM_CALCULATED_FIELDS}

    result = update_records_aim(
        ds.hit, "hit", [aim_service.AimUpdate("hit-1", record, original_version, calculated_aim)]
    )

    assert result == ([], [])
    assert ds.hit.get("hit-1", version=True)[1] == original_version


def test_override_only_aim_block_is_current_when_no_annotation_counts():
    aim = {"tier_override": 6, "tier_override_reason": "human override", "tier": 6}

    assert aim_service.aim_matches_calculation({"howler": {"aim": aim}}, None)


@pytest.mark.parametrize("model", [Hit, Event])
def test_howler_score_is_deprecated_in_hit_and_event_models(model):
    score = model.flat_fields()["howler.score"]

    assert score.deprecated is True
    assert score.deprecated_description == "Use howler.aim.score instead."


def test_unchanged_annotation_keeps_its_version(ds):
    _seed(ds, _annotation(), records=(_hit(),))

    annotation_queue_service.process_targets([HIT_1])

    assert len(ds.annotation.writes) == 1  # only the initial save


def test_event_updates_recheck_event_annotations(ds):
    _seed(ds, _annotation("event", "event-1"), records=(_event("after"),))

    annotation_queue_service.process_targets([EVENT_1])

    assert ds.annotation.get("ann-1").stale is True


def test_duplicate_targets_in_a_batch_only_save_each_annotation_once(ds):
    _seed(ds, _annotation(), records=(_hit("after"),))

    annotation_queue_service.process_targets([HIT_1, HIT_1])

    assert len(ds.annotation.writes) == 2  # initial save and one write for the deduplicated target


def test_target_batches_search_with_chunked_terms_and_multiget_only_annotated_targets(monkeypatch, ds):
    _seed(
        ds,
        _annotation(target_id="hit-1", annotation_id="ann-1"),
        _annotation(target_id="hit-4", annotation_id="ann-4"),
        records=(_hit("after"), _hit("after", target_id="hit-4")),
    )
    ds.hit.multiget = MagicMock(wraps=ds.hit.multiget)
    ds.annotation.multiget = MagicMock(wraps=ds.annotation.multiget)
    monkeypatch.setattr(annotation_queue_service, "TARGET_BATCH_SIZE", 2)

    annotation_queue_service.process_targets([{"type": "hit", "id": f"hit-{index}"} for index in range(1, 6)])

    assert ds.annotation.refresh_all.call_count == 1
    filters = [call.kwargs["query"]["bool"]["filter"] for call in ds.annotation.scan_with_retry.call_args_list]
    assert filters == [
        [{"term": {"link.type": "hit"}}, {"terms": {"link.id": target_ids}}]
        for target_ids in (["hit-1", "hit-2"], ["hit-3", "hit-4"], ["hit-5"])
    ]
    assert _batches(ds.hit.multiget, limit=2) == {"hit-1", "hit-4"}
    assert _batches(ds.annotation.multiget) == {"ann-1", "ann-4"}
    assert ds.annotation.get("ann-1").stale is True
    assert ds.annotation.get("ann-4").stale is True


def test_target_processing_isolates_failures_and_returns_only_the_failed_target(ds):
    _seed(
        ds,
        _annotation(target_id="hit-1", annotation_id="ann-1"),
        _annotation(target_id="hit-2", annotation_id="ann-2"),
        records=(_hit("after"), _hit("after", target_id="hit-2")),
    )
    save = ds.annotation.save

    def fail_first_save(key, *args, **kwargs):
        if key == "ann-1":
            raise RuntimeError("annotation write failed")
        return save(key, *args, **kwargs)

    ds.annotation.save = fail_first_save

    assert annotation_queue_service.process_targets([HIT_1, HIT_2]) == [HIT_1]
    assert ds.annotation.get("ann-1").stale is False
    assert ds.annotation.get("ann-2").stale is True


def test_target_deduplication_preserves_the_highest_retry_count(ds):
    ds.annotation.refresh_all = MagicMock(side_effect=RuntimeError("index unavailable"))
    retried = {**HIT_1, "attempts": 2}

    assert annotation_queue_service.process_targets([retried, HIT_1]) == [retried]


def test_staleness_update_retries_a_version_conflict_without_losing_concurrent_edits(ds):
    _seed(ds, _annotation(), records=(_hit("after"),))
    save = ds.annotation.save

    def conflict_once(key, *_args, version=None, **_kwargs):
        ds.annotation.save = save
        concurrent_edit = ds.annotation.get(key)
        concurrent_edit.rationale = "Concurrent change"
        save(key, concurrent_edit, version=version)
        raise VersionConflictException("another writer saved first")

    ds.annotation.save = conflict_once

    annotation_queue_service.process_targets([HIT_1])

    updated = ds.annotation.get("ann-1")
    assert updated.stale is True
    assert updated.rationale == "Concurrent change"


def test_enqueue_targets_pushes_distinct_targets_to_the_enabled_queue(monkeypatch):
    queue = MagicMock()
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", True)
    monkeypatch.setattr(annotation_queue_service, "get_annotation_queue", lambda: queue)

    annotation_queue_service.enqueue_targets([EVENT_1, EVENT_1])

    queue.push.assert_called_once_with(EVENT_1)


def test_disabled_queue_processes_staleness_before_returning(monkeypatch, ds):
    _seed(ds, _annotation(), records=(_hit("after"),))
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", False)

    annotation_queue_service.enqueue_targets([HIT_1])

    assert ds.annotation.get("ann-1").stale is True


def test_reconciliation_enqueues_only_targets_with_stale_mismatches(ds, reconciled):
    _seed(
        ds,
        _annotation(target_id="hit-1", annotation_id="ann-1"),
        _annotation(target_id="hit-2", annotation_id="ann-2"),
        records=(_hit("changed"), _hit(target_id="hit-2")),
    )
    ds.hit.multiget = MagicMock(wraps=ds.hit.multiget)

    annotation_reconciliation.execute()

    reconciled.assert_called_once_with([HIT_1])
    assert _batches(ds.hit.multiget) == {"hit-1", "hit-2"}
    streamed_fields = ds.annotation.stream_search.call_args.kwargs["fl"].split(",")
    assert {"link.field", "link.start", "link.end", "value", "stale"}.issubset(streamed_fields)


def test_reconciliation_enqueues_profile_hash_mismatches(monkeypatch, ds, reconciled):
    hit, annotation = _hit(), _annotation(weight=1)
    _store_calculated_aim(hit, annotation)
    _seed(ds, annotation, records=(hit,))
    _use_profile(monkeypatch, score_thresholds=[14, 25, 41, 58, 82])

    annotation_reconciliation.execute()

    reconciled.assert_called_once_with([HIT_1])


def test_reconciliation_finds_missing_and_outdated_aim_with_batched_reads(ds):
    annotations = [
        _annotation(target_id="hit-1", annotation_id="ann-1", weight=4),
        _annotation(target_id="hit-2", annotation_id="ann-2", weight=4),
        _annotation(target_id="hit-2", annotation_id="ann-2-assurance", weight=-1),
        _annotation(target_id="hit-3", annotation_id="ann-3", weight=4),
    ]
    missing, current, outdated = (_hit(target_id=f"hit-{index}") for index in range(1, 4))
    _store_calculated_aim(current, *annotations[1:3])
    _store_calculated_aim(outdated, annotations[3], score=104)
    _seed(ds, *annotations, records=(missing, current, outdated))
    ds.hit.multiget = MagicMock(wraps=ds.hit.multiget)
    ds.annotation.multiget = MagicMock(wraps=ds.annotation.multiget)

    targets = annotation_queue_service.targets_with_stale_mismatches(ds, _primitives(*annotations))

    assert targets == [HIT_1, {"type": "hit", "id": "hit-3"}]
    assert _batches(ds.hit.multiget) == {"hit-1", "hit-2", "hit-3"}
    assert _batches(ds.annotation.multiget) == {annotation.annotation_id for annotation in annotations}
    assert (len(ds.hit.writes), len(ds.annotation.writes)) == (3, 4)  # only the initial saves


def test_reconciliation_finds_aim_blocks_after_all_linked_annotations_are_removed(ds, reconciled):
    hit = _hit()
    _store_calculated_aim(hit, _annotation(weight=4))
    _seed(ds, records=(hit,))
    ds.hit.stream_search.return_value = iter([hit.as_primitives(hidden_fields=True)])
    ds.hit.multiget = MagicMock(wraps=ds.hit.multiget)

    annotation_reconciliation.execute()

    reconciled.assert_called_once_with([HIT_1])
    assert _batches(ds.hit.multiget) == {"hit-1"}
    assert len(ds.hit.writes) == 1


def test_reconciliation_sends_bounded_stream_batches_to_the_mismatch_check(monkeypatch, ds, reconciled):
    _seed(ds, *(_annotation(annotation_id=f"ann-{index}") for index in range(3)))
    observed_batch_sizes = []
    check_batch = MagicMock(side_effect=lambda _ds, batch: observed_batch_sizes.append(len(batch)))
    monkeypatch.setattr(annotation_reconciliation, "RECONCILIATION_BATCH_SIZE", 2)
    monkeypatch.setattr(annotation_reconciliation, "targets_with_stale_mismatches", check_batch)

    annotation_reconciliation.execute()

    assert observed_batch_sizes == [2, 1]


@pytest.mark.parametrize(
    ("targets", "failed", "requeued"),
    [
        ([HIT_1, EVENT_1], [], []),
        ([HIT_1, EVENT_1], [HIT_1], [{**HIT_1, "attempts": 1}]),
        ([{**HIT_1, "attempts": 2}], [{**HIT_1, "attempts": 2}], []),
    ],
    ids=["full-batch-succeeds", "only-failed-targets-are-requeued", "dropped-after-bounded-attempts"],
)
def test_queue_worker_flushes_a_full_batch_and_retries_failures(monkeypatch, caplog, targets, failed, requeued):
    queue = MagicMock()
    queue.pop.side_effect = [*targets, KeyboardInterrupt]
    process = MagicMock(return_value=failed)
    monkeypatch.setattr(annotation_queue_worker.config.system.annotation_queue, "enabled", True)
    monkeypatch.setattr(annotation_queue_worker, "BATCH_SIZE", len(targets))
    monkeypatch.setattr(annotation_queue_worker, "get_annotation_queue", lambda: queue)
    monkeypatch.setattr(annotation_queue_worker, "process_targets", process)

    with pytest.raises(KeyboardInterrupt):
        annotation_queue_worker.run_worker()

    process.assert_called_once_with(targets)
    assert [call.args[0] for call in queue.push.call_args_list] == requeued
    assert ("dropping target" in caplog.text.casefold()) is (len(failed) > len(requeued))
