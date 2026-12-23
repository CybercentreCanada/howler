import uuid
from collections.abc import Callable
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.odm import Model
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")
    return app


def _build_user(user_type: list[str] | None = None) -> User:
    user_data: User = random_model_obj(cast(Model, User))
    user_data.type = user_type or ["admin", "user"]
    user_data.uname = f"test_{uuid.uuid4().hex[:12]}"
    user_data.api_quota = 1000
    user_data.is_active = True
    return user_data


def _mock_auth(mock_auth_service, user, priv=None):
    if priv is None:
        priv = ["R", "W", "E"]

    mock_auth_service.bearer_auth = MagicMock(return_value=(user, priv))


@patch("howler.api.v1.dossier.dossier_service")
@patch("howler.api.QUOTA_TRACKER")
@patch("howler.security.login.QUOTA_TRACKER")
@patch("howler.security.login.auth_service")
def test_get_pivot_groups_returns_service_results_for_authenticated_user(
    mock_auth_service, mock_login_quota_tracker, mock_api_quota_tracker, mock_dossier_service, request_context: Flask
):
    user = _build_user()
    _mock_auth(mock_auth_service, user)
    mock_login_quota_tracker.begin.return_value = True
    mock_dossier_service.get_pivot_groups.return_value = ["network/dns"]

    with request_context.test_request_context(
        "/api/v1/dossier/groups?prefix=network/",
        headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
    ):
        from howler.api.v1.dossier import get_pivot_groups

        result: Response = get_pivot_groups()

        assert result.status_code == 200
        assert result.get_json()["api_response"] == ["network/dns"]
        mock_dossier_service.get_pivot_groups.assert_called_once_with("network/", username=user.uname)
        mock_login_quota_tracker.begin.assert_called_once_with(user.uname, user.api_quota)
        mock_api_quota_tracker.end.assert_called_once_with(user.uname)


@patch("howler.api.v1.dossier.datastore")
@patch("howler.api.QUOTA_TRACKER")
@patch("howler.security.login.QUOTA_TRACKER")
@patch("howler.security.login.auth_service")
def test_get_dossier_uses_get_and_handles_missing_and_value_error(
    mock_auth_service: MagicMock,
    mock_login_quota_tracker: MagicMock,
    mock_api_quota_tracker: MagicMock,
    mock_datastore: MagicMock,
    request_context: Flask,
):
    from howler.api.v1.dossier import get_dossier  # pyright: ignore[reportUnknownVariableType]

    call_get_dossier = cast(Callable[..., Response], get_dossier)
    user = _build_user()
    _mock_auth(mock_auth_service, user)
    mock_login_quota_tracker.begin.return_value = True
    dossier_col = mock_datastore.return_value.dossier
    dossier_col.get.return_value = {"dossier_id": "d-1", "title": "Test"}

    with request_context.test_request_context("/api/v1/dossier/d-1", headers={"Authorization": "Bearer ."}):
        result = call_get_dossier(id="d-1")

    assert result.status_code == 200
    assert cast(dict[str, Any], result.get_json())["api_response"] == {"dossier_id": "d-1", "title": "Test"}
    dossier_col.get.assert_called_once_with("d-1", as_obj=False)
    dossier_col.search.assert_not_called()

    dossier_col.get.return_value = None
    with request_context.test_request_context("/api/v1/dossier/missing", headers={"Authorization": "Bearer ."}):
        missing = call_get_dossier(id="missing")

    assert missing.status_code == 404
    assert cast(dict[str, Any], missing.get_json())["api_error_message"] == "Dossier not found"
    dossier_col.search.assert_not_called()

    dossier_col.get.side_effect = ValueError("bad id")
    with request_context.test_request_context("/api/v1/dossier/bad", headers={"Authorization": "Bearer ."}):
        bad = call_get_dossier(id="bad")

    assert bad.status_code == 400
    assert cast(dict[str, Any], bad.get_json())["api_error_message"] == "bad id"


@patch("howler.api.v1.dossier.dossier_service")
@patch("howler.api.v1.dossier.datastore")
@patch("howler.api.QUOTA_TRACKER")
@patch("howler.security.login.QUOTA_TRACKER")
@patch("howler.security.login.auth_service")
def test_get_dossier_for_hit_uses_get_and_handles_missing_and_value_error(
    mock_auth_service: MagicMock,
    mock_login_quota_tracker: MagicMock,
    mock_api_quota_tracker: MagicMock,
    mock_datastore: MagicMock,
    mock_dossier_service: MagicMock,
    request_context: Flask,
):
    from howler.api.v1.dossier import get_dossier_for_hit  # pyright: ignore[reportUnknownVariableType]

    call_get_dossier_for_hit = cast(Callable[..., Response], get_dossier_for_hit)
    user = _build_user()
    _mock_auth(mock_auth_service, user)
    mock_login_quota_tracker.begin.return_value = True
    hit_col = mock_datastore.return_value.hit
    hit_doc = {"howler": {"id": "hit-1"}}
    hit_col.get.return_value = hit_doc
    mock_dossier_service.get_matching_dossiers.return_value = [{"dossier_id": "d-1"}]

    with request_context.test_request_context("/api/v1/dossier/hit/hit-1", headers={"Authorization": "Bearer ."}):
        result = call_get_dossier_for_hit(id="hit-1")

    assert result.status_code == 200
    assert cast(dict[str, Any], result.get_json())["api_response"] == [{"dossier_id": "d-1"}]
    hit_col.get.assert_called_once_with("hit-1", as_obj=False)
    hit_col.search.assert_not_called()
    mock_dossier_service.get_matching_dossiers.assert_called_once_with(hit_doc, username=user.uname)

    hit_col.get.return_value = None
    with request_context.test_request_context("/api/v1/dossier/hit/missing", headers={"Authorization": "Bearer ."}):
        missing = call_get_dossier_for_hit(id="missing")

    assert missing.status_code == 404
    assert cast(dict[str, Any], missing.get_json())["api_error_message"] == "Hit does not exist."
    hit_col.search.assert_not_called()

    hit_col.get.side_effect = ValueError("bad hit id")
    with request_context.test_request_context("/api/v1/dossier/hit/bad", headers={"Authorization": "Bearer ."}):
        bad = call_get_dossier_for_hit(id="bad")

    assert bad.status_code == 400
    assert cast(dict[str, Any], bad.get_json())["api_error_message"] == "bad hit id"
