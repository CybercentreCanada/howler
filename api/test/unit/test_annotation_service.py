from typing import Any

import pytest

from howler.common.exceptions import HowlerValueError
from howler.services.annotation_service import (
    capture_value,
    is_stale,
    normalize_link,
    validate_descriptor,
)


def test_link_string_and_structured_forms_round_trip():
    """Both input forms produce the same canonical link."""
    expected = {
        "type": "event",
        "id": "Ab123",
        "field": "threat.indicator.1.ip",
        "start": 0,
        "end": 7,
        "ref": "$event:Ab123:threat.indicator.1.ip:0-7",
    }

    assert normalize_link(ref=expected["ref"]) == expected
    assert normalize_link(structured={key: value for key, value in expected.items() if key != "ref"}) == expected


@pytest.mark.parametrize("ref", ["$hit:X", "$event:X:source.ip", "$hit:X:items.00.name"])
def test_links_without_ranges_round_trip(ref):
    """Links without ranges round-trip through the structured form.

    Args:
        ref: A valid whole-record or whole-field link reference.
    """
    link = normalize_link(ref=ref)
    assert normalize_link(structured={key: value for key, value in link.items() if key != "ref"}) == link


def test_hyphenated_uuid_links_round_trip():
    """Hyphenated UUID target IDs round-trip in both string and structured forms."""
    uuid_id = "550e8400-e29b-41d4-a716-446655440000"
    expected = {
        "type": "hit",
        "id": uuid_id,
        "field": "message",
        "start": 0,
        "end": 4,
        "ref": f"$hit:{uuid_id}:message:0-4",
    }

    assert normalize_link(ref=expected["ref"]) == expected
    assert normalize_link(structured={key: value for key, value in expected.items() if key != "ref"}) == expected


def test_range_bounds_are_serialized_canonically():
    """Range bounds are normalized when deriving the reference."""
    assert normalize_link(ref="$hit:X:value:001-003")["ref"] == "$hit:X:value:1-3"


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
