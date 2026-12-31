import inspect
from unittest.mock import MagicMock

import pytest
from flask import Flask

from howler.api.v1 import view
from howler.models.user import User
from howler.models.view import View


@pytest.fixture
def view_context(monkeypatch):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test secret"
    storage = MagicMock()
    monkeypatch.setattr(view, "datastore", lambda: storage)
    user = User.model_validate({"uname": "owner", "name": "Owner", "password": "hash"})
    storage.view.get.return_value = View.model_validate(
        {"title": "Alerts", "query": "*:*", "type": "personal", "owner": user.uname}
    )
    return app, storage, user


def test_invalid_view_update_rejected_before_search_or_save(view_context):
    app, storage, user = view_context
    with app.test_request_context(json={"query": "*:*", "settings": {"display": "invalid"}}):
        response = inspect.unwrap(view.update_view)(view_id=storage.view.get.return_value.view_id, user=user)
    assert response.status_code == 400
    storage.hit.search.assert_not_called()
    storage.view.save.assert_not_called()


@pytest.mark.parametrize("endpoint", [view.set_as_favourite, view.remove_as_favourite])
def test_missing_favourite_owner_returns_not_found(view_context, endpoint):
    app, storage, user = view_context
    storage.user.get.return_value = None
    with app.test_request_context():
        response = inspect.unwrap(endpoint)(view_id=storage.view.get.return_value.view_id, user=user)
    assert response.status_code == 404
    storage.user.save.assert_not_called()
