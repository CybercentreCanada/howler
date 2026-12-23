import uuid
from datetime import datetime, timedelta
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.config import config
from howler.odm import Model
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj

time = datetime.now() + timedelta(seconds=10)


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")

    app.config.update(SECRET_KEY="test test")

    return app


@pytest.fixture(autouse=True)
def mock_auth_dependencies(monkeypatch: pytest.MonkeyPatch) -> dict[str, User]:
    users: dict[str, User] = {}

    def save_user(uname: str, user: User, **_kwargs) -> None:
        users[uname] = user

    def get_user(uname: str) -> User | None:
        return users.get(uname)

    storage = MagicMock()
    storage.user.save.side_effect = save_user
    storage.user.get_if_exists.side_effect = get_user
    quota_tracker = MagicMock()
    quota_tracker.begin.return_value = True
    monkeypatch.setattr("howler.api.v1.auth.datastore", lambda: storage)
    monkeypatch.setattr("howler.api.v1.auth.auth_service.invalidate_apikey_cache", MagicMock())
    monkeypatch.setattr("howler.security.login.QUOTA_TRACKER", quota_tracker)
    monkeypatch.setattr("howler.api.QUOTA_TRACKER", MagicMock())
    monkeypatch.setattr("howler.security.login.audit", MagicMock())
    return users


def _build_user() -> User:
    user_data: User = random_model_obj(cast(Model, User))
    user_data.api_quota = 1000
    user_data.type = ["admin", "user"]

    # The randomizer draws unames from ["admin", "user", "shawnh"], which are
    # real fixture users whose Redis quota slots get exhausted by integration
    # tests. Force a unique uname so this ephemeral test user never collides.
    user_data.uname = f"test_{uuid.uuid4().hex[:12]}"
    user_data.is_active = True

    return user_data


@patch("howler.api.v1.auth.jwt_service")
@patch("howler.security.login.auth_service")
def test_add_apikey(
    mock_auth_service: MagicMock,
    mock_jwt_service: MagicMock,
    request_context: Flask,
    mock_auth_dependencies: dict[str, User],
):
    mock_auth_service.bearer_auth = MagicMock()
    mock_jwt_service.decode = MagicMock(return_value={"exp": (datetime.now() + timedelta(minutes=5)).timestamp()})

    user_data = _build_user()
    mock_auth_dependencies[user_data.uname] = user_data

    mock_auth_service.bearer_auth.return_value = (
        user_data,
        ["R", "W", "E"],
    )

    with request_context.test_request_context(
        headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        json={
            "name": "tester_key_name",
            "priv": "RW",
            "expiry_date": (datetime.now() + timedelta(minutes=1)).isoformat(),
        },
    ):
        from howler.api.v1.auth import add_apikey

        result: Response = add_apikey()

        assert result.status_code < 300


@patch("howler.api.v1.auth.jwt_service")
@patch("howler.security.login.auth_service")
def test_add_apikey_no_extended(
    mock_auth_service: MagicMock,
    mock_jwt_service: MagicMock,
    request_context: Flask,
    mock_auth_dependencies: dict[str, User],
):
    config.auth.allow_extended_apikeys = False

    mock_auth_service.bearer_auth = MagicMock()
    mock_jwt_service.decode = MagicMock(return_value={"exp": (datetime.now() + timedelta(minutes=5)).timestamp()})

    user_data = _build_user()
    mock_auth_dependencies[user_data.uname] = user_data

    mock_auth_service.bearer_auth.return_value = (
        user_data,
        ["R", "W", "E"],
    )

    with request_context.test_request_context(
        headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        json={
            "name": "tester_key_name",
            "priv": "RWE",
            "expiry_date": (datetime.now() + timedelta(minutes=1)).isoformat(),
        },
    ):
        from howler.api.v1.auth import add_apikey

        result: Response = add_apikey()

        assert result.status_code == 400


@patch("howler.api.v1.auth.jwt_service")
@patch("howler.security.login.auth_service")
def test_add_apikey_bad_date_format(
    mock_auth_service: MagicMock,
    mock_jwt_service: MagicMock,
    request_context: Flask,
    mock_auth_dependencies: dict[str, User],
):
    config.auth.allow_extended_apikeys = False

    mock_auth_service.basic_auth = MagicMock()
    mock_jwt_service.decode = MagicMock(return_value={"exp": (datetime.now() + timedelta(minutes=5)).timestamp()})

    user_data = _build_user()
    mock_auth_dependencies[user_data.uname] = user_data
    mock_auth_service.basic_auth.return_value = (
        user_data,
        ["R", "W", "E"],
    )

    with request_context.test_request_context(
        headers={"Authorization": "Basic potato", "Content-Type": "application/json"},
        json={
            "name": "tester_key_name",
            "priv": "RW",
            "expiry_date": "2023/09/10 12:45",
        },
    ):
        from howler.api.v1.auth import add_apikey

        result: Response = add_apikey()

        assert result.status_code == 400
        assert (
            result.json is not None
            and result.json["api_error_message"] == "Invalid expiry date format. Please use ISO format."
        )


@patch("howler.security.login.auth_service")
def test_add_apikey_bad_config(mock_auth_service, request_context: Flask, mock_auth_dependencies: dict[str, User]):
    config.auth.max_apikey_duration_amount = 10
    config.auth.max_apikey_duration_unit = "days"

    mock_auth_service.basic_auth = MagicMock()

    user_data = _build_user()
    mock_auth_dependencies[user_data.uname] = user_data
    mock_auth_service.basic_auth.return_value = (
        user_data,
        ["R", "W", "E"],
    )

    with request_context.test_request_context(
        headers={"Authorization": "Basic potato", "Content-Type": "application/json"},
        json={
            "name": "tester_key_name",
            "priv": "RW",
            "expiry_date": (datetime.now() + timedelta(days=20)).isoformat(),
        },
    ):
        from howler.api.v1.auth import add_apikey

        result: Response = add_apikey()

        assert result.status_code == 400
        assert result.json is not None and result.json["api_error_message"].startswith("Expiry date must be before")


@patch("howler.security.login.auth_service")
def test_add_apikey_no_exp(mock_auth_service, request_context: Flask, mock_auth_dependencies: dict[str, User]):
    config.auth.max_apikey_duration_amount = 10
    config.auth.max_apikey_duration_unit = "days"

    mock_auth_service.basic_auth = MagicMock()

    user_data = _build_user()
    mock_auth_dependencies[user_data.uname] = user_data
    mock_auth_service.basic_auth.return_value = (
        user_data,
        ["R", "W", "E"],
    )

    with request_context.test_request_context(
        headers={"Authorization": "Basic potato", "Content-Type": "application/json"},
        json={
            "name": "tester_key_name",
            "priv": "RW",
        },
    ):
        from howler.api.v1.auth import add_apikey

        result: Response = add_apikey()

        assert result.status_code == 400
        assert result.json is not None and result.json["api_error_message"] == "API keys must have an expiry date."
