import base64
from unittest.mock import MagicMock

import pytest
from flask import Flask, Response

from howler.common.exceptions import AuthenticationException
from howler.models.user import User
from howler.security import login
from howler.services import auth_service


def _make_user(is_active: bool) -> User:
    """Build a minimal user with a test API key."""
    return User.model_validate(
        {
            "uname": "alice",
            "name": "Alice",
            "type": ["user"],
            "password": "password-hash",
            "is_active": is_active,
            "apikeys": {"dev": {"acl": ["R", "E"], "password": "key-hash"}},
        }
    )


@pytest.mark.parametrize("is_active", [True, False])
def test_bearer_auth_checks_internal_token_user(monkeypatch: pytest.MonkeyPatch, is_active: bool) -> None:
    user = _make_user(is_active)
    datastore = MagicMock()
    datastore.user.get.return_value = user
    monkeypatch.setattr(auth_service, "datastore", lambda: datastore)
    monkeypatch.setattr(auth_service, "validate_token", lambda *_args: ["R"])

    if is_active:
        assert auth_service.bearer_auth("alice:token") == (user, ["R"])
    else:
        with pytest.raises(AuthenticationException, match="inactive"):
            auth_service.bearer_auth("alice:token")


def test_bearer_auth_preserves_missing_internal_token_user(monkeypatch: pytest.MonkeyPatch) -> None:
    datastore = MagicMock()
    datastore.user.get.return_value = None
    monkeypatch.setattr(auth_service, "datastore", lambda: datastore)
    monkeypatch.setattr(auth_service, "validate_token", lambda *_args: ["R"])

    assert auth_service.bearer_auth("alice:token") == (None, ["R"])


@pytest.mark.parametrize("is_active", [True, False])
def test_bearer_auth_checks_jwt_user(monkeypatch: pytest.MonkeyPatch, is_active: bool) -> None:
    user = _make_user(is_active)
    monkeypatch.setattr(auth_service.jwt_service, "decode", lambda *_args, **_kwargs: {"sub": "alice"})
    monkeypatch.setattr(auth_service.jwt_service, "get_provider", lambda *_args: "provider")
    monkeypatch.setattr(auth_service.user_service, "parse_user_data", lambda *_args: user)

    if is_active:
        assert auth_service.bearer_auth("header.payload.signature") == (user, ["R", "W", "E"])
    else:
        with pytest.raises(AuthenticationException, match="inactive"):
            auth_service.bearer_auth("header.payload.signature")


@pytest.mark.parametrize(("is_active", "cached"), [(True, True), (False, True), (True, False), (False, False)])
def test_apikey_auth_checks_user(monkeypatch: pytest.MonkeyPatch, is_active: bool, cached: bool) -> None:
    user = _make_user(is_active)
    datastore = MagicMock()
    datastore.user.get.return_value = user
    monkeypatch.setattr(auth_service, "datastore", lambda: datastore)
    monkeypatch.setattr(auth_service.config.auth, "allow_apikeys", True)
    monkeypatch.setattr(auth_service, "_is_apikey_cached", lambda *_args: cached)
    monkeypatch.setattr(auth_service, "verify_password", lambda *_args: True)
    monkeypatch.setattr(auth_service, "_cache_apikey_verification", lambda *_args: None)

    if is_active:
        result_user, privileges = auth_service.validate_apikey("alice", "dev:secret")
        assert result_user == user
        assert privileges == ["R", "E"]
    else:
        with pytest.raises(AuthenticationException, match="inactive"):
            auth_service.validate_apikey("alice", "dev:secret")


@pytest.mark.parametrize("is_active", [True, False])
def test_password_auth_checks_user(monkeypatch: pytest.MonkeyPatch, is_active: bool) -> None:
    user = _make_user(is_active)
    datastore = MagicMock()
    datastore.user.get.return_value = user
    monkeypatch.setattr(auth_service, "datastore", lambda: datastore)
    monkeypatch.setattr(auth_service.config.auth.internal, "enabled", True)
    monkeypatch.setattr(auth_service, "verify_password", lambda *_args: True)

    if is_active:
        assert auth_service.validate_userpass("alice", "password") == (user, ["R", "W", "E"])
    else:
        with pytest.raises(AuthenticationException, match="inactive"):
            auth_service.validate_userpass("alice", "password")


@pytest.mark.parametrize("is_active", [True, False])
def test_basic_auth_checks_password_user(monkeypatch: pytest.MonkeyPatch, is_active: bool) -> None:
    user = _make_user(is_active)
    datastore = MagicMock()
    datastore.user.get.return_value = user
    queue = MagicMock()
    queue.length.return_value = 0
    monkeypatch.setattr(auth_service, "datastore", lambda: datastore)
    monkeypatch.setattr(auth_service, "validate_apikey", lambda *_args: (None, None))
    monkeypatch.setattr(auth_service, "NamedQueue", lambda *_args, **_kwargs: queue)
    monkeypatch.setattr(auth_service.config.auth.internal, "enabled", True)
    monkeypatch.setattr(auth_service.config.auth.internal, "max_failures", 5)
    monkeypatch.setattr(auth_service, "verify_password", lambda *_args: True)

    if is_active:
        assert auth_service.basic_auth("alice:password", is_base64=False) == (user, ["R", "W", "E"])
    else:
        with pytest.raises(AuthenticationException, match="inactive"):
            auth_service.basic_auth("alice:password", is_base64=False)


@pytest.mark.parametrize("is_active", [True, False])
def test_api_login_checks_authenticated_user(monkeypatch: pytest.MonkeyPatch, is_active: bool) -> None:
    user = _make_user(is_active)
    monkeypatch.setattr(login.auth_service, "bearer_auth", lambda *_args, **_kwargs: (user, ["E"]))
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"

    @login.api_login(audit=False, enforce_quota=False)
    def endpoint(user: User) -> tuple[dict[str, str], int]:
        return {"username": user.uname}, 200

    with app.test_request_context("/", headers={"Authorization": "Bearer token"}):
        result = endpoint()

    if is_active:
        assert result == ({"username": "alice"}, 200)
    else:
        assert isinstance(result, Response)
        assert result.status_code == 401


def test_api_login_rejects_inactive_impersonated_user(monkeypatch: pytest.MonkeyPatch) -> None:
    active_user = _make_user(True)
    inactive_user = _make_user(False)
    monkeypatch.setattr(login.auth_service, "bearer_auth", lambda *_args, **_kwargs: (active_user, ["E"]))
    monkeypatch.setattr(login.auth_service, "validate_apikey", lambda *_args: (inactive_user, ["E"]))
    impersonation = base64.b64encode(b"alice:dev:secret").decode()
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"

    @login.api_login(audit=False, enforce_quota=False)
    def endpoint(user: User) -> tuple[dict[str, str], int]:
        return {"username": user.uname}, 200

    with app.test_request_context(
        "/",
        headers={
            "Authorization": "Bearer token",
            "X-Impersonating": f"Basic {impersonation}",
        },
    ):
        result = endpoint()

    assert isinstance(result, Response)
    assert result.status_code == 401
