"""Unit tests for the user notification endpoint."""

from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.common.exceptions import InvalidDataException, NotFoundException
from howler.odm.models.notification import Notification
from howler.odm.models.user import User
from test.utils.fake_datastore import FakeDatastore


@pytest.fixture(scope="module")
def request_context():
    app = Flask("notification_endpoint_test")
    app.config.update(SECRET_KEY="test secret")
    return app


def _user() -> User:
    return User(
        {
            "uname": "authenticated-user",
            "name": "Authenticated User",
            "password": "__NO_PASSWORD__",
            "type": ["user"],
            "api_quota": 1000,
        }
    )


def _configure_auth(mock_auth_service, user: User, privileges: list[str] | None = None):
    mock_auth_service.bearer_auth = MagicMock(return_value=(user, privileges or ["R"]))


class TestGetUserNotificationsEndpoint:
    """Tests for GET /api/v2/notification."""

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_defaults_to_first_page_for_authenticated_user(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user())
        mock_login_quota.begin.return_value = True
        mock_notification_service.get_user_notifications.return_value = {
            "items": [{"notification_id": "n-1"}],
            "offset": 0,
            "rows": 1,
            "total": 1,
        }

        with request_context.test_request_context(
            method="GET", path="/api/v2/notification", headers={"Authorization": "Bearer token"}
        ):
            from howler.api.v2.notification import get_user_notifications

            result: Response = get_user_notifications()

        assert result.status_code == 200
        assert result.get_json()["api_response"] == mock_notification_service.get_user_notifications.return_value
        mock_notification_service.get_user_notifications.assert_called_once_with(
            "authenticated-user", offset=0, rows=25
        )

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_parses_pagination(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user())
        mock_login_quota.begin.return_value = True
        mock_notification_service.get_user_notifications.return_value = {
            "items": [],
            "offset": 10,
            "rows": 5,
            "total": 0,
        }

        with request_context.test_request_context(
            method="GET",
            path="/api/v2/notification",
            query_string={"offset": "10", "rows": "5"},
            headers={"Authorization": "Bearer token"},
        ):
            from howler.api.v2.notification import get_user_notifications

            result: Response = get_user_notifications()

        assert result.status_code == 200
        mock_notification_service.get_user_notifications.assert_called_once_with(
            "authenticated-user", offset=10, rows=5
        )

    @pytest.mark.parametrize(
        ("query_string", "error_fragment"),
        [
            ({"offset": "-1"}, "offset"),
            ({"offset": "abc"}, "offset"),
            ({"rows": "0"}, "rows"),
            ({"rows": "101"}, "rows"),
            ({"rows": "many"}, "rows"),
        ],
    )
    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_invalid_pagination_returns_400(
        self,
        mock_notification_service,
        mock_auth_service,
        mock_login_quota,
        _mock_api_quota,
        request_context: Flask,
        query_string: dict[str, str],
        error_fragment: str,
    ):
        _configure_auth(mock_auth_service, _user())
        mock_login_quota.begin.return_value = True

        with request_context.test_request_context(
            method="GET",
            path="/api/v2/notification",
            query_string=query_string,
            headers={"Authorization": "Bearer token"},
        ):
            from howler.api.v2.notification import get_user_notifications

            result: Response = get_user_notifications()

        assert result.status_code == 400
        assert error_fragment in result.get_json()["api_error_message"]
        mock_notification_service.get_user_notifications.assert_not_called()

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_search_failure_returns_400(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user())
        mock_login_quota.begin.return_value = True
        mock_notification_service.get_user_notifications.side_effect = InvalidDataException("bad search")

        with request_context.test_request_context(
            method="GET", path="/api/v2/notification", headers={"Authorization": "Bearer token"}
        ):
            from howler.api.v2.notification import get_user_notifications

            result: Response = get_user_notifications()

        assert result.status_code == 400

    @patch("howler.security.login.auth_service")
    def test_requires_authentication(self, mock_auth_service, request_context: Flask):
        with request_context.test_request_context(method="GET", path="/api/v2/notification"):
            from howler.api.v2.notification import get_user_notifications

            result: Response = get_user_notifications()

        assert result.status_code == 401
        mock_auth_service.bearer_auth.assert_not_called()


