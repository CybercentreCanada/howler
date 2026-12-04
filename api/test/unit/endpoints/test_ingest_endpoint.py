"""Unit tests for the ingest API endpoint (howler.api.v2.ingest)."""

import uuid
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.common.loader import datastore
from howler.models import DynamicMapping, Keyword
from howler.models.hit import Hit
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")
    return app


def _build_user(user_type: list[str] | None = None) -> User:
    user_data: User = random_model_obj(User)
    user_data.type = user_type or ["admin", "user"]
    user_data.uname = f"test_{uuid.uuid4().hex[:12]}"
    user_data.api_quota = 1000
    return user_data


def _mock_auth(mock_auth_service, user, priv=None):
    """Configure auth mocks so api_login passes."""
    if priv is None:
        priv = ["R", "W", "E"]
    mock_auth_service.bearer_auth = MagicMock(return_value=(user, priv))
    datastore().user.save(user.uname, user)


def _sample_hit(analytic: str = "Test Analytic", detection: str = "Test Detection") -> dict:
    return {
        "howler": {
            "analytic": analytic,
            "detection": detection,
        },
        "event": {
            "kind": "alert",
        },
    }


def _sample_event() -> dict:
    return {
        "howler": {
            "data": ["raw entry"],
        },
    }


# ---------------------------------------------------------------------------
# POST /api/v2/ingest/<index> — create
# ---------------------------------------------------------------------------


class TestCreateEndpoint:
    """Tests for the POST create endpoint."""

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.event_service")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_hit_success(
        self, mock_auth_service, mock_hit_svc, mock_obs_svc, mock_queue_fn, request_context: Flask
    ):
        """Returns 201 with IDs when hits are created successfully."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_hit = MagicMock()
        mock_hit.howler.id = "hit-001"
        mock_hit.classification = None
        mock_hit_svc.convert_hit.return_value = (mock_hit, [])

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit()],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit")

            assert result.status_code == 201
            body = result.get_json()
            assert body["api_response"] == ["hit-001"]
            mock_hit_svc.create_hits.assert_called_once_with([mock_hit], user.uname, overwrite=False, refresh=None)
            mock_queue_fn.return_value.push.assert_called_once_with({"id": "hit-001", "rule_id": None})

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.event_service")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_event_success(
        self, mock_auth_service, mock_hit_svc, mock_obs_svc, mock_queue_fn, request_context: Flask
    ):
        """Returns 201 with IDs when events are created successfully."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_obs = MagicMock()
        mock_obs.howler.id = "event-001"
        mock_obs.classification = None
        mock_obs_svc.convert_event.return_value = (mock_obs, [])

        with request_context.test_request_context(
            method="POST",
            json=[_sample_event()],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="event")

            assert result.status_code == 201
            body = result.get_json()
            assert body["api_response"] == ["event-001"]
            mock_obs_svc.create_events.assert_called_once_with([mock_obs], user.uname, overwrite=False, refresh=None)
            mock_hit_svc.convert_hit.assert_not_called()

    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_no_body_returns_400(self, mock_auth_service, mock_hit_svc, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit")

            assert result.status_code == 400

    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_non_list_returns_400(self, mock_auth_service, mock_hit_svc, request_context: Flask):
        """Returns 400 when the JSON payload is not a list."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json={"howler": {"analytic": "A"}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit")

            assert result.status_code == 400

    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_multi_index_returns_400(self, mock_auth_service, mock_hit_svc, request_context: Flask):
        """Returns 400 when trying to create across multiple indexes."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit()],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit,event")

            assert result.status_code == 400

    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_disallowed_index_returns_400(self, mock_auth_service, mock_hit_svc, request_context: Flask):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit()],
            headers={"Authorization": "******"},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="notification")

            assert result.status_code == 400
            mock_hit_svc.convert_hit.assert_not_called()

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_multiple_hits(self, mock_auth_service, mock_hit_svc, mock_queue_fn, request_context: Flask):
        """Returns 201 with multiple IDs when multiple hits are created."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        hit1, hit2 = MagicMock(), MagicMock()
        hit1.howler.id = "hit-001"
        hit2.howler.id = "hit-002"
        hit1.classification = None
        hit2.classification = None
        mock_hit_svc.convert_hit.side_effect = [(hit1, []), (hit2, ["warning1"])]

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit(), _sample_hit(analytic="Other")],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit")

            assert result.status_code == 201
            body = result.get_json()
            assert body["api_response"] == ["hit-001", "hit-002"]
            assert "warning1" in body["api_warning"]
            mock_queue_fn.return_value.push.assert_called_once_with(
                {"id": "hit-001", "rule_id": None},
                {"id": "hit-002", "rule_id": None},
            )

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_conversion_failure_returns_400(
        self, mock_auth_service, mock_hit_svc, mock_queue_fn, request_context: Flask
    ):
        """Returns 400 when hit conversion raises HowlerException."""
        from howler.common.exceptions import HowlerValueError

        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_hit_svc.convert_hit.side_effect = HowlerValueError("Invalid field")

        with request_context.test_request_context(
            method="POST",
            json=[{"bad": "data"}],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit")

            assert result.status_code == 400
            mock_queue_fn.return_value.push.assert_not_called()

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_queue_failure_still_returns_201(
        self, mock_auth_service, mock_hit_svc, mock_queue_fn, request_context: Flask
    ):
        """Returns 201 even when enqueuing to correlation queue fails."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_hit = MagicMock()
        mock_hit.howler.id = "hit-001"
        mock_hit.classification = None
        mock_hit_svc.convert_hit.return_value = (mock_hit, [])
        mock_queue_fn.return_value.push.side_effect = Exception("Redis down")

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit()],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit")

            assert result.status_code == 201
            body = result.get_json()
            assert body["api_response"] == ["hit-001"]
            assert "Correlation processing could not be scheduled." in body["api_warning"]
            mock_hit_svc.create_hits.assert_called_once_with([mock_hit], user.uname, overwrite=False, refresh=None)


