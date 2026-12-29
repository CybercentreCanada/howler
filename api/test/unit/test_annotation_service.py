from typing import Any
from unittest.mock import ANY, MagicMock

import pytest

from howler.common.exceptions import HowlerValueError, InvalidClassification, NotFoundException
from howler.config import CLASSIFICATION
from howler.datastore.collection import CREATE_TOKEN
from howler.datastore.exceptions import VersionConflictException
from howler.odm.models.annotation import Annotation
from howler.odm.models.user import User
from howler.services import (
    annotation_deletion_service,
    annotation_queue_service,
    annotation_service,
    user_service,
)
from howler.services.annotation_link_service import (
    capture_value,
    is_stale,
    normalize_link,
    validate_classification,
    validate_descriptor,
)


@pytest.mark.parametrize(
    ("target_type", "target_id", "field"),
    [("event", "Ab123", "threat.indicator.1.ip"), ("hit", "550e8400-e29b-41d4-a716-446655440000", "message")],
)
def test_link_string_and_structured_forms_round_trip(target_type, target_id, field):
    """Both input forms, including hyphenated UUID IDs, produce the same canonical link."""
    expected = {
        "type": target_type,
        "id": target_id,
        "field": field,
        "start": 0,
        "end": 7,
        "ref": f"${target_type}:{target_id}:{field}:0-7",
    }

    assert normalize_link(ref=expected["ref"]).as_primitives() == expected
    assert (
        normalize_link(structured={key: value for key, value in expected.items() if key != "ref"}).as_primitives()
        == expected
    )


@pytest.mark.parametrize("ref", ["$hit:X", "$event:X:source.ip", "$hit:X:items.00.name"])
def test_links_without_ranges_round_trip(ref):
    """Links without ranges round-trip through the structured form.

    Args:
        ref: A valid whole-record or whole-field link reference.
    """
    link = normalize_link(ref=ref).as_primitives()
    assert (
        normalize_link(structured={key: value for key, value in link.items() if key != "ref"}).as_primitives() == link
    )


def test_range_bounds_are_serialized_canonically():
    """Range bounds are normalized when deriving the reference."""
    assert normalize_link(ref="$hit:X:value:001-003").ref == "$hit:X:value:1-3"


def test_zero_range_start_is_kept_as_a_range():
    """A range starting at zero keeps its start and is not treated as absent."""
    link = normalize_link(ref="$hit:X:value:0-3")

    assert link.start == 0
    assert capture_value(link, {"value": "abc"}) == "abc"
    assert link.as_primitives()["start"] == 0


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({}, "link"),
        ({"ref": "$hit:Ab123", "structured": {"type": "hit", "id": "Ab123"}}, "link"),
        ({"ref": "$hit:Ab123::0-1"}, "link.field"),
        ({"ref": "hit:Ab123"}, "link"),
        ({"ref": "$HIT:Ab123"}, "link"),
        ({"ref": "$hit:Ab_123"}, "link.id"),
        ({"ref": "$hit:-Ab123"}, "link.id"),
        ({"ref": "$hit:Ab123-"}, "link.id"),
        ({"ref": "$hit:Ab--123"}, "link.id"),
        ({"ref": "$hit:Ab123:foo..bar"}, "link.field"),
        ({"structured": {"type": "event", "id": "Ab123", "start": 0, "end": 1}}, "link.field"),
        ({"structured": {"type": "hit", "id": "Ab123", "field": "foo", "start": 0}}, "link.end"),
        ({"structured": {"type": "hit", "id": "Ab123", "field": "foo", "start": True, "end": 1}}, "link.start"),
        ({"structured": {"type": "hit", "id": "Ab123", "ref": "$hit:Ab123"}}, "link"),
        ({"ref": "$hit:Ab123:foo:1-1"}, "link.range"),
        ({"ref": "$hit:Ab123:foo:2-1"}, "link.range"),
        ({"ref": "$hit:Ab123:foo:1-"}, "link.range"),
        ({"ref": "$hit:Ab123:foo:-1-3"}, "link.range"),
        ({"ref": "$hit:Ab123:foo:1-2-3"}, "link.range"),
        ({"ref": "$hit:Ab123:foo:1-²"}, "link.range"),
        ({"ref": f"$hit:Ab123:foo:{'0' * 10000}"}, "link.range"),
    ],
)
def test_invalid_links_report_the_relevant_field(kwargs, field):
    """Invalid links report the field responsible for the error.

    Args:
        kwargs: Link input passed to the normalizer.
        field: Expected field name on the validation error.
    """
    with pytest.raises(HowlerValueError) as error:
        normalize_link(**kwargs)
    assert error.value.message.startswith(field)


