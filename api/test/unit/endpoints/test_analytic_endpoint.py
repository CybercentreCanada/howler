import inspect
import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from flask import Flask, Response

from howler.api.v1 import analytic as analytic_api
from howler.models.analytic import Analytic
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj
from test.utils.fake_datastore import FakeDatastore


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")
    return app


@pytest.fixture
def user(monkeypatch: pytest.MonkeyPatch) -> User:
    """An authenticated admin user."""
    user: User = random_model_obj(User)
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
def empty_datastore(monkeypatch: pytest.MonkeyPatch) -> FakeDatastore:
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
    empty_datastore: FakeDatastore,
    endpoint: str,
    method: str,
    url_args: dict[str, str],
    payload: Any,
):
    """An analytic that is gone by the time it is read gives a 404 and is not written back."""
    with request_context.test_request_context(method=method, json=payload, headers={"Authorization": "Bearer ."}):
        response = getattr(analytic_api, endpoint)(id="analytic-1", **url_args)

    assert response.status_code == 404
    assert empty_datastore.analytic.writes == []


@pytest.fixture
def analytic_context(monkeypatch):
    app = Flask("test_analytic_endpoint")
    app.config["SECRET_KEY"] = "test secret"
    analytic = Analytic.model_validate({"analytic_id": "c09c3f16-53ef-47c2-8f22-6f6584713bd4", "name": "Test Analytic"})
    storage = MagicMock()
    storage.analytic.get.return_value = analytic
    monkeypatch.setattr(analytic_api, "datastore", lambda: storage)
    monkeypatch.setattr(analytic_api.analytic_service, "get_analytic", lambda *_, **_kwargs: analytic)
    return app, analytic, storage


def test_update_analytic_saves_triage_settings(analytic_context):
    app, analytic, storage = analytic_context
    analytic.triage_settings.dossiers = ["existing"]
    with app.test_request_context(json={"triage_settings": {"skip_rationale": True}}):
        response: Response = inspect.unwrap(analytic_api.update_analytic)("analytic-1", user=MagicMock())

    assert response.status_code == 200
    assert analytic.triage_settings.skip_rationale is True
    assert analytic.triage_settings.dossiers == ["existing"]
    storage.analytic.save.assert_called_once_with(analytic.analytic_id, analytic, refresh=None)


@pytest.mark.parametrize(
    ("endpoint", "field", "payload"),
    [
        ("add_comment", "comment", {"value": "Investigation note"}),
        ("add_notebook", "notebooks", {"value": "https://nbgallery.example/notebook/1", "name": "Investigation"}),
    ],
)
def test_add_analytic_entry_saves_author_and_payload(endpoint, field, payload, analytic_context):
    app, analytic, storage = analytic_context
    with app.test_request_context(json=payload):
        user = User.model_validate({"uname": "analyst", "name": "Analyst", "password": "not-a-real-password-hash"})
        response: Response = inspect.unwrap(getattr(analytic_api, endpoint))("analytic-1", user=user)

    assert response.status_code == 200
    entry = getattr(analytic, field)[-1]
    assert entry.user == "analyst"
    assert entry.value == payload["value"]
    if "name" in payload:
        assert entry.name == payload["name"]
    storage.analytic.save.assert_called_once_with(analytic.analytic_id, analytic)
