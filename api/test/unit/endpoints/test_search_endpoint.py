"""Unit tests for the search API endpoint (howler.api.v2.search)."""

import importlib
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, create_autospec, patch

import elasticsearch
import pytest
from flask import Flask, Response

from howler.models.fields import HowlerFieldMetadata
from howler.models.registry import model_registry
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    app.config.update(SECRET_KEY="test test")
    return app


@pytest.fixture(autouse=True)
def isolate_quota_trackers():
    """Keep endpoint unit tests from touching the shared Redis-backed quota trackers."""
    with (
        patch("howler.security.login.QUOTA_TRACKER") as login_quota_tracker,
        patch("howler.api.QUOTA_TRACKER"),
    ):
        login_quota_tracker.begin.return_value = True
        yield


def _build_user(user_type: list[str] | None = None) -> User:
    user_data: User = random_model_obj(User)
    user_data.type = user_type or ["admin", "user"]
    user_data.uname = f"test_{uuid.uuid4().hex[:12]}"
    user_data.api_quota = 1000
    user_data.is_active = True
    return user_data


def _stored_field():
    return SimpleNamespace(metadata=HowlerFieldMetadata(kind="Keyword", index=True, store=True))


def _mock_auth(mock_auth_service, user, priv=None):
    """Configure auth mocks so api_login passes."""
    if priv is None:
        priv = ["R", "W", "E"]
    mock_auth_service.bearer_auth = MagicMock(return_value=(user, priv))


# ---------------------------------------------------------------------------
# generate_params()
# ---------------------------------------------------------------------------


class TestGenerateParams:
    """Tests for the generate_params helper."""

    @pytest.mark.parametrize(
        ("method", "values"),
        [("POST", {"query": "howler.id:*", "offset": 10, "rows": 50}), ("GET", {"query": "howler.id:*", "rows": "25"})],
    )
    def test_generate_params_extracts_fields(self, request_context: Flask, method, values):
        with request_context.test_request_context(
            method=method,
            json=values if method == "POST" else None,
            query_string=values if method == "GET" else None,
        ):
            from flask import request as flask_request

            from howler.api.v2.search import generate_params

            params, _ = generate_params(flask_request, list(values), [])
            assert params == values

    def test_generate_params_get_multi_fields(self, request_context: Flask):
        """GET requests use getlist for multi_fields."""
        with request_context.test_request_context(
            method="GET",
            query_string=[("filters", "f1"), ("filters", "f2")],
        ):
            from flask import request as flask_request

            from howler.api.v2.search import generate_params

            params, req_data = generate_params(flask_request, [], ["filters"])

            assert params["filters"] == ["f1", "f2"]

    def test_generate_params_post_multi_fields(self, request_context: Flask):
        """POST requests extract multi_fields from JSON body directly."""
        with request_context.test_request_context(
            method="POST",
            json={"filters": ["f1", "f2"], "metadata": ["dossiers"]},
            headers={"Content-Type": "application/json"},
        ):
            from flask import request as flask_request

            from howler.api.v2.search import generate_params

            params, req_data = generate_params(flask_request, [], ["filters", "metadata"])

            assert params["filters"] == ["f1", "f2"]
            assert params["metadata"] == ["dossiers"]

    def test_generate_params_post_bad_json_defaults(self, request_context: Flask):
        """POST with invalid JSON falls back to query=*:*."""
        with request_context.test_request_context(
            method="POST",
            data=b"not json",
            content_type="text/plain",
        ):
            from flask import request as flask_request

            from howler.api.v2.search import generate_params

            params, req_data = generate_params(flask_request, ["query"], [])

            assert req_data == {"query": "*:*"}


# ---------------------------------------------------------------------------
# GET/POST /api/v2/search/<indexes>
# ---------------------------------------------------------------------------