def test_capture_resolves_list_indexes_and_uses_unicode_code_points():
    """Capture resolves list elements and slices by Unicode code point."""
    link = normalize_link(ref="$event:Ab123:threat.indicator.1.ip:1-3")
    record = {"threat": {"indicator": [{"ip": "other"}, {"ip": "a😀éb"}]}}

    assert capture_value(link, record) == "😀é"


@pytest.mark.parametrize(
    ("ref", "record", "field"),
    [
        ("$hit:X:missing", {}, "link.field"),
        ("$hit:X:items.1", {"items": ["one"]}, "link.field"),
        ("$hit:X:items.key", {"items": ["one"]}, "link.field"),
        ("$hit:X:items.0", {"items": {"0": "one"}}, "link.field"),
        ("$hit:X:value:0-1", {"value": 10}, "link.range"),
        ("$hit:X:value:0-4", {"value": "abc"}, "link.range"),
    ],
)
def test_capture_reports_invalid_paths_and_ranges(ref, record, field):
    """Invalid target paths and ranges report the relevant field.

    Args:
        ref: Link reference to capture.
        record: Target record containing the values to resolve.
        field: Expected field name on the validation error.
    """
    with pytest.raises(HowlerValueError) as error:
        capture_value(normalize_link(ref=ref), record)
    assert error.value.message.startswith(field)


def test_staleness_detects_drift_and_clears_on_restoration():
    """Staleness follows changes to a ranged capture and clears when restored."""
    link = normalize_link(ref="$hit:X:items.0:1-3")
    captured = capture_value(link, {"items": ["a😀bc"]})

    assert not is_stale(link, captured, {"items": ["a😀bc"]})
    assert is_stale(link, captured, {"items": ["aXYc"]})
    assert is_stale(link, captured, {"items": ["a"]})
    assert is_stale(link, captured, {"items": []})
    assert is_stale(link, captured, {"items": [123]})
    assert not is_stale(link, captured, {"items": ["a😀bc"]})


def test_staleness_handles_whole_records_and_mutable_whole_fields():
    """Whole-record links stay fresh and whole-field captures detect mutations."""
    whole_record = normalize_link(ref="$event:X")
    assert capture_value(whole_record, {"foo": "bar"}) is None
    assert not is_stale(whole_record, None, {})

    link = normalize_link(ref="$event:X:foo")
    record: dict[str, Any] = {"foo": ["a", {"nested": 1}]}
    captured = capture_value(link, record)
    record["foo"][1]["nested"] = 2
    assert captured == '["a",{"nested":1}]'
    assert is_stale(link, captured, record)
    record["foo"][1]["nested"] = 1
    assert not is_stale(link, captured, record)


def test_staleness_detects_changes_to_serialized_list_values():
    """Staleness compares captured list values after serialization."""
    link = normalize_link(ref="$hit:X:value")
    captured = capture_value(link, {"value": [True]})
    assert is_stale(link, captured, {"value": [1]})


def test_whole_field_keyword_capture_uses_deterministic_json_for_non_strings():
    """Non-string field captures use deterministic JSON text."""
    link = normalize_link(ref="$hit:X:value")
    assert capture_value(link, {"value": {"b": True, "a": "😀"}}) == '{"a":"😀","b":true}'
    assert not is_stale(link, '{"a":"😀","b":true}', {"value": {"b": True, "a": "😀"}})
    assert capture_value(link, {"value": 1}) == "1"
    assert capture_value(link, {"value": "1"}) == "1"
    assert not is_stale(link, "1", {"value": 1})
    assert not is_stale(link, "1", {"value": "1"})


