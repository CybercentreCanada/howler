"""Unit tests for the access_control path in user_service.parse_user_data.

Specifically tests the three branches that govern whether add_access_control()
is called and the user is saved after OAuth profile sync:

  1. User data changed -> add_access_control + save
  2. User data unchanged, access_control missing -> add_access_control + save
  3. User data unchanged, access_control already present -> no save

The tests mock every collaborator (datastore, parse_profile, etc.) so no
running server or Elasticsearch is required.
"""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from howler.common.exceptions import AccessDeniedException
from howler.models.user import User
from howler.services import user_service

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_profile(uname="alice", email="alice@example.com") -> dict:
    return {
        "uname": uname,
        "email": email,
        "name": "Alice Example",
        "classification": "UNRESTRICTED",
        "type": ["user"],
        "groups": [],
        "password": "hashed",
        "access": True,
    }


def _make_existing_user(uname="alice", email="alice@example.com", **extra) -> dict:
    base = {
        "uname": uname,
        "email": email,
        "name": "Alice Example",
        "classification": "UNRESTRICTED",
        "type": ["user"],
        "groups": [],
        "password": "hashed",
    }
    base.update(extra)
    return base


def _mock_storage(existing_user: dict | None):
    """Build a mock datastore() return value that returns existing_user on user.search."""
    storage = MagicMock()
    if existing_user is not None:
        storage.user.search.return_value = {"items": [existing_user]}
    else:
        storage.user.search.return_value = {"items": []}
        storage.user.exists.return_value = False
    return storage