class TestSearch:
    """Tests for the search endpoint."""

    @patch("howler.api.v2.search.hit_service")
    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_search_success(self, mock_auth_service, mock_search_svc, mock_hit_svc, request_context: Flask):
        """Returns 200 with search results for a valid query."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_svc.DEFAULT_SORT = "event.created desc"
        mock_search_svc.search.return_value = {"total": 1, "items": [{"howler": {"id": "hit-1"}}], "offset": 0}

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

            assert result.status_code == 200
            body = result.get_json()
            assert body["api_response"]["total"] == 1
            mock_search_svc.search.assert_called_once()
            assert "sort" not in mock_search_svc.search.call_args.kwargs
            assert "include_unstored_fields" not in mock_search_svc.search.call_args.kwargs

    @pytest.mark.parametrize("method", ["GET", "POST"])
    @pytest.mark.parametrize("include_unstored_fields", [True, False])
    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_search_forwards_include_unstored_fields(
        self, mock_auth_service, mock_search_svc, request_context: Flask, method: str, include_unstored_fields: bool
    ):
        """GET and POST requests forward the parsed full-source flag to the service."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_search_svc.search.return_value = {"total": 0, "items": [], "offset": 0}
        payload = {"query": "howler.id:*", "include_unstored_fields": include_unstored_fields}

        with request_context.test_request_context(
            method=method,
            json=payload if method == "POST" else None,
            query_string=payload if method == "GET" else None,
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit,event", user=user)

        assert result.status_code == 200
        mock_search_svc.search.assert_called_once_with(
            "hit,event", "howler.id:*", user=user, include_unstored_fields=include_unstored_fields
        )

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_search_scroll_projects_stored_fields(
        self, mock_quota_tracker, mock_auth_service, mock_search, mock_get_collection, request_context: Flask
    ):
        """Scroll requests use the requested keep-alive and stored-field projection."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True

        collection = MagicMock()
        collection.model_class = None
        collection.stored_fields = {"name": _stored_field()}
        mock_get_collection.return_value = lambda: collection
        mock_search.return_value = {
            "total": 1,
            "items": [{"__index": "hit", "name": "allowed"}],
            "offset": 0,
        }

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*", "deep_paging_id": "*", "scroll": "37s", "fl": "name"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

        assert result.status_code == 200
        item = result.get_json()["api_response"]["items"][0]
        assert item == {"name": "allowed", "__index": "hit"}
        assert mock_search.call_args.args == ("hit", "id:*")
        assert mock_search.call_args.kwargs["scroll"] == "37s"
        assert mock_search.call_args.kwargs["deep_paging_id"] == "*"
        assert mock_search.call_args.kwargs["fl"] == "name"
        assert mock_search.call_args.kwargs["include_id"] is False

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_search_scroll_continuation_without_scroll_is_projected(
        self, mock_quota_tracker, mock_auth_service, mock_search, mock_get_collection, request_context: Flask
    ):
        """Scroll continuation remains projected when the client omits the keep-alive."""
        from howler.api.search_utils import issue_scroll_token

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True

        hit_collection = MagicMock()
        hit_collection.model_class = None
        hit_collection.stored_fields = {"action.operations.operation_id": _stored_field()}
        user_collection = MagicMock()
        user_collection.model_class = None
        user_collection.stored_fields = {"uname": _stored_field()}
        collections = {"hit": hit_collection, "user": user_collection}
        mock_get_collection.side_effect = lambda index, _user: lambda: collections[index]
        mock_search.return_value = {
            "total": 2,
            "items": [
                {
                    "__index": "hit",
                    "action": {"operations": [{"operation_id": "add_label"}]},
                },
                {"__index": "user", "uname": "allowed"},
            ],
            "offset": 0,
        }

        token = issue_scroll_token(user, "hit,user", "scroll-token", "id:*")

        with request_context.test_request_context(
            method="POST",
            json={
                "query": "id:*",
                "deep_paging_id": token,
                "fl": "action.operations.operation_id,uname",
            },
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit,user", user=user)

        assert result.status_code == 200
        assert result.get_json()["api_response"]["items"] == [
            {"action": {"operations": [{"operation_id": "add_label"}]}, "__index": "hit"},
            {"uname": "allowed", "__index": "user"},
        ]
        assert mock_search.call_args.kwargs["scroll"] is None
        assert mock_search.call_args.kwargs["deep_paging_id"] == "scroll-token"
        assert mock_search.call_args.kwargs["fl"] == "action.operations.operation_id,uname"
        assert mock_search.call_args.kwargs["include_id"] is False

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_search_scroll_applies_allowlist_per_index(
        self, mock_quota_tracker, mock_auth_service, mock_search, mock_get_collection, request_context: Flask
    ):
        """Multi-index scroll results use each item's own collection allowlist."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True

        hit_collection = MagicMock()
        hit_collection.model_class = None
        hit_collection.stored_fields = {
            "uname": _stored_field(),
            "hit_only": _stored_field(),
        }
        user_collection = MagicMock()
        user_collection.model_class = None
        user_collection.stored_fields = {"uname": _stored_field()}
        collections = {"hit": hit_collection, "user": user_collection}
        mock_get_collection.side_effect = lambda index, _user: lambda: collections[index]
        mock_search.return_value = {
            "total": 2,
            "items": [
                {"__index": "hit", "uname": "hit", "hit_only": "allowed"},
                {"__index": "user", "uname": "user"},
            ],
            "offset": 0,
        }

        with request_context.test_request_context(
            method="POST",
            json={
                "query": "id:*",
                "deep_paging_id": "*",
                "scroll": "1m",
                "fl": "uname,hit_only",
            },
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit, user", user=user)

        assert result.status_code == 200
        assert result.get_json()["api_response"]["items"] == [
            {"uname": "hit", "hit_only": "allowed", "__index": "hit"},
            {"uname": "user", "__index": "user"},
        ]
        assert mock_search.call_args.kwargs["fl"] == "uname,hit_only"

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.datastore")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_search_scroll_rejects_sensitive_user_fields(
        self, mock_quota_tracker, mock_auth_service, mock_datastore, mock_get_collection, request_context: Flask
    ):
        """Applying the scroll allowlist does not bypass sensitive-user-field rejection."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_get_collection.return_value = lambda: SimpleNamespace(
            model_class=User,
            stored_fields={
                name: field
                for name, field in model_registry.flat_fields(User).items()
                if field.metadata is not None and field.metadata.store
            },
        )

        with request_context.test_request_context(
            method="POST",
            json={"query": "uname:*", "deep_paging_id": "*", "scroll": "1m", "fl": "password"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="user", user=user)

        assert result.status_code == 400
        mock_datastore.assert_not_called()
        mock_get_collection.assert_called_once()

    @patch("howler.services.search_service.clear_scroll")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_clear_scroll(self, mock_quota_tracker, mock_auth_service, mock_clear_scroll, request_context: Flask):
        """A caller can clear a scroll context they opened."""
        from howler.api.search_utils import issue_scroll_token

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_clear_scroll.return_value = {"succeeded": True, "num_freed": 1}
        token = issue_scroll_token(user, "hit", "scroll-raw", "id:*")

        with request_context.test_request_context(
            method="DELETE",
            json={"scroll_id": token},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import clear_scroll

            result: Response = clear_scroll(user=user)

        assert result.status_code == 200
        mock_clear_scroll.assert_called_once_with("scroll-raw")

    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    @pytest.mark.parametrize("api_module", ["howler.api.v1.search", "howler.api.v2.search"])
    def test_clear_scroll_retry_failure_is_sanitized_as_503(
        self, mock_quota_tracker, mock_auth_service, api_module: str, request_context: Flask
    ):
        from howler.datastore.exceptions import SearchRetryException

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R"])
        mock_quota_tracker.begin.return_value = True
        with patch(
            f"{api_module}.search_service.clear_owned_scroll",
            side_effect=SearchRetryException("scroll_id: raw-es-scroll, connection reset"),
        ):
            with request_context.test_request_context(
                method="DELETE",
                json={"scroll_id": "safe-encrypted-token"},
                headers={"Authorization": "Bearer ."},
            ):
                clear_scroll = importlib.import_module(api_module).clear_scroll
                result: Response = clear_scroll(user=user)

        assert result.status_code == 503
        assert "raw-es-scroll" not in result.get_data(as_text=True)
        assert "connection reset" not in result.get_data(as_text=True)

    @pytest.mark.parametrize(
        ("api_module", "route_args"),
        [
            ("howler.api.v1.search", {"index": "hit"}),
            ("howler.api.v2.search", {"indexes": "hit"}),
        ],
    )
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_scroll_search_retry_failure_returns_sanitized_503(
        self,
        mock_quota_tracker,
        mock_auth_service,
        api_module: str,
        route_args: dict[str, str],
        request_context: Flask,
    ):
        from howler.datastore.exceptions import SearchRetryException

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R"])
        mock_quota_tracker.begin.return_value = True

        with (
            patch(
                f"{api_module}.search_service.scroll_search",
                side_effect=SearchRetryException("raw-scroll-id: connection reset"),
            ),
            patch(f"{api_module}.get_collection", return_value=MagicMock()) as mock_get_collection,
            patch(f"{api_module}.get_default_sort", create=True, return_value="id asc"),
        ):
            with request_context.test_request_context(
                method="POST",
                json={"query": "id:*", "deep_paging_id": "*"},
                headers={"Authorization": "Bearer ."},
            ):
                search = importlib.import_module(api_module).search
                result: Response = search(user=user, **route_args)

        assert result.status_code == 503
        assert "raw-scroll-id" not in result.get_data(as_text=True)
        assert "connection reset" not in result.get_data(as_text=True)
        if api_module.endswith("v1.search"):
            mock_get_collection.assert_called_once_with("hit", user)

    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_search_normalizes_sort(self, mock_auth_service, mock_search_svc, request_context: Flask):
        """Splits comma-separated sort fields and removes empty entries."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_svc.search.return_value = {"total": 0, "items": [], "offset": 0}

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "sort": "event.created desc,,howler.id asc"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

            assert result.status_code == 200
            assert mock_search_svc.search.call_args.kwargs["sort"] == ["event.created desc", "howler.id asc"]

    @pytest.mark.parametrize("sensitive_field", ["password", "apikeys", "*"])
    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_search_rejects_sensitive_user_fields(
        self, mock_auth_service, mock_search_svc, request_context: Flask, sensitive_field: str
    ):
        """Maps the service's sensitive field exception to a forbidden response."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        from howler.services.search_service import SensitiveUserFieldsException

        mock_search_svc.search.side_effect = SensitiveUserFieldsException("Invalid fields to retrieve.")

        with request_context.test_request_context(
            method="POST",
            json={"query": "uname:*", "fl": sensitive_field},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="user", user=user)

            assert result.status_code == 403
            mock_search_svc.search.assert_called_once()

    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_search_no_query_returns_400(self, mock_auth_service, mock_search_svc, request_context: Flask):
        """Returns 400 when no query is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_svc.DEFAULT_SORT = "event.created desc"

        with request_context.test_request_context(
            method="POST",
            json={"rows": 10},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

            assert result.status_code == 400
            mock_search_svc.search.assert_not_called()

    @patch("howler.api.v2.search.hit_service")
    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_search_with_metadata_augments(
        self, mock_auth_service, mock_search_svc, mock_hit_svc, request_context: Flask
    ):
        """When metadata is requested for hit index, augment_metadata is called."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        items = [{"howler": {"id": "hit-1"}}]
        mock_search_svc.DEFAULT_SORT = "event.created desc"
        mock_search_svc.search.return_value = {"total": 1, "items": items, "offset": 0}

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "metadata": ["dossiers"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

            assert result.status_code == 200
            mock_hit_svc.augment_metadata.assert_called_once_with(items, ["dossiers"], user)

    @patch("howler.api.v2.search.hit_service")
    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_search_passes_access_control_for_hits(
        self, mock_auth_service, mock_search_svc, mock_hit_svc, request_context: Flask
    ):
        """Search on 'hit' index includes access_control in params."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_svc.DEFAULT_SORT = "event.created desc"
        mock_search_svc.search.return_value = {"total": 0, "items": [], "offset": 0}

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            search(indexes="hit", user=user)

            call_kwargs = mock_search_svc.search.call_args
            assert "user" in call_kwargs.kwargs


# ---------------------------------------------------------------------------
# GET/POST /api/v2/search/count/<index>
# ---------------------------------------------------------------------------


class TestCount:
    """Tests for the count endpoint."""

    @patch("howler.api.v2.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_count_success(self, mock_auth_service, mock_get_collection, request_context: Flask):
        """Returns 200 with the count for a valid query."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_collection = MagicMock()
        mock_collection.return_value.count.return_value = 42
        mock_get_collection.return_value = mock_collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import count

            result: Response = count(index="hit", user=user)

            assert result.status_code == 200
            body = result.get_json()
            assert body["api_response"] == 42

    @patch("howler.api.v2.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_count_invalid_index_returns_400(self, mock_auth_service, mock_get_collection, request_context: Flask):
        """Returns 400 when the index is not valid."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_get_collection.return_value = None

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import count

            result: Response = count(index="invalid_index", user=user)

            assert result.status_code == 400

    @patch("howler.api.v2.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_count_no_query_returns_400(self, mock_auth_service, mock_get_collection, request_context: Flask):
        """Returns 400 when no query is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_get_collection.return_value = MagicMock()

        with request_context.test_request_context(
            method="POST",
            json={"rows": 10},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import count

            result: Response = count(index="hit", user=user)

            assert result.status_code == 400

    @patch("howler.api.v2.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_count_search_exception_returns_400(self, mock_auth_service, mock_get_collection, request_context: Flask):
        """Returns 400 when the search raises a SearchException."""
        from howler.datastore.exceptions import SearchException

        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_collection = MagicMock()
        mock_collection.return_value.count.side_effect = SearchException("bad query")
        mock_get_collection.return_value = mock_collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "bad:::query"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import count

            result: Response = count(index="hit", user=user)

            assert result.status_code == 400


# ---------------------------------------------------------------------------
# GET/POST /api/v2/search/<index>/explain
# ---------------------------------------------------------------------------


class TestExplain:
    """Tests for the explain endpoint."""

    @patch("howler.services.lucene_service.datastore")
    @patch("howler.api.v2.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_explain_success(self, mock_auth_service, mock_get_collection, mock_ds, request_context: Flask):
        """Returns 200 with query explanation on success."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_collection = MagicMock()
        mock_collection.return_value.index_name = "howler-hit"
        mock_get_collection.return_value = mock_collection

        mock_indices = MagicMock()
        mock_indices.validate_query.return_value.body = {
            "_shards": {},
            "valid": True,
            "explanations": [{"valid": True, "explanation": "MatchAll", "index": "howler-hit"}],
        }
        mock_ds.return_value.hit.datastore.client = MagicMock()
        mock_ds.return_value.hit.datastore.client.indices = mock_indices

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import explain_query

            result: Response = explain_query(index="hit", user=user)

            assert result.status_code == 200
            body = result.get_json()
            assert body["api_response"]["valid"] is True
            assert "_shards" not in body["api_response"]
            assert "index" not in body["api_response"]["explanations"][0]

    @patch("howler.api.v2.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_explain_invalid_index_returns_400(self, mock_auth_service, mock_get_collection, request_context: Flask):
        """Returns 400 when the index is not valid."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_get_collection.return_value = None

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import explain_query

            result: Response = explain_query(index="badindex", user=user)

            assert result.status_code == 400

    @patch("howler.api.v2.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_explain_no_query_returns_400(self, mock_auth_service, mock_get_collection, request_context: Flask):
        """Returns 400 when no query is provided."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_get_collection.return_value = MagicMock()

        with request_context.test_request_context(
            method="POST",
            json={"rows": 10},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import explain_query

            result: Response = explain_query(index="hit", user=user)

            assert result.status_code == 400


# ---------------------------------------------------------------------------
# GET/POST /api/v1/search/grouped/<index>/<group_field>
# ---------------------------------------------------------------------------


class TestGroupedSearch:
    """Tests for the grouped search endpoint."""

    @patch("howler.api.v1.search.get_default_sort", return_value="name asc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_grouped_user_search_without_field_list_checks_group_field(
        self,
        mock_quota_tracker,
        mock_auth_service,
        mock_get_collection,
        mock_default_sort,
        request_context: Flask,
    ):
        """A missing optional fl must not be treated as a malformed field request."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.grouped_search.return_value = {
            "total": 1,
            "items": [{"value": "Test User", "total": 1, "items": []}],
        }
        mock_get_collection.return_value = lambda: collection

        with request_context.test_request_context(method="GET", headers={"Authorization": "Bearer ."}):
            from howler.api.v1.search import group_search

            result: Response = group_search(index="user", group_field="name", user=user)

        assert result.status_code == 200


# ---------------------------------------------------------------------------
# GET/POST /api/v2/search/facet/<indexes>
# ---------------------------------------------------------------------------


class TestFacet:
    """Tests for the facet endpoint."""

    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_facet_success(self, mock_auth_service, mock_search_service, request_context: Flask):
        """Returns 200 with facet results for a valid request."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_service.facet.return_value = {"howler.analytic": {"AnalyticA": 5, "AnalyticB": 3}}

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "fields": ["howler.analytic"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import facet

            result: Response = facet(indexes="hit", user=user)

            assert result.status_code == 200
            body = result.get_json()
            assert body["api_response"]["howler.analytic"]["AnalyticA"] == 5
            mock_search_service.facet.assert_called_once()

    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_facet_service_exception_returns_400(self, mock_auth_service, mock_search_service, request_context: Flask):
        """Returns 400 when the service raises SearchException."""
        from howler.datastore.exceptions import SearchException

        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_service.facet.side_effect = SearchException("Not a valid index to search in: badindex")

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "fields": ["howler.analytic"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import facet

            result: Response = facet(indexes="badindex", user=user)

            assert result.status_code == 400

    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_facet_passes_expected_params(self, mock_auth_service, mock_search_service, request_context: Flask):
        """Facet passes parsed params through to search_service.facet."""
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_service.facet.return_value = {"howler.analytic": {"AnalyticA": 5}}

        with request_context.test_request_context(
            method="POST",
            json={
                "query": "howler.id:*",
                "fields": ["howler.analytic"],
                "filters": ["howler.status:open"],
                "mincount": 2,
                "rows": 11,
            },
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import facet

            result: Response = facet(indexes="hit", user=user)

            assert result.status_code == 200
            mock_search_service.facet.assert_called_once_with(
                indexes="hit",
                fields=["howler.analytic"],
                query="howler.id:*",
                mincount=2,
                rows=11,
                filters=["howler.status:open"],
                user=user,
            )


def _scroll_collection(*stored_fields: str) -> MagicMock:
    collection = MagicMock()
    collection.model_class = None
    collection.stored_fields = {field: _stored_field() for field in stored_fields}
    return collection


class TestScrollTokens:
    """Scroll IDs handed to clients are bound to their opener and cannot be replayed by other callers."""

    @pytest.mark.parametrize("version", [1, 2])
    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (elasticsearch.exceptions.TransportError("No search context found for raw-es-scroll"), 400),
            (elasticsearch.exceptions.ConnectionError("raw-es-scroll"), 503),
        ],
    )
    def test_continuation_backend_errors_do_not_expose_scroll_id(self, request_context: Flask, version, error, status):
        from howler.api.search_utils import issue_scroll_token

        user = _build_user()
        token = issue_scroll_token(user, "hit", "raw-es-scroll", "id:*")
        endpoint = importlib.import_module(f"howler.api.v{version}.search")
        with (
            patch("howler.security.login.auth_service") as mock_auth,
            patch("howler.services.search_service.get_collection", return_value=lambda: _scroll_collection("name")),
            patch("howler.services.search_service.datastore") as mock_datastore,
            request_context.test_request_context(
                method="POST",
                json={"query": "id:*", "deep_paging_id": token, "fl": "name"},
                headers={"Authorization": "Bearer ."},
            ),
        ):
            _mock_auth(mock_auth, user)
            mock_datastore.return_value.ds.client.scroll.side_effect = error
            result: Response = endpoint.search(**{"index" if version == 1 else "indexes": "hit"}, user=user)

        assert result.status_code == status
        assert "raw-es-scroll" not in result.get_data(as_text=True)

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_open_returns_token_bound_to_opener(
        self, mock_quota_tracker, mock_auth_service, mock_search, mock_get_collection, request_context: Flask
    ):
        """Clients receive a token that resolves back to the raw scroll ID for the opener only."""
        from howler.api.search_utils import resolve_deep_paging_id

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_get_collection.return_value = lambda: _scroll_collection("name")
        mock_search.return_value = {
            "total": 2,
            "items": [{"__index": "hit", "id": "hit-1", "name": "allowed"}],
            "offset": 0,
            "next_deep_paging_id": "raw-es-scroll",
        }

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*", "deep_paging_id": "*", "fl": "name"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

        assert result.status_code == 200
        token = result.get_json()["api_response"]["next_deep_paging_id"]
        assert token != "raw-es-scroll"
        assert resolve_deep_paging_id(user, "hit", token, "id:*") == "raw-es-scroll"

    @pytest.mark.parametrize("case", ["other_user", "raw_scroll_id", "revoked_access", "other_index"])
    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_continuation_rejects_foreign_or_stale_tokens(
        self,
        mock_quota_tracker,
        mock_auth_service,
        mock_search,
        mock_get_collection,
        request_context: Flask,
        case: str,
    ):
        """A token continues only for its opener, on the same indexes, with unchanged access control."""
        from howler.api.search_utils import issue_scroll_token

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_get_collection.return_value = lambda: _scroll_collection("name")

        token = "raw-es-scroll"
        if case == "other_user":
            token = issue_scroll_token(_build_user(), "hit", token, "id:*")
        elif case == "revoked_access":
            user.type = ["user"]
            user.classification = "RESTRICTED"
            token = issue_scroll_token(user, "hit", token, "id:*")
            user.classification = "UNRESTRICTED"
        elif case == "other_index":
            token = issue_scroll_token(user, "user", token, "id:*")

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*", "deep_paging_id": token, "fl": "name"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

        assert result.status_code == 403
        mock_search.assert_not_called()

    @pytest.mark.parametrize("scroll", ["11m", "1h", "0s", "soon", 60])
    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_open_rejects_unbounded_keep_alive(
        self,
        mock_quota_tracker,
        mock_auth_service,
        mock_search,
        mock_get_collection,
        request_context: Flask,
        scroll,
    ):
        """Client-controlled keep-alive is capped so a caller cannot hold scroll contexts open indefinitely."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_get_collection.return_value = lambda: _scroll_collection("name")

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*", "deep_paging_id": "*", "fl": "name", "scroll": scroll},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

        assert result.status_code == 400
        mock_search.assert_not_called()

    @pytest.mark.parametrize("scroll_id", ["other_user", "raw_scroll_id", "_all"])
    @patch("howler.services.search_service.clear_scroll")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_clear_rejects_tokens_not_owned_by_caller(
        self, mock_quota_tracker, mock_auth_service, mock_clear_scroll, request_context: Flask, scroll_id: str
    ):
        """Only the opener of a scroll can clear it."""
        from howler.api.search_utils import issue_scroll_token

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True

        value = scroll_id
        if scroll_id == "other_user":
            value = issue_scroll_token(_build_user(), "hit", "raw-es-scroll", "id:*")

        with request_context.test_request_context(
            method="DELETE",
            json={"scroll_id": value},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import clear_scroll

            result: Response = clear_scroll(user=user)

        assert result.status_code == 403
        mock_clear_scroll.assert_not_called()

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_scroll_user_wildcard_fields_use_the_safe_projection_path(
        self, mock_quota_tracker, mock_auth_service, mock_search, mock_get_collection, request_context: Flask
    ):
        """Search scroll wildcards reach the shared stored-field projection instead of raw source output."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_get_collection.return_value = lambda: _scroll_collection("uname")
        mock_search.return_value = {
            "total": 1,
            "items": [{"__index": "user", "uname": "alice"}],
            "offset": 0,
        }

        with request_context.test_request_context(
            method="POST",
            json={"query": "uname:*", "deep_paging_id": "*", "scroll": "1m", "fl": ["*"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="user", user=user)

        assert result.status_code == 200
        assert result.get_json()["api_response"]["items"] == [{"__index": "user", "uname": "alice"}]
        mock_get_collection.assert_not_called()
        mock_search.assert_called_once()
        assert mock_search.call_args.kwargs["fl"] == ["*"]
        assert mock_search.call_args.kwargs["include_id"] is True


class TestAssignedHitScrollTokenScope:
    """Assigned-hit paging cannot consume a scroll opened for a different search query."""

    @patch("howler.api.v1.hit.hit_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    @patch("howler.api.QUOTA_TRACKER")
    def test_assigned_hit_scroll_returns_and_advances_with_a_token(
        self,
        mock_api_quota_tracker,
        mock_quota_tracker,
        mock_auth_service,
        mock_hit_search,
        request_context: Flask,
    ):
        from howler.api.search_utils import resolve_deep_paging_id

        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_hit_search.side_effect = [
            {"items": [{"howler": {"id": "hit-1"}}], "next_deep_paging_id": "raw-first-scroll"},
            {"items": [{"howler": {"id": "hit-2"}}], "next_deep_paging_id": "raw-second-scroll"},
        ]
        query = f"howler.assignment:{user.uname}"

        with request_context.test_request_context(
            method="GET",
            query_string={"deep_paging_id": "*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.hit import get_assigned_hits

            first_response: Response = get_assigned_hits(user=user)

        first_result = first_response.get_json()["api_response"]
        first_token = first_result["next_deep_paging_id"]
        assert first_result["items"] == [{"howler": {"id": "hit-1"}}]
        assert "raw-first-scroll" not in first_response.get_data(as_text=True)
        assert resolve_deep_paging_id(user, "hit", first_token, query) == "raw-first-scroll"

        with request_context.test_request_context(
            method="GET",
            query_string={"deep_paging_id": first_token},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.hit import get_assigned_hits

            second_response: Response = get_assigned_hits(user=user)

        second_result = second_response.get_json()["api_response"]
        assert mock_hit_search.call_args_list[1].kwargs["deep_paging_id"] == "raw-first-scroll"
        assert resolve_deep_paging_id(user, "hit", second_result["next_deep_paging_id"], query) == "raw-second-scroll"
        assert mock_api_quota_tracker.end.call_count == 2

    @patch("howler.api.v1.hit.hit_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_assigned_hit_endpoint_rejects_token_for_another_query(
        self, mock_quota_tracker, mock_auth_service, mock_hit_search, request_context: Flask
    ):
        from howler.api.search_utils import issue_scroll_token

        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        token = issue_scroll_token(user, "hit", "raw-es-scroll", "id:*")

        with request_context.test_request_context(
            method="GET",
            query_string={"deep_paging_id": token},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.hit import get_assigned_hits

            result: Response = get_assigned_hits(user=user)

        assert result.status_code == 403
        mock_hit_search.assert_not_called()


class TestV1DeepPagingRouting:
    """Deep paging through v1 always uses the token path, even when the scroll keep-alive is omitted."""

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.api.v1.search.get_default_sort", return_value="event.created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_deep_paging_without_keep_alive_is_tokenised(
        self,
        mock_quota_tracker,
        mock_auth_service,
        mock_v1_get_collection,
        mock_default_sort,
        mock_search,
        mock_get_collection,
        request_context: Flask,
    ):
        """The legacy datastore deep paging path is not reachable with raw scroll IDs."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        legacy_collection = MagicMock()
        mock_v1_get_collection.return_value = lambda: legacy_collection
        mock_get_collection.return_value = lambda: _scroll_collection("name")
        mock_search.return_value = {
            "total": 1,
            "items": [],
            "offset": 0,
            "next_deep_paging_id": "raw-es-scroll",
        }

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*", "deep_paging_id": "*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import search

            result: Response = search(index="hit", user=user)

        assert result.status_code == 200
        legacy_collection.search.assert_not_called()
        assert mock_search.call_args.kwargs["deep_paging_id"] == "*"
        assert result.get_json()["api_response"]["next_deep_paging_id"] != "raw-es-scroll"


class TestCredentialGuards:
    """Sigma refuses deep paging, facets refuse non-stored user fields, and scroll refuses malformed field requests."""

    @patch("howler.services.search_service.get_collection")
    @patch("howler.services.search_service.search")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_scroll_rejects_non_list_field_request(
        self, mock_quota_tracker, mock_auth_service, mock_search, mock_get_collection, request_context: Flask
    ):
        """A JSON object in fl must not reach the stored-field projection as its keys."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True

        with request_context.test_request_context(
            method="POST",
            json={"query": "uname:*", "deep_paging_id": "*", "scroll": "1m", "fl": {"password": 1}},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="user", user=user)

        assert result.status_code == 400
        mock_get_collection.assert_not_called()
        mock_search.assert_not_called()

    @patch("howler.api.v1.search.get_default_sort", return_value="event.created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_sigma_rejects_deep_paging(
        self,
        mock_quota_tracker,
        mock_auth_service,
        mock_get_collection,
        mock_default_sort,
        request_context: Flask,
    ):
        """Sigma results are not scroll-tokenised, so raw scroll IDs must never be accepted or returned there."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        mock_get_collection.return_value = lambda: MagicMock()

        with request_context.test_request_context(
            method="POST",
            json={"sigma": "title: example", "deep_paging_id": "raw-es-scroll"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import sigma_search

            result: Response = sigma_search(index="hit", user=user)

        assert result.status_code == 400
        assert "Deep paging is not supported" in str(result.get_json())

    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_facet_rejects_non_stored_user_field(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, request_context: Flask
    ):
        """Facets on fields that are never stored (such as access_control) are refused on the user index."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.return_value.fields.return_value = {"access_control": {"type": "keyword"}}
        mock_get_collection.return_value = collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "uname:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import facet_field

            result: Response = facet_field(index="user", field="access_control", user=user)

        assert result.status_code == 403
        collection.return_value.facet.assert_not_called()

    @patch("howler.services.search_service.datastore")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v2_search_refuses_physical_index_names(
        self, mock_quota_tracker, mock_auth_service, mock_datastore, request_context: Flask
    ):
        """Physical index names bypass the logical-name field rules, so the real service refuses them."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True

        with request_context.test_request_context(
            method="POST",
            json={"query": "uname:*", "fl": ["password"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="howler-user", user=user)

        assert result.status_code == 400
        mock_datastore.return_value.ds.client.search.assert_not_called()

    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_histogram_refuses_non_stored_user_field(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, request_context: Flask
    ):
        """Histograms on non-stored user fields such as api_quota are refused."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.return_value.fields.return_value = {"api_quota": {"type": "integer"}}
        mock_get_collection.return_value = collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import histogram

            result: Response = histogram(index="user", field="api_quota", user=user)

        assert result.status_code == 403
        collection.return_value.histogram.assert_not_called()

    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_stats_refuses_non_stored_user_field(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, request_context: Flask
    ):
        """Stats on non-stored user fields such as api_quota are refused."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.return_value.fields.return_value = {"api_quota": {"type": "integer"}}
        mock_get_collection.return_value = collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import stats

            result: Response = stats(index="user", int_field="api_quota", user=user)

        assert result.status_code == 403
        collection.return_value.stats.assert_not_called()

    @patch("howler.api.v1.search.get_default_sort", return_value="event.created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_grouped_search_refuses_non_stored_group_field(
        self,
        mock_quota_tracker,
        mock_auth_service,
        mock_get_collection,
        mock_default_sort,
        request_context: Flask,
    ):
        """Grouping on a non-stored user field would return its values as group keys, so it is refused."""
        user = _build_user()
        mock_auth_service.bearer_auth.return_value = (user, ["R", "W", "E"])
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        mock_get_collection.return_value = collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "id:*"},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import group_search

            result: Response = group_search(index="user", group_field="api_quota", user=user)

        assert result.status_code == 403
        collection.return_value.grouped_search.assert_not_called()


class TestDossierProjectionHitIdPreservation:
    """Tests that dossier metadata matching works when fl omits howler.id."""

    @patch("howler.services.dossier_service.lucene_service.match_queries")
    def test_dossier_matching_accepts_synthetic_id_formats(self, mock_match_queries):
        from howler.services import dossier_service

        mock_match_queries.return_value = {"hit-1": {"0"}, "hit-2": {"0"}, "hit-3": set()}
        dossiers = [{"dossier_id": "d1", "query": "howler.status:open"}]

        result = dossier_service.get_matching_dossiers(
            [
                {"id": "hit-1", "howler": {"status": "open"}},
                {"id": ["hit-2"], "howler": {"status": "open"}},
                {"howler": {"id": "hit-3", "status": "closed"}},
            ],
            dossiers=dossiers,
        )

        mock_match_queries.assert_called_once_with(["hit-1", "hit-2", "hit-3"], {"0": "howler.status:open"})
        assert result == [dossiers, dossiers, []]

    @patch("howler.api.v2.search.hit_service")
    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_v2_search_preserves_and_strips_internal_id_for_dossier_projection(
        self, mock_auth_service, mock_search_svc, mock_hit_svc, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        seen_items: list[dict] = []

        def fake_augment(items, metadata, augment_user):
            seen_items.extend(item.copy() for item in items)
            for item in items:
                item["__dossiers"] = [{"dossier_id": "d1"}]

        mock_hit_svc.augment_metadata.side_effect = fake_augment
        mock_search_svc.search.return_value = {
            "total": 1,
            "offset": 0,
            "rows": 1,
            "items": [{"id": "hit-1", "__index": "hit", "howler": {"status": "open"}}],
        }

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "fl": "howler.status", "metadata": ["dossiers"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

        assert result.status_code == 200
        assert mock_search_svc.search.call_args.kwargs["include_id"] is True
        assert seen_items == [{"id": "hit-1", "__index": "hit", "howler": {"status": "open"}}]
        body = result.get_json()
        assert body["api_response"]["items"] == [
            {"__index": "hit", "howler": {"status": "open"}, "__dossiers": [{"dossier_id": "d1"}]}
        ]

    @patch("howler.api.v2.search.hit_service")
    @patch("howler.api.v2.search.search_service")
    @patch("howler.security.login.auth_service")
    def test_v2_search_keeps_id_when_explicitly_requested_with_dossiers(
        self, mock_auth_service, mock_search_svc, mock_hit_svc, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        mock_search_svc.search.return_value = {
            "total": 1,
            "offset": 0,
            "rows": 1,
            "items": [{"id": "hit-1", "__index": "hit", "howler": {"status": "open"}}],
        }

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "fl": "id,howler.status", "metadata": ["dossiers"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v2.search import search

            result: Response = search(indexes="hit", user=user)

        assert result.status_code == 200
        assert "include_id" not in mock_search_svc.search.call_args.kwargs
        body = result.get_json()
        assert body["api_response"]["items"] == [{"id": "hit-1", "__index": "hit", "howler": {"status": "open"}}]

    @patch("howler.api.v1.search.hit_service")
    @patch("howler.api.v1.search.get_default_sort", return_value="event.created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_v1_search_preserves_and_strips_internal_id_for_dossier_projection(
        self, mock_auth_service, mock_get_collection, mock_default_sort, mock_hit_svc, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        seen_items: list[dict] = []

        def fake_augment(items, metadata, augment_user):
            seen_items.extend(item.copy() for item in items)
            for item in items:
                item["__dossiers"] = [{"dossier_id": "d1"}]

        mock_hit_svc.augment_metadata.side_effect = fake_augment
        collection = MagicMock()
        collection.return_value.search.return_value = {
            "total": 1,
            "offset": 0,
            "rows": 1,
            "items": [{"id": ["hit-1"], "howler": {"status": "open"}}],
        }
        mock_get_collection.return_value = collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "fl": "howler.status", "metadata": ["dossiers"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import search

            result: Response = search(index="hit", user=user)

        assert result.status_code == 200
        assert collection.return_value.search.call_args.kwargs["fl"] == "howler.status,id"
        assert seen_items == [{"id": ["hit-1"], "howler": {"status": "open"}}]
        body = result.get_json()
        assert body["api_response"]["items"] == [{"howler": {"status": "open"}, "__dossiers": [{"dossier_id": "d1"}]}]

    @patch("howler.api.v1.search.hit_service")
    @patch("howler.api.v1.search.get_default_sort", return_value="event.created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_v1_search_appends_and_strips_id_for_wildcard_matching_id_prefix(
        self, mock_auth_service, mock_get_collection, mock_default_sort, mock_hit_svc, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        collection = MagicMock()
        collection.return_value.search.return_value = {
            "total": 1,
            "offset": 0,
            "rows": 1,
            "items": [{"id": ["hit-1"], "howler": {"status": "open"}}],
        }
        mock_get_collection.return_value = collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "fl": "i*", "metadata": ["dossiers"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import search

            result: Response = search(index="hit", user=user)

        assert result.status_code == 200
        assert collection.return_value.search.call_args.kwargs["fl"] == "i*,id"
        body = result.get_json()
        assert body["api_response"]["items"] == [{"howler": {"status": "open"}}]

    @patch("howler.api.v1.search.hit_service")
    @patch("howler.api.v1.search.get_default_sort", return_value="event.created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_v1_search_appends_and_strips_id_for_parent_howler_field(
        self, mock_auth_service, mock_get_collection, mock_default_sort, mock_hit_svc, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)

        seen_items: list[dict] = []

        def fake_augment(items, metadata, augment_user):
            seen_items.extend(item.copy() for item in items)
            for item in items:
                item["__dossiers"] = [{"dossier_id": "d1"}]

        mock_hit_svc.augment_metadata.side_effect = fake_augment
        collection = MagicMock()
        collection.return_value.search.return_value = {
            "total": 1,
            "offset": 0,
            "rows": 1,
            "items": [{"id": ["hit-1"], "howler": {}, "event": {"action": "login"}}],
        }
        mock_get_collection.return_value = collection

        with request_context.test_request_context(
            method="POST",
            json={"query": "howler.id:*", "fl": "howler,event.action", "metadata": ["dossiers"]},
            headers={"Authorization": "Bearer ."},
        ):
            from howler.api.v1.search import search

            result: Response = search(index="hit", user=user)

        assert result.status_code == 200
        assert collection.return_value.search.call_args.kwargs["fl"] == "howler,event.action,id"
        assert seen_items == [{"id": ["hit-1"], "howler": {}, "event": {"action": "login"}}]
        body = result.get_json()
        assert body["api_response"]["items"] == [
            {"howler": {}, "event": {"action": "login"}, "__dossiers": [{"dossier_id": "d1"}]}
        ]


# ---------------------------------------------------------------------------
# v1 routes returning annotation records apply the search policy
# ---------------------------------------------------------------------------


def _annotation_record() -> dict[str, Any]:
    return {
        "annotation_id": "ann-1",
        "snapshot": {"original_state": '{"a": 1}', "original_version": "v1", "current": "x"},
        "source": {"details": '{"b": 2}', "kind": "comment"},
        "log": [{"message": "hi"}],
    }


def _decoded_annotation_record() -> dict[str, Any]:
    return {
        "annotation_id": "ann-1",
        "snapshot": {"current": "x"},
        "source": {"details": {"b": 2}, "kind": "comment"},
    }


def _v1_annotation_request(
    route: str, user, request_context: Flask, json_body: dict[str, Any], index: str = "annotation"
):
    from howler.api.v1 import search as v1_search

    with request_context.test_request_context(method="POST", json=json_body, headers={"Authorization": "Bearer ."}):
        handler = getattr(v1_search, route)
        if route == "group_search":
            return handler(index=index, group_field="annotation_id", user=user)
        return handler(index=index, user=user)


class TestV1AnnotationSearchPolicy:
    """Every v1 route that returns annotation records hides detail fields unless fl names them."""

    SIGMA_RULE = (
        "title: test\n"
        "logsource:\n"
        "  category: test\n"
        "detection:\n"
        "  selection:\n"
        "    annotation_id: ann-1\n"
        "  condition: selection\n"
    )

    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_search_hides_detail_fields_by_default_and_returns_them_when_named(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, mock_default_sort, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.return_value.search.side_effect = lambda *args, **kwargs: {
            "total": 1,
            "items": [_annotation_record()],
        }
        mock_get_collection.return_value = collection

        default = _v1_annotation_request("search", user, request_context, {"query": "id:*"})
        requested = _v1_annotation_request(
            "search", user, request_context, {"query": "id:*", "fl": "snapshot.original_state,log"}
        )

        assert default.status_code == requested.status_code == 200
        assert default.get_json()["api_response"]["items"] == [_decoded_annotation_record()]
        requested_item = requested.get_json()["api_response"]["items"][0]
        assert requested_item["snapshot"]["original_state"] == {"a": 1}
        assert requested_item["log"] == [{"message": "hi"}]

    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_eql_hides_detail_fields_in_items_and_sequences(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.return_value.raw_eql_search.side_effect = lambda *args, **kwargs: {
            "rows": 1,
            "total": 1,
            "items": [_annotation_record()],
            "sequences": [[_annotation_record()]],
        }
        mock_get_collection.return_value = collection

        default = _v1_annotation_request("eql_search", user, request_context, {"eql_query": "any where true"})
        requested = _v1_annotation_request(
            "eql_search", user, request_context, {"eql_query": "any where true", "fl": "log"}
        )

        body = default.get_json()["api_response"]
        assert body["items"] == [_decoded_annotation_record()]
        assert body["sequences"] == [[_decoded_annotation_record()]]
        assert requested.get_json()["api_response"]["items"][0]["log"] == [{"message": "hi"}]

    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_sigma_hides_detail_fields_by_default_and_returns_them_when_named(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, mock_default_sort, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.return_value.search.side_effect = lambda *args, **kwargs: {
            "total": 1,
            "items": [_annotation_record()],
        }
        mock_get_collection.return_value = collection

        default = _v1_annotation_request("sigma_search", user, request_context, {"sigma": self.SIGMA_RULE})
        requested = _v1_annotation_request(
            "sigma_search", user, request_context, {"sigma": self.SIGMA_RULE, "fl": "log"}
        )

        assert default.get_json()["api_response"]["items"] == [_decoded_annotation_record()]
        assert requested.get_json()["api_response"]["items"][0]["log"] == [{"message": "hi"}]

    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_grouped_search_hides_detail_fields_in_nested_items(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, mock_default_sort, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = MagicMock()
        collection.return_value.grouped_search.side_effect = lambda *args, **kwargs: {
            "offset": 0,
            "rows": 1,
            "total": 1,
            "items": [{"value": "ann-1", "total": 1, "items": [_annotation_record()]}],
        }
        mock_get_collection.return_value = collection

        default = _v1_annotation_request("group_search", user, request_context, {"query": "id:*"})
        requested = _v1_annotation_request("group_search", user, request_context, {"query": "id:*", "fl": "log"})

        assert default.get_json()["api_response"]["items"][0]["items"] == [_decoded_annotation_record()]
        assert requested.get_json()["api_response"]["items"][0]["items"][0]["log"] == [{"message": "hi"}]

    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_hit_records_are_untouched_by_the_annotation_policy(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, request_context: Flask
    ):
        user = _build_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        hit_record = {"howler": {"id": "hit-1"}, "log": "kept", "snapshot": {"original_state": "kept"}}
        collection = MagicMock()
        collection.return_value.raw_eql_search.return_value = {
            "rows": 1,
            "total": 1,
            "items": [dict(hit_record)],
            "sequences": [],
        }
        mock_get_collection.return_value = collection

        result = _v1_annotation_request(
            "eql_search", user, request_context, {"eql_query": "any where true"}, index="hit"
        )

        assert result.get_json()["api_response"]["items"] == [hit_record]


# ---------------------------------------------------------------------------
# v1 routes returning case records filter items by classification
# ---------------------------------------------------------------------------


def _case_record(*, include_classification: bool = True) -> dict[str, Any]:
    items = [
        {"id": "item-u", "name": "public", "classification": "UNRESTRICTED"},
        {"id": "item-r", "name": "secret", "classification": "RESTRICTED"},
        {"id": "item-n", "name": "unclassified"},
    ]
    if not include_classification:
        items = [{k: v for k, v in item.items() if k != "classification"} for item in items]
    return {"case_id": "case-1", "title": "Example", "items": items}


def _v1_case_request(route: str, user, request_context: Flask, json_body: dict[str, Any]):
    from howler.api.v1 import search as v1_search

    with request_context.test_request_context(method="POST", json=json_body, headers={"Authorization": "Bearer ."}):
        handler = getattr(v1_search, route)
        if route == "group_search":
            return handler(index="case", group_field="status", user=user)
        return handler(index="case", user=user)


def _mock_case_collection():
    from howler.models.case import Case

    collection_instance = MagicMock()
    collection_instance.model_class = Case
    collection_instance.stored_fields = {
        name: field
        for name, field in model_registry.flat_field_view(Case).items()
        if field.metadata is not None and field.metadata.store
    }
    collection_instance.index_name = "howler-case"
    return collection_instance


def _restricted_user() -> User:
    user = _build_user(user_type=["user"])
    user.classification = "UNRESTRICTED"
    return user


class TestV1CaseSearchPolicy:
    """Every v1 route that returns case records filters items above the reader's classification."""

    SIGMA_RULE = (
        "title: test\n"
        "logsource:\n"
        "  category: test\n"
        "detection:\n"
        "  selection:\n"
        "    case_id: case-1\n"
        "  condition: selection\n"
    )

    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_search_filters_case_items_by_classification(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, mock_default_sort, request_context: Flask
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = _mock_case_collection()
        collection.search.side_effect = lambda *args, **kwargs: {"total": 1, "items": [_case_record()]}
        mock_get_collection.return_value = lambda: collection

        result = _v1_case_request("search", user, request_context, {"query": "id:*"})

        assert result.status_code == 200
        assert result.get_json()["api_response"]["items"] == [
            {
                "case_id": "case-1",
                "title": "Example",
                "items": [
                    {"id": "item-u", "name": "public", "classification": "UNRESTRICTED"},
                    {"id": "item-n", "name": "unclassified"},
                ],
            }
        ]

    @pytest.mark.parametrize("fl", ["items.name", "items.n*", "*name"])
    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_search_fetches_and_strips_items_classification_when_omitted(
        self,
        mock_quota_tracker,
        mock_auth_service,
        mock_get_collection,
        mock_default_sort,
        request_context: Flask,
        fl: str,
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = _mock_case_collection()
        collection.search.side_effect = lambda *args, **kwargs: {
            "total": 1,
            "items": [
                {
                    "items": [
                        {"name": "public", "classification": "UNRESTRICTED"},
                        {"name": "secret", "classification": "RESTRICTED"},
                    ]
                }
            ],
        }
        mock_get_collection.return_value = lambda: collection

        result = _v1_case_request("search", user, request_context, {"query": "id:*", "fl": fl})

        assert result.status_code == 200
        assert collection.search.call_args.kwargs["fl"] == f"{fl},items.classification"
        assert result.get_json()["api_response"]["items"] == [{"items": [{"name": "public"}]}]

    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_search_keeps_items_classification_when_wildcard_requested(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, mock_default_sort, request_context: Flask
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = _mock_case_collection()
        collection.search.side_effect = lambda *args, **kwargs: {"total": 1, "items": [_case_record()]}
        mock_get_collection.return_value = lambda: collection

        result = _v1_case_request("search", user, request_context, {"query": "id:*", "fl": "items.*"})

        assert result.status_code == 200
        assert collection.search.call_args.kwargs["fl"] == "items.*"
        assert result.get_json()["api_response"]["items"][0]["items"] == [
            {"id": "item-u", "name": "public", "classification": "UNRESTRICTED"},
            {"id": "item-n", "name": "unclassified"},
        ]

    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_eql_filters_case_items_in_items_and_sequences(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, request_context: Flask
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = _mock_case_collection()
        collection.raw_eql_search.side_effect = lambda *args, **kwargs: {
            "rows": 1,
            "total": 1,
            "items": [
                {
                    "items": [
                        {"name": "public", "classification": "UNRESTRICTED"},
                        {"name": "secret", "classification": "RESTRICTED"},
                    ]
                }
            ],
            "sequences": [
                [
                    {
                        "items": [
                            {"name": "public", "classification": "UNRESTRICTED"},
                            {"name": "secret", "classification": "RESTRICTED"},
                        ]
                    }
                ]
            ],
        }
        mock_get_collection.return_value = lambda: collection

        result = _v1_case_request(
            "eql_search", user, request_context, {"eql_query": "any where true", "fl": "items.name"}
        )

        assert result.status_code == 200
        assert collection.raw_eql_search.call_args.kwargs["fl"] == "items.name,items.classification"
        body = result.get_json()["api_response"]
        assert body["items"] == [{"items": [{"name": "public"}]}]
        assert body["sequences"] == [[{"items": [{"name": "public"}]}]]

    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_sigma_filters_case_items_and_strips_added_classification(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, mock_default_sort, request_context: Flask
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = _mock_case_collection()
        collection.search.side_effect = lambda *args, **kwargs: {
            "total": 1,
            "items": [
                {
                    "items": [
                        {"name": "public", "classification": "UNRESTRICTED"},
                        {"name": "secret", "classification": "RESTRICTED"},
                    ]
                }
            ],
        }
        mock_get_collection.return_value = lambda: collection

        result = _v1_case_request("sigma_search", user, request_context, {"sigma": self.SIGMA_RULE, "fl": "items.name"})

        assert result.status_code == 200
        assert collection.search.call_args.kwargs["fl"] == "items.name,items.classification"
        assert result.get_json()["api_response"]["items"] == [{"items": [{"name": "public"}]}]

    @patch("howler.api.v1.search.get_default_sort", return_value="created desc")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    @patch("howler.security.login.QUOTA_TRACKER")
    def test_v1_grouped_search_filters_case_items_and_strips_added_classification(
        self, mock_quota_tracker, mock_auth_service, mock_get_collection, mock_default_sort, request_context: Flask
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        mock_quota_tracker.begin.return_value = True
        collection = _mock_case_collection()
        collection.grouped_search.side_effect = lambda *args, **kwargs: {
            "offset": 0,
            "rows": 1,
            "total": 1,
            "items": [
                {
                    "value": "open",
                    "total": 1,
                    "items": [
                        {
                            "items": [
                                {"name": "public", "classification": "UNRESTRICTED"},
                                {"name": "secret", "classification": "RESTRICTED"},
                            ]
                        }
                    ],
                }
            ],
        }
        mock_get_collection.return_value = lambda: collection

        result = _v1_case_request("group_search", user, request_context, {"query": "id:*", "fl": "items.name"})

        assert result.status_code == 200
        assert collection.grouped_search.call_args.kwargs["fl"] == "items.name,items.classification"
        assert result.get_json()["api_response"]["items"][0]["items"] == [{"items": [{"name": "public"}]}]


class TestV1EqlAccessControl:
    """v1 EQL search folds effective access control into filters for ESCollection.raw_eql_search."""

    @staticmethod
    def _autospec_collection(model_class=None):
        from howler.datastore.collection import ESCollection

        collection = create_autospec(ESCollection, instance=True)
        collection.model_class = model_class
        collection.raw_eql_search.return_value = {
            "rows": 5,
            "total": 0,
            "items": [],
            "sequences": [],
        }
        return collection

    @staticmethod
    def _post_eql(index: str, user: User, request_context: Flask, body: dict[str, Any]):
        from howler.api.v1 import search as v1_search

        with request_context.test_request_context(method="POST", json=body, headers={"Authorization": "Bearer ."}):
            return v1_search.eql_search(index=index, user=user)

    @pytest.mark.parametrize("index", ["hit", "event", "case", "annotation"])
    @patch("howler.api.v1.search.user_service.resolve_user_access_control", return_value="__access_lvl__:[0 TO 100]")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_adds_access_control_to_filters_for_access_controlled_indexes(
        self, mock_auth_service, mock_get_collection, mock_resolve_acl, index: str, request_context: Flask
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        collection = self._autospec_collection()
        mock_get_collection.return_value = lambda: collection

        response = self._post_eql(index, user, request_context, {"eql_query": "any where true"})

        assert response.status_code == 200
        mock_resolve_acl.assert_called_once_with(user)
        assert collection.raw_eql_search.call_args.kwargs["filters"] == ["__access_lvl__:[0 TO 100]"]
        assert "access_control" not in collection.raw_eql_search.call_args.kwargs

    @pytest.mark.parametrize(
        ("caller_filters", "expected_filters"),
        [
            ("howler.status:open", ["howler.status:open", "__access_lvl__:[0 TO 100]"]),
            (
                ["howler.status:open", "howler.score:>50"],
                ["howler.status:open", "howler.score:>50", "__access_lvl__:[0 TO 100]"],
            ),
            ([], ["__access_lvl__:[0 TO 100]"]),
            ("", ["__access_lvl__:[0 TO 100]"]),
            (None, ["__access_lvl__:[0 TO 100]"]),
        ],
    )
    @patch("howler.api.v1.search.user_service.resolve_user_access_control", return_value="__access_lvl__:[0 TO 100]")
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_preserves_caller_filters_when_appending_access_control(
        self,
        mock_auth_service,
        mock_get_collection,
        mock_resolve_acl,
        caller_filters: Any,
        expected_filters: list[str],
        request_context: Flask,
    ):
        user = _restricted_user()
        _mock_auth(mock_auth_service, user)
        collection = self._autospec_collection()
        mock_get_collection.return_value = lambda: collection

        response = self._post_eql(
            "hit", user, request_context, {"eql_query": "any where true", "filters": caller_filters}
        )

        assert response.status_code == 200
        assert collection.raw_eql_search.call_args.kwargs["filters"] == expected_filters

    @patch("howler.api.v1.search.user_service.resolve_user_access_control", return_value=None)
    @patch("howler.api.v1.search.get_collection")
    @patch("howler.security.login.auth_service")
    def test_does_not_add_filter_when_user_has_no_access_control(
        self, mock_auth_service, mock_get_collection, mock_resolve_acl, request_context: Flask
    ):
        user = _build_user(user_type=["admin", "user"])
        _mock_auth(mock_auth_service, user)
        collection = self._autospec_collection()
        mock_get_collection.return_value = lambda: collection

        without_filters = self._post_eql("hit", user, request_context, {"eql_query": "any where true"})
        with_filters = self._post_eql(
            "hit", user, request_context, {"eql_query": "any where true", "filters": "howler.status:open"}
        )

        assert without_filters.status_code == with_filters.status_code == 200
        first_kwargs, second_kwargs = [call.kwargs for call in collection.raw_eql_search.call_args_list]
        assert "filters" not in first_kwargs
        assert second_kwargs["filters"] == "howler.status:open"

    @pytest.mark.parametrize(
        ("model_path", "expected_timestamp_field"),
        [
            ("howler.models.hit.Hit", "timestamp"),
            ("howler.models.event.Event", "timestamp"),
            ("howler.models.case.Case", "created"),
            ("howler.models.annotation.Annotation", "timestamp"),
            (None, "timestamp"),
        ],
    )
    def test_raw_eql_search_selects_timestamp_field_from_model(
        self, model_path: str | None, expected_timestamp_field: str
    ):
        from howler.datastore.collection import ESCollection

        model_class = None
        if model_path is not None:
            module_name, attr_name = model_path.rsplit(".", 1)
            model_class = getattr(importlib.import_module(module_name), attr_name)

        mock_ds = MagicMock()
        with patch.object(ESCollection, "_ensure_collection"), patch.object(ESCollection, "_check_fields"):
            collection = ESCollection(mock_ds, "test", model_class=model_class)
        collection.with_retries = MagicMock(
            return_value={"hits": {"total": {"value": 0}, "events": [], "sequences": []}}
        )

        collection.raw_eql_search("any where true", fl="id")

        assert collection.with_retries.call_args.kwargs["timestamp_field"] == expected_timestamp_field