def test_mitre_descriptors_use_existing_lookup_shapes():
    """MITRE descriptors use tactic and technique lookups; other frameworks do not."""
    lookups = {
        "tactics": {"TA0001": {"key": "TA0001", "name": "Initial Access"}},
        "techniques": {"T1059.001": {"key": "T1059.001", "name": "PowerShell"}},
    }
    descriptor = {"framework": "mitre att&ck", "code": "T1059.001", "title": ""}

    assert validate_descriptor(descriptor, lookups=lookups) == {
        "framework": "MITRE ATT&CK",
        "code": "T1059.001",
        "title": "PowerShell",
    }
    assert descriptor["title"] == ""
    assert validate_descriptor({"framework": "MiTrE AtT&Ck", "code": "TA0001"}, lookups=lookups)["title"] == (
        "Initial Access"
    )
    assert (
        validate_descriptor({"framework": "MITRE ATT&CK", "code": "TA0001", "title": "Custom"}, lookups=lookups)[
            "title"
        ]
        == "Custom"
    )
    with pytest.raises(HowlerValueError) as error:
        validate_descriptor({"framework": "MITRE ATT&CK", "code": "T9999"}, lookups=lookups)
    assert error.value.message.startswith("descriptor.code")

    other = {"framework": "custom", "code": "not-in-mitre", "title": ""}
    assert validate_descriptor(other, lookups=lookups) == other

    with pytest.raises(HowlerValueError) as error:
        validate_descriptor({"framework": "MITRE ATT&CK", "code": "T1059.001", "code.extra": "bad"}, lookups=lookups)
    assert error.value.message.startswith("descriptor.code.extra")


def test_mitre_descriptors_load_configured_lookups_by_default(tmp_path, monkeypatch):
    """MITRE validation loads configured lookups when none are supplied.

    Args:
        tmp_path: Temporary directory holding a generated lookup file.
        monkeypatch: Fixture redirecting the configured loader to that directory.
    """
    from howler.common import loader

    (tmp_path / "techniques.yml").write_text("T1001:\n  name: Data Obfuscation\n  key: T1001\n")
    load = loader.get_lookups
    monkeypatch.setattr(loader, "get_lookups", lambda: load(str(tmp_path)))

    assert validate_descriptor({"framework": "mitre att&ck", "code": "T1001"})["title"] == "Data Obfuscation"


def _analyst(**extra):
    return User(
        {
            "uname": "analyst",
            "name": "Analyst",
            "type": ["user"],
            "classification": CLASSIFICATION.UNRESTRICTED,
            "password": "unused",
            **extra,
        }
    )


def _target(**extra):
    return {
        "classification": CLASSIFICATION.UNRESTRICTED,
        "timestamp": "2026-01-01T00:00:00Z",
        "howler": {"analytic": "Test", "detection": "Det"},
        **extra,
    }


def _create_ds(*target_reads, saves=("v1",)):
    ds = MagicMock()
    ds.annotation.ilm_config = None
    ds.annotation.save.side_effect = list(saves)
    ds.hit.get.side_effect = list(target_reads)
    return ds


@pytest.fixture
def emit_mock(monkeypatch):
    emit = MagicMock()
    monkeypatch.setattr(annotation_service.comms_service, "emit", emit)
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", MagicMock())
    return emit


@pytest.fixture
def enqueue_mock(monkeypatch):
    enqueue = MagicMock()
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", enqueue)
    return enqueue


WHOLE_HIT = {"link": "$hit:target1", "rationale": "A note", "source": {"method": "analyst"}}
FIELD_HIT = {**WHOLE_HIT, "link": "$hit:target1:message"}


def test_classification_rejects_disjoint_release_groups_as_field_error(monkeypatch):
    """InvalidClassification raised by max_classification is surfaced as a classification field error."""
    monkeypatch.setattr(CLASSIFICATION, "normalize_classification", lambda value: value)

    def _disjoint(_left, _right):
        raise InvalidClassification("Incompatible release groups")

    monkeypatch.setattr(CLASSIFICATION, "max_classification", _disjoint)

    with pytest.raises(HowlerValueError) as error:
        validate_classification("TLP:A//REL TO D2", "TLP:A//REL TO D1", _analyst())
    assert error.value.message == "classification: Incompatible release groups"


@pytest.mark.parametrize(
    ("verification", "error"), [(None, NotFoundException), (RuntimeError("es read failed"), RuntimeError)]
)
def test_create_annotation_rolls_back_when_target_verification_fails(emit_mock, verification, error):
    """Concurrent target deletion or failed target verification rolls back the annotation without emitting."""
    ds = _create_ds((_target(), "tv1"), verification)

    with pytest.raises(error):
        annotation_service.create_annotation(WHOLE_HIT, user=_analyst(), ds=ds)

    ds.annotation.delete.assert_called_once_with(ANY, refresh="wait_for", version="v1")
    emit_mock.assert_not_called()