# ---------------------------------------------------------------------------
# DELETE /api/v2/ingest/<indexes> — delete
# ---------------------------------------------------------------------------


class TestDeleteEndpoint:
    """Tests for the DELETE endpoint."""

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_success_admin(self, mock_auth_service, mock_datastore, request_context: Flask):
        """Admin user can delete records and gets 204."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user)

        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        mock_ds.__getitem__ = MagicMock(return_value=MagicMock())
        mock_ds.__getitem__.return_value.exists.return_value = True

        with request_context.test_request_context(
            method="DELETE",
            json=["hit-001"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit", user=user)

            assert result.status_code == 204

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_no_body_returns_400(self, mock_auth_service, mock_datastore, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            data=b"null",
            content_type="application/json",
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit", user=user)

            assert result.status_code == 400

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_forbidden_non_admin(self, mock_auth_service, mock_datastore, request_context: Flask):
        """Non-admin user gets 403."""
        user = _build_user(["user"])
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            json=["hit-001"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit", user=user)

            assert result.status_code == 403

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_not_found_returns_404(self, mock_auth_service, mock_datastore, request_context: Flask):
        """Returns 404 when record IDs do not exist."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user)

        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        mock_ds.__getitem__ = MagicMock(return_value=MagicMock())
        mock_ds.__getitem__.return_value.exists.return_value = False

        with request_context.test_request_context(
            method="DELETE",
            json=["nonexistent"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit", user=user)

            assert result.status_code == 404

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_inaccessible_record_returns_404_without_deleting(
        self, mock_auth_service, mock_datastore, request_context: Flask
    ):
        """Records hidden by access control are treated as unavailable for deletion."""
        user = _build_user(["admin", "user"])
        user.access_control = "__access_lvl__:[0 TO 100]"
        _mock_auth(mock_auth_service, user)

        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        mock_index = MagicMock()
        mock_index.exists.return_value = False
        mock_ds.__getitem__ = MagicMock(return_value=mock_index)

        with request_context.test_request_context(
            method="DELETE",
            json=["restricted"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit", user=user)

            assert result.status_code == 404
            mock_index.exists.assert_called_once_with(
                "restricted",
                access_control="__access_lvl__:[0 TO 100]",
            )
            mock_index.delete.assert_not_called()

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_rejects_indexes_outside_ingest_allowlist(
        self, mock_auth_service, mock_datastore, request_context: Flask
    ):
        """Only hit and event indexes can be deleted through the ingest API."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="DELETE",
            json=["record-001"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit,notification", user=user)

            assert result.status_code == 400
            mock_datastore.assert_not_called()

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_across_multiple_indexes(self, mock_auth_service, mock_datastore, request_context: Flask):
        """Deletion across comma-separated indexes returns 204."""
        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user)

        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        mock_index = MagicMock()
        mock_index.exists.return_value = True
        mock_ds.__getitem__ = MagicMock(return_value=mock_index)

        with request_context.test_request_context(
            method="DELETE",
            json=["rec-001"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit,event", user=user)

            assert result.status_code == 204

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_delete_datastore_error_returns_500(self, mock_auth_service, mock_datastore, request_context: Flask):
        """Returns 500 when the datastore raises an error during deletion."""
        from howler.datastore.exceptions import DataStoreException

        user = _build_user(["admin", "user"])
        _mock_auth(mock_auth_service, user)

        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        mock_index = MagicMock()
        mock_index.exists.return_value = True
        mock_index.delete.side_effect = DataStoreException("ES failure")
        mock_ds.__getitem__ = MagicMock(return_value=mock_index)

        with request_context.test_request_context(
            method="DELETE",
            json=["hit-001"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import delete

            result: Response = delete(indexes="hit", user=user)

            assert result.status_code == 500


# ---------------------------------------------------------------------------
# POST /api/v2/ingest/<index>/validate — validate
# ---------------------------------------------------------------------------


class TestValidateEndpoint:
    """Tests for the POST validate endpoint."""

    @patch("howler.api.v2.ingest.hit_service")
    def test_validate_valid_hits(self, mock_hit_svc, request_context: Flask):
        """Valid hits are placed in the 'valid' list."""
        mock_hit_svc.convert_hit.return_value = (MagicMock(), [])

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit()],
            headers={"Content-Type": "application/json"},
        ):
            from howler.api.v2.ingest import validate

            result: Response = validate(index="hit")

            assert result.status_code == 200
            body = result.get_json()
            assert len(body["api_response"]["valid"]) == 1
            assert len(body["api_response"]["invalid"]) == 0

    @patch("howler.api.v2.ingest.hit_service")
    def test_validate_invalid_hit(self, mock_hit_svc, request_context: Flask):
        """Invalid hits are placed in the 'invalid' list with the error message."""
        from howler.common.exceptions import HowlerValueError

        mock_hit_svc.convert_hit.side_effect = HowlerValueError("Bad field")

        with request_context.test_request_context(
            method="POST",
            json=[{"bad": "data"}],
            headers={"Content-Type": "application/json"},
        ):
            from howler.api.v2.ingest import validate

            result: Response = validate(index="hit")

            assert result.status_code == 200
            body = result.get_json()
            assert len(body["api_response"]["valid"]) == 0
            assert len(body["api_response"]["invalid"]) == 1
            assert "Bad field" in body["api_response"]["invalid"][0]["error"]

    @patch("howler.api.v2.ingest.event_service")
    def test_validate_event(self, mock_obs_svc, request_context: Flask):
        """Event index routes to convert_event."""
        mock_obs_svc.convert_event.return_value = (MagicMock(), [])

        with request_context.test_request_context(
            method="POST",
            json=[_sample_event()],
            headers={"Content-Type": "application/json"},
        ):
            from howler.api.v2.ingest import validate

            result: Response = validate(index="event")

            assert result.status_code == 200
            body = result.get_json()
            assert len(body["api_response"]["valid"]) == 1

    def test_validate_no_body_returns_400(self, request_context: Flask):
        """Returns 400 when no JSON body is provided."""
        with request_context.test_request_context(
            method="POST",
            data=b"null",
            content_type="application/json",
        ):
            from howler.api.v2.ingest import validate

            result: Response = validate(index="hit")

            assert result.status_code == 400

    def test_validate_multi_index_returns_400(self, request_context: Flask):
        """Returns 400 when trying to validate across multiple indexes."""
        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit()],
            headers={"Content-Type": "application/json"},
        ):
            from howler.api.v2.ingest import validate

            result: Response = validate(index="hit,event")

            assert result.status_code == 400

    @patch("howler.api.v2.ingest.hit_service")
    def test_validate_mixed_valid_and_invalid(self, mock_hit_svc, request_context: Flask):
        """A batch with both valid and invalid hits returns both lists correctly."""
        from howler.common.exceptions import HowlerValueError

        mock_hit_svc.convert_hit.side_effect = [
            (MagicMock(), []),
            HowlerValueError("Missing field"),
        ]

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit(), {"bad": "data"}],
            headers={"Content-Type": "application/json"},
        ):
            from howler.api.v2.ingest import validate

            result: Response = validate(index="hit")

            assert result.status_code == 200
            body = result.get_json()
            assert len(body["api_response"]["valid"]) == 1
            assert len(body["api_response"]["invalid"]) == 1


# ---------------------------------------------------------------------------
# POST /api/v2/ingest/<index> — enqueue for correlation
# ---------------------------------------------------------------------------


class TestIngestionQueueing:
    """Tests that the create endpoint enqueues IDs for the correlation worker."""

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_enqueues_hit_ids(self, mock_auth_service, mock_hit_svc, mock_queue_fn, request_context: Flask):
        """All newly created hit IDs are pushed to the ingestion queue."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        hit1, hit2 = MagicMock(), MagicMock()
        hit1.howler.id = "hit-a"
        hit2.howler.id = "hit-b"
        hit1.classification = None
        hit2.classification = None
        mock_hit_svc.convert_hit.side_effect = [(hit1, []), (hit2, [])]

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit(), _sample_hit()],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            create(index="hit")

            mock_queue_fn.return_value.push.assert_called_once_with(
                {"id": "hit-a", "rule_id": None},
                {"id": "hit-b", "rule_id": None},
            )

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.event_service")
    @patch("howler.security.login.auth_service")
    def test_enqueues_event_ids(self, mock_auth_service, mock_obs_svc, mock_queue_fn, request_context: Flask):
        """Event IDs are also enqueued for correlation."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        obs = MagicMock()
        obs.howler.id = "event-a"
        obs.classification = None
        mock_obs_svc.convert_event.return_value = (obs, [])

        with request_context.test_request_context(
            method="POST",
            json=[_sample_event()],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            create(index="event")

            mock_queue_fn.return_value.push.assert_called_once_with({"id": "event-a", "rule_id": None})

    @patch("howler.api.v2.ingest.correlation_service._get_ingestion_queue")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_no_enqueue_when_all_fail(self, mock_auth_service, mock_hit_svc, mock_queue_fn, request_context: Flask):
        """Queue push is not called when every record fails conversion."""
        from howler.common.exceptions import HowlerValueError

        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_hit_svc.convert_hit.side_effect = HowlerValueError("bad")

        with request_context.test_request_context(
            method="POST",
            json=[{"bad": "data"}],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            create(index="hit")

            mock_queue_fn.return_value.push.assert_not_called()


# ---------------------------------------------------------------------------
# PATCH /api/v2/ingest/<index>/<id>/overwrite
# ---------------------------------------------------------------------------


class TestOverwrite:
    """Tests for the overwrite endpoint."""

    @pytest.fixture(autouse=True)
    def offline_auth(self, monkeypatch):
        """These direct calls need only bearer authentication and an available quota."""
        monkeypatch.setattr("howler.api.QUOTA_TRACKER", MagicMock())
        monkeypatch.setattr("howler.security.login.QUOTA_TRACKER", MagicMock())

    @pytest.fixture
    def overwrite_setup(self, monkeypatch):
        user = _build_user()
        auth = MagicMock()
        auth.bearer_auth.return_value = (user, ["R", "W", "E"])
        index = MagicMock()
        store = MagicMock()
        store.__getitem__.return_value = index
        monkeypatch.setattr("howler.security.login.auth_service", auth)
        monkeypatch.setattr("howler.api.v2.ingest.datastore", lambda: store)
        monkeypatch.setattr("howler.services.ingest_service.datastore", lambda: store)
        return user, index

    @pytest.mark.parametrize("replace, expected", [("false", ["old", "new"]), ("true", ["new"])])
    def test_overwrite_ignores_stored_index_helper_but_preserves_read_response(
        self, overwrite_setup, request_context: Flask, replace, expected
    ):
        """A synthetic index field from storage is excluded from validation but remains in the response shape."""
        user, index = overwrite_setup

        class ExtendedHit(Hit):
            groups: DynamicMapping[list[Keyword]]

        existing = ExtendedHit.model_validate(
            {"howler.analytic": "Original", "howler.hash": "ab", "groups": {"team": ["old"]}}
        ).as_primitives()
        existing["__index"] = "howler-hit-index"
        updated = {**existing, "howler": {**existing["howler"], "detection": "Updated detection"}}

        index.get.side_effect = [(existing, "v1"), (updated, "v2")]
        index.model_class = ExtendedHit

        with request_context.test_request_context(
            method="PATCH",
            json={"howler": {"analytic": {}, "detection": "Updated detection"}, "groups": {"team": ["new"]}},
            query_string={"refresh": "wait_for", "replace": replace},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id=existing["howler"]["id"], user=user)

        assert result.status_code == 200
        assert result.headers.get("ETag") == "v2"
        assert result.get_json()["api_response"]["__index"] == "howler-hit-index"
        index.save.assert_called_once()
        saved_hit = index.save.call_args.args[1]
        assert isinstance(saved_hit, ExtendedHit)
        assert saved_hit.groups == {"team": expected}
        assert existing["groups"] == {"team": ["old"]}
        assert saved_hit.howler.analytic == "Original"
        assert saved_hit.howler.detection == "Updated detection"
        assert "__index" not in Hit.model_fields
        assert "__index" not in (saved_hit.__pydantic_extra__ or {})
        assert index.save.call_args.kwargs == {"version": "v1", "refresh": "wait_for"}

    def test_overwrite_rejects_client_supplied_index_helper(self, overwrite_setup, request_context: Flask):
        """A caller cannot smuggle the synthetic index field through strict Hit validation."""
        user, index = overwrite_setup

        existing = random_model_obj(Hit).as_primitives()
        existing["__index"] = "howler-hit-index"
        index.get.return_value = (existing, "v1")
        index.model_class = Hit

        with request_context.test_request_context(
            method="PATCH",
            json={"__index": "attacker-controlled-index"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id=existing["howler"]["id"], user=user)

        assert result.status_code == 400
        assert index.save.call_count == 0

    def test_overwrite_success(self, overwrite_setup, request_context: Flask, monkeypatch):
        """Returns 200 with the updated record on successful overwrite."""
        from howler.security import login

        hook = MagicMock()
        monkeypatch.setattr("howler.services.post_write_service.record_written", hook)
        user, index = overwrite_setup
        cast(MagicMock, login.auth_service).bearer_auth.return_value = (user, ["W"])

        existing = {"howler": {"id": "hit-001", "analytic": "A"}, "event": {"kind": "alert"}}
        index.get.side_effect = [
            (existing, "v1"),
            ({"howler": {"id": "hit-001", "analytic": "B"}, "event": {"kind": "alert"}}, "v2"),
        ]
        index.save.return_value = True
        index.model_class = None

        with request_context.test_request_context(
            method="PATCH",
            json={"howler": {"analytic": "B"}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", user=user)

            assert result.status_code == 200
            assert result.headers.get("ETag") == "v2"
            index.save.assert_called_once_with(
                "hit-001",
                {
                    "howler.id": "hit-001",
                    "howler.analytic": "B",
                    "event.kind": "alert",
                },
                version="v1",
                refresh=None,
            )
            hook.assert_called_once_with({"type": "hit", "id": "hit-001"})

    @pytest.mark.parametrize(
        ("indexes", "record", "payload", "status"),
        [
            ("hit,event", None, {"howler": {"analytic": "B"}}, 400),
            ("hit", None, {"howler": {"analytic": "B"}}, 404),
            ("hit", {"howler": {"id": "hit-001"}}, ["not", "a", "dict"], 400),
        ],
    )
    def test_overwrite_rejects_bad_request(self, overwrite_setup, request_context, indexes, record, payload, status):
        user, index = overwrite_setup
        index.get.return_value = (record, "v1" if record else "create")

        with request_context.test_request_context(method="PATCH", json=payload, headers={"Authorization": "Bearer ."}):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index=indexes, id="hit-001", server_version="v1", user=user)

        assert result.status_code == status

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_disallowed_index_returns_400(self, mock_auth_service, mock_ds, request_context: Flask):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PATCH",
            json={"unread": False},
            headers={"Authorization": "******"},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="notification", id="notification-001", user=user)

            assert result.status_code == 400
            mock_ds.assert_not_called()

    @pytest.mark.parametrize("stored_classification, expected_status", [("", 404), (None, 400)])
    def test_denies_inaccessible_existing_or_proposed_classification(
        self, overwrite_setup, request_context, stored_classification, expected_status
    ):
        from howler.api.v2.ingest import overwrite
        from howler.models.event import Event

        user, collection = overwrite_setup
        user.type = ["user"]
        collection.get.return_value = ({"classification": stored_classification}, "v1")
        collection.model_class = Event
        with request_context.test_request_context(
            method="PATCH", json={"classification": "", "unknown": 1}, headers={"Authorization": "Bearer ."}
        ):
            response = overwrite(index="event", id="event-1")

        assert response.status_code == expected_status
        assert response.get_json()["api_error_message"] == (
            "Record event-1 does not exist" if expected_status == 404 else "Cannot set classification to "
        )
        assert "ETag" not in response.headers
        collection.save.assert_not_called()


# ---------------------------------------------------------------------------
# PUT /api/v2/ingest/<indexes>/update
# ---------------------------------------------------------------------------


class TestUpdateByQuery:
    """Tests for the update_by_query endpoint."""

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_update_by_query_rejects_disallowed_index(self, mock_auth_service, mock_ds, request_context: Flask):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PUT",
            json={
                "query": "howler.id:*",
                "operations": [["SET", "unread", False]],
            },
            headers={"Authorization": "******"},
        ):
            from howler.api.v2.ingest import update_by_query

            result: Response = update_by_query(indexes="hit,notification", user=user)

            assert result.status_code == 400
            mock_ds.assert_not_called()

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_update_by_query_success(self, mock_auth_service, mock_ds, request_context: Flask):
        """Returns 200 with success=True on valid update."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_ds.return_value.__getitem__.return_value.update_by_query.return_value = True

        with request_context.test_request_context(
            method="PUT",
            json={
                "query": "howler.id:*",
                "operations": [["SET", "howler.assignment", "user"]],
            },
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import update_by_query

            result: Response = update_by_query(indexes="hit", user=user)

            assert result.status_code == 200
            body = result.get_json()
            assert body["api_response"]["success"] is True

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_update_by_query_rejects_protected_field(self, mock_auth_service, mock_ds, request_context: Flask):
        """Returns 400 when an operation targets classification or its derived
        access-control fields — script updates bypass ODM serialization and
        would corrupt classification enforcement."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        for field in ("classification", "__access_lvl__", "__access_grp1__"):
            with request_context.test_request_context(
                method="PUT",
                json={
                    "query": "howler.id:*",
                    "operations": [["SET", field, "anything"]],
                },
                headers={"Authorization": "Bearer ."},
            ):
                from howler.api.v2.ingest import update_by_query

                result: Response = update_by_query(indexes="hit", user=user)

                assert result.status_code == 400, field
                assert f"protected field {field}" in result.get_json()["api_error_message"]

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_update_by_query_bad_operation_returns_400(self, mock_auth_service, mock_ds, request_context: Flask):
        """Returns 400 when an operation fails validation."""

        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PUT",
            json={
                "query": "howler.id:*",
                "operations": [["INVALID_OP", "howler.assignment", "user"]],
            },
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import update_by_query

            result: Response = update_by_query(indexes="hit", user=user)

            assert result.status_code == 400

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_update_by_query_missing_query_returns_400(self, mock_auth_service, mock_ds, request_context: Flask):
        """Returns 400 when the query key is missing from the body."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PUT",
            json={
                "operations": [["SET", "howler.assignment", "user"]],
            },
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import update_by_query

            result: Response = update_by_query(indexes="hit", user=user)

            assert result.status_code == 400
