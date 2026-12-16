import os
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from howler.common.exceptions import HowlerImportError
from howler.config_models import Config, System
from howler.plugins.config import BasePluginConfig

yml_config_good = Path(__file__).parent / "config.yml"
yml_config_good_mapping = Path(__file__).parent / "mappings.yml"
yml_config_bad = Path(__file__).parent / "config-broken.yml"
yml_config_bad_mapping = Path(__file__).parent / "config-broken-mappings.yml"


def test_builtin_config():
    from howler.config import config

    assert config.auth


def test_builtin_config_mapping():
    from howler.config import config

    assert isinstance(config.mapping, dict)


def test_encryption_key_requires_32_bytes():
    secret_key = "0123456789abcdef0123456789abcdef"

    assert System(encryption_key=secret_key).encryption_key == secret_key
    with pytest.raises(ValidationError, match="exactly 32 bytes"):
        System(encryption_key="too-short")


def test_custom_config():
    with yml_config_good.open() as _yaml:
        _conf = yaml.safe_load(_yaml)

    config = Config.model_validate(_conf)

    assert config.auth.oauth.enabled


def test_custom_config_mapping():
    with yml_config_good_mapping.open() as _yaml:
        _conf = yaml.safe_load(_yaml)

    config = Config.model_validate(_conf)

    assert config.mapping


def test_custom_bad_config():
    with pytest.raises(ValidationError) as err:
        with yml_config_bad.open() as _yaml:
            _conf = yaml.safe_load(_yaml)

        Config.model_validate(_conf)

    assert "random-key" in str(err)


def test_custom_bad_config_mapping():
    with pytest.raises(ValidationError) as err:
        with yml_config_bad_mapping.open() as _yaml:
            _conf = yaml.safe_load(_yaml)

        Config.model_validate(_conf)

    assert "random-key" in str(err)


_FAKE_PLUGIN = "_howler_test_nonexistent_plugin_"


@pytest.mark.parametrize(
    ("target", "value", "expected_path"),
    [
        ("hit", True, f"{_FAKE_PLUGIN}.models.hit:declare_hit_extension"),
        ("clue", True, f"{_FAKE_PLUGIN}.models.clue:declare_clue_extension"),
        ("hit", f"{_FAKE_PLUGIN}.custom.path:custom_declare", f"{_FAKE_PLUGIN}.custom.path:custom_declare"),
    ],
)
def test_extension_manifest_defers_import_until_use(target, value, expected_path):
    manifest = {"name": _FAKE_PLUGIN, "modules": {"models": {"declare_extensions": {target: value}}}}

    reference = BasePluginConfig.model_validate(manifest).modules.models.declare_extensions[target]

    assert reference.path == expected_path and not reference.resolved
    with pytest.raises(HowlerImportError, match=f"Plugin {_FAKE_PLUGIN} could not import '{expected_path}'"):
        reference.resolve()


def test_plugin_references_are_validated_and_cached():
    with pytest.raises(ValidationError, match="Invalid plugin reference"):
        BasePluginConfig.model_validate({"name": _FAKE_PLUGIN, "modules": {"routes": ["not a/path"]}})

    config = BasePluginConfig.model_validate(
        {
            "name": _FAKE_PLUGIN,
            "modules": {
                "token_functions": {"clue": "os.path:join", "unused": f"{_FAKE_PLUGIN}.token:never_imported"},
                "operations": ["os.path"],
            },
        }
    )
    assert config.model_dump()["modules"]["token_functions"]["clue"] == "os.path:join"
    assert not config.modules.token_functions.references["clue"].resolved
    assert config.modules.token_functions["clue"] is os.path.join
    assert config.modules.token_functions.get("clue") is os.path.join
    assert not config.modules.token_functions.references["unused"].resolved
    assert config.modules.operations[0] is os.path and list(config.modules.operations) == [os.path]


def test_broken_reference_is_imported_and_logged_once(monkeypatch, caplog):
    from howler.plugins import config as plugin_config

    attempts = []
    real_import_path = plugin_config._import_path

    def counting_import_path(path):
        attempts.append(path)
        return real_import_path(path)

    monkeypatch.setattr(plugin_config, "_import_path", counting_import_path)
    plugin = BasePluginConfig.model_validate(
        {
            "name": _FAKE_PLUGIN,
            "modules": {
                "token_functions": {"clue": f"{_FAKE_PLUGIN}.token:get_token"},
                "routes": [f"{_FAKE_PLUGIN}.routes:missing"],
            },
        }
    )
    refs = (plugin.modules.token_functions.references["clue"], plugin.modules.routes.references[0])

    with caplog.at_level("ERROR"):
        for _ in range(3):
            assert plugin.modules.token_functions.get("clue") is None and list(plugin.modules.routes) == []

    assert attempts == [ref.path for ref in refs]
    for ref in refs:
        assert ref.failed and not ref.resolved
        logged = [record for record in caplog.records if ref.path in record.getMessage()]
        assert len(logged) == 1 and _FAKE_PLUGIN in logged[0].getMessage() and logged[0].exc_info

    with pytest.raises(HowlerImportError) as first:
        _ = plugin.modules.token_functions["clue"]
    with pytest.raises(HowlerImportError) as second:
        _ = plugin.modules.token_functions["clue"]
    assert first.value is second.value and isinstance(first.value.__cause__, ModuleNotFoundError)
    assert attempts == [ref.path for ref in refs]


def test_only_missing_modules_and_attributes_count_as_unimportable(tmp_path, monkeypatch):
    (tmp_path / "_howler_test_raising_module_.py").write_text("raise AttributeError('raised while executing')\n")
    monkeypatch.syspath_prepend(str(tmp_path))

    def reference(path):
        config = BasePluginConfig.model_validate({"name": _FAKE_PLUGIN, "modules": {"token_functions": {"x": path}}})
        return config.modules.token_functions.references["x"]

    with pytest.raises(HowlerImportError, match="has no attribute 'not_a_function'"):
        reference("os.path:not_a_function").resolve()

    executing = reference("_howler_test_raising_module_:get_token")
    with pytest.raises(AttributeError, match="raised while executing") as raised:
        executing.resolve()
    assert not isinstance(raised.value, HowlerImportError) and not executing.failed


@pytest.mark.parametrize("modules", [{"models": {"declare_extensions": {"hit": False}}}, {}])
def test_disabled_or_missing_extensions_have_empty_declaration_map(modules):
    config = BasePluginConfig.model_validate({"name": _FAKE_PLUGIN, "modules": modules})
    assert config.modules.models.declare_extensions == {}