def test_create_annotation_marks_concurrently_modified_target_stale_before_emit(monkeypatch, emit_mock):
    """Persist and emit the stale state when the target changes during creation."""
    created_at = "2026-01-01T00:00:00Z"
    stale_checked = "2026-01-01T00:00:01.000000Z"
    monkeypatch.setattr(annotation_service, "now_as_iso", MagicMock(side_effect=[created_at, stale_checked]))
    ds = _create_ds((_target(message="before"), "target-v1"), _target(message="after"), saves=("v1", "v2"))

    result, version = annotation_service.create_annotation(FIELD_HIT, user=_analyst(), ds=ds)

    assert result["stale"] is True
    assert result["stale_checked"] == stale_checked
    assert version == "v2"
    first_save, stale_save = ds.annotation.save.call_args_list
    assert first_save.args[0] == stale_save.args[0] == result["annotation_id"]
    assert first_save.kwargs["version"] == CREATE_TOKEN
    assert stale_save.kwargs["version"] == "v1"
    assert stale_save.args[1]["stale"] is True
    assert stale_save.args[1]["stale_checked"].isoformat().startswith(stale_checked[:19])
    emit_mock.assert_called_once_with("annotations", {"action": "created", "annotation": result, "version": "v2"})


def test_create_annotation_enqueues_its_target_once(emit_mock, enqueue_mock):
    ds = _create_ds((_target(message="before"), "target-v1"), _target(message="before"))

    annotation_service.create_annotation(FIELD_HIT, user=_analyst(), ds=ds)

    enqueue_mock.assert_called_once_with([{"type": "hit", "id": "target1"}])


def test_create_annotation_does_not_fail_when_queue_processing_raises(emit_mock, enqueue_mock):
    enqueue_mock.side_effect = RuntimeError("annotation worker down")
    ds = _create_ds((_target(message="before"), "target-v1"), _target(message="before"))

    result, version = annotation_service.create_annotation(FIELD_HIT, user=_analyst(), ds=ds)

    assert result["annotation_id"]
    assert version == "v1"
    ds.annotation.save.assert_called_once()
    emit_mock.assert_called_once()


@pytest.mark.parametrize("already_stale", [True, False])
def test_create_annotation_publishes_stale_state_after_a_concurrent_annotation_write(
    emit_mock, enqueue_mock, already_stale
):
    """A conflict on the stale-state save is resolved against the stored annotation."""
    ds = _create_ds(
        (_target(message="before"), "target-v1"),
        _target(message="after"),
        saves=("v1", VersionConflictException(), "v3"),
    )

    def stored_annotation(annotation_id, **_kwargs):
        created = ds.annotation.save.call_args_list[0].args[1].as_primitives()
        return Annotation({**created, "context": "concurrent edit", "stale": already_stale}), "v2"

    ds.annotation.get.side_effect = stored_annotation

    result, version = annotation_service.create_annotation(FIELD_HIT, user=_analyst(), ds=ds)

    assert result["stale"] is True
    assert result["context"] == "concurrent edit"
    assert version == ("v2" if already_stale else "v3")
    emit_mock.assert_called_once_with("annotations", {"action": "created", "annotation": result, "version": version})
    enqueue_mock.assert_called_once_with([{"type": "hit", "id": "target1"}])
    ds.annotation.delete.assert_not_called()


def test_create_annotation_is_rolled_back_when_its_stale_state_cannot_be_saved(emit_mock):
    """A failed create must not leave an annotation that the client was never told about."""
    ds = _create_ds(
        (_target(message="before"), "target-v1"), _target(message="after"), saves=("v1", RuntimeError("save failed"))
    )

    with pytest.raises(RuntimeError, match="save failed"):
        annotation_service.create_annotation(FIELD_HIT, user=_analyst(), ds=ds)

    annotation_id = ds.annotation.save.call_args_list[0].args[0]
    ds.annotation.delete.assert_called_once_with(annotation_id, refresh="wait_for", version="v1")
    emit_mock.assert_not_called()


def test_create_annotation_rejects_target_excluded_by_custom_access_control(emit_mock):
    """create_annotation returns NotFoundException when the target fails the caller's access_control filter."""
    ds = _create_ds((_target(howler={"analytic": "secret", "detection": "Det"}), "tv1"))
    ds.hit.name = "hit"
    ds.hit.exists.return_value = False

    user = _analyst(access_control="howler.analytic:allowed")
    with pytest.raises(NotFoundException, match="link.id: target does not exist"):
        annotation_service.create_annotation(WHOLE_HIT, user=user, ds=ds)

    ds.hit.exists.assert_called_once_with(
        "target1", access_control=user_service.resolve_user_access_control(user), version="tv1"
    )
    ds.annotation.save.assert_not_called()
    emit_mock.assert_not_called()


