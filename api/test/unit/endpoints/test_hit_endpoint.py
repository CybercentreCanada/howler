import json
import uuid
from inspect import unwrap
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.models import DynamicMapping, Keyword
from howler.models.ecs.related import Related
from howler.models.hit import Hit
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj
from howler.services import comms_service, hit_service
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
def stored_hit(monkeypatch: pytest.MonkeyPatch) -> FakeDatastore:
    """A datastore holding one hit, whose updates only apply changes to the score."""
    ds = FakeDatastore()
    hit: Hit = random_model_obj(Hit)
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


def _setup_overwrite(monkeypatch, cached_hit):
    from howler.api.v1.hit import overwrite_hit
    from howler.api.v1.utils.etag import add_etag
    from howler.api.v1.utils.params import parse_parameters, parse_refresh

    save_hit = MagicMock(return_value=({}, "v2"))
    monkeypatch.setattr(hit_service, "save_hit", save_hit)
    endpoint = parse_parameters(refresh=parse_refresh)(unwrap(overwrite_hit))
    endpoint = add_etag(getter=lambda _id, **_kwargs: (cached_hit, "v1"), check_if_match=False)(endpoint)
    return endpoint, save_hit


@pytest.mark.parametrize("replace, expected", [("false", ["old", "new"]), ("true", ["new"])])
def test_overwrite_merges_lists_within_hit_extension(monkeypatch, request_context, replace, expected):
    class ExtendedHit(Hit):
        plugin: Related
        groups: DynamicMapping[list[Keyword]]

    cached = ExtendedHit.model_validate(
        {"howler.analytic": "Example", "howler.hash": "ab", "plugin.ids": ["old"], "groups": {"team": ["old"]}}
    )
    endpoint, save_hit = _setup_overwrite(monkeypatch, cached)
    user = User.model_validate({"uname": "analyst", "name": "Analyst", "password": "hash", "type": ["user"]})
    with request_context.test_request_context(
        method="PUT",
        query_string={"replace": replace, "refresh": "wait_for"},
        json={"plugin": {"ids": ["new"]}, "groups": {"team": ["new"]}, "howler.analytic": {}},
    ):
        response = endpoint(id=cached.howler.id, user=user)

    assert response.status_code == 200
    updated = save_hit.call_args.args[0]
    assert isinstance(updated, ExtendedHit)
    assert updated.plugin.ids == expected
    # V1 treats a dynamic mapping entry as a leaf update even in additive mode.
    assert updated.groups == {"team": ["new"]}
    assert cached.plugin.ids == ["old"]
    assert updated.howler.analytic == "Example"
    save_hit.assert_called_once_with(updated, "v1", refresh="wait_for", user=user)


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"classification": "", "unknown": 1}, "Cannot set classification to "),
        ({"__index": "hit"}, "__index"),
    ],
)
def test_overwrite_rejects_invalid_input_without_saving(monkeypatch, request_context, payload, error):
    cached = Hit.model_validate({"howler.analytic": "Example", "howler.hash": "ab"})
    endpoint, save_hit = _setup_overwrite(monkeypatch, cached)
    user = User.model_validate({"uname": "analyst", "name": "Analyst", "password": "hash", "type": ["user"]})
    kwargs = {"user": user} if "classification" in payload else {}
    with request_context.test_request_context(method="PUT", json=payload):
        response = endpoint(id=cached.howler.id, **kwargs)

    assert response.status_code == 400
    message = response.get_json()["api_error_message"]
    if "classification" in payload:
        assert message == error
    else:
        assert error in message
    assert "ETag" not in response.headers
    save_hit.assert_not_called()
