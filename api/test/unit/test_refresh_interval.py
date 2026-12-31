from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest
import yaml

from howler.config_models import Config, Datastore
from howler.datastore.collection import ESCollection
from howler.datastore.store import ESStore
from howler.models import HowlerESModel


def test_datastore_refresh_interval_is_unset_by_default():
    assert Datastore().refresh_interval is None


def test_datastore_refresh_interval_accepts_explicit_value():
    assert Datastore(refresh_interval="250ms").refresh_interval == "250ms"


def test_test_config_sets_short_refresh_interval():
    config_path = Path(__file__).with_name("config.yml")
    config_data = yaml.safe_load(config_path.read_text())
    config = Config.model_validate(config_data)

    assert config.datastore.refresh_interval == "100ms"


@pytest.mark.parametrize("refresh_interval", [None, "250ms"])
def test_new_index_settings_use_configured_refresh_interval(
    monkeypatch: pytest.MonkeyPatch, refresh_interval: str | None
):
    datastore = MagicMock()
    datastore.refresh_interval = refresh_interval
    datastore.client.indices.exists.return_value = False
    datastore.client.cluster.health.return_value = {"timed_out": False}
    _collection: ESCollection[HowlerESModel] = ESCollection(cast(ESStore, datastore), "refresh_test")

    index_settings = datastore.client.indices.create.call_args.kwargs["settings"]["index"]
    if refresh_interval is None:
        assert "refresh_interval" not in index_settings
    else:
        assert index_settings["refresh_interval"] == refresh_interval