def test_get_annotation_hides_record_excluded_by_custom_access_control(monkeypatch):
    """get_annotation returns (None, None) when the annotation fails the caller's access_control filter."""
    ds = MagicMock()
    ds.annotation.name = "annotation"
    ds.annotation.get.return_value = (
        {"annotation_id": "ann-1", "classification": CLASSIFICATION.UNRESTRICTED, "link": {"type": "hit", "id": "t1"}},
        "v1",
    )
    ds.annotation.exists.return_value = False
    monkeypatch.setattr(annotation_service, "datastore", lambda: ds)

    user = _analyst(access_control="howler.analytic:allowed")
    result = annotation_service.get_annotation("ann-1", as_odm=True, version=True, user=user)

    assert result == (None, None)
    ds.annotation.exists.assert_called_once_with(
        "ann-1", access_control=user_service.resolve_user_access_control(user), version="v1"
    )
    ds.hit.get.assert_not_called()


def test_capture_deleted_annotations_checks_only_custom_filters_once_per_id_chunk():
    """Deleted event capture batches each custom filter and omits classification-derived filters."""
    ds = MagicMock()
    ds.annotation.ilm_config = None
    custom_reader = _analyst(uname="custom-reader", access_control="owner:analyst")
    default_reader = _analyst(uname="default-reader")
    ds.user.stream_search.return_value = iter([{"uname": custom_reader.uname}, {"uname": default_reader.uname}])
    ds.user.multiget.return_value = [custom_reader, default_reader]
    annotations = [
        (
            {
                "annotation_id": f"ann-{index:03d}",
                "link": {"type": "hit", "id": "hit-1", "ref": "$hit:hit-1"},
                "classification": CLASSIFICATION.UNRESTRICTED,
            },
            f"{index}---1",
        )
        for index in range(201)
    ]

    def search(_method, **kwargs):
        query_ids = kwargs["query"]["bool"]["filter"][0]["ids"]["values"]
        version = int(query_ids[0].removeprefix("ann-"))
        return {
            "timed_out": False,
            "_shards": {"failed": 0},
            "hits": {"hits": [{"_id": query_ids[0], "_seq_no": version, "_primary_term": 1}]},
        }

    ds.annotation.with_retries.side_effect = search

    captured = annotation_deletion_service.capture_deleted_annotations(annotations, ds=ds)

    assert len(captured) == 201
    custom_filter = user_service.resolve_custom_access_control(custom_reader)
    assert custom_filter is not None
    assert captured[0]["_authorized_filters"] == [custom_filter]
    assert captured[1]["_authorized_filters"] == []
    assert captured[200]["_authorized_filters"] == [custom_filter]
    annotation_batches = [call.kwargs["size"] for call in ds.annotation.with_retries.call_args_list]
    assert annotation_batches
    assert all(batch_size <= 200 for batch_size in annotation_batches)
    assert sum(annotation_batches) == len(annotations)
    assert all(
        call.kwargs["query"]["bool"]["filter"][1] == {"query_string": {"query": custom_filter}}
        for call in ds.annotation.with_retries.call_args_list
    )
    assert all(
        call.args[0] == "type:(user OR admin) AND is_active:true" for call in ds.user.stream_search.call_args_list
    )
    reader_batches = [call.args[0] for call in ds.user.multiget.call_args_list]
    assert all(len(batch) <= 200 for batch in reader_batches)
    assert {reader_id for batch in reader_batches for reader_id in batch} == {custom_reader.uname, default_reader.uname}


def test_capture_deleted_annotations_fails_closed_when_custom_filter_search_fails():
    """A failed custom-filter query does not authorize that reader for the deleted event."""
    ds = MagicMock()
    ds.annotation.ilm_config = None
    reader = _analyst(uname="custom-reader", access_control="owner:analyst")
    ds.user.stream_search.return_value = iter([{"uname": reader.uname}])
    ds.user.multiget.return_value = [reader]
    ds.annotation.with_retries.side_effect = RuntimeError("search unavailable")
    annotation = {
        "annotation_id": "ann-1",
        "link": {"type": "hit", "id": "hit-1", "ref": "$hit:hit-1"},
        "classification": CLASSIFICATION.UNRESTRICTED,
    }

    captured = annotation_deletion_service.capture_deleted_annotations([(annotation, "1---1")], ds=ds)

    assert captured[0]["_authorized_filters"] == []


