"""Unit tests for the ingest API endpoint (howler.api.v2.ingest)."""

import uuid
from typing import Any, cast
from unittest.mock import MagicMock, Mock, patch

import pytest
from flask import Flask, Response

from howler.datastore.write_context import WriteContext
from howler.odm import Model
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj


@pytest.fixture(autouse=True)
def mock_quota_tracker(monkeypatch: pytest.MonkeyPatch):
    quota_tracker = MagicMock()
    quota_tracker.begin.return_value = True
    monkeypatch.setattr("howler.security.login.QUOTA_TRACKER", quota_tracker)
    monkeypatch.setattr("howler.api.QUOTA_TRACKER", MagicMock())
    monkeypatch.setattr("howler.security.login.audit", MagicMock())


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")
    return app


def _writing(created=None):
    """A ``create_hits`` stand-in that reports its hits to the post-write seam, as the real service does."""
    from howler.services import post_write_service

    def create_hits(hits, *, refresh=None, **_kwargs):
        written = hits if created is None else created
        for hit in written:
            post_write_service.record_written(
                {"type": "hit", "id": hit.howler.id}, WriteContext(cause="create", refresh=refresh)
            )
        return written

    return create_hits


def _build_user(user_type: list[str] | None = None) -> User:
    user_data: User = random_model_obj(cast(Model, User))
    user_data.type = user_type or ["admin", "user"]
    user_data.uname = f"test_{uuid.uuid4().hex[:12]}"
    user_data.api_quota = 1000
    user_data.is_active = True
    return user_data


