"""Unit tests for the access_control path in user_service.parse_user_data.

Specifically tests the three branches that govern whether add_access_control()
is called and the user is saved after OAuth profile sync:

  1. User data changed -> add_access_control + save
  2. User data unchanged, access_control missing -> add_access_control + save
  3. User data unchanged, access_control already present -> no save

The tests mock every collaborator (datastore, parse_profile, etc.) so no
running server or Elasticsearch is required.
"""

from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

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
    storage.user.get_if_exists.return_value = existing
    storage.user.save.return_value = True
    fake_user_cls = MagicMock()
    fake_user_cls.return_value.as_primitives.return_value = dict(updated)

    with (
        patch("howler.services.user_service.datastore", return_value=storage),
        patch("howler.services.user_service.User", fake_user_cls),
        patch("howler.services.user_service.add_access_control", **aac_kwargs) as mock_aac,
    ):
        result = user_service.save_user_account(existing["uname"], updated, actor)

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
        from howler.common.exceptions import AccessDeniedException

        with pytest.raises(AccessDeniedException, match="access_control"):
            _save_user_account(_make_existing_user(), _make_existing_user(access_control="id:*"), ALICE)


class TestResolveUserAccessControl:
    """Ensure missing access_control fails closed for non-admins while admins bypass."""

    def test_returns_none_for_none_user(self):
        assert user_service.resolve_user_access_control(None) is None

    def test_preserves_stored_filter_including_for_admin(self):
        admin = {"uname": "root", "type": ["admin"], "access_control": "howler.id:abc"}
        assert user_service.resolve_user_access_control(admin) == "howler.id:abc"

    def test_non_admin_stored_filter_only_narrows_classification(self):
        reader = {"uname": "alice", "type": ["user"], "access_control": "howler.analytic:allowed"}
        with patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")):
            assert user_service.resolve_user_access_control(reader) == "(derived-acl) AND (howler.analytic:allowed)"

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


CUSTOM_READER = {
    "uname": "alice",
    "type": ["user"],
    "classification": "UNRESTRICTED",
    "access_control": "howler.analytic:allowed",
}


class TestMatchesAccessControl:
    """Ensure custom access_control predicates are evaluated against Elasticsearch."""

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

    @pytest.mark.parametrize(("enforce", "user_type"), [(True, ["admin"]), (False, ["user"]), (False, ["admin"])])
    def test_evaluates_stored_standard_filter_without_enforced_derivation(self, enforce, user_type):
        """The classification check does not restrict these users, so their stored filter must be queried."""
        collection = MagicMock(name="hit")
        collection.exists.return_value = False
        reader = {"uname": "oauth", "type": user_type, "classification": "RESTRICTED", "access_control": "derived-acl"}

        with (
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")),
        ):
            mock_cls.enforce = enforce
            assert user_service.matches_access_control(reader, lambda: collection, "doc-1", version="v1") is False

        collection.exists.assert_called_once_with("doc-1", access_control="derived-acl", version="v1")

    def test_checks_exists_for_custom_filter_and_fails_closed_without_doc_id(self):
        collection = MagicMock(name="hit")
        collection.name = "hit"
        collection.exists.return_value = False
        reader = dict(CUSTOM_READER)

        with (
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")),
        ):
            mock_cls.enforce = True
            assert user_service.matches_access_control(reader, lambda: collection, None) is False
            collection.exists.assert_not_called()
            assert user_service.matches_access_control(reader, lambda: collection, "doc-1") is False

        collection.exists.assert_called_once_with(
            "doc-1", access_control="(derived-acl) AND (howler.analytic:allowed)", version=None
        )

    def test_passes_version_and_caches_per_version(self):
        from howler.utils.dispatch_context import dispatch_cache_scope

        collection = MagicMock(name="hit")
        collection.name = "hit"
        collection.exists.side_effect = lambda _id, access_control, version: version == "v2"

        with (
            dispatch_cache_scope(),
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")),
        ):
            mock_cls.enforce = True
            match = user_service.matches_access_control
            assert match(CUSTOM_READER, lambda: collection, "doc-1", version="v1", use_dispatch_cache=True) is False
            assert match(CUSTOM_READER, lambda: collection, "doc-1", version="v2", use_dispatch_cache=True) is True

        assert [c.kwargs["version"] for c in collection.exists.call_args_list] == ["v1", "v2"]

    def test_checks_exists_for_admin_with_explicit_filter(self):
        collection = MagicMock(name="hit")
        collection.name = "hit"
        collection.exists.return_value = True
        admin = {**CUSTOM_READER, "uname": "root", "type": ["admin"]}

        assert user_service.matches_access_control(admin, lambda: collection, "doc-1") is True
        collection.exists.assert_called_once_with("doc-1", access_control="howler.analytic:allowed", version=None)

    def test_caches_custom_filter_lookup_within_dispatch_scope(self):
        from howler.utils.dispatch_context import dispatch_cache_scope

        collection = MagicMock(name="hit")
        collection.name = "hit"
        collection.exists.return_value = True
        reader = dict(CUSTOM_READER)

        with (
            dispatch_cache_scope(),
            patch("howler.services.user_service.CLASSIFICATION") as mock_cls,
            patch("howler.services.user_service.build_access_control", return_value=({}, "derived-acl")),
        ):
            mock_cls.enforce = True
            assert user_service.matches_access_control(reader, lambda: collection, "doc-1", use_dispatch_cache=True)
            assert user_service.matches_access_control(reader, lambda: collection, "doc-1", use_dispatch_cache=True)

        collection.exists.assert_called_once_with(
            "doc-1", access_control="(derived-acl) AND (howler.analytic:allowed)", version=None
        )


class TestAddUserAccountAccessControl:
    """Ensure add_user_account skips derived access_control for admins and explicit filters."""

    def _call_add_user(self, payload: dict[str, Any]):
        from flask import Flask

        from howler.api.v1 import user as user_api

        storage = MagicMock()
        storage.user.get_if_exists.return_value = None
        storage.user.save.return_value = True

        app = Flask(__name__)
        with (
            app.test_request_context(f"/api/v1/user/{payload['uname']}", method="POST", json=payload),
            patch("howler.api.v1.user.datastore", return_value=storage),
            patch("howler.api.v1.user.user_service.get_dynamic_classification", return_value=payload["classification"]),
            patch("howler.api.v1.user.User", side_effect=lambda d: MagicMock(as_primitives=lambda: dict(d))),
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