def test_capture_deleted_annotations_skips_reader_lookups_for_empty_input():
    """No deleted annotations means no user-index scan or filter query."""
    ds = MagicMock()

    assert annotation_deletion_service.capture_deleted_annotations([], ds=ds) == []

    ds.user.stream_search.assert_not_called()
    ds.annotation.with_retries.assert_not_called()


def test_emit_deleted_annotations_only_emits_confirmed_ids_and_continues_after_emit_error(monkeypatch):
    """Emission skips unconfirmed removals and isolates socket publisher failures per annotation."""
    events = [
        {"action": "deleted", "annotation": {"annotation_id": "ann-1"}, "version": "v1"},
        {"action": "deleted", "annotation": {"annotation_id": "ann-2"}, "version": "v2"},
        {"action": "deleted", "annotation": {"annotation_id": "ann-3"}, "version": "v3"},
    ]
    emit = MagicMock(side_effect=[RuntimeError("publisher unavailable"), None])
    monkeypatch.setattr(annotation_service.comms_service, "emit", emit)

    annotation_deletion_service.emit_deleted_annotations(events, {"ann-1", "ann-2"})

    assert [call.args[1]["annotation"]["annotation_id"] for call in emit.call_args_list] == ["ann-1", "ann-2"]


def test_delete_target_annotations_emits_only_after_delete_and_confirmation(monkeypatch):
    """Target cleanup confirms absent annotation IDs before asking the shared emitter to publish them."""
    ds = MagicMock()
    annotation = {
        "annotation_id": "ann-1",
        "link": {"type": "hit", "id": "hit-1", "ref": "$hit:hit-1"},
        "classification": CLASSIFICATION.UNRESTRICTED,
    }
    ds.annotation.stream_search.return_value = iter([{"annotation_id": "ann-1"}])
    ds.annotation.multiget.return_value = [(annotation, "v1")]
    ds.annotation.existing_ids.return_value = set()
    order = []

    def capture(annotations, *, ds):
        assert list(annotations) == [(annotation, "v1")]
        order.append("capture")
        return [{"action": "deleted", "annotation": {"annotation_id": "ann-1"}, "version": "v1"}]

    def delete(_query, **_kwargs):
        order.append("delete")

    def emit(events, deleted_ids):
        assert deleted_ids == {"ann-1"}
        order.append("emit")

    monkeypatch.setattr(annotation_deletion_service, "capture_deleted_annotations", capture)
    monkeypatch.setattr(annotation_deletion_service, "emit_deleted_annotations", emit)
    ds.annotation.delete_by_search_object.side_effect = delete
    ds.annotation.existing_ids.side_effect = lambda _ids: order.append("confirm") or set()

    annotation_deletion_service.delete_target_annotations("hit", ["hit-1"], ds=ds)

    assert order == ["capture", "delete", "confirm", "emit"]


def test_delete_target_annotations_does_not_emit_for_annotations_still_present(monkeypatch):
    """The shared emitter receives only IDs absent after the target cleanup query."""
    ds = MagicMock()
    annotations = [
        {"annotation_id": annotation_id, "link": {"type": "hit", "id": "hit-1"}, "classification": "UNRESTRICTED"}
        for annotation_id in ("ann-1", "ann-2")
    ]
    ds.annotation.stream_search.return_value = iter([{"annotation_id": "ann-1"}, {"annotation_id": "ann-2"}])
    ds.annotation.multiget.return_value = [(annotation, "v1") for annotation in annotations]
    ds.annotation.existing_ids.return_value = {"ann-2"}
    events = [
        {"action": "deleted", "annotation": {"annotation_id": annotation_id}, "version": "v1"}
        for annotation_id in ("ann-1", "ann-2")
    ]
    emit = MagicMock()
    monkeypatch.setattr(annotation_deletion_service, "capture_deleted_annotations", lambda _annotations, *, ds: events)
    monkeypatch.setattr(annotation_service.comms_service, "emit", emit)

    annotation_deletion_service.delete_target_annotations("hit", ["hit-1"], ds=ds)

    emit.assert_called_once_with("annotations", events[0])