def _base_patches(storage, profile: dict, provider_config):
    """Return a dict of patch targets shared across all parse_user_data tests."""
    return {
        "howler.services.user_service.datastore": MagicMock(return_value=storage),
        "howler.services.user_service.parse_profile": MagicMock(return_value=profile),
        "howler.services.user_service.get_dynamic_classification": MagicMock(return_value=profile["classification"]),
        "howler.services.user_service.config": MagicMock(
            auth=MagicMock(oauth=MagicMock(providers={"test_provider": provider_config}))
        ),
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestParseUserDataAccessControl:
    """Tests for the access_control population branches inside parse_user_data."""

    def _provider_config(self, auto_sync=True, auto_create=True):
        cfg = MagicMock()
        cfg.auto_sync = auto_sync
        cfg.auto_create = auto_create
        cfg.required_groups = []
        cfg.user_get = None
        return cfg

    def _run(self, patches: dict, profile: dict, app_context: MagicMock):
        """Apply all patches and call parse_user_data with a minimal Flask app context."""
        with (
            patch("howler.services.user_service.datastore", patches["howler.services.user_service.datastore"]),
            patch("howler.services.user_service.parse_profile", patches["howler.services.user_service.parse_profile"]),
            patch(
                "howler.services.user_service.get_dynamic_classification",
                patches["howler.services.user_service.get_dynamic_classification"],
            ),
            patch("howler.services.user_service.config", patches["howler.services.user_service.config"]),
            patch("howler.services.user_service.current_app", app_context),
            patch("howler.services.user_service.request", MagicMock(args={})),
            patch(
                "howler.services.user_service.add_access_control",
                wraps=lambda u: u.update({"access_control": "mock_acl"}),
            ) as mock_aac,
            patch("howler.services.user_service.User", MagicMock()),
        ):
            user_service.parse_user_data({"sub": "abc"}, "test_provider", skip_setup=True)
            return mock_aac

    def _make_app(self):
        oauth_mock = MagicMock()
        oauth_mock.parse_id_token = None
        app = MagicMock()
        app.extensions = {
            "authlib.integrations.flask_client": MagicMock(create_client=MagicMock(return_value=oauth_mock))
        }
        return app

    def test_changed_user_triggers_add_access_control_and_save(self):
        """When existing user data differs from the OAuth profile, add_access_control and save are called."""
        existing = _make_existing_user(name="Old Name")  # name differs from profile
        profile = _make_profile()  # name = "Alice Example"
        storage = _mock_storage(existing)
        provider_config = self._provider_config()
        patches = _base_patches(storage, profile, provider_config)
        app = self._make_app()

        mock_aac = self._run(patches, profile, app)

        mock_aac.assert_called_once()
        storage.user.save.assert_called()

    def test_unchanged_user_without_access_control_triggers_save(self):
        """When existing user is up-to-date but lacks access_control, add_access_control and save are called."""
        profile = _make_profile()
        existing = _make_existing_user()  # identical to profile, no access_control key
        storage = _mock_storage(existing)
        provider_config = self._provider_config()
        patches = _base_patches(storage, profile, provider_config)
        app = self._make_app()

        mock_aac = self._run(patches, profile, app)

        mock_aac.assert_called_once()
        storage.user.save.assert_called()

    def test_unchanged_user_with_access_control_skips_save(self):
        """When existing user is up-to-date and has access_control, no save occurs."""
        profile = _make_profile()
        existing = _make_existing_user(access_control="(__access_grp1__:__EMPTY__) AND __access_lvl__:[0 TO 100]")
        storage = _mock_storage(existing)
        provider_config = self._provider_config()
        patches = _base_patches(storage, profile, provider_config)
        app = self._make_app()

        with (
            patch("howler.services.user_service.datastore", patches["howler.services.user_service.datastore"]),
            patch("howler.services.user_service.parse_profile", patches["howler.services.user_service.parse_profile"]),
            patch(
                "howler.services.user_service.get_dynamic_classification",
                patches["howler.services.user_service.get_dynamic_classification"],
            ),
            patch("howler.services.user_service.config", patches["howler.services.user_service.config"]),
            patch("howler.services.user_service.current_app", app),
            patch("howler.services.user_service.request", MagicMock(args={})),
            patch("howler.services.user_service.add_access_control") as mock_aac,
            patch("howler.services.user_service.User", MagicMock()),
        ):
            user_service.parse_user_data({"sub": "abc"}, "test_provider", skip_setup=True)

        mock_aac.assert_not_called()
        storage.user.save.assert_not_called()


def _save_user_account(existing: dict[str, Any], updated: dict[str, Any], actor: dict[str, Any], **aac_kwargs: Any):
    """Run save_user_account with mocked storage and return (result, add_access_control mock, saved doc)."""
    storage = MagicMock()
    storage.user.get.return_value = existing
    storage.user.save.return_value = True
    fake_user_cls = MagicMock()
    fake_user_cls.model_validate.return_value.as_primitives.return_value = dict(updated)

    with (
        patch("howler.services.user_service.datastore", return_value=storage),
        patch("howler.services.user_service.User", fake_user_cls),
        patch("howler.services.user_service.add_access_control", **aac_kwargs) as mock_aac,
    ):
        result = user_service.save_user_account(existing["uname"], updated, SimpleNamespace(**actor))

    saved = storage.user.save.call_args.args[1] if storage.user.save.called else None
    return result, mock_aac, saved


ALICE = {"uname": "alice", "type": ["user"]}
ROOT = {"uname": "root", "type": ["admin"]}
ADMIN_TYPES = {"uname": "root", "type": ["admin", "user"]}
CUSTOM_ACL = "__access_lvl__:[0 TO 100] AND howler.analytic:allowed"


class TestSaveUserAccountAccessControl:
    """Ensure saving a user account refreshes its derived access_control filter."""

    def test_save_user_account_calls_add_access_control(self):
        result, mock_aac, saved = _save_user_account(
            _make_existing_user(classification="UNRESTRICTED"),
            _make_existing_user(classification="RESTRICTED"),
            {"uname": "admin", "type": ["admin"]},
            wraps=lambda u: u.update({"access_control": "derived-acl"}),
        )

        assert result is True
        mock_aac.assert_called_once()
        assert saved["access_control"] == "derived-acl"

    def test_save_user_account_refreshes_previous_derived_filter_on_classification_change(self):
        """A resubmitted derived filter follows the new classification instead of being kept as custom."""
        _, previous = user_service.build_access_control("UNRESTRICTED")
        _, mock_aac, saved = _save_user_account(
            _make_existing_user(classification="UNRESTRICTED", access_control=previous),
            _make_existing_user(classification="RESTRICTED", access_control=previous),
            ROOT,
            wraps=lambda u: u.update({"access_control": "derived-acl"}),
        )

        mock_aac.assert_called_once()
        assert saved["access_control"] == "derived-acl"

    @pytest.mark.parametrize(
        ("existing", "updated", "actor", "expected_acl"),
        [
            # A classification change keeps an unchanged custom filter.
            (
                _make_existing_user(classification="UNRESTRICTED", access_control=CUSTOM_ACL),
                _make_existing_user(classification="RESTRICTED", access_control=CUSTOM_ACL),
                ROOT,
                CUSTOM_ACL,
            ),
            # Self-update keeps a custom filter.
            (
                _make_existing_user(name="Alice Old", access_control=CUSTOM_ACL),
                _make_existing_user(name="Alice New", access_control=CUSTOM_ACL),
                ALICE,
                CUSTOM_ACL,
            ),
            # Admin accounts never receive a derived filter.
            (
                _make_existing_user(**ADMIN_TYPES, classification="UNRESTRICTED"),
                _make_existing_user(**ADMIN_TYPES, name="Root Admin", classification="UNRESTRICTED"),
                ROOT,
                None,
            ),
            # Admin accounts keep an explicit filter.
            (
                _make_existing_user(**ADMIN_TYPES, access_control="howler.analytic:allowed"),
                _make_existing_user(**ADMIN_TYPES, name="Root Admin", access_control="howler.analytic:allowed"),
                ROOT,
                "howler.analytic:allowed",
            ),
            # An admin-set explicit filter on a user wins over the derived one.
            (
                _make_existing_user(classification="UNRESTRICTED"),
                _make_existing_user(classification="RESTRICTED", access_control=CUSTOM_ACL),
                {"uname": "admin", "type": ["admin"]},
                CUSTOM_ACL,
            ),
        ],
    )
    def test_save_user_account_preserves_access_control(self, existing, updated, actor, expected_acl):
        result, mock_aac, saved = _save_user_account(existing, updated, actor)

        assert result is True
        mock_aac.assert_not_called()
        assert saved.get("access_control") == expected_acl

    def test_save_user_account_rejects_non_admin_injecting_missing_access_control(self):
        with pytest.raises(AccessDeniedException, match="access_control"):
            _save_user_account(_make_existing_user(), _make_existing_user(access_control="id:*"), ALICE)


class TestResolveUserAccessControl:
    """Ensure missing access_control fails closed for non-admins while admins bypass."""

    def test_returns_none_for_none_user(self):
        assert user_service.resolve_user_access_control(None) is None

    @pytest.mark.parametrize("stored", ["howler.id:abc", "howler.id:*", "derived-acl"])
    @pytest.mark.parametrize(
        ("user_type", "enforce", "expected"),
        [(["user"], True, "derived-acl"), (["user"], False, None), (["admin"], True, None), (["admin"], False, None)],
    )
    def test_ignores_stored_filter(self, stored, user_type, enforce, expected):
        """A stored filter neither narrows nor widens access, for admins or non-admins."""
        user = {"uname": "alice", "type": user_type, "classification": "UNRESTRICTED", "access_control": stored}
        with (
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")),
        ):
            mock_cls.enforce = enforce
            assert user_service.resolve_user_access_control(user) == expected

    def test_admin_without_stored_filter_bypasses_classification(self):
        admin = {"uname": "root", "type": ["admin"], "classification": "UNRESTRICTED", "access_control": None}
        assert user_service.resolve_user_access_control(admin) is None

    @pytest.mark.parametrize(
        ("reader", "expected_arg"),
        [
            ({"uname": "legacy", "type": ["user"], "classification": None, "access_control": None}, None),
            (
                {"uname": "legacy", "type": ["user"], "classification": "RESTRICTED", "access_control": None},
                "RESTRICTED",
            ),
            (
                MagicMock(
                    access_control=None, type=["user"], classification=type("_C", (), {"__str__": lambda _: "R"})()
                ),
                "R",
            ),
        ],
    )
    def test_non_admin_without_stored_filter_fails_closed_to_classification(self, reader, expected_arg):
        with (
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")) as mock_b,
        ):
            mock_cls.enforce = True
            assert user_service.resolve_user_access_control(reader) == "derived-acl"
        mock_b.assert_called_once_with(expected_arg)

    def test_non_admin_without_stored_filter_returns_none_when_enforce_disabled(self):
        reader = {"uname": "legacy", "type": ["user"], "classification": "UNRESTRICTED", "access_control": None}
        with patch("howler.services.user_service.CLASSIFICATION") as mock_cls:
            mock_cls.enforce = False
            assert user_service.resolve_user_access_control(reader) is None


class TestMatchesAccessControl:
    """Ensure documents are not checked against a filter stored on the user."""

    def test_skips_exists_when_no_filter_or_admin_without_stored_filter(self):
        collection = MagicMock(name="hit")
        admin = {"uname": "root", "type": ["admin"], "classification": "UNRESTRICTED", "access_control": None}

        assert user_service.matches_access_control(None, lambda: collection, "doc-1") is True
        assert user_service.matches_access_control(admin, lambda: collection, "doc-1") is True
        collection.exists.assert_not_called()

    def test_skips_exists_for_derived_classification_filter_when_enforced(self):
        collection = MagicMock(name="hit")
        reader = {"uname": "alice", "type": ["user"], "classification": "RESTRICTED", "access_control": "derived-acl"}

        with (
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")),
        ):
            mock_cls.enforce = True
            assert user_service.matches_access_control(reader, lambda: collection, "doc-1") is True

        collection.exists.assert_not_called()

    @pytest.mark.parametrize("enforce", [True, False])
    @pytest.mark.parametrize("user_type", [["user"], ["admin"]])
    def test_ignores_stored_filter(self, enforce, user_type):
        collection = MagicMock(name="hit")
        collection.exists.return_value = False
        reader = {
            "uname": "alice",
            "type": user_type,
            "classification": "UNRESTRICTED",
            "access_control": "howler.analytic:allowed",
        }

        with (
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")),
        ):
            mock_cls.enforce = enforce
            assert user_service.matches_access_control(reader, lambda: collection, "doc-1", version="v1") is True


class TestAddUserAccountAccessControl:
    """Ensure add_user_account skips derived access_control for admins and explicit filters."""

    def _call_add_user(self, payload: dict[str, Any]):
        from flask import Flask

        from howler.api.v1 import user as user_api

        storage = MagicMock()
        storage.user.get.return_value = None
        storage.user.save.return_value = True

        app = Flask(__name__)
        with (
            app.test_request_context(f"/api/v1/user/{payload['uname']}", method="POST", json=payload),
            patch("howler.api.v1.user.datastore", return_value=storage),
            patch("howler.api.v1.user.user_service.get_dynamic_classification", return_value=payload["classification"]),
            patch(
                "howler.api.v1.user.User.model_validate",
                side_effect=lambda d: MagicMock(as_primitives=lambda: dict(d)),
            ),
            patch("howler.api.v1.user.user_service.add_access_control") as mock_aac,
            patch("howler.api.v1.user.ok", side_effect=lambda body: body),
        ):
            resp = cast(Any, user_api.add_user_account).__wrapped__.__wrapped__(payload["uname"], refresh=None)

        return resp, mock_aac, storage.user.save.call_args.args[1]

    @pytest.mark.parametrize(
        ("payload", "derived", "expected_acl"),
        [
            ({"uname": "new_admin", "type": ["admin", "user"]}, False, None),
            (
                {"uname": "new_admin", "type": ["admin", "user"], "access_control": "howler.analytic:allowed"},
                False,
                "howler.analytic:allowed",
            ),
            ({"uname": "new_user", "type": ["user"]}, True, None),
        ],
    )
    def test_add_user_access_control(self, payload, derived, expected_acl):
        resp, mock_aac, saved = self._call_add_user({"name": "New", "classification": "UNRESTRICTED", **payload})
        assert resp == {"success": True}
        assert mock_aac.called is derived
        if not derived:
            assert saved.get("access_control") == expected_acl


def test_convert_user_preserves_public_apikey_expiry_shape():
    user = User.model_validate(
        {
            "uname": "alice",
            "name": "Alice",
            "password": "hash",
            "apikeys": {
                "no-expiry": {"acl": ["R"], "password": "key-hash"},
                "expires": {"acl": ["R", "W"], "password": "key-hash", "expiry_date": "2025-01-01T00:00:00Z"},
            },
        }
    )
    storage = MagicMock()
    storage.user.get.return_value = user
    with patch.object(user_service, "datastore", return_value=storage):
        response = user_service.convert_user(user)
    assert ("no-expiry", ["R"], None) in response["apikeys"]
    assert ("expires", ["R", "W"], "2025-01-01T00:00:00.000000Z") in response["apikeys"]


def test_set_user_account_protects_server_managed_fields():
    from howler.api.v1.user import set_user_account

    current = User.model_validate(
        {
            "uname": "alice",
            "name": "Alice",
            "email": "alice@example.com",
            "password": "password-hash",
            "type": ["user"],
            "groups": ["USERS"],
            "api_quota": 25,
            "apikeys": {"key-id": {"acl": ["R"], "password": "api-key-hash"}},
        }
    ).as_primitives()
    storage = MagicMock()
    storage.user.get.return_value = current
    storage.user.save.return_value = True
    payload = {
        **{k: v for k, v in current.items() if k not in ("password", "type")},
        "name": "Alice Updated",
        "roles": ["user", "admin"],
        "username": "alice",
        "has_password": True,
        "api_quota": 9999,
        "apikeys": [("attacker", ["R", "W"])],
    }
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"

    def req(body):
        return app.test_request_context(
            "/api/v1/user/alice", method="PUT", headers={"Authorization": "Bearer test-token"}, json=body
        )

    with (
        req(payload),
        patch(
            "howler.security.login.auth_service.bearer_auth",
            return_value=(User.model_validate(current), ["R", "W", "E"]),
        ),
        patch("howler.security.login.audit"),
        patch("howler.api.v1.user.datastore", return_value=storage),
        patch.object(user_service, "datastore", return_value=storage),
        patch("howler.api.v1.user.config", MagicMock()),
        patch.object(user_service, "get_dynamic_classification", return_value=current["classification"]),
    ):
        assert set_user_account("alice").status_code == 200
        saved = storage.user.save.call_args.args[1]
        assert saved["name"] == "Alice Updated"
        assert all(saved[k] == current[k] for k in ("uname", "type", "api_quota", "apikeys", "password"))
        assert "roles" not in saved and "username" not in saved
        storage.user.save.reset_mock()
        with pytest.raises(AccessDeniedException, match="change the username"):
            user_service.save_user_account(
                "alice",
                {**current, "roles": ["user"], "username": "alice", "uname": "mallory"},
                User.model_validate(current),
            )
        with req({**payload, "uname": "mallory"}):
            assert set_user_account("alice").status_code == 400
        storage.user.save.assert_not_called()