class TestMarkNotificationReadEndpoint:
    """Tests for PUT /api/v2/notification/<id>."""

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_marks_notification_read(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True
        mock_notification_service.mark_notification_read.return_value = {"notification_id": "n-1", "read": True}

        with request_context.test_request_context(
            method="PUT",
            path="/api/v2/notification/n-1",
            headers={"Authorization": "Bearer token"},
            json={"read": True},
        ):
            from howler.api.v2.notification import mark_notification_read

            result: Response = mark_notification_read(notification_id="n-1")

        assert result.status_code == 200
        assert result.get_json()["api_response"] == {"notification_id": "n-1", "read": True}
        mock_notification_service.mark_notification_read.assert_called_once_with("n-1", "authenticated-user", read=True)

    @pytest.mark.parametrize("read", [True, False])
    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_sets_requested_read_state(
        self,
        mock_notification_service,
        mock_auth_service,
        mock_login_quota,
        _mock_api_quota,
        request_context: Flask,
        read: bool,
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True
        mock_notification_service.mark_notification_read.return_value = {"notification_id": "n-1", "read": read}

        with request_context.test_request_context(
            method="PUT",
            path="/api/v2/notification/n-1",
            headers={"Authorization": "Bearer token"},
            json={"read": read},
        ):
            from howler.api.v2.notification import mark_notification_read

            result: Response = mark_notification_read(notification_id="n-1")

        assert result.status_code == 200
        mock_notification_service.mark_notification_read.assert_called_once_with("n-1", "authenticated-user", read=read)

    @pytest.mark.parametrize("body", [None, {}, {"read": "false"}, {"read": 0}, ["read"]])
    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_rejects_invalid_read_state(
        self,
        mock_notification_service,
        mock_auth_service,
        mock_login_quota,
        _mock_api_quota,
        request_context: Flask,
        body,
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True

        with request_context.test_request_context(
            method="PUT",
            path="/api/v2/notification/n-1",
            headers={"Authorization": "Bearer token"},
            json=body,
        ):
            from howler.api.v2.notification import mark_notification_read

            result: Response = mark_notification_read(notification_id="n-1")

        assert result.status_code == 400
        mock_notification_service.mark_notification_read.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "status_code"),
        [(NotFoundException("missing"), 404), (InvalidDataException("failed"), 400)],
    )
    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_maps_service_errors(
        self,
        mock_notification_service,
        mock_auth_service,
        mock_login_quota,
        _mock_api_quota,
        request_context: Flask,
        error: Exception,
        status_code: int,
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True
        mock_notification_service.mark_notification_read.side_effect = error

        with request_context.test_request_context(
            method="PUT",
            path="/api/v2/notification/n-1",
            headers={"Authorization": "Bearer token"},
            json={"read": True},
        ):
            from howler.api.v2.notification import mark_notification_read

            result: Response = mark_notification_read(notification_id="n-1")

        assert result.status_code == status_code


class TestDeleteNotificationEndpoint:
    """Tests for DELETE /api/v2/notification/<id>."""

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_deletes_notification(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True

        with request_context.test_request_context(
            method="DELETE", path="/api/v2/notification/n-1", headers={"Authorization": "Bearer token"}
        ):
            from howler.api.v2.notification import delete_notification

            result: Response = delete_notification(notification_id="n-1")

        assert result.status_code == 204
        mock_notification_service.delete_notification.assert_called_once_with("n-1", "authenticated-user")

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_missing_notification_returns_404(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True
        mock_notification_service.delete_notification.side_effect = NotFoundException("missing")

        with request_context.test_request_context(
            method="DELETE", path="/api/v2/notification/n-1", headers={"Authorization": "Bearer token"}
        ):
            from howler.api.v2.notification import delete_notification

            result: Response = delete_notification(notification_id="n-1")

        assert result.status_code == 404

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_requires_write_privilege(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user(), ["R"])
        mock_login_quota.begin.return_value = True

        with request_context.test_request_context(
            method="DELETE", path="/api/v2/notification/n-1", headers={"Authorization": "Bearer token"}
        ):
            from howler.api.v2.notification import delete_notification

            result: Response = delete_notification(notification_id="n-1")

        assert result.status_code == 403
        mock_notification_service.delete_notification.assert_not_called()


class TestCreateNotificationEndpoint:
    """Tests for POST /api/v2/notification."""

    @staticmethod
    def _payload(**overrides):
        data = {
            "recipient": "owner",
            "resource_type": "analytic",
            "resource_id": "d23e8c2d-0f09-4a60-a50d-aac7db97b10a",
            "resource_name": "Suspicious Login",
            "message": "authenticated-user commented on your analytic Suspicious Login.",
            "url_path": "/analytics/d23e8c2d-0f09-4a60-a50d-aac7db97b10a",
        }
        data.update(overrides)
        return data

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_creates_notification_for_authenticated_sender(
        self, mock_notification_service, mock_auth_service, mock_login_quota, _mock_api_quota, request_context: Flask
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True
        mock_notification_service.create_notification.return_value = {"notification_id": "n-1"}

        with request_context.test_request_context(
            method="POST",
            path="/api/v2/notification",
            headers={"Authorization": "Bearer token"},
            json=self._payload(sender="spoofed", read=True),
        ):
            from howler.api.v2.notification import create_notification

            result: Response = create_notification()

        assert result.status_code == 200
        assert result.get_json()["api_response"] == {"notification_id": "n-1"}
        mock_notification_service.create_notification.assert_called_once()
        notification: Notification = mock_notification_service.create_notification.call_args.args[0]
        assert notification.notification_id
        assert notification.sender == "authenticated-user"
        assert notification.recipient == "owner"
        assert notification.resource_type == "analytic"
        assert notification.resource_id == "d23e8c2d-0f09-4a60-a50d-aac7db97b10a"
        assert notification.resource_name == "Suspicious Login"
        assert notification.message == "authenticated-user commented on your analytic Suspicious Login."
        assert notification.url_path == "/analytics/d23e8c2d-0f09-4a60-a50d-aac7db97b10a"
        assert notification.read is False

    @pytest.mark.parametrize(
        "body",
        [
            None,
            {},
            {"recipient": "owner"},
            {
                "recipient": " ",
                "resource_type": "analytic",
                "resource_id": "id",
                "resource_name": "Name",
                "message": "Hi",
            },
            {
                "recipient": "owner",
                "resource_type": "analytic",
                "resource_id": "id",
                "resource_name": "Name",
                "message": "Hi",
                "url_path": "  ",
            },
            {
                "recipient": "owner",
                "resource_type": "analytic",
                "resource_id": "id",
                "resource_name": "Name",
                "message": "Hi",
                "url_path": "https://evil.example/analytics/1",
            },
        ],
        ids=["no-body", "empty", "missing-fields", "blank-recipient", "blank-url-path", "absolute-url-path"],
    )
    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v2.notification.notification_service")
    def test_rejects_invalid_payload(
        self,
        mock_notification_service,
        mock_auth_service,
        mock_login_quota,
        _mock_api_quota,
        request_context: Flask,
        body,
    ):
        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True

        with request_context.test_request_context(
            method="POST",
            path="/api/v2/notification",
            headers={"Authorization": "Bearer token"},
            json=body,
        ):
            from howler.api.v2.notification import create_notification

            result: Response = create_notification()

        assert result.status_code == 400
        mock_notification_service.create_notification.assert_not_called()


class TestAnalyticCommentNotification:
    """Tests that adding an analytic comment notifies the analytic's owner server-side."""

    @patch("howler.api.QUOTA_TRACKER")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.security.login.auth_service")
    @patch("howler.api.v1.analytic.datastore")
    @patch("howler.api.v1.analytic.analytic_service")
    def test_add_comment_notifies_analytic_owner(
        self,
        mock_analytic_service,
        mock_datastore,
        mock_auth_service,
        mock_login_quota,
        _mock_api_quota,
        request_context: Flask,
    ):
        from howler.odm.models.analytic import Analytic

        _configure_auth(mock_auth_service, _user(), ["R", "W"])
        mock_login_quota.begin.return_value = True
        analytic = Analytic(
            {
                "analytic_id": "a7c2f1f0-2f43-4d2b-9b4c-2c7e9f6d1e11",
                "name": "Suspicious Login",
                "owner": "owner",
            }
        )
        mock_analytic_service.does_analytic_exist.return_value = True
        mock_analytic_service.get_analytic.return_value = analytic
        fake_ds = mock_datastore.return_value = FakeDatastore()

        with request_context.test_request_context(
            method="POST",
            path=f"/api/v1/analytic/{analytic.analytic_id}/comments",
            headers={"Authorization": "Bearer token"},
            json={"value": "Nice rule"},
        ):
            from howler.api.v1.analytic import add_comment

            result: Response = add_comment(id=analytic.analytic_id)

        assert result.status_code == 200
        assert [comment.value for comment in fake_ds.analytic.get(analytic.analytic_id).comment] == ["Nice rule"]
        mock_analytic_service.notify_owner_of_comment.assert_called_once_with(analytic, "authenticated-user")
