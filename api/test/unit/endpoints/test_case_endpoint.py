import uuid
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.common.exceptions import (
    HowlerRuntimeError,
    InvalidDataException,
    NotFoundException,
    ResourceExists,
)
from howler.datastore.exceptions import DataStoreException, VersionConflictException
from howler.models.case import Case
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj
from test.utils.fake_datastore import FakeDatastore


@pytest.fixture(autouse=True)
def mock_quota_tracker(monkeypatch: pytest.MonkeyPatch):
    quota_tracker = MagicMock()
    quota_tracker.begin.return_value = True
    monkeypatch.setattr("howler.security.login.QUOTA_TRACKER", quota_tracker)
    monkeypatch.setattr("howler.api.QUOTA_TRACKER", MagicMock())
    monkeypatch.setattr("howler.security.login.audit", MagicMock())
    monkeypatch.setattr("howler.api.v2.case.comms_service", MagicMock())


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")
    return app


def _build_user(user_type: list[str] | None = None) -> User:
    user_data: User = random_model_obj(User)
    user_data.type = user_type or ["admin", "user"]

    # The randomizer draws unames from ["admin", "user", "shawnh"], which are
    # real fixture users whose Redis quota slots get exhausted by integration
    # tests. Force a unique uname so this ephemeral test user never collides.
    user_data.uname = f"test_{uuid.uuid4().hex[:12]}"
    user_data.api_quota = 1000
    user_data.is_active = True

    return user_data


def _build_case(case_id: str = "case-001") -> Case:
    case = Case.model_validate({"case_id": case_id, "title": "Test Case", "summary": "S"})
    object.__setattr__(case, "save", MagicMock())
    return case


@pytest.fixture
def stored_case():
    """A case in the fake datastore, with the version it was stored at."""
    ds = FakeDatastore()
    case = Case.model_validate({"case_id": "case-001", "title": "Test Case", "summary": "S"})
    version = ds.case.save(case.case_id, case)
    ds.case.writes.clear()
    with patch("howler.models.mixins.datastore", return_value=ds):
        yield ds, case, version


def _mock_auth(mock_auth_service, user, priv=None):
    """Configure auth mocks so api_login passes."""
    if priv is None:
        priv = ["R", "W", "E"]
    mock_auth_service.bearer_auth = MagicMock(return_value=(user, priv))


# ---------------------------------------------------------------------------
# GET /api/v2/case/<id>
# ---------------------------------------------------------------------------