def _mock_auth(mock_auth_service, user, priv=None):
    """Configure auth mocks so api_login passes."""
    if priv is None:
        priv = ["R", "W", "E"]
    mock_auth_service.bearer_auth = MagicMock(return_value=(user, priv))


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

    @pytest.mark.parametrize(
        ("index", "record"),
        [
            ("hit", {"howler.aim.score": 5}),
            ("hit", {"howler.aim": {"score": 5}}),
            ("hit", {"howler": {"analytic": "Test", "aim": {"score": 5}}}),
            ("event", {"howler": {"aim": {"score": 5}}}),
        ],
    )
    @patch("howler.security.login.auth_service")
    def test_create_rejects_client_supplied_aim(
        self, mock_auth_service, request_context: Flask, index: str, record: dict[str, Any]
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json=[record],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index=index)

        assert result.status_code == 400

    @patch("howler.api.v2.ingest.event_service")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_hit_success(self, mock_auth_service, mock_hit_svc, mock_obs_svc, request_context: Flask):
        """Returns 201 with IDs when hits are created successfully."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_hit = MagicMock()
        mock_hit.howler.id = "hit-001"
        mock_hit.classification = None
        mock_hit_svc.convert_hit.return_value = (mock_hit, [])
        mock_hit_svc.create_hits.return_value = [mock_hit]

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
            mock_hit_svc.create_hits.assert_called_once_with([mock_hit], user=user, overwrite=False, refresh=None)

    @patch("howler.api.v2.ingest.event_service")
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_event_success(self, mock_auth_service, mock_hit_svc, mock_obs_svc, request_context: Flask):
        """Returns 201 with IDs when events are created successfully."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_obs = MagicMock()
        mock_obs.howler.id = "event-001"
        mock_obs.classification = None
        mock_obs_svc.convert_event.return_value = (mock_obs, [])
        mock_obs_svc.create_events.return_value = [mock_obs]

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
            mock_obs_svc.create_events.assert_called_once_with([mock_obs], user=user, overwrite=False, refresh=None)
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

    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_reports_only_written_hits(self, mock_auth_service, mock_hit_svc, request_context: Flask):
        """Hits the datastore failed to write are left out of the response and reported as a warning."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        hit1, hit2 = MagicMock(), MagicMock()
        hit1.howler.id = "hit-001"
        hit2.howler.id = "hit-002"
        hit1.classification = None
        hit2.classification = None
        mock_hit_svc.convert_hit.side_effect = [(hit1, []), (hit2, [])]
        mock_hit_svc.create_hits.return_value = [hit2]

        with request_context.test_request_context(
            method="POST",
            json=[_sample_hit(), _sample_hit(analytic="Other")],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import create

            result: Response = create(index="hit")

            body = result.get_json()
            assert body["api_response"] == ["hit-002"]
            assert "Record hit-001 could not be written and was skipped." in body["api_warning"]

    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_multiple_hits(self, mock_auth_service, mock_hit_svc, request_context: Flask):
        """Returns 201 with multiple IDs when multiple hits are created."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        hit1, hit2 = MagicMock(), MagicMock()
        hit1.howler.id = "hit-001"
        hit2.howler.id = "hit-002"
        hit1.classification = None
        hit2.classification = None
        mock_hit_svc.convert_hit.side_effect = [(hit1, []), (hit2, ["warning1"])]
        mock_hit_svc.create_hits.return_value = [hit1, hit2]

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
            mock_hit_svc.create_hits.assert_called_once_with([hit1, hit2], user=user, overwrite=False, refresh=None)

    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_conversion_failure_returns_400(self, mock_auth_service, mock_hit_svc, request_context: Flask):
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
            mock_hit_svc.create_hits.assert_not_called()

    @patch(
        "howler.services.post_write_service.records_written",
        return_value=["Correlation processing could not be scheduled."],
    )
    @patch("howler.api.v2.ingest.hit_service")
    @patch("howler.security.login.auth_service")
    def test_create_queue_failure_still_returns_201(
        self, mock_auth_service, mock_hit_svc, _mock_records_written, request_context: Flask
    ):
        """Returns 201 even when enqueuing to correlation queue fails."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_hit = MagicMock()
        mock_hit.howler.id = "hit-001"
        mock_hit.classification = None
        mock_hit_svc.convert_hit.return_value = (mock_hit, [])
        mock_hit_svc.create_hits.side_effect = _writing()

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
            mock_hit_svc.create_hits.assert_called_once()


class TestLegacyHitCreate:
    """The v1 hit and tool-ingest create routes share the AIM create restriction."""

    @pytest.mark.parametrize(
        ("endpoint", "payload"),
        [
            ("hit", [{"howler": {"aim": {"score": 5}}}]),
            ("tool", {"map": {"score": ["howler.aim.score"]}, "hits": [{"score": 5}]}),
        ],
    )
    @patch("howler.security.login.auth_service")
    def test_create_rejects_client_supplied_aim(self, mock_auth_service, request_context: Flask, endpoint, payload):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="POST",
            json=payload,
            headers={"Authorization": "Bearer ."},
        ):
            if endpoint == "hit":
                from howler.api.v1.hit import create_hits

                result: Response = create_hits(user=user)
            else:
                from howler.api.v1.tool import create_one_or_many_hits

                result = create_one_or_many_hits(tool_name="test-tool", user=user)

        assert result.status_code == 400


def _tool_hit(hit_id: str, hash_value: str = "h1") -> MagicMock:
    odm = MagicMock(howler=MagicMock(id=hit_id, hash=hash_value))
    odm.as_primitives.return_value = {"howler": {"id": hit_id}}
    return odm


class TestV1WriteContextAndWarnings:
    """v1 hit/tool endpoints propagate post-write warnings, label causes, and invalid assessment errors."""

    @pytest.fixture
    def tool_env(self):
        with (
            patch("howler.security.login.auth_service") as mock_auth,
            patch("howler.api.v1.tool.hit_service") as mock_hit_svc,
            patch("howler.api.v1.tool.datastore") as mock_ds,
            patch("howler.services.post_write_service.records_written", return_value=[]) as mock_written,
        ):
            user = _build_user()
            _mock_auth(mock_auth, user)
            mock_ds.return_value.hit.facet.return_value = {}
            yield user, mock_hit_svc, mock_written

    @pytest.mark.parametrize("endpoint_name", ["hit", "tool"])
    @patch("howler.api.v1.hit.hit_service")
    def test_v1_create_returns_correlation_warning(self, mock_hit_svc, tool_env, request_context: Flask, endpoint_name):
        from howler.api.v1.hit import create_hits
        from howler.api.v1.tool import create_one_or_many_hits
        from howler.odm.models.hit import Hit

        user, mock_tool_hit_svc, mock_records_written = tool_env
        warning = "Correlation processing could not be scheduled."
        mock_records_written.return_value = [warning]
        if endpoint_name == "hit":
            hit: Hit = random_model_obj(cast(Model, Hit))
            hit.howler.id = "hit-v1"
            mock_hit_svc.convert_hit.return_value = (hit, [])
            mock_hit_svc.create_hits.side_effect = _writing()
            payload = [_sample_hit()]
        else:
            mock_tool_hit_svc.convert_hit.return_value = (_tool_hit("hit-tool", "hash"), [])
            mock_tool_hit_svc.create_hits.side_effect = _writing()
            payload = {"map": {}, "hits": [{}]}

        with request_context.test_request_context(method="POST", json=payload, headers={"Authorization": "Bearer ."}):
            result: Response = (
                create_hits(user=user) if endpoint_name == "hit" else create_one_or_many_hits("test-tool", user=user)
            )
        assert result.status_code == 201 and warning in result.get_json()["api_warning"]

    @patch("howler.services.bundle_compat_service.create_bundle")
    def test_v1_tool_bundle_only_attaches_written_children(self, mock_create_bundle, tool_env, request_context: Flask):
        from howler.api.v1.tool import create_one_or_many_hits

        user, mock_tool_hit_svc, _ = tool_env
        root_odm, child_ok, child_fail = _tool_hit("bundle-root"), _tool_hit("child-ok"), _tool_hit("child-fail", "h2")
        mock_tool_hit_svc.convert_hit.side_effect = [(root_odm, []), (child_ok, []), (child_fail, [])]
        mock_tool_hit_svc.create_hits.side_effect = _writing([child_ok])
        mock_create_bundle.return_value = {"howler": {"id": "created-root"}, "_case_id": "case-1", "_warnings": []}

        payload = {"map": {"is_bundle": ["howler.is_bundle"]}, "hits": [{"is_bundle": True}, {}, {}]}
        with request_context.test_request_context(method="POST", json=payload, headers={"Authorization": "Bearer ."}):
            result: Response = create_one_or_many_hits("test-tool", user=user)

        assert result.status_code == 201
        mock_create_bundle.assert_called_once_with(
            {"howler": {"id": "bundle-root"}}, ["child-ok"], user=user, refresh="wait_for"
        )
        assert [entry["id"] for entry in result.get_json()["api_response"]] == ["created-root", "child-ok"]
        assert "Hit child-fail could not be written and was skipped." in result.get_json()["api_warning"]

    def test_v1_tool_bundle_children_and_root_reach_the_hook_as_one_batch(self, tool_env, request_context: Flask):
        from howler.api.v1.tool import create_one_or_many_hits
        from howler.services import post_write_service

        user, mock_tool_hit_svc, mock_records_written = tool_env
        mock_tool_hit_svc.convert_hit.side_effect = [(_tool_hit("bundle-root"), []), (_tool_hit("child"), [])]
        mock_tool_hit_svc.create_hits.side_effect = _writing()

        def create_bundle(*_args, **_kwargs):
            # The real service writes the root with its own refresh, which differs from the request's
            post_write_service.record_written(
                {"type": "hit", "id": "created-root"}, WriteContext(cause="create", refresh="wait_for")
            )
            return {"howler": {"id": "created-root"}, "_case_id": "case-1", "_warnings": []}

        payload = {"map": {"is_bundle": ["howler.is_bundle"]}, "hits": [{"is_bundle": True}, {}]}
        with (
            patch("howler.api.v1.tool.DEBUG_FORCE_REFRESH", False),
            patch("howler.services.bundle_compat_service.create_bundle", side_effect=create_bundle),
            request_context.test_request_context(
                method="POST",
                json=payload,
                query_string={"refresh": "false"},
                headers={"Authorization": "Bearer ."},
            ),
        ):
            create_one_or_many_hits("test-tool", user=user)

        mock_records_written.assert_called_once_with(
            "hit", ["child", "created-root"], WriteContext(cause="create", refresh="false")
        )

    def test_v1_tool_reports_only_written_hits(self, tool_env, request_context: Flask):
        from howler.api.v1.tool import create_one_or_many_hits

        user, mock_tool_hit_svc, _ = tool_env
        written, skipped = _tool_hit("written"), _tool_hit("skipped", "h2")
        mock_tool_hit_svc.convert_hit.side_effect = [(written, []), (skipped, [])]
        mock_tool_hit_svc.create_hits.side_effect = _writing([written])

        with request_context.test_request_context(
            method="POST", json={"map": {}, "hits": [{}, {}]}, headers={"Authorization": "Bearer ."}
        ):
            result: Response = create_one_or_many_hits("test-tool", user=user)

        assert [entry["id"] for entry in result.get_json()["api_response"]] == ["written"]
        assert "Hit skipped could not be written and was skipped." in result.get_json()["api_warning"]

    @patch("howler.services.bundle_compat_service.create_bundle")
    def test_v1_tool_bundle_flushes_written_hits_if_create_bundle_fails(
        self, mock_create_bundle, tool_env, request_context: Flask
    ):
        from howler.api.v1.tool import create_one_or_many_hits
        from howler.common.exceptions import InvalidDataException

        user, mock_tool_hit_svc, mock_records_written = tool_env
        mock_tool_hit_svc.convert_hit.side_effect = [(_tool_hit("bundle-root"), []), (_tool_hit("child-ok"), [])]
        mock_tool_hit_svc.create_hits.side_effect = _writing()
        mock_create_bundle.side_effect = InvalidDataException("boom")

        payload = {"map": {"is_bundle": ["howler.is_bundle"]}, "hits": [{"is_bundle": True}, {}]}
        with (
            patch("howler.api.v1.tool.DEBUG_FORCE_REFRESH", False),
            request_context.test_request_context(method="POST", json=payload, headers={"Authorization": "Bearer ."}),
            pytest.raises(InvalidDataException),
        ):
            create_one_or_many_hits("test-tool", user=user)

        mock_records_written.assert_called_once_with("hit", ["child-ok"], WriteContext(cause="create"))

    @pytest.mark.parametrize(
        ("method", "value", "cause"),
        [("PUT", ["new-label"], "add_label"), ("DELETE", ["old-label"], "remove_label")],
    )
    @patch("howler.api.v1.hit.hit_service")
    @patch("howler.security.login.auth_service")
    def test_label_endpoint_passes_cause_to_update(
        self, mock_auth_service, mock_hit_svc, request_context: Flask, method, value, cause
    ):
        from howler.api.v1.hit import add_label, remove_labels
        from howler.odm.models.hit import Hit

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        hit: Hit = random_model_obj(cast(Model, Hit))
        hit.howler.id, hit.howler.labels.generic = "hit-label", (["old-label"] if method == "DELETE" else [])
        mock_hit_svc.get_hit.return_value = ({"howler": {"id": "hit-label"}}, "v2")

        with request_context.test_request_context(
            method=method, json={"value": value}, headers={"Authorization": "Bearer ."}
        ):
            (add_label if method == "PUT" else remove_labels)(
                "hit-label", "generic", user=user, record=hit, server_version="v1"
            )

        assert mock_hit_svc.update_hit.call_args.kwargs["cause"] == cause
        assert mock_hit_svc.update_hit.call_args.kwargs["user"] is user

    @patch("howler.api.v1.hit.hit_service")
    @patch("howler.security.login.auth_service")
    def test_invalid_assessment_returns_bad_request(self, mock_auth_service, mock_hit_svc, request_context: Flask):
        from howler.api.v1.hit import transition
        from howler.common.exceptions import InvalidDataException
        from howler.odm.models.hit import Hit

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        hit: Hit = random_model_obj(cast(Model, Hit))
        mock_hit_svc.transition_hit.side_effect = InvalidDataException("Must set assessment to a valid value.")

        with request_context.test_request_context(
            method="POST",
            json={"transition": "assess", "data": {"assessment": "not-valid"}},
            headers={"Authorization": "Bearer ."},
        ):
            result: Response = transition(hit.howler.id, user=user, record=hit, server_version="v1")

        assert result.status_code == 400 and "Must set assessment" in result.get_json()["api_error_message"]

    @patch("howler.api.v1.hit.hit_service")
    @patch("howler.security.login.auth_service")
    def test_transition_does_not_accept_automated_flag_from_request(
        self, mock_auth_service, mock_hit_svc, request_context: Flask
    ):
        from howler.api.v1.hit import transition
        from howler.odm.models.hit import Hit

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        hit: Hit = random_model_obj(cast(Model, Hit))
        mock_hit_svc.transition_hit.return_value = (hit, "v2")

        with request_context.test_request_context(
            method="POST",
            json={"transition": "release", "data": {"automated": True}},
            headers={"Authorization": "Bearer ."},
        ):
            transition(hit.howler.id, user=user, record=hit, server_version="v1")

        assert "automated" not in mock_hit_svc.transition_hit.call_args.kwargs

    @pytest.mark.parametrize("data", [[], None, "release", 1])
    @patch("howler.api.v1.hit.hit_service")
    @patch("howler.security.login.auth_service")
    def test_transition_rejects_non_object_data(self, mock_auth_service, mock_hit_svc, data, request_context: Flask):
        from howler.api.v1.hit import transition
        from howler.odm.models.hit import Hit

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        hit: Hit = random_model_obj(cast(Model, Hit))

        with request_context.test_request_context(
            method="POST",
            json={"transition": "release", "data": data},
            headers={"Authorization": "Bearer ."},
        ):
            result = transition(hit.howler.id, user=user, record=hit, server_version="v1")

        assert result.status_code == 400
        assert result.get_json()["api_error_message"] == "Invalid transition data"
        mock_hit_svc.transition_hit.assert_not_called()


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
# PATCH /api/v2/ingest/<index>/<id>/overwrite
# ---------------------------------------------------------------------------


class TestOverwrite:
    """Tests for the overwrite endpoint."""

    @patch("howler.services.annotation_queue_service.enqueue_targets", Mock())
    @patch("howler.services.ingest_service.INDEXES", {"hit": None})
    @patch("howler.services.ingest_service.datastore")
    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_success(self, mock_auth_service, mock_ds, mock_service_ds, request_context: Flask):
        """Returns 200 with the updated record on successful overwrite."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_service_ds.return_value = mock_ds.return_value

        existing = {"howler": {"id": "hit-001", "analytic": "A"}, "event": {"kind": "alert"}}
        mock_ds.return_value.__getitem__.return_value.get.side_effect = [
            (existing, "v1"),
            ({"howler": {"id": "hit-001", "analytic": "B"}, "event": {"kind": "alert"}}, "v2"),
        ]
        mock_ds.return_value.__getitem__.return_value.save.return_value = True

        with request_context.test_request_context(
            method="PATCH",
            json={"howler": {"analytic": "B"}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", user=user)

            assert result.status_code == 200
            assert result.headers.get("ETag") == "v2"
            save = mock_ds.return_value.__getitem__.return_value.save
            save.assert_called_once()
            assert save.call_args.args == (
                "hit-001",
                {"howler.id": "hit-001", "howler.analytic": "B", "event.kind": "alert"},
            )
            assert save.call_args.kwargs["version"] == "v1"

    @patch("howler.services.ingest_service.INDEXES", {"hit": None})
    @patch("howler.services.ingest_service.post_write_service.record_saved")
    @patch("howler.services.ingest_service.datastore")
    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_applies_override_and_effective_tier_together(
        self, mock_auth_service, mock_ds, mock_service_ds, _record_saved, request_context: Flask, monkeypatch
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_service_ds.return_value = mock_ds.return_value
        emit = Mock()
        monkeypatch.setattr("howler.services.ingest_service.comms_service.emit", emit)
        existing = {
            "howler": {
                "id": "hit-001",
                "analytic": "A",
                "aim": {
                    "concern": 4,
                    "assurance": 0,
                    "efficacy": 1,
                    "score": 4,
                    "ambiguity": 0,
                    "score_tier": 0,
                    "ambiguity_tier": 0,
                    "calculated_tier": 0,
                    "tier": 0,
                    "count": 1,
                    "profile_hash": "profile",
                    "calculated": "2026-01-01T00:00:00Z",
                },
                "log": [],
            },
            "event": {"kind": "alert"},
        }
        overridden_record = {
            "howler": {
                **existing["howler"],
                "aim": {
                    **existing["howler"]["aim"],
                    "tier_override": 6,
                    "tier_override_reason": "urgent investigation",
                    "tier": 6,
                },
                "log": [
                    {
                        "timestamp": "2026-01-01T00:00:00Z",
                        "key": "howler.aim.tier_override",
                        "explanation": "Tier override set to 6: urgent investigation",
                        "new_value": "6",
                        "previous_value": "None",
                        "type": "set",
                        "user": user.uname,
                    }
                ],
            },
            "event": {"kind": "alert"},
        }
        cleared_record = {
            "howler": {
                **existing["howler"],
                "log": [
                    {
                        "timestamp": "2026-01-01T00:00:00Z",
                        "key": "howler.aim.tier_override",
                        "explanation": "Tier override cleared from 6.",
                        "new_value": "None",
                        "previous_value": "6",
                        "type": "removed",
                        "user": user.uname,
                    }
                ],
            },
            "event": {"kind": "alert"},
        }
        mock_ds.return_value.__getitem__.return_value.get.side_effect = [
            (existing, "v1"),
            (overridden_record, "v2"),
            (overridden_record, "v2"),
            (cleared_record, "v3"),
        ]
        mock_ds.return_value.__getitem__.return_value.save.return_value = True

        with request_context.test_request_context(
            method="PATCH",
            json={"howler": {"aim": {"tier_override": 6, "tier_override_reason": "urgent investigation"}}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", user=user)

        assert result.status_code == 200
        save = mock_ds.return_value.__getitem__.return_value.save
        saved = save.call_args_list[0].args[1]
        assert saved["howler.aim.calculated_tier"] == 0
        assert saved["howler.aim.tier_override"] == 6
        assert saved["howler.aim.tier_override_reason"] == "urgent investigation"
        assert saved["howler.aim.tier"] == 6
        assert "urgent investigation" in saved["howler.log"][-1]["explanation"]
        assert emit.call_args.args[0] == "hits"
        assert emit.call_args.args[1]["hit"]["howler"]["aim"]["tier_override"] == 6

        with request_context.test_request_context(
            method="PATCH",
            json={"howler": {"aim": {"tier_override": None}}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            clear_result: Response = overwrite(index="hit", id="hit-001", user=user)

        assert clear_result.status_code == 200
        cleared = save.call_args_list[1].args[1]
        assert cleared["howler.aim.calculated_tier"] == 0
        assert cleared["howler.aim.tier"] == 0
        assert "howler.aim.tier_override" not in cleared
        assert "howler.aim.tier_override_reason" not in cleared
        assert len(emit.call_args_list) == 2
        assert emit.call_args_list[1].args[0] == "hits"
        assert "tier_override" not in emit.call_args_list[1].args[1]["hit"]["howler"]["aim"]

    @pytest.mark.parametrize("value", [True, 6.0, "6", -1, 7])
    @patch("howler.services.ingest_service.INDEXES", {"hit": None})
    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_rejects_invalid_tier_override(self, mock_auth_service, mock_ds, request_context, value):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_ds.return_value.__getitem__.return_value.get.return_value = ({"howler": {"id": "hit-001"}}, "v1")

        with request_context.test_request_context(
            method="PATCH",
            json={"howler.aim.tier_override": value, "howler.aim.tier_override_reason": "invalid"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", user=user)

        assert result.status_code == 400
        mock_ds.return_value.__getitem__.return_value.save.assert_not_called()

    @pytest.mark.parametrize(
        "payload",
        [
            {"howler.aim.tier_override": 6},
            {"howler": {"aim": {"tier_override": 6, "tier_override_reason": "   "}}},
            {"howler": {"aim": {"score": 99}}},
        ],
    )
    @patch("howler.services.ingest_service.INDEXES", {"hit": None})
    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_rejects_missing_reason_or_computed_field_change(
        self, mock_auth_service, mock_ds, request_context, payload
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        existing = {
            "howler": {
                "id": "hit-001",
                "aim": {"score": 4, "calculated_tier": 0, "tier": 0},
            }
        }
        mock_ds.return_value.__getitem__.return_value.get.return_value = (existing, "v1")

        with request_context.test_request_context(
            method="PATCH",
            json=payload,
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", user=user)

        assert result.status_code == 400
        mock_ds.return_value.__getitem__.return_value.save.assert_not_called()

    @patch("howler.api.v1.hit.hit_service.save_hit")
    @patch("howler.security.login.auth_service")
    def test_v1_overwrite_rejects_boolean_matching_an_existing_override(
        self, mock_auth_service, mock_save_hit, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        record = Hit(
            {
                "howler": {
                    "id": "hit-001",
                    "analytic": "Test",
                    "hash": "a",
                    "aim": {"tier_override": 1, "tier_override_reason": "existing reason", "tier": 1},
                }
            }
        )

        with request_context.test_request_context(
            method="PUT",
            json={"howler": {"aim": {"tier_override": True, "tier_override_reason": "existing reason"}}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.hit import overwrite_hit

            result: Response = overwrite_hit("hit-001", user=user, record=record, server_version="v1")

        assert result.status_code == 400
        mock_save_hit.assert_not_called()

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_multi_index_returns_400(self, mock_auth_service, mock_ds, request_context: Flask):
        """Returns 400 when index contains a comma."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        with request_context.test_request_context(
            method="PATCH",
            json={"howler": {"analytic": "B"}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit,event", id="hit-001", server_version="v1", user=user)

            assert result.status_code == 400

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

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_not_found(self, mock_auth_service, mock_ds, request_context: Flask):
        """Returns 404 when the record does not exist."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_ds.return_value.__getitem__.return_value.get.return_value = (None, "create")

        with request_context.test_request_context(
            method="PATCH",
            json={"howler": {"analytic": "B"}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", server_version="v1", user=user)

            assert result.status_code == 404

    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_non_dict_body_returns_400(self, mock_auth_service, mock_ds, request_context: Flask):
        """Returns 400 when the JSON payload is not a dict."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_ds.return_value.__getitem__.return_value.get.return_value = ({"howler": {"id": "hit-001"}}, "v1")

        with request_context.test_request_context(
            method="PATCH",
            json=["not", "a", "dict"],
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", server_version="v1", user=user)

            assert result.status_code == 400

    @pytest.mark.parametrize(
        "payload",
        [
            {"howler": {"id": "hit-002"}, "classification": "RESTRICTED"},
            {"howler.id": "hit-002", "classification": "RESTRICTED"},
            {"howler.id.extra": "changed"},
            {"howler": {"id": {"extra": "changed"}}},
        ],
    )
    @patch("howler.api.v2.ingest.datastore")
    @patch("howler.security.login.auth_service")
    def test_overwrite_mismatched_howler_id_returns_400(
        self, mock_auth_service, mock_ds, payload, request_context: Flask
    ):
        """Returns 400 without saving when embedded howler.id differs from the URL ID."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_ds.return_value.__getitem__.return_value.get.return_value = ({"howler": {"id": "hit-001"}}, "v1")

        with request_context.test_request_context(
            method="PATCH",
            json=payload,
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.ingest import overwrite

            result: Response = overwrite(index="hit", id="hit-001", server_version="v1", user=user)

            assert result.status_code == 400
            mock_ds.return_value.__getitem__.return_value.save.assert_not_called()

    @pytest.mark.parametrize(
        "payload",
        [
            {"howler": {"id": "hit-002"}},
            {"howler.id": "hit-002"},
            {"howler.id.extra": "changed"},
            {"howler": {"id": {"extra": "changed"}}},
        ],
    )
    @patch("howler.api.v1.hit.hit_service.save_hit")
    @patch("howler.security.login.auth_service")
    def test_v1_hit_overwrite_rejects_nested_or_mismatched_howler_id(
        self, mock_auth_service, mock_save_hit, payload, request_context: Flask
    ):
        """Returns 400 without saving when v1 hit overwrite modifies howler.id or howler.id.*."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        record = Hit({"howler": {"id": "hit-001", "analytic": "Test", "hash": "a"}})

        with request_context.test_request_context(
            method="PUT",
            json=payload,
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.hit import overwrite_hit

            result: Response = overwrite_hit("hit-001", user=user, record=record, server_version="v1")

            assert result.status_code == 400
            mock_save_hit.assert_not_called()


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
