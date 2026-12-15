import logging
from pathlib import Path

import pytest
from pydantic_settings import SettingsConfigDict

from howler.models import declare_model_extensions, model_extensions
from howler.models.hit import BaseHit
from howler.plugins import get_plugins
from howler.plugins.config import BasePluginConfig, PluginReference


class HowlerTestPluginConfig(BasePluginConfig):
    model_config = SettingsConfigDict(
        yaml_file=Path(__file__).parent / "test-plugin.yml", yaml_file_encoding="utf-8", strict=True
    )


def generate(hit):
    "Add cccs-specific changes to hits on generation"
    return [], hit


@pytest.fixture(autouse=True, scope="module")
def mock_plugin():
    from howler.plugins import PLUGINS

    conf = HowlerTestPluginConfig(name="test-plugin")

    conf.modules.models.declare_extensions["hit"] = PluginReference.of(lambda: None, plugin="test-plugin")

    PLUGINS["test-plugin"] = conf
    yield
    PLUGINS.pop("test-plugin", None)


def test_typed_extension_declaration(caplog):
    with caplog.at_level(logging.INFO), model_extensions.isolated():
        declare_model_extensions(BaseHit, index="hit", plugins=get_plugins())

    assert "Declaring hit model extension with function from plugin test-plugin" in caplog.text