class TestGetCase:
    """Tests for the GET case endpoint."""

    @patch("howler.services.case_service.datastore")
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_get_case_success(self, mock_auth_service, mock_case_service, mock_datastore, request_context: Flask):
        """Returns 200 and the case dict when it exists."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        case_data = {
            "case_id": "case-001",
            "title": "Test Case",
            "summary": "summary",
            "overview": "overview",
            "escalation": "crisis",
        }
        mock_case_service.get_case.return_value = case_data

        with request_context.test_request_context(
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import get_case

            result: Response = get_case("case-001", record=case_data, user=user)

            assert result.status_code == 200
            body = result.get_json()
            assert body["api_response"]["case_id"] == "case-001"
            assert body["api_response"]["title"] == "Test Case"
            assert body["api_response"]["escalation"] == "crisis"
            mock_case_service.filter_case_items_by_classification.assert_called_once_with(
                case_data, user.classification
            )

    @patch("howler.services.case_service.datastore")
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_get_case_not_found(self, mock_auth_service, mock_case_service, mock_datastore, request_context: Flask):
        """Returns 404 when the case does not exist."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_case_service.get_case.side_effect = NotFoundException("Case case-001 does not exist")

        with request_context.test_request_context(
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import get_case

            result: Response = get_case("nonexistent", record=None, user=user)

            assert result.status_code == 404
            mock_case_service.filter_case_items_by_classification.assert_not_called()


# ---------------------------------------------------------------------------
# DELETE /api/v2/case/
# ---------------------------------------------------------------------------


class TestDeleteCases:
    """Tests for the DELETE cases endpoint (bulk delete via JSON list)."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_cases_no_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user, ["R", "W"])

        with request_context.test_request_context(
            method="DELETE",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import delete_cases

            result: Response = delete_cases(user=user)

            assert result.status_code == 400
            mock_case_service.delete_cases.assert_not_called()

    @patch("howler.services.case_service.datastore")
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_cases_success_admin(
        self, mock_auth_service, mock_case_service, mock_datastore, request_context: Flask
    ):
        """Admin user can delete cases and gets 204."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user, ["R", "W"])

        mock_datastore.return_value.case.exists.return_value = True

        with request_context.test_request_context(
            method="DELETE",
            json=["case-del"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import delete_cases

            result: Response = delete_cases(user=user)

            assert result.status_code == 204
            mock_case_service.delete_cases.assert_called_once_with(["case-del"], refresh=None, user=user)

    @patch("howler.services.case_service.datastore")
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_cases_not_found(self, mock_auth_service, mock_case_service, mock_datastore, request_context: Flask):
        """Returns 404 when a case ID does not exist."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user, ["R", "W"])

        mock_datastore.return_value.case.exists.return_value = False
        mock_case_service.delete_cases.return_value = False

        with request_context.test_request_context(
            method="DELETE",
            json=["nonexistent"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import delete_cases

            result: Response = delete_cases(user=user)

            assert result.status_code == 204
            mock_case_service.delete_cases.assert_called_once_with(["nonexistent"], refresh=None, user=user)

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_cases_forbidden_non_admin(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Non-admin user gets 403 when trying to delete."""
        user = _build_user(["user"])
        _mock_auth(mock_auth_service, user, ["R", "W"])

        with request_context.test_request_context(
            method="DELETE",
            json=["case-del"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import delete_cases

            result: Response = delete_cases(user=user)

            assert result.status_code == 403
            mock_case_service.delete_cases.assert_not_called()


# ---------------------------------------------------------------------------
# POST /api/v2/case/
# ---------------------------------------------------------------------------


class TestCreateCaseEndpoint:
    """Tests for the POST case endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_create_case_success(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 201 with the new case when valid data is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        expected = {"case_id": "case-new-case", "title": "New Case", "summary": "S"}
        mock_case_service.create_case.return_value = expected

        with request_context.test_request_context(
            method="POST",
            json={"title": "New Case", "summary": "S"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import create_case

            result: Response = create_case(user=user)

            assert result.status_code == 201
            body = result.get_json()
            assert body["api_response"]["case_id"] == "case-new-case"
            mock_case_service.create_case.assert_called_once_with(
                {"title": "New Case", "summary": "S"}, refresh=None, user=user
            )

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_create_case_no_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import create_case

            result: Response = create_case(user=user)

            assert result.status_code == 400
            mock_case_service.create_case.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_create_case_already_exists_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when a case with the derived ID already exists."""
        from howler.common.exceptions import ResourceExists

        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_case_service.create_case.side_effect = ResourceExists("Case already exists")

        with request_context.test_request_context(
            method="POST",
            json={"title": "Duplicate", "summary": "S"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import create_case

            result: Response = create_case(user=user)

            assert result.status_code == 400

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (HowlerRuntimeError("Maximum of 3 retries reached. Aborting ES connection"), 500),
            (DataStoreException("save failed"), 500),
            (VersionConflictException("case was modified"), 400),
        ],
    )
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_create_case_separates_outages_from_conflicts(
        self, mock_auth_service, mock_case_service, request_context: Flask, error, status
    ):
        """Returns 500 for datastore failures, and 400 for write conflicts."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_case_service.create_case.side_effect = error

        with request_context.test_request_context(
            method="POST",
            json={"title": "New Case", "summary": "S"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import create_case

            result: Response = create_case(user=user)

            assert result.status_code == status

    @pytest.mark.parametrize("invalid", [{"title": None}, {"classification": "NOT A CLASSIFICATION"}])
    @patch("howler.security.login.auth_service")
    def test_create_case_invalid_model_data_returns_400(self, mock_auth_service, request_context: Flask, invalid):
        """Returns 400 when the case fails model or classification validation."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json={"title": "New Case", "summary": "S", **invalid},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import create_case

            result: Response = create_case(user=user)

            assert result.status_code == 400


# ---------------------------------------------------------------------------
# PUT /api/v2/case/<id>
# ---------------------------------------------------------------------------


class TestUpdateCaseEndpoint:
    """Tests for the PUT case endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_update_case_success(self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 200 with updated case data when the update succeeds."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        updated = Case.model_validate(
            {
                "case_id": "case-001",
                "title": "Updated Title",
                "summary": "S",
                "overview": "O",
                "escalation": "normal",
            }
        )
        mock_case_service.update_case.return_value = updated

        with request_context.test_request_context(
            method="PUT",
            json={"title": "Updated Title"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import update_case

            result: Response = update_case("case-001", user=user)

            assert result.status_code == 200
            mock_case_service.update_case.assert_called_once_with(
                "case-001", {"title": "Updated Title"}, user, refresh=None
            )

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_update_case_not_found(self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 404 when the case does not exist."""
        from howler.common.exceptions import NotFoundException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.update_case.side_effect = NotFoundException("Case case-001 does not exist")

        with request_context.test_request_context(
            method="PUT",
            json={"title": "New"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import update_case

            result: Response = update_case("case-001", user=user)

            assert result.status_code == 404

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_update_case_no_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PUT",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import update_case

            result: Response = update_case("case-001", user=user)

            assert result.status_code == 400


# ---------------------------------------------------------------------------
# POST /api/v2/case/<id>/items — append_item
# ---------------------------------------------------------------------------


class TestAppendItemEndpoint:
    """Tests for the POST case/<id>/items endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_append_item_success(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask, stored_case
    ):
        """Returns 200 when a valid item is appended."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}
        mock_datastore.return_value.__getitem__.return_value.get.return_value = {"classification": "UNRESTRICTED"}

        mock_case_service.append_case_item.return_value = Case.model_validate(
            {"case_id": "case-001", "title": "T", "summary": "S"}
        )
        fake_ds, record, version = stored_case

        with request_context.test_request_context(
            method="POST",
            json={"type": "hit", "value": "hit-001", "name": "Hit 001"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=record, server_version=version)

            assert result.status_code == 200
            mock_case_service.append_case_item.assert_called_once()
            assert [write.version for write in fake_ds.case.writes] == [version]

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_append_item_with_path_resolves_parent(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask, stored_case
    ):
        """Resolves `path` to a parent folder id before appending."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        resolved_parent = MagicMock()
        resolved_parent.id = "folder-123"

        mock_case_service.get_parent_from_path.return_value = resolved_parent
        mock_case_service.append_case_item.return_value = Case.model_validate(
            {"case_id": "case-001", "title": "T", "summary": "S"}
        )
        fake_ds, record, version = stored_case

        with request_context.test_request_context(
            method="POST",
            json={"type": "reference", "value": "https://example.com", "name": "Example", "path": "refs/external"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=record, server_version=version)

            assert result.status_code == 200
            mock_case_service.append_case_item.assert_called_once()
            appended_item = mock_case_service.append_case_item.call_args.args[1]
            assert appended_item.parent == "folder-123"
            assert appended_item.name == "Example"
            assert "path" not in mock_case_service.append_case_item.call_args.kwargs
            assert [write.version for write in fake_ds.case.writes] == [version]

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_append_item_with_parent_skips_path_resolution(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Uses the provided parent id directly when no `path` is supplied."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.append_case_item.return_value = Case.model_validate(
            {"case_id": "case-001", "title": "T", "summary": "S"}
        )

        with request_context.test_request_context(
            method="POST",
            json={"type": "reference", "value": "https://example.com", "name": "Example", "parent": "folder-456"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == 200
            mock_case_service.get_parent_from_path.assert_not_called()

            appended_item = mock_case_service.append_case_item.call_args.args[1]
            assert appended_item.parent == "folder-456"
            assert appended_item.name == "Example"

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_append_item_invalid_json_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when the body is not valid JSON."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            data=b"not json",
            content_type="text/plain",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == 400
            mock_case_service.append_case_item.assert_not_called()

    @pytest.mark.parametrize("missing_field", ["value", "type", "name"])
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_append_item_missing_field_returns_400(
        self, mock_auth_service, mock_case_service, request_context: Flask, missing_field: str
    ):
        """Returns 400 when a required field is missing from the body."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        body = {"type": "hit", "value": "hit-001", "name": "Hit 001"}
        del body[missing_field]

        with request_context.test_request_context(
            method="POST",
            json=body,
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == 400
            assert missing_field in result.get_json()["api_error_message"]
            mock_case_service.append_case_item.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_append_item_missing_name_returns_expected_error(
        self, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns the specific API error when item name is missing."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json={"type": "hit", "value": "hit-001"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == 400
            assert result.get_json()["api_error_message"] == "Field 'name' is required"
            mock_case_service.append_case_item.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_append_item_datastore_error_returns_500(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 500 when the final case save raises DataStoreException."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}
        mock_datastore.return_value.__getitem__.return_value.get.return_value = {"classification": "UNRESTRICTED"}

        record = _build_case()
        record.save.side_effect = DataStoreException("save failed")

        with request_context.test_request_context(
            method="POST",
            json={"type": "hit", "value": "hit-001", "name": "Hit 001"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=record)

            assert result.status_code == 500

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_append_item_invalid_data_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when case_service raises InvalidDataException."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}
        mock_datastore.return_value.__getitem__.return_value.get.return_value = {"classification": "UNRESTRICTED"}

        mock_case_service.append_case_item.side_effect = InvalidDataException("bad type")

        with request_context.test_request_context(
            method="POST",
            json={"type": "hit", "value": "hit-001", "name": "Hit 001"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == 400

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (HowlerRuntimeError("Maximum of 3 retries reached. Aborting ES connection"), 500),
            (ResourceExists("An item with the same name already exists in this location."), 400),
        ],
    )
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_append_item_separates_outages_from_invalid_input(
        self, mock_auth_service, mock_case_service, request_context: Flask, error, status
    ):
        """Returns 500 when Elasticsearch retries are exhausted, and 400 for conflicting items."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_case_service.append_case_item.side_effect = error

        with request_context.test_request_context(
            method="POST",
            json={"type": "hit", "value": "hit-001", "name": "Hit 001"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == status

    @pytest.mark.parametrize("invalid", [{"type": "unknown"}, {"classification": "NOT A CLASSIFICATION"}])
    @patch("howler.security.login.auth_service")
    def test_append_item_invalid_model_data_returns_400(self, mock_auth_service, request_context: Flask, invalid):
        """Returns 400 when the item fails model or classification validation."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json={"type": "hit", "value": "hit-001", "name": "Hit 001", **invalid},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == 400

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_update_case_invalid_field_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when the service raises InvalidDataException (e.g. immutable field)."""
        from howler.common.exceptions import InvalidDataException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.update_case.side_effect = InvalidDataException("Cannot modify immutable field(s): case_id")

        with request_context.test_request_context(
            method="PUT",
            json={"case_id": "new-id"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import update_case

            result: Response = update_case("case-001", user=user)

            assert result.status_code == 400
            mock_case_service.update_case.assert_called_once_with("case-001", {"case_id": "new-id"}, user, refresh=None)


# ---------------------------------------------------------------------------
# POST /api/v2/case/hide
# ---------------------------------------------------------------------------


class TestHideCasesEndpoint:
    """Tests for the POST /hide case endpoint."""

    @patch("howler.services.case_service.datastore")
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_hide_cases_success(self, mock_auth_service, mock_case_service, mock_datastore, request_context: Flask):
        """Returns 204 when all supplied case IDs exist."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T", "summary": "S"}

        with request_context.test_request_context(
            method="POST",
            json=["case-001", "case-002"],
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import hide_cases

            result: Response = hide_cases(user=user)

            assert result.status_code == 204
            mock_case_service.hide_cases.assert_called_once_with(["case-001", "case-002"], user=user, refresh=None)

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_hide_cases_no_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when the JSON body is null (no case IDs sent)."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import hide_cases

            result: Response = hide_cases(user=user)

            assert result.status_code == 400
            mock_case_service.hide_cases.assert_not_called()

    @patch("howler.services.case_service.datastore")
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_hide_cases_nonexistent_id_returns_404(
        self, mock_auth_service, mock_case_service, mock_datastore, request_context: Flask
    ):
        """Returns 404 when a supplied case ID does not exist."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        # Only "case-001" exists
        mock_datastore.return_value.case.get.side_effect = lambda case_id, **kwargs: (
            {"case_id": case_id, "title": "T", "summary": "S"} if case_id == "case-001" else None
        )

        mock_case_service.hide_cases.return_value = None

        with request_context.test_request_context(
            method="POST",
            json=["case-001", "nonexistent"],
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import hide_cases

            result: Response = hide_cases(user=user)

            assert result.status_code == 204
            mock_case_service.hide_cases.assert_called_once_with(["case-001", "nonexistent"], user=user, refresh=None)

    @patch("howler.services.case_service.datastore")
    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_hide_cases_all_nonexistent_returns_404(
        self, mock_auth_service, mock_case_service, mock_datastore, request_context: Flask
    ):
        """Returns 404 when none of the supplied case IDs exist."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_datastore.return_value.case.get.return_value = None
        mock_case_service.hide_cases.return_value = None

        with request_context.test_request_context(
            method="POST",
            json=["ghost-1", "ghost-2"],
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import hide_cases

            result: Response = hide_cases(user=user)

            assert result.status_code == 204
            mock_case_service.hide_cases.assert_called_once_with(["ghost-1", "ghost-2"], user=user, refresh=None)


# ---------------------------------------------------------------------------
# DELETE /api/v2/case/<id>/items
# ---------------------------------------------------------------------------


class TestDeleteItemEndpoint:
    """Tests for the DELETE /<id>/items case endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_delete_item_success(self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 200 with the updated case when a single item is removed successfully."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.remove_case_items.return_value = {"case_id": "case-001", "title": "Test"}

        with request_context.test_request_context(
            method="DELETE",
            json={"ids": ["hit-001"]},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 200
            call = mock_case_service.remove_case_items.call_args
            assert call.args[0].case_id == "case-001"
            assert call.args[1] == ["hit-001"]
            assert call.kwargs == {"force": False, "refresh": None, "version": None, "user": user}

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_delete_item_multiple_values(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Calls remove_case_item once with the full list and returns 200 with the updated case."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.remove_case_items.return_value = {"case_id": "case-001", "title": "Test"}

        with request_context.test_request_context(
            method="DELETE",
            json={"ids": ["hit-001", "hit-002", "obs-003"]},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 200
            call = mock_case_service.remove_case_items.call_args
            assert call.args[0].case_id == "case-001"
            assert call.args[1] == ["hit-001", "hit-002", "obs-003"]
            assert call.kwargs == {"force": False, "refresh": None, "version": None, "user": user}

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_item_missing_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when no JSON body is sent."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 400
            mock_case_service.remove_case_items.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_item_missing_values_field_returns_400(
        self, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when the JSON body does not contain a 'ids' field."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            json={"type": "hit"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 400
            mock_case_service.remove_case_items.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_item_empty_values_list_returns_400(
        self, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when 'ids' is an empty list."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            json={"values": []},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 400
            mock_case_service.remove_case_items.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_item_values_not_a_list_returns_400(
        self, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when 'ids' is not a list."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            json={"values": "hit-001"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 400
            mock_case_service.remove_case_items.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_delete_item_not_found_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when case_service raises NotFoundException (missing item or case)."""
        from howler.common.exceptions import NotFoundException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.remove_case_items.side_effect = NotFoundException(
            "Case item(s) not found in case: missing-item"
        )

        with request_context.test_request_context(
            method="DELETE",
            json={"ids": ["missing-item"]},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 404
            call = mock_case_service.remove_case_items.call_args
            assert call.args[0].case_id == "case-001"
            assert call.args[1] == ["missing-item"]
            assert call.kwargs == {"force": False, "refresh": None, "version": None, "user": user}

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_delete_item_invalid_data_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when case_service raises InvalidDataException."""
        from howler.common.exceptions import InvalidDataException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.remove_case_items.side_effect = InvalidDataException("Invalid item data")

        with request_context.test_request_context(
            method="DELETE",
            json={"ids": ["hit-001"]},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 400

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_delete_item_datastore_error_returns_500(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 500 when case_service raises DataStoreException."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.remove_case_items.side_effect = DataStoreException("datastore failure")

        with request_context.test_request_context(
            method="DELETE",
            json={"ids": ["hit-001"]},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 500

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_item_non_bool_force_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when 'force' is present but not a boolean."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            json={"ids": ["hit-001"], "force": "yes"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 400
            assert "force" in result.get_json()["api_error_message"]
            mock_case_service.remove_case_items.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_delete_item_non_string_ids_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when 'ids' contains non-string values."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            json={"ids": [1, 2, 3]},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_item

            result: Response = delete_item("case-001", record=_build_case())

            assert result.status_code == 400
            assert "strings" in result.get_json()["api_error_message"]
            mock_case_service.remove_case_items.assert_not_called()


# ---------------------------------------------------------------------------
# PATCH /api/v2/case/<case_id>/items
# ---------------------------------------------------------------------------


class TestRenameItemEndpoint:
    """Tests for the PATCH /<case_id>/items endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_rename_item_success(self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 200 with the updated case when the rename succeeds."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        record = _build_case()
        mock_case_service.rename_case_item.return_value = _build_case()

        with request_context.test_request_context(
            method="PUT",
            json={"id": "item-uuid", "name": "Renamed Item"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=record)

            assert result.status_code == 200
            mock_case_service.rename_case_item.assert_called_once_with(record, "item-uuid", "Renamed Item", user=user)

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_rename_item_missing_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PUT",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=_build_case())

            assert result.status_code == 400
            mock_case_service.rename_case_item.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_rename_item_missing_value_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when 'id' field is missing from the body."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PUT",
            json={"name": "Renamed Item"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=_build_case())

            assert result.status_code == 400
            mock_case_service.rename_case_item.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_move_item_missing_name_or_parent_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when neither 'name' nor 'parent' is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        with request_context.test_request_context(
            method="PUT",
            json={"id": "item-uuid"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=_build_case())

            assert result.status_code == 400
            mock_case_service.rename_case_item.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_rename_item_not_found_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when case_service raises NotFoundException."""
        from howler.common.exceptions import NotFoundException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.rename_case_item.side_effect = NotFoundException("Item not found")

        with request_context.test_request_context(
            method="PUT",
            json={"id": "item-uuid", "name": "Renamed Item"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=_build_case())

            assert result.status_code == 404

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_rename_item_path_conflict_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when case_service raises InvalidDataException (path already taken)."""
        from howler.common.exceptions import InvalidDataException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.rename_case_item.side_effect = InvalidDataException("Path already taken")

        with request_context.test_request_context(
            method="PUT",
            json={"id": "item-uuid", "name": "Renamed Item"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=_build_case())

            assert result.status_code == 400

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_rename_item_datastore_error_returns_500(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 500 when case_service raises DataStoreException."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.rename_case_item.side_effect = DataStoreException("datastore failure")

        with request_context.test_request_context(
            method="PUT",
            json={"id": "item-uuid", "name": "Renamed Item"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=_build_case())

            assert result.status_code == 500

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_move_item_with_parent_calls_move_case_item(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """When 'parent' is present in the body, move_case_item is called."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}
        record = _build_case()

        mock_case_service.move_case_item.return_value = _build_case()

        with request_context.test_request_context(
            method="PUT",
            json={"id": "item-uuid", "parent": "folder-abc"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import rename_item

            result: Response = rename_item("case-001", record=record)

            assert result.status_code == 200
            mock_case_service.move_case_item.assert_called_once_with(record, "item-uuid", "folder-abc", user=user)
            mock_case_service.rename_case_item.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_append_item_null_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when the JSON body is null (not a dict)."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import append_item

            result: Response = append_item("case-001", user=user, record=_build_case())

            assert result.status_code == 400
            mock_case_service.append_case_item.assert_not_called()


# ---------------------------------------------------------------------------
# POST /api/v2/case/<id>/rules
# ---------------------------------------------------------------------------


class TestAddRule:
    """Tests for the POST rule endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_add_rule_success(self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 200 with the updated case when a valid rule is added."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.add_case_rule.return_value = {
            "case_id": "case-001",
            "rules": [{"rule_id": "rule-1", "query": "event.kind:alert", "destination": "alerts/incoming"}],
        }

        with request_context.test_request_context(
            method="POST",
            json={"query": "event.kind:alert", "destination": "alerts/incoming"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import add_rule

            result: Response = add_rule(id="case-001", user=user)

            assert result.status_code == 200
            mock_case_service.add_case_rule.assert_called_once()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_add_rule_no_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import add_rule

            result: Response = add_rule(id="case-001", user=user)

            assert result.status_code == 400
            mock_case_service.add_case_rule.assert_not_called()

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_add_rule_case_not_found_returns_404(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 404 when the case does not exist."""
        from howler.common.exceptions import NotFoundException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.add_case_rule.side_effect = NotFoundException("Case not found")

        with request_context.test_request_context(
            method="POST",
            json={"query": "event.kind:alert", "destination": "alerts/incoming"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import add_rule

            result: Response = add_rule(id="nonexistent", user=user)

            assert result.status_code == 404

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_add_rule_invalid_data_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when case_service raises InvalidDataException."""
        from howler.common.exceptions import InvalidDataException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.add_case_rule.side_effect = InvalidDataException("Missing query")

        with request_context.test_request_context(
            method="POST",
            json={"destination": "alerts/incoming"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import add_rule

            result: Response = add_rule(id="case-001", user=user)

            assert result.status_code == 400


# ---------------------------------------------------------------------------
# DELETE /api/v2/case/<id>/rules/<rule_id>
# ---------------------------------------------------------------------------


class TestDeleteRule:
    """Tests for the DELETE rule endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_delete_rule_success(self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 200 with the updated case when a rule is deleted."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.remove_case_rule.return_value = {"case_id": "case-001", "rules": []}

        with request_context.test_request_context(
            method="DELETE",
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_rule

            result: Response = delete_rule(id="case-001", rule_id="rule-1", user=user)

            assert result.status_code == 200
            mock_case_service.remove_case_rule.assert_called_once_with("case-001", "rule-1", user, refresh=None)

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_delete_rule_not_found_returns_404(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 404 when the rule does not exist."""
        from howler.common.exceptions import NotFoundException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.remove_case_rule.side_effect = NotFoundException("Rule not found")

        with request_context.test_request_context(
            method="DELETE",
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import delete_rule

            result: Response = delete_rule(id="case-001", rule_id="nonexistent", user=user)

            assert result.status_code == 404


# ---------------------------------------------------------------------------
# PATCH /api/v2/case/<id>/rules/<rule_id>
# ---------------------------------------------------------------------------


class TestUpdateRule:
    """Tests for the PUT rule endpoint."""

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_update_rule_success(self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 200 with the updated case when a rule is updated."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.update_case_rule.return_value = {
            "case_id": "case-001",
            "rules": [{"rule_id": "rule-1", "enabled": False}],
        }

        with request_context.test_request_context(
            method="PUT",
            json={"enabled": False},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import update_rule

            result: Response = update_rule(id="case-001", rule_id="rule-1", user=user)

            assert result.status_code == 200
            mock_case_service.update_case_rule.assert_called_once_with(
                "case-001", "rule-1", {"enabled": False}, user, refresh=None
            )

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    def test_update_rule_no_body_returns_400(self, mock_auth_service, mock_case_service, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PUT",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.case import update_rule

            result: Response = update_rule(id="case-001", rule_id="rule-1", user=user)

            assert result.status_code == 400

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_update_rule_not_found_returns_404(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 404 when the rule does not exist."""
        from howler.common.exceptions import NotFoundException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.update_case_rule.side_effect = NotFoundException("Rule not found")

        with request_context.test_request_context(
            method="PUT",
            json={"enabled": False},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import update_rule

            result: Response = update_rule(id="case-001", rule_id="nonexistent", user=user)

            assert result.status_code == 404

    @patch("howler.api.v2.case.case_service")
    @patch("howler.security.login.auth_service")
    @patch("howler.services.case_service.datastore")
    def test_update_rule_invalid_data_returns_400(
        self, mock_datastore, mock_auth_service, mock_case_service, request_context: Flask
    ):
        """Returns 400 when case_service raises InvalidDataException."""
        from howler.common.exceptions import InvalidDataException

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_datastore.return_value.case.get.return_value = {"case_id": "case-001", "title": "T"}

        mock_case_service.update_case_rule.side_effect = InvalidDataException("No valid fields")

        with request_context.test_request_context(
            method="PUT",
            json={"invalid_field": "value"},
            headers={"Authorization": "Bearer .", "Content-Type": "application/json"},
        ):
            from howler.api.v2.case import update_rule

            result: Response = update_rule(id="case-001", rule_id="rule-1", user=user)

            assert result.status_code == 400
