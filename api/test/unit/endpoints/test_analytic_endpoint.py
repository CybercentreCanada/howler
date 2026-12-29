import uuid
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from flask import Flask

from howler.api.v1 import analytic as analytic_api
from howler.odm import Model
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj
from test.utils.fake_datastore import FakeDatastore


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")
    return app


@pytest.fixture
def user(monkeypatch: pytest.MonkeyPatch) -> User:
    """An authenticated admin user."""
    user: User = random_model_obj(cast(Model, User))
    user.type = ["admin", "user"]
    user.uname = f"test_{uuid.uuid4().hex[:12]}"
    user.api_quota = 1000
    user.is_active = True

    quota_tracker = MagicMock()
    quota_tracker.begin.return_value = True
    auth_service = MagicMock()
    auth_service.bearer_auth.return_value = (user, ["R", "W"])
    monkeypatch.setattr("howler.security.login.QUOTA_TRACKER", quota_tracker)
    monkeypatch.setattr("howler.api.QUOTA_TRACKER", MagicMock())
    monkeypatch.setattr("howler.security.login.audit", MagicMock())
    monkeypatch.setattr("howler.security.login.auth_service", auth_service)
    return user


@pytest.fixture
def deleted_analytic(monkeypatch: pytest.MonkeyPatch) -> FakeDatastore:
    """An empty datastore that still reports analytics as existing, as if one was deleted mid-request."""
    ds = FakeDatastore()
    ds.analytic.exists = lambda _id: True  # type: ignore[attr-defined]
    monkeypatch.setattr("howler.services.analytic_service.datastore", lambda: ds)
    monkeypatch.setattr("howler.api.v1.analytic.datastore", lambda: ds)
    monkeypatch.setattr("howler.api.v1.analytic.user_service.get_user", lambda _id: {"uname": "new-owner"})
    return ds


@pytest.mark.parametrize(
    ("endpoint", "method", "url_args", "payload"),
    [
        ("get_analytic", "GET", {}, None),
        ("add_comment", "POST", {}, {"value": "comment"}),
        ("edit_comment", "PUT", {"comment_id": "comment-1"}, {"value": "comment"}),
        ("react_comment", "PUT", {"comment_id": "comment-1"}, {"type": "thumbsup"}),
        ("remove_react_comment", "DELETE", {"comment_id": "comment-1"}, None),
        ("delete_comments", "DELETE", {}, ["comment-1"]),
        ("set_analytic_owner", "POST", {}, {"username": "new-owner"}),
        ("add_notebook", "POST", {}, {"value": "https://nbgallery.example.com", "name": "notebook"}),
        ("delete_notebook", "DELETE", {}, ["notebook-1"]),
    ],
)
def test_analytic_deleted_during_request_is_not_found(
    request_context: Flask,
    user: User,
    deleted_analytic: FakeDatastore,
    endpoint: str,
    method: str,
    url_args: dict[str, str],
    payload: Any,
):
    """An analytic that is gone by the time it is read gives a 404 and is not written back."""
    with request_context.test_request_context(method=method, json=payload, headers={"Authorization": "Bearer ."}):
        response = getattr(analytic_api, endpoint)(id="analytic-1", **url_args)

    assert response.status_code == 404
    assert deleted_analytic.analytic.writes == []
