from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask import Flask

from howler.common.exceptions import ForbiddenException, InvalidDataException
from howler.models.view import View
from howler.services import permission_service


class DummyOwnership:
    def __init__(self, *, owner="owner", admins=None, members=None):
        self.dummyownership_id = "dummy-id"
        self.owner = owner
        self.admins = admins or []
        self.members = members or []

    def as_primitives(self):
        return {
            "dummyownership_id": self.dummyownership_id,
            "owner": self.owner,
            "admins": self.admins,
            "members": self.members,
        }


@pytest.fixture(scope="module")
def app():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")

    return app


def make_user(uname="owner", user_types=None):
    return SimpleNamespace(uname=uname, type=user_types or [])


def mock_datastore(monkeypatch, ownership):
    collection = MagicMock()
    collection.get.return_value = (ownership, "dummy-version")

    user_collection = MagicMock()
    user_collection.exists.return_value = True

    storage = MagicMock()
    storage.__getitem__.side_effect = lambda index: collection
    storage.user = user_collection
    monkeypatch.setattr(permission_service, "datastore", lambda: storage)

    return collection, user_collection


def test_is_allowed_to_change_allows_global_admin():
    assert permission_service._is_allowed_to_change("owner", make_user("analyst", ["admin"]), DummyOwnership())


def test_is_allowed_to_change_rejects_user_without_object_privileges():
    assert not permission_service._is_allowed_to_change("members", make_user("analyst"), DummyOwnership())


def test_is_allowed_to_change_rejects_local_admin_owner_transfer():
    ownership = DummyOwnership(admins=["admin"])

    assert not permission_service._is_allowed_to_change("owner", make_user("admin"), ownership)


def test_is_allowed_to_change_allows_owner_and_local_admin_updates():
    ownership = DummyOwnership(admins=["admin"])

    assert permission_service._is_allowed_to_change("owner", make_user(), ownership)
    assert permission_service._is_allowed_to_change("members", make_user("admin"), ownership)


def test_build_permissions_request_returns_valid_payload(app):
    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        permission_request = permission_service._build_permissions_request()

    assert permission_request[0].privilege == "members"
    assert permission_request[0].user_id == "analyst"


def test_build_permissions_request_rejects_non_object_payload(app):
    with app.test_request_context(json={"privilege": "members", "user_id": "analyst"}):
        with pytest.raises(InvalidDataException, match="Request body must be a JSON array"):
            permission_service._build_permissions_request()


def test_build_permissions_request_maps_model_validation_errors(app, monkeypatch):
    def raise_value_error(payload):
        raise ValueError("invalid payload")

    monkeypatch.setattr(
        permission_service,
        "PermissionRequest",
        SimpleNamespace(model_validate=raise_value_error),
    )

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        with pytest.raises(InvalidDataException, match="invalid payload"):
            permission_service._build_permissions_request()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        [{"privilege": "members", "user_id": ""}],
        [{"privilege": "members"}],
    ],
)
def test_build_permissions_request_rejects_empty_user_id(app, payload):
    with app.test_request_context(json=payload):
        with pytest.raises(InvalidDataException, match="user_id|at least one permission"):
            permission_service._build_permissions_request()


@pytest.mark.parametrize("operation", [permission_service.give_privileges, permission_service.remove_privileges])
def test_permission_operations_reject_empty_user_id(app, monkeypatch, operation):
    collection, _ = mock_datastore(monkeypatch, DummyOwnership(members=["analyst"]))

    with app.test_request_context(json=[{"privilege": "members", "user_id": ""}]):
        with pytest.raises(InvalidDataException, match="user_id"):
            operation("dummy-id", make_user(), DummyOwnership)

    collection.save.assert_not_called()


def test_give_privilege_rejects_missing_object(app, monkeypatch):
    collection, _ = mock_datastore(monkeypatch, None)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        with pytest.raises(InvalidDataException, match="Dummyownership dummy-id does not exist"):
            permission_service.give_privileges("dummy-id", make_user(), DummyOwnership)

    collection.save.assert_not_called()


def test_give_privilege_rejects_unauthorized_requester(app, monkeypatch):
    ownership = DummyOwnership()
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        with pytest.raises(ForbiddenException, match="not allowed"):
            permission_service.give_privileges("dummy-id", make_user("other"), DummyOwnership)

    collection.save.assert_not_called()


