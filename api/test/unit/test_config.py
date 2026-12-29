from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from howler.odm.models.config import Config, System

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


def test_annotation_queue_config_defaults_and_accepts_overrides():
    defaults = System().annotation_queue
    configured = System(annotation_queue={"enabled": False, "batch_size": 20, "batch_timeout": 3}).annotation_queue

    assert (defaults.enabled, defaults.batch_size, defaults.batch_timeout) == (True, 100, 10)
    assert (configured.enabled, configured.batch_size, configured.batch_timeout) == (False, 20, 3)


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
