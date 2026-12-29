import json
import uuid
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.odm import Model
from howler.odm.models.hit import Hit
from howler.odm.models.howler_data import Comment
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj
from howler.services import comms_service
from test.utils.fake_datastore import FakeDatastore

HIT_ID = "hit-001"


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
def stored_hit(monkeypatch: pytest.MonkeyPatch) -> FakeDatastore:
    """A datastore holding one hit, whose updates only apply changes to the score."""
    ds = FakeDatastore()
    hit: Hit = random_model_obj(cast(Model, Hit))
    hit.howler.id = HIT_ID
    hit.howler.score = 1
    ds.hit.save(HIT_ID, hit)

    def update(key, operations, version=None, refresh=None):
        updated = ds.hit.get(key)
        for operation in operations:
            if operation.key == "howler.score":
                updated.howler.score = operation.value
        return True, ds.hit.save(key, updated, version=version, refresh=refresh)

    ds.hit.update = update  # type: ignore[attr-defined]
    monkeypatch.setattr("howler.services.hit_service.datastore", lambda: ds)
    monkeypatch.setattr("howler.services.hit_service.post_write_service.record_written", MagicMock())
    return ds


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Messages that reach Redis, after the real event sender has converted them to JSON."""
    messages: list[dict[str, Any]] = []
    client = MagicMock()
    client.publish.side_effect = lambda _path, message: messages.append(json.loads(message))
    monkeypatch.setattr("howler.remote.datatypes.events.get_client", lambda *_args: client)
    monkeypatch.setattr(comms_service, "_sender", None)
    return messages


def _update_hit(app: Flask, user: User, hit_id: str, operations: list[tuple[str, str, Any]]) -> Response:
    """Call the hit update endpoint."""
    from howler.api.v1.hit import update_hit

    with app.test_request_context(method="PUT", json=operations, headers={"Authorization": "Bearer ."}):
        return update_hit(id=hit_id, user=user)


class TestUpdateHit:
    """Tests for the PUT hit update endpoint."""

    def test_sends_one_event_with_saved_hit(self, request_context, user, stored_hit, published):
        """A successful update publishes the saved hit and its new version once, without errors."""
        with patch.object(comms_service, "logger") as logger:
            response = _update_hit(request_context, user, HIT_ID, [("SET", "howler.score", 42)])

        assert response.status_code == 200
        saved_hit, saved_version = stored_hit.hit.get(HIT_ID, version=True)
        assert response.headers["ETag"] == saved_version
        assert response.get_json()["api_response"]["howler"]["score"] == 42

        logger.exception.assert_not_called()
        assert len(published) == 1
        assert published[0]["__event__"] == "hits"
        payload = published[0]["__payload__"]
        assert payload["version"] == saved_version
        assert payload["hit"]["howler"]["score"] == 42
        assert payload["hit"] == json.loads(json.dumps(saved_hit.as_primitives()))

    @pytest.mark.parametrize(
        ("hit_id", "operation", "status_code"),
        [
            (HIT_ID, ("SET", "howler.id", "other-id"), 400),
            (HIT_ID, ("SET", "howler.status", "resolved"), 400),
            ("missing", ("SET", "howler.score", 42), 404),
        ],
    )
    def test_rejected_update_sends_no_event(
        self, request_context, user, stored_hit, published, hit_id, operation, status_code
    ):
        """A rejected update publishes nothing."""
        response = _update_hit(request_context, user, hit_id, [operation])

        assert response.status_code == status_code
        assert published == []


HIT_WRITES = [
    ("update_hit", "PUT", {}, [("SET", "howler.score", 42)]),
    ("add_label", "PUT", {"label_set": "generic"}, {"value": ["new-label"]}),
    ("remove_labels", "DELETE", {"label_set": "generic"}, {"value": ["old-label"]}),
    ("transition", "POST", {}, {"transition": "assign_to_me"}),
    ("add_comment", "POST", {}, {"value": "comment"}),
    ("edit_comment", "PUT", {"comment_id": "comment-1"}, {"value": "comment"}),
    ("delete_comments", "DELETE", {}, ["comment-1"]),
]


@pytest.mark.parametrize(("endpoint", "method", "url_args", "payload"), HIT_WRITES)
@pytest.mark.parametrize("deleted_after", ["prefetch", "update"])
def test_hit_deleted_during_request_is_not_found(
    request_context: Flask,
    user: User,
    stored_hit: FakeDatastore,
    published: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    deleted_after: str,
    endpoint: str,
    method: str,
    url_args: dict[str, str],
    payload: Any,
):
    """A hit deleted before or just after it is updated gives a 404 without a version, and is not written back."""
    from howler.api.v1 import hit as hit_api

    hit = stored_hit.hit.get(HIT_ID)
    hit.howler.status = "open"
    hit.howler.assignment = "unassigned"
    hit.howler.labels.generic = ["old-label"]
    hit.howler.comment = [Comment({"id": "comment-1", "user": user.uname, "value": "original"})]
    stored_hit.hit.save(HIT_ID, hit)

    if deleted_after == "prefetch":
        fake_get = stored_hit.hit.get

        def get_then_delete(*args, **kwargs):
            result = fake_get(*args, **kwargs)
            stored_hit.hit.delete(HIT_ID)
            return result

        monkeypatch.setattr(stored_hit.hit, "get", get_then_delete)
    else:

        def update_then_delete(key, _operations, _version=None, refresh=None):
            stored_hit.hit.delete(key)
            return True, "next-version"

        monkeypatch.setattr(stored_hit.hit, "update", update_then_delete)

    with request_context.test_request_context(method=method, json=payload, headers={"Authorization": "Bearer ."}):
        response = getattr(hit_api, endpoint)(id=HIT_ID, user=user, **url_args)

    assert response.status_code == 404
    assert "ETag" not in response.headers
    assert stored_hit.hit.get(HIT_ID) is None
    assert published == []
