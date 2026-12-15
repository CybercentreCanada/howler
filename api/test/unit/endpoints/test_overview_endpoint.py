import inspect
from typing import Annotated
from unittest.mock import MagicMock

import pytest
from flask import Flask

from howler.api.v1 import overview as overview_api
from howler.models import Keyword, metadata, model_extensions
from howler.models.overview import BaseOverview, Overview
from howler.models.user import User

OVERVIEW_DATA = {
    "overview_id": "c09c3f16-53ef-47c2-8f22-6f6584713bd4",
    "analytic": "test analytic",
    "content": "# Overview",
}


@pytest.fixture
def overview_context(monkeypatch):
    app = Flask("test_overview_endpoint")
    app.config["SECRET_KEY"] = "test secret"
    storage = MagicMock()
    storage.overview.search.return_value = {"total": 0, "items": []}
    monkeypatch.setattr(overview_api, "datastore", lambda: storage)

    with model_extensions.isolated():
        model_extensions.declare(
            BaseOverview, "team", Annotated[Keyword | None, metadata(default=None)], plugin="teams"
        )
        extended = model_extensions.finalize(BaseOverview)
        monkeypatch.setattr(overview_api, "Overview", extended)
        user = User.model_validate(
            {"uname": "analyst", "name": "Analyst", "password": "__NO_PASSWORD__", "type": ["user"]}
        )
        yield app, storage, extended, user


def test_create_overview_accepts_and_saves_declared_plugin_field(overview_context):
    app, storage, extended, user = overview_context
    with app.test_request_context("/api/v1/overview/", method="POST", json={**OVERVIEW_DATA, "team": "blue"}):
        response = inspect.unwrap(overview_api.create_overview)(user=user, refresh="wait_for")

    assert response.status_code == 201
    saved = storage.overview.save.call_args.args[1]
    assert type(saved) is extended
    assert saved.model_dump()["team"] == "blue"
    assert saved.owner == "analyst"
    assert "team" not in BaseOverview.model_fields
    storage.overview.save.assert_called_once_with(OVERVIEW_DATA["overview_id"], saved, refresh="wait_for")
    assert response.get_json()["api_response"] == {**OVERVIEW_DATA, "team": "blue", "owner": "analyst"}


@pytest.mark.parametrize("use_extension", [False, True], ids=["original", "extended"])
def test_create_overview_rejects_undeclared_fields(overview_context, monkeypatch, use_extension):
    app, storage, _, user = overview_context
    if not use_extension:
        monkeypatch.setattr(overview_api, "Overview", Overview)
    payload = {**OVERVIEW_DATA, "undeclared_field": "not allowed"}
    if use_extension:
        payload["team"] = "blue"

    with app.test_request_context("/api/v1/overview/", method="POST", json=payload):
        response = inspect.unwrap(overview_api.create_overview)(user=user)

    assert response.status_code == 400
    body = response.get_json()
    assert "undeclared_field" in body["api_error_message"]
    assert "extra_forbidden" in body["api_error_message"]
    assert body["api_response"] == {"success": False}
    storage.overview.search.assert_not_called()
    storage.overview.save.assert_not_called()
