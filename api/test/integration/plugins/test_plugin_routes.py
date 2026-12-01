import importlib
import logging
from pathlib import Path

import pytest
import werkzeug
from pydantic_settings import SettingsConfigDict

from howler.plugins.config import BasePluginConfig, PluginReference

# No clue why this is necessary
werkzeug.__version__ = "1.0.0"  # type: ignore


class HowlerTestPluginConfig(BasePluginConfig):
    model_config = SettingsConfigDict(
        yaml_file=Path(__file__).parent / "test-plugin.yml", yaml_file_encoding="utf-8", strict=True
    )


@pytest.fixture(autouse=True, scope="module")
def mock_plugin():
    from howler.plugins import PLUGINS

    conf = HowlerTestPluginConfig(name="test-plugin")

    PLUGINS["test-plugin"] = conf


def test_route_hook(caplog):
    with caplog.at_level(logging.INFO):
        app = importlib.import_module("howler.app")
        importlib.reload(app)

    assert "Enabling additional endpoint: /api/v1/test" not in caplog.text

    from howler.plugins import PLUGINS

    PLUGINS["test-plugin"].modules.routes.extend(  # type: ignore[union-attr]
        [
            PluginReference("test.utils.plugins.missing_route:missing_api", plugin="test-plugin"),
            PluginReference("test.utils.plugins.example_route:example_route", plugin="test-plugin"),
        ]
    )

    with caplog.at_level(logging.INFO):
        app = importlib.import_module("howler.app")
        importlib.reload(app)

    # A route that cannot be imported is logged and skipped; the plugin's other routes still load.
    skipped = [record for record in caplog.records if "test.utils.plugins.missing_route" in record.getMessage()]
    assert skipped and all("test-plugin" in record.getMessage() and record.exc_info for record in skipped)
    assert "Enabling additional endpoint: /api/v1/test" in caplog.text

    client = app.app.test_client()
    assert client.get("/api/v1/test/example").json["api_response"] == {"success": True}
