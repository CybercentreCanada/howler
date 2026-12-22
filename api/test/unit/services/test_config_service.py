from datetime import datetime, timedelta
from typing import cast
from unittest import mock
from unittest.mock import MagicMock

from howler.config import config
from howler.odm.models.user import User
from howler.services import jwt_service

time = datetime.now() + timedelta(seconds=10)


def test_config_service_config_on_oauth():
    config.auth.oauth.strict_apikeys = True
    config.auth.max_apikey_duration_amount = 180
    config.auth.max_apikey_duration_unit = "days"

    jwt_service.decode = MagicMock(return_value={"exp": time.timestamp()})

    request = MagicMock()

    request.headers = {"Authorization": "Bearer ."}

    with (
        mock.patch("howler.services.config_service.request", request),
        mock.patch("howler.services.config_service.list_all_fields", return_value={}),
    ):
        from howler.services import config_service

        result = config_service.get_configuration(user=cast(User, None), discovery_url=None)

        assert result["lookups"]["case.escalation"] == ["normal", "focus", "crisis"]
        assert result["configuration"]["auth"]["max_apikey_duration_amount"] <= 10
        assert result["configuration"]["auth"]["max_apikey_duration_unit"] <= "seconds"


def test_config_service_apps_empty_when_eureka_disabled():
    config.discovery.enabled = False

    jwt_service.decode = MagicMock(return_value={"exp": time.timestamp()})

    request = MagicMock()
    request.headers = {"Authorization": "Bearer ."}

    with (
        mock.patch("howler.services.config_service.request", request),
        mock.patch("howler.services.config_service.list_all_fields", return_value={}),
    ):
        from howler.services import config_service

        result = config_service.get_configuration(
            user=cast(User, None), discovery_url="https://discover.example.com/eureka/apps"
        )

        assert result["configuration"]["ui"]["apps"] == []

    config.discovery.enabled = True