def test_give_privilege_transfers_owner(app, monkeypatch):
    ownership = DummyOwnership()
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "owner", "user_id": "new-owner"}]):
        result = permission_service.give_privileges("dummy-id", make_user(), DummyOwnership, refresh="wait_for")

    assert result["owner"] == "new-owner"
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh="wait_for")


@pytest.mark.parametrize(
    ("requested_privilege", "existing_privilege"),
    [("admins", "members"), ("members", "admins")],
)
def test_give_privilege_switches_non_owner_privilege(app, monkeypatch, requested_privilege, existing_privilege):
    ownership = DummyOwnership(**{existing_privilege: ["analyst"]})
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": requested_privilege, "user_id": "analyst"}]):
        result = permission_service.give_privileges("dummy-id", make_user(), DummyOwnership)

    assert result[existing_privilege] == []
    assert result[requested_privilege] == ["analyst"]
    assert result["owner"] == "owner"
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh=None)


def test_give_privilege_does_not_implicitly_remove_owner(app, monkeypatch):
    ownership = DummyOwnership()
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "owner"}]):
        result = permission_service.give_privileges("dummy-id", make_user(), DummyOwnership)

    assert result["owner"] == "owner"
    assert result["members"] == ["owner"]
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh=None)


@pytest.mark.parametrize(
    ("existing_members", "user_exists", "expected_message"),
    [
        ([], False, "User analyst does not exist"),
        (["analyst"], True, "User analyst already has permission members"),
    ],
)
def test_give_privilege_rejects_invalid_entries(app, monkeypatch, existing_members, user_exists, expected_message):
    ownership = DummyOwnership(members=existing_members)
    collection, user_collection = mock_datastore(monkeypatch, ownership)
    user_collection.exists.return_value = user_exists

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        with pytest.raises(InvalidDataException, match=expected_message):
            permission_service.give_privileges("dummy-id", make_user(), DummyOwnership)

    collection.save.assert_not_called()


def test_give_privilege_adds_multiple_users_with_independent_privileges(app, monkeypatch):
    ownership = DummyOwnership()
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(
        json=[
            {"privilege": "members", "user_id": "one"},
            {"privilege": "admins", "user_id": "two"},
        ]
    ):
        result = permission_service.give_privileges("dummy-id", make_user(), DummyOwnership, refresh="true")

    assert result["members"] == ["one"]
    assert result["admins"] == ["two"]
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh="true")


def test_give_privilege_rejects_duplicate_privilege(app, monkeypatch):
    ownership = DummyOwnership(members=["analyst"])
    collection, user_collection = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        with pytest.raises(InvalidDataException, match="already has permission members"):
            permission_service.give_privileges("dummy-id", make_user(), DummyOwnership)

    user_collection.exists.assert_called_once_with("analyst")
    collection.save.assert_not_called()


def test_give_privilege_validates_the_entire_batch_before_applying(app, monkeypatch):
    ownership = DummyOwnership()
    collection, user_collection = mock_datastore(monkeypatch, ownership)
    user_collection.exists.side_effect = lambda user_id: user_id == "one"

    with app.test_request_context(
        json=[
            {"privilege": "members", "user_id": "one"},
            {"privilege": "admins", "user_id": "missing"},
        ]
    ):
        with pytest.raises(InvalidDataException, match="User missing does not exist"):
            permission_service.give_privileges("dummy-id", make_user(), DummyOwnership)

    assert ownership.members == []
    assert ownership.admins == []
    collection.save.assert_not_called()


def test_remove_privilege_rejects_missing_object(app, monkeypatch):
    collection, _ = mock_datastore(monkeypatch, None)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        with pytest.raises(InvalidDataException, match="Dummyownership dummy-id does not exist"):
            permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership)

    collection.save.assert_not_called()


def test_remove_privilege_rejects_unauthorized_requester(app, monkeypatch):
    ownership = DummyOwnership(members=["analyst"])
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        with pytest.raises(ForbiddenException, match="not allowed"):
            permission_service.remove_privileges("dummy-id", make_user("other"), DummyOwnership)

    collection.save.assert_not_called()


def test_remove_privilege_rejects_owner_removal(app, monkeypatch):
    ownership = DummyOwnership()
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "owner", "user_id": "owner"}]):
        with pytest.raises(InvalidDataException, match="Only transfer is allowed"):
            permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership)

    collection.save.assert_not_called()


