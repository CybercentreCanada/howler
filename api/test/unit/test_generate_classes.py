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
    assert "export interface APIC12Ndef extends ClassificationDefinition {}" in generated
