from types import SimpleNamespace

from build_scripts import generate_classes


def test_generate_api_config_types_supports_empty_lookup_lists(tmp_path, monkeypatch):
    response = {
        "api_response": {
            "indexes": {"hit": {"timestamp": {"type": "date", "values": []}}},
            "lookups": {"icons": []},
            "configuration": {
                "mapping": {},
                "features": {"clue": False},
                "clue": {"status_checks": []},
                "ui": {"apps": []},
            },
            "c12nDef": {},
        }
    }
    monkeypatch.setattr(generate_classes, "TS_GENERATED_PATH", tmp_path)
    monkeypatch.setattr(
        generate_classes.requests,
        "get",
        lambda *_args, **_kwargs: SimpleNamespace(json=lambda: response),
    )

    generate_classes.generate_api_config_types()

    generated = (tmp_path / "ApiType.d.ts").read_text(encoding="utf-8")
    assert "icons: string[];" in generated
    assert "values: string[];" in generated
    assert "mapping: { [index: string]: string };" in generated
    assert "[feature: string]: boolean;" in generated
    assert (
        "apps: { alt: string; name: string; img_d: string; img_l: string; route: string; classification: string }[];"
        in generated
    )
    assert "status_checks: string[]" in generated
    assert "status_checks: []" not in generated
    assert ": []" not in generated
    assert "export interface APIC12Ndef extends ClassificationDefinition {}" in generated


def test_generate_structure_recognizes_seeded_compound_list_shape(monkeypatch):
    config_response = {
        "api_response": {
            "indexes": {
                "analytic": {
                    "log.timestamp": {"list": True, "type": "date"},
                    "log.user": {"list": True, "type": "keyword"},
                }
            }
        }
    }
    search_response = {
        "api_response": {
            "items": [
                {
                    "analytic_id": "analytic-001",
                    "log": [{"timestamp": "2026-01-01T00:00:00Z", "user": "analyst"}],
                }
            ]
        }
    }

    def fake_get(url, **_kwargs):
        return SimpleNamespace(
            status_code=200,
            json=lambda: config_response if url.endswith("configs") else search_response,
        )

    monkeypatch.setattr(generate_classes.requests, "get", fake_get)

    structure = generate_classes.generate_structure()

    assert structure["analytic"]["log"]["__list"] is True
    assert structure["analytic"]["log"]["timestamp"]["__ts_field_type"] == "string"
    assert structure["analytic"]["log"]["user"]["__ts_field_type"] == "string"


def test_compound_list_path_inference_ignores_nested_list_wrappers():
    index_data = {
        "clue.types.field": {"list": True},
        "clue.types.type": {"list": True},
        "assemblyline.antivirus.type": {"list": True},
        "assemblyline.antivirus.value": {"list": True},
        "assemblyline.attribution.type": {"list": True},
        "assemblyline.attribution.value": {"list": True},
        "user.dashboard.entry_id": {"list": True},
        "user.dashboard.type": {"list": True},
        "user.dashboard.config": {"list": True},
    }

    assert generate_classes._compound_list_paths(index_data) == {
        "clue.types",
        "assemblyline.antivirus",
        "assemblyline.attribution",
        "user.dashboard",
    }


def test_hit_event_howler_merge_preserves_optional_clue_for_shared_records():
    structure = {
        "hit": {
            "howler": {"id": {"__ts_field_type": "string", "__required": True}, "__required": True},
            "clue": {"types": {"__class_name": "Type", "__required": True}, "__required": False},
        },
        "event": {"howler": {"id": {"__ts_field_type": "string", "__required": True}, "__required": True}},
    }

    generate_classes._merge_hit_and_event_howler(structure)

    assert structure["event"]["clue"]["__required"] is False