@pytest.mark.parametrize(
    ("privilege", "ownership"),
    [
        ("admins", DummyOwnership(admins=[])),
        ("members", DummyOwnership(members=[])),
    ],
)
def test_remove_privilege_requires_existing_privilege(app, monkeypatch, privilege, ownership):
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": privilege, "user_id": "analyst"}]):
        with pytest.raises(InvalidDataException, match=f"does not have the '{privilege}' privilege"):
            permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership)

    collection.save.assert_not_called()


def test_remove_privilege_removes_missing_target_user_without_validating_user(app, monkeypatch):
    ownership = DummyOwnership(members=["analyst"])
    collection, user_collection = mock_datastore(monkeypatch, ownership)
    user_collection.exists.return_value = False

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        result = permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership)

    assert result["members"] == []
    user_collection.exists.assert_not_called()
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh=None)


def test_remove_privilege_uses_the_privilege_collection_for_removal(app, monkeypatch):
    ownership = DummyOwnership(members=["analyst"])
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        result = permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership)

    assert result["members"] == []
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh=None)


@pytest.mark.parametrize("privilege", ["admins", "members"])
def test_remove_privilege_removes_users_and_saves(app, monkeypatch, privilege):
    ownership = DummyOwnership(
        admins=["analyst"] if privilege == "admins" else [],
        members=["analyst"] if privilege == "members" else [],
    )
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": privilege, "user_id": "analyst"}]):
        result = permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership, refresh="wait_for")

    assert result[privilege] == []
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh="wait_for")


def test_remove_privilege_removes_user(app, monkeypatch):
    ownership = DummyOwnership(members=["analyst"])
    collection, user_collection = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(json=[{"privilege": "members", "user_id": "analyst"}]):
        result = permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership)

    assert result["members"] == []
    user_collection.exists.assert_not_called()
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh=None)


def test_remove_privilege_removes_multiple_users(app, monkeypatch):
    ownership = DummyOwnership(members=["one", "two"])
    collection, _ = mock_datastore(monkeypatch, ownership)

    with app.test_request_context(
        json=[
            {"privilege": "members", "user_id": "one"},
            {"privilege": "members", "user_id": "two"},
        ]
    ):
        result = permission_service.remove_privileges("dummy-id", make_user(), DummyOwnership)

    assert result["members"] == []
    collection.save.assert_called_once_with("dummy-id", ownership, version="dummy-version", refresh=None)


def test_permission_operations_support_finalized_ownership_model(app, monkeypatch):
    view = View(
        owner="owner",
        title="Team View",
        query="howler.id:*",
        type="personal",
        admins=["existing-admin"],
        members=["analyst"],
    )
    collection, _ = mock_datastore(monkeypatch, view)

    # Grant and switch privileges (members -> admins) on a real non-subscriptable model.
    with app.test_request_context(
        json=[
            {"privilege": "admins", "user_id": "analyst"},
            {"privilege": "members", "user_id": "viewer"},
        ]
    ):
        granted = permission_service.give_privileges(view.view_id, make_user("owner"), View, refresh="wait_for")

    assert granted["admins"] == ["existing-admin", "analyst"]
    assert granted["members"] == ["viewer"]
    collection.save.assert_called_with(view.view_id, view, version="dummy-version", refresh="wait_for")

    # Transfer ownership and verify new owner is removed from admins/members.
    with app.test_request_context(json=[{"privilege": "owner", "user_id": "analyst"}]):
        transferred = permission_service.give_privileges(view.view_id, make_user("owner"), View)

    assert transferred["owner"] == "analyst"
    assert transferred["admins"] == ["existing-admin"]
    assert transferred["members"] == ["viewer"]
    collection.save.assert_called_with(view.view_id, view, version="dummy-version", refresh=None)

    # Revoke privileges using the new owner.
    with app.test_request_context(
        json=[
            {"privilege": "admins", "user_id": "existing-admin"},
            {"privilege": "members", "user_id": "viewer"},
        ]
    ):
        revoked = permission_service.remove_privileges(view.view_id, make_user("analyst"), View, refresh="true")

    assert revoked["admins"] == []
    assert revoked["members"] == []
    collection.save.assert_called_with(view.view_id, view, version="dummy-version", refresh="true")
