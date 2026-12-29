"""Unit tests for ILM methods on ESCollection.

These tests mock the Elasticsearch client to verify the correct ILM policy,
index template, and _ensure_collection_ilm logic without requiring a running ES.
"""

import json
from functools import partial
from typing import Any, cast
from unittest.mock import MagicMock, patch

import elasticsearch
import pytest
from elastic_transport import ApiResponseMeta, ObjectApiResponse

from howler.common.exceptions import HowlerRuntimeError
from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import DataStoreException, MultiKeyError
from howler.odm.models.config import ILMConfig, ILMIndexConfig
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.services import event_service, hit_service


@pytest.fixture(autouse=True)
def skip_ensure_collection():
    """Prevent ESCollection from calling _ensure_collection on init."""
    ESCollection.IGNORE_ENSURE_COLLECTION = True
    yield
    ESCollection.IGNORE_ENSURE_COLLECTION = False


@pytest.fixture()
def mock_datastore():
    """Create a mock ESStore with a mock ES client."""
    ds = MagicMock()
    ds.client = MagicMock()
    ds.client.ilm = MagicMock()
    ds.client.indices = MagicMock()
    ds.DEFAULT_SORT = "id asc"
    ds.refresh_interval = None
    return ds


@pytest.fixture()
def ilm_global():
    """Default global ILM config for tests."""
    return ILMConfig(
        enabled=True,
        rollover_max_age="30d",
        rollover_max_size="50gb",
        indices={"testcol": ILMIndexConfig(warm="30d", cold="90d")},
    )


def _make_collection(mock_datastore: MagicMock, ilm_config: ILMIndexConfig | None = None) -> ESCollection[Any]:
    """Helper to create an ESCollection with the given ILM config."""
    mock_datastore._models = {"testcol": None}
    col: ESCollection[Any] = ESCollection(mock_datastore, "testcol", model_class=None, ilm_config=ilm_config)
    return col


def _alias(col_name: str, *indices: str) -> dict[str, Any]:
    return {
        index: {"aliases": {col_name: {"is_write_index": True} if index == indices[-1] else {}}} for index in indices
    }


def _doc(
    index: str,
    doc_id: str,
    value: str | None = None,
    *,
    found: bool = True,
    seq_no: int | None = None,
    primary_term: int | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if error is not None:
        return {"_index": index, "_id": doc_id, "error": error}
    row: dict[str, Any] = {"_index": index, "_id": doc_id, "found": found}
    if value is not None:
        row["_source"] = {"id": doc_id, "value": value}
    if seq_no is not None:
        row["_seq_no"] = seq_no
    if primary_term is not None:
        row["_primary_term"] = primary_term
    return row


class TestAsyncTaskOperations:
    """Tests for asynchronous Elasticsearch query task handling."""

    @staticmethod
    def _query_result(updated=1, version_conflicts=0, **kwargs):
        return {
            "timed_out": False,
            "failures": [],
            "updated": updated,
            "version_conflicts": version_conflicts,
            **kwargs,
        }

    def test_get_task_results_polls_until_completed(self, mock_datastore, monkeypatch):
        col = _make_collection(mock_datastore)
        mock_datastore.client.tasks.get.side_effect = [
            {"completed": False},
            {"completed": True, "response": self._query_result()},
        ]
        monkeypatch.setattr("howler.datastore.collection.time.sleep", lambda _: None)

        assert col._get_task_results({"task": "node:1"}) == self._query_result()

        assert mock_datastore.client.tasks.get.call_count == 2
        assert mock_datastore.client.tasks.get.call_args.kwargs == {
            "task_id": "node:1",
            "wait_for_completion": False,
        }

    def test_get_task_results_accepts_elasticsearch_response_wrapper(self, mock_datastore):
        col = _make_collection(mock_datastore)
        meta = ApiResponseMeta(status=200, http_version="1.1", headers={}, duration=0.0, node=None)
        mock_datastore.client.tasks.get.return_value = ObjectApiResponse(
            meta=meta,
            body={"completed": True, "response": self._query_result()},
        )

        assert col._get_task_results({"task": "node:1"}) == self._query_result()

    def test_get_task_results_rejects_task_error(self, mock_datastore):
        col = _make_collection(mock_datastore)
        mock_datastore.client.tasks.get.return_value = {"completed": True, "error": {"reason": "failed"}}

        with pytest.raises(DataStoreException, match="task node:1 failed"):
            col._get_task_results({"task": "node:1"})

    @pytest.mark.parametrize(
        "response",
        [
            {"completed": True, "response": {"timed_out": True, "failures": []}},
            {"completed": True, "response": {"timed_out": False, "failures": [{"reason": "failed"}]}},
        ],
    )
    def test_get_task_results_rejects_strict_query_failures(self, mock_datastore, response):
        col = _make_collection(mock_datastore)
        mock_datastore.client.tasks.get.return_value = response

        with pytest.raises(DataStoreException):
            col._get_task_results({"task": "node:1"})

    def test_get_task_results_can_preserve_reindex_failures(self, mock_datastore):
        col = _make_collection(mock_datastore)
        response = {"completed": True, "response": {"failures": [{"reason": "bad document"}]}}
        mock_datastore.client.tasks.get.return_value = response

        assert col._get_task_results({"task": "node:1"}, strict=False) == response["response"]

    def test_get_task_results_times_out(self, mock_datastore, monkeypatch):
        col = _make_collection(mock_datastore)
        col.TASK_POLL_TIMEOUT = 1
        mock_datastore.client.tasks.get.return_value = {"completed": False}
        monotonic_values = iter([0, 0, 1])
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: next(monotonic_values))
        monkeypatch.setattr("howler.datastore.collection.time.sleep", lambda _: None)

        with pytest.raises(HowlerRuntimeError, match="Timed out waiting"):
            col._get_task_results({"task": "node:1"})

    @pytest.mark.parametrize(
        "task,response",
        [
            ({}, None),
            ({"task": "node:1"}, {"completed": True}),
            ({"task": "node:1"}, {"completed": None, "response": {}}),
            ({"task": "node:1"}, {"completed": True, "response": []}),
        ],
    )
    def test_get_task_results_rejects_malformed_responses(self, mock_datastore, task, response):
        col = _make_collection(mock_datastore)
        mock_datastore.client.tasks.get.return_value = response

        with pytest.raises(DataStoreException):
            col._get_task_results(task)

    @pytest.mark.parametrize(
        ("refresh", "expected"),
        [(None, None), (True, True), (False, False), ("true", True), ("false", False), ("wait_for", True)],
    )
    def test_update_async_normalizes_refresh(self, mock_datastore, refresh, expected):
        col = _make_collection(mock_datastore)
        monkeypatch_result = self._query_result()
        with patch.object(col, "_get_task_results", return_value=monkeypatch_result):
            col._update_async("test-index", {"source": ""}, {"match_all": {}}, refresh=refresh)

        assert mock_datastore.client.update_by_query.call_args.kwargs["refresh"] is expected

    def test_delete_async_normalizes_wait_for_refresh(self, mock_datastore):
        col = _make_collection(mock_datastore)
        result = {"timed_out": False, "failures": [], "deleted": 1, "version_conflicts": 0}
        with patch.object(col, "_get_task_results", return_value=result):
            col._delete_async("test-index", {"match_all": {}}, refresh="wait_for")

        assert mock_datastore.client.delete_by_query.call_args.kwargs["refresh"] is True

    def test_delete_async_rejects_partial_results(self, mock_datastore):
        col = _make_collection(mock_datastore)
        result = {"timed_out": False, "failures": [{"reason": "failed"}], "deleted": 1, "version_conflicts": 0}
        with patch.object(col, "_get_task_results", return_value=result):
            with pytest.raises(DataStoreException):
                col._delete_async("test-index", {"match_all": {}})

    @pytest.mark.parametrize(
        "result",
        [
            {"timed_out": True, "failures": [], "updated": 1, "version_conflicts": 0},
            {"timed_out": False, "failures": [{"reason": "failed"}], "updated": 1, "version_conflicts": 0},
        ],
    )
    def test_update_async_rejects_partial_results(self, mock_datastore, result):
        col = _make_collection(mock_datastore)
        with patch.object(col, "_get_task_results", return_value=result):
            with pytest.raises(DataStoreException):
                col._update_async("test-index", {"source": ""}, {"match_all": {}})

    def test_update_async_preserves_counts_across_conflict_retry(self, mock_datastore):
        col = _make_collection(mock_datastore)
        results = [self._query_result(updated=2, version_conflicts=1), self._query_result(updated=3)]
        with patch.object(col, "_get_task_results", side_effect=results):
            result = col._update_async("test-index", {"source": ""}, {"match_all": {}})

        assert result["updated"] == 5
        assert mock_datastore.client.update_by_query.call_count == 2

    def test_update_async_bounds_conflict_retries(self, mock_datastore):
        col = _make_collection(mock_datastore)
        col.MAX_VERSION_CONFLICT_ATTEMPTS = 2
        with patch.object(col, "_get_task_results", return_value=self._query_result(version_conflicts=1)):
            with pytest.raises(DataStoreException, match="2 version-conflict"):
                col._update_async("test-index", {"source": ""}, {"match_all": {}})

        assert mock_datastore.client.update_by_query.call_count == 2


class TestExists:
    """Tests for real-time ILM and alias-safe document existence checks."""

    def test_ilm_exists_uses_mget_with_source_disabled(self, mock_datastore: MagicMock):
        """Unfiltered ILM existence checks use real-time multi-get with _source disabled."""
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        older_index, newer_index = f"{col.name}-000001", f"{col.name}-000002"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, older_index, newer_index)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(newer_index, "document-id"), _doc(older_index, "document-id", found=False)]
        }

        assert col.exists("document-id") is True

        mock_datastore.client.exists.assert_not_called()
        mock_datastore.client.search.assert_not_called()
        mock_datastore.client.mget.assert_called_once_with(
            docs=[{"_index": newer_index, "_id": "document-id"}, {"_index": older_index, "_id": "document-id"}],
            realtime=True,
            source=False,
        )

    def test_ilm_exists_with_access_control_uses_search(self, mock_datastore: MagicMock):
        """ACL-filtered existence checks on ILM collections still use alias-safe search."""
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        mock_datastore.client.search.return_value = {"hits": {"total": {"value": 1, "relation": "eq"}}}

        assert col.exists("document-id", access_control="__access_lvl__:[0 TO 100]") is True

        mock_datastore.client.mget.assert_not_called()
        mock_datastore.client.exists.assert_not_called()
        mock_datastore.client.search.assert_called_once_with(
            index=col.name,
            query={
                "bool": {
                    "must": {"ids": {"values": ["document-id"]}},
                    "filter": [{"query_string": {"query": "__access_lvl__:[0 TO 100]"}}],
                }
            },
            size=0,
            track_total_hits=True,
        )

    @pytest.mark.parametrize(
        ("version", "expected"), [("testcol-000002---7---2", True), ("testcol-000002---6---2", False)]
    )
    def test_exists_with_version_only_matches_that_searchable_revision(
        self, mock_datastore: MagicMock, version: str, expected: bool
    ):
        """A filtered check bound to a version fails closed when the searchable revision differs."""
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        mock_datastore.client.search.return_value = {
            "hits": {"hits": [{"_index": "testcol-000002", "_id": "doc", "_seq_no": 7, "_primary_term": 2}]}
        }

        assert col.exists("doc", access_control="howler.analytic:allowed", version=version) is expected
        assert mock_datastore.client.search.call_args.kwargs["seq_no_primary_term"] is True

    def test_exists_refreshes_only_when_requested_revision_is_not_searchable(self, mock_datastore: MagicMock):
        """A just-written revision is refreshed into search before the filter is applied."""
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        revision = {"hits": {"hits": [{"_index": "testcol-000002", "_id": "doc", "_seq_no": 7, "_primary_term": 2}]}}
        unsearchable = {"hits": {"hits": []}}
        mock_datastore.client.search.side_effect = [unsearchable, revision]

        with patch.object(col, "refresh_all") as mock_refresh:
            assert col.exists("doc", access_control="howler.analytic:allowed", version="testcol-000002---7---2") is True

        mock_refresh.assert_called_once_with()
        assert mock_datastore.client.search.call_count == 2
        first, second = mock_datastore.client.search.call_args_list
        assert "bool" not in first.kwargs["query"]
        assert second.kwargs["query"]["bool"]["filter"] == [{"query_string": {"query": "howler.analytic:allowed"}}]

        mock_datastore.client.search.reset_mock(side_effect=True)
        mock_datastore.client.search.side_effect = [revision, revision]
        with patch.object(col, "refresh_all") as mock_refresh:
            assert col.exists("doc", access_control="howler.analytic:allowed", version="testcol-000002---7---2") is True

        mock_refresh.assert_not_called()

    def test_exists_denies_newer_revision_after_refresh(self, mock_datastore: MagicMock):
        """A revision that never matches the requested version is still denied after refreshing."""
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        newer = {"hits": {"hits": [{"_index": "testcol-000002", "_id": "doc", "_seq_no": 8, "_primary_term": 2}]}}
        mock_datastore.client.search.return_value = newer

        with patch.object(col, "refresh_all") as mock_refresh:
            assert (
                col.exists("doc", access_control="howler.analytic:allowed", version="testcol-000002---7---2") is False
            )

        mock_refresh.assert_called_once_with()
        assert mock_datastore.client.search.call_count == 2

    def test_exists_falls_back_to_search_after_bad_request(self, mock_datastore, caplog):
        """Unexpected multi-index alias errors recover through the alias-safe search."""
        col = _make_collection(mock_datastore)
        meta = ApiResponseMeta(status=400, http_version="1.1", headers={}, duration=0.0, node=None)
        mock_datastore.client.exists.side_effect = elasticsearch.exceptions.BadRequestError("bad_request", meta, {})
        mock_datastore.client.search.return_value = {"hits": {"total": {"value": 0, "relation": "eq"}}}

        with caplog.at_level("ERROR", logger="howler.api.datastore"):
            assert col.exists("document-id") is False

        assert "falling back to an alias-safe search" in caplog.text
        mock_datastore.client.search.assert_called_once_with(
            index=col.name,
            query={"ids": {"values": ["document-id"]}},
            size=0,
            track_total_hits=True,
        )

    def test_exists_applies_access_control_filter(self, mock_datastore):
        """ACL-filtered existence checks only match documents visible to the user."""
        col = _make_collection(mock_datastore)
        mock_datastore.client.search.return_value = {"hits": {"total": {"value": 0, "relation": "eq"}}}

        assert col.exists("document-id", access_control="__access_lvl__:[0 TO 100]") is False

        mock_datastore.client.search.assert_called_once_with(
            index=col.name,
            query={
                "bool": {
                    "must": {"ids": {"values": ["document-id"]}},
                    "filter": [{"query_string": {"query": "__access_lvl__:[0 TO 100]"}}],
                }
            },
            size=0,
            track_total_hits=True,
        )


class TestILMVersionedOperations:
    """Tests for real-time multi-get ILM reads followed by optimistic-concurrency writes."""

    def test_versioned_get_uses_mget_and_returns_concrete_index(self, mock_datastore: MagicMock):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        older_index, newer_index = f"{col.name}-000001", f"{col.name}-000002"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, older_index, newer_index)
        mock_datastore.client.mget.return_value = {
            "docs": [
                _doc(newer_index, "document-id", "original", seq_no=5, primary_term=2),
                _doc(older_index, "document-id", found=False),
            ]
        }

        data, version = col.get("document-id", as_obj=False, version=True)

        assert data == {"value": "original"}
        assert version == f"{newer_index}---5---2"
        mock_datastore.client.get.assert_not_called()
        mock_datastore.client.search.assert_not_called()
        mock_datastore.client.mget.assert_called_once_with(
            docs=[{"_index": newer_index, "_id": "document-id"}, {"_index": older_index, "_id": "document-id"}],
            realtime=True,
        )

    def test_get_and_require_use_mget_for_ilm_collections(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(concrete_index, "document-id", "hello", seq_no=7, primary_term=3)]
        }

        assert col.get("document-id", as_obj=False) == {"value": "hello"}
        assert col.require("document-id", as_obj=False, version=True) == (
            {"value": "hello"},
            f"{concrete_index}---7---3",
        )
        # Cached concrete index list avoids repeating get_alias on hits.
        mock_datastore.client.indices.get_alias.assert_called_once_with(name=col.name)
        mock_datastore.client.get.assert_not_called()
        mock_datastore.client.search.assert_not_called()

    def test_versioned_get_returns_create_token_for_missing_ilm_document(self, mock_datastore: MagicMock):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {"docs": [_doc(concrete_index, "missing-document", found=False)]}

        data, version = col.get("missing-document", as_obj=False, version=True)

        assert data is None
        assert version == "create"
        mock_datastore.client.search.assert_not_called()

    def test_versioned_writes_target_the_concrete_ilm_index(self, mock_datastore):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        version = f"{concrete_index}---5---2"
        mock_datastore.client.update.return_value = {
            "result": "updated",
            "_index": concrete_index,
            "_seq_no": 6,
            "_primary_term": 2,
        }

        col.save("document-id", {"value": "updated"}, version=version)
        updated, new_version = col.update("document-id", [(col.UPDATE_SET, "value", "updated")], version=version)

        assert mock_datastore.client.index.call_args.kwargs["index"] == concrete_index
        assert mock_datastore.client.update.call_args.kwargs["index"] == concrete_index
        assert mock_datastore.client.index.call_args.kwargs["if_seq_no"] == "5"
        assert mock_datastore.client.index.call_args.kwargs["if_primary_term"] == "2"
        assert updated is True
        assert new_version == f"{concrete_index}---6---2"

    def test_unversioned_save_resolves_the_existing_ilm_document_version(self, mock_datastore: MagicMock):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(concrete_index, "document-id", "original", seq_no=5, primary_term=2)]
        }

        col.save("document-id", {"value": "updated"})

        assert mock_datastore.client.index.call_args.kwargs["index"] == concrete_index
        assert mock_datastore.client.index.call_args.kwargs["if_seq_no"] == "5"
        assert mock_datastore.client.index.call_args.kwargs["if_primary_term"] == "2"

    def test_unversioned_save_creates_a_missing_ilm_document(self, mock_datastore: MagicMock):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {"docs": [_doc(concrete_index, "document-id", found=False)]}

        col.save("document-id", {"value": "new"})

        assert mock_datastore.client.index.call_args.kwargs["index"] == col.name
        assert mock_datastore.client.index.call_args.kwargs["op_type"] == "create"

    def test_unversioned_update_resolves_the_existing_ilm_document_version(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(concrete_index, "document-id", "original", seq_no=5, primary_term=2)]
        }
        mock_datastore.client.update.return_value = {
            "result": "updated",
            "_index": concrete_index,
            "_seq_no": 6,
            "_primary_term": 2,
        }

        updated, new_version = col.update("document-id", [(col.UPDATE_SET, "value", "updated")])

        assert updated is True
        assert new_version == f"{concrete_index}---6---2"
        mock_datastore.client.search.assert_not_called()
        mock_datastore.client.update.assert_called_once()
        assert mock_datastore.client.update.call_args.kwargs["index"] == concrete_index
        assert mock_datastore.client.update.call_args.kwargs["if_seq_no"] == "5"
        assert mock_datastore.client.update.call_args.kwargs["if_primary_term"] == "2"

    def test_versioned_delete_uses_optimistic_concurrency(self, mock_datastore):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"

        deleted = col.delete("document-id", version=f"{concrete_index}---5---2")
        assert deleted is False

        delete_kwargs = mock_datastore.client.delete.call_args.kwargs
        assert delete_kwargs["index"] == concrete_index
        assert delete_kwargs["if_seq_no"] == "5"
        assert delete_kwargs["if_primary_term"] == "2"


def _identity_normalize(data: dict[str, Any], as_obj: bool = True) -> dict[str, Any]:
    return data


class TestILMMultiGet:
    """Tests for real-time concrete-index multi-get behavior on ILM collections."""

    def test_multiget_queries_concrete_indexes_across_rollovers(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        older_index, newer_index = f"{col.name}-000001", f"{col.name}-000002"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, older_index, newer_index)
        mock_datastore.client.mget.return_value = {
            "docs": [
                _doc(newer_index, "doc-1", "in-new", seq_no=4, primary_term=2),
                _doc(older_index, "doc-1", found=False),
                _doc(newer_index, "doc-2", found=False),
                _doc(older_index, "doc-2", "only-old", seq_no=2, primary_term=1),
            ]
        }

        assert col.multiget(["doc-1", "doc-2"], as_dictionary=True, as_obj=False) == {
            "doc-1": {"value": "in-new"},
            "doc-2": {"value": "only-old"},
        }
        mock_datastore.client.mget.assert_called_once_with(
            docs=[
                {"_index": newer_index, "_id": "doc-1"},
                {"_index": newer_index, "_id": "doc-2"},
                {"_index": older_index, "_id": "doc-1"},
                {"_index": older_index, "_id": "doc-2"},
            ],
            realtime=True,
        )

    def test_multiget_preserves_list_and_error_on_missing_semantics(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(concrete_index, "doc-1", "present"), _doc(concrete_index, "doc-missing", found=False)]
        }

        assert col.multiget(["doc-1", "doc-missing"], as_dictionary=False, as_obj=False, error_on_missing=False) == [
            {"value": "present"}
        ]

        with pytest.raises(MultiKeyError) as exc_info:
            col.multiget(["doc-1", "doc-missing"], as_dictionary=True, as_obj=False, error_on_missing=True)
        assert exc_info.value.keys == {"doc-missing"}
        assert cast(Any, exc_info.value).partial_output == {"doc-1": {"value": "present"}}

    def test_non_ilm_multiget_uses_direct_alias_path(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=None)
        captured_calls: list[dict[str, Any]] = []

        def fake_mget(**kwargs: Any) -> dict[str, Any]:
            captured_calls.append({"ids": list(kwargs["ids"]), "index": kwargs["index"]})
            return {"docs": [_doc(f"{col.name}_hot", "doc-1", "legacy")]}

        mock_datastore.client.mget.side_effect = fake_mget

        assert col.multiget(["doc-1"], as_dictionary=True, as_obj=False) == {"doc-1": {"value": "legacy"}}
        mock_datastore.client.indices.get_alias.assert_not_called()
        assert captured_calls == [{"ids": ["doc-1"], "index": col.name}]

    def test_multiget_normalizes_objects_when_as_obj_true(self, mock_datastore: MagicMock):
        class FakeModel:
            def __init__(self, data: dict[str, Any]):
                self.data = data

        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        col.model_class = FakeModel
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {"docs": [_doc(concrete_index, "doc-1", "obj-val")]}

        result = col.multiget(["doc-1"], as_dictionary=True, as_obj=True)

        assert isinstance(result["doc-1"], FakeModel)
        assert result["doc-1"].data == {"value": "obj-val"}

    def test_miss_refreshes_alias_after_rollover_and_retries_once(
        self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch
    ):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        first_index, second_index = f"{col.name}-000001", f"{col.name}-000002"
        clock = iter([100.0, 100.0 + col.ILM_ALIAS_REFRESH_INTERVAL + 1.0])
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: next(clock))
        mock_datastore.client.indices.get_alias.side_effect = [
            _alias(col.name, first_index),
            _alias(col.name, first_index, second_index),
        ]
        mock_datastore.client.mget.side_effect = [
            {"docs": [_doc(first_index, "rolled-doc", found=False)]},
            {"docs": [_doc(second_index, "rolled-doc", "after-rollover", seq_no=12, primary_term=4)]},
        ]

        data, version = col.get("rolled-doc", as_obj=False, version=True)

        assert data == {"value": "after-rollover"}
        assert version == f"{second_index}---12---4"
        assert mock_datastore.client.indices.get_alias.call_count == 2
        assert mock_datastore.client.mget.call_count == 2
        assert mock_datastore.client.mget.call_args_list[1].kwargs == {
            "docs": [{"_index": second_index, "_id": "rolled-doc"}],
            "realtime": True,
        }

    def test_batch_refresh_retries_only_missing_ids_against_new_rollover_index(
        self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch
    ):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        first_index, second_index = f"{col.name}-000001", f"{col.name}-000002"
        clock = iter([100.0, 100.0 + col.ILM_ALIAS_REFRESH_INTERVAL + 1.0])
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: next(clock))
        mock_datastore.client.indices.get_alias.side_effect = [
            _alias(col.name, first_index),
            _alias(col.name, first_index, second_index),
        ]
        mock_datastore.client.mget.side_effect = [
            {"docs": [_doc(first_index, "doc-1", "existing"), _doc(first_index, "doc-2", found=False)]},
            {"docs": [_doc(second_index, "doc-2", "after-rollover")]},
        ]

        assert col.multiget(["doc-1", "doc-2"], as_dictionary=True, as_obj=False) == {
            "doc-1": {"value": "existing"},
            "doc-2": {"value": "after-rollover"},
        }
        assert mock_datastore.client.mget.call_args_list[1].kwargs == {
            "docs": [{"_index": second_index, "_id": "doc-2"}],
            "realtime": True,
        }

    def test_repeated_misses_are_throttled(self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        now = 100.0
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: now)
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {"docs": [_doc(concrete_index, "missing", found=False)]}

        assert col.get("missing", as_obj=False) is None
        now = 100.0 + col.ILM_ALIAS_REFRESH_INTERVAL / 2
        assert col.get("missing", as_obj=False) is None

        # Only the initial cold-start discovery ran; both misses within the window skipped refresh.
        mock_datastore.client.indices.get_alias.assert_called_once_with(name=col.name)
        assert mock_datastore.client.mget.call_count == 2

    def test_miss_with_unchanged_index_set_does_not_retry_mget(
        self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch
    ):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        clock = iter([100.0, 100.0 + col.ILM_ALIAS_REFRESH_INTERVAL + 1.0])
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: next(clock))
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {"docs": [_doc(concrete_index, "missing", found=False)]}

        assert col.get("missing", as_obj=False) is None
        assert mock_datastore.client.indices.get_alias.call_count == 2
        assert mock_datastore.client.mget.call_count == 1

    @pytest.mark.parametrize("ilm_config", [None, ILMIndexConfig(warm="30d")], ids=["standard", "ilm"])
    @pytest.mark.parametrize(("version", "expected"), [(False, None), (True, (None, "create"))])
    def test_get_missing_document_reads_once_without_sleeping(
        self,
        mock_datastore: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        ilm_config: ILMIndexConfig | None,
        version: bool,
        expected: Any,
    ):
        col: Any = _make_collection(mock_datastore, ilm_config=ilm_config)
        concrete_index = f"{col.name}-000001"
        sleep = MagicMock()
        monkeypatch.setattr("howler.datastore.collection.time.sleep", sleep)
        mock_datastore.client.get.side_effect = elasticsearch.exceptions.NotFoundError(
            "not_found", MagicMock(status=404), {"found": False}
        )
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {"docs": [_doc(concrete_index, "missing", found=False)]}

        assert col.get("missing", as_obj=False, version=version) == expected

        assert mock_datastore.client.get.call_count + mock_datastore.client.mget.call_count == 1
        sleep.assert_not_called()

    def test_non_ilm_get_uses_direct_get_endpoint(self, mock_datastore: MagicMock):
        col = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.get.return_value = {
            "_index": f"{col.name}_hot",
            "_seq_no": 3,
            "_primary_term": 1,
            "_source": {"id": "doc-1", "value": "direct"},
        }

        data, version = col.get("doc-1", as_obj=False, version=True)

        assert data == {"value": "direct"}
        assert version == "3---1"
        mock_datastore.client.get.assert_called_once_with(index=col.name, id="doc-1")
        mock_datastore.client.mget.assert_not_called()
        mock_datastore.client.indices.get_alias.assert_not_called()

    def test_index_not_found_refreshes_immediately_and_recovers(
        self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch
    ):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        stale_index, fresh_index = f"{col.name}-000001", f"{col.name}-000002"
        # Stay inside the miss throttle window to prove index_not_found_exception bypasses it.
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: 100.0)
        mock_datastore.client.indices.get_alias.side_effect = [
            _alias(col.name, stale_index),
            _alias(col.name, fresh_index),
        ]
        mock_datastore.client.mget.side_effect = [
            {
                "docs": [
                    _doc(
                        stale_index,
                        "doc-1",
                        error={"type": "index_not_found_exception", "reason": f"no such index [{stale_index}]"},
                    )
                ]
            },
            {"docs": [_doc(fresh_index, "doc-1", "recovered", seq_no=9, primary_term=1)]},
        ]

        data, version = col.get("doc-1", as_obj=False, version=True)

        assert data == {"value": "recovered"}
        assert version == f"{fresh_index}---9---1"
        assert mock_datastore.client.indices.get_alias.call_count == 2
        assert mock_datastore.client.mget.call_count == 2

    def test_index_not_found_for_removed_index_returns_miss_without_error(
        self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch
    ):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        old_index, current_index = f"{col.name}-000001", f"{col.name}-000002"
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: 100.0)
        mock_datastore.client.indices.get_alias.side_effect = [
            _alias(col.name, old_index, current_index),
            _alias(col.name, current_index),
        ]
        mock_datastore.client.mget.return_value = {
            "docs": [
                _doc(current_index, "doc-1", found=False),
                _doc(old_index, "doc-1", error={"root_cause": [{"type": "index_not_found_exception"}]}),
            ]
        }

        assert col.get("doc-1", as_obj=False) is None
        assert mock_datastore.client.indices.get_alias.call_count == 2
        assert mock_datastore.client.mget.call_count == 1

    def test_index_not_found_on_present_index_raises_even_when_other_index_has_doc(
        self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch
    ):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        old_index, newest_index = f"{col.name}-000001", f"{col.name}-000002"
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: 100.0)
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, old_index, newest_index)
        mock_datastore.client.mget.return_value = {
            "docs": [
                _doc(newest_index, "doc-1", error={"type": "index_not_found_exception", "reason": "missing shard"}),
                _doc(old_index, "doc-1", "stale", seq_no=1, primary_term=1),
            ]
        }

        with pytest.raises(DataStoreException, match="index_not_found_exception"):
            col.get("doc-1", as_obj=False, version=True)

    def test_unresolved_index_not_found_after_refresh_raises(
        self, mock_datastore: MagicMock, monkeypatch: pytest.MonkeyPatch
    ):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        stale_index = f"{col.name}-000001"
        monkeypatch.setattr("howler.datastore.collection.time.monotonic", lambda: 100.0)
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, stale_index)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(stale_index, "doc-1", error={"type": "index_not_found_exception", "reason": "still missing"})]
        }

        with pytest.raises(DataStoreException, match="index_not_found_exception"):
            col.get("doc-1", as_obj=False)

    @pytest.mark.parametrize(
        ("method", "kwargs", "error_type", "reason"),
        [
            ("get", {"as_obj": False}, "security_exception", "action denied"),
            ("exists", {}, "shard_not_available_exception", "shard down"),
        ],
    )
    def test_unexpected_per_document_error_propagates(
        self, mock_datastore: MagicMock, method: str, kwargs: dict[str, Any], error_type: str, reason: str
    ):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(concrete_index, "doc-1", error={"type": error_type, "reason": reason})]
        }

        with pytest.raises(DataStoreException, match=error_type):
            getattr(col, method)("doc-1", **kwargs)

    def test_existing_ids_uses_source_free_realtime_mget_for_ilm(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        older_index, newer_index = f"{col.name}-000001", f"{col.name}-000002"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, older_index, newer_index)
        mock_datastore.client.mget.return_value = {
            "docs": [
                _doc(newer_index, "doc-1", found=True),
                _doc(older_index, "doc-1", found=False),
                _doc(newer_index, "doc-2", found=False),
                _doc(older_index, "doc-2", found=False),
            ]
        }

        assert col.existing_ids(["doc-1", "doc-2", "doc-1"]) == {"doc-1"}
        mock_datastore.client.mget.assert_called_once_with(
            docs=[
                {"_index": newer_index, "_id": "doc-1"},
                {"_index": newer_index, "_id": "doc-2"},
                {"_index": older_index, "_id": "doc-1"},
                {"_index": older_index, "_id": "doc-2"},
            ],
            realtime=True,
            source=False,
        )

    def test_multiget_version_true_returns_ilm_version_tokens(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        older_index, newer_index = f"{col.name}-000001", f"{col.name}-000002"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, older_index, newer_index)
        mock_datastore.client.mget.return_value = {
            "docs": [
                _doc(newer_index, "doc-1", "in-new", seq_no=4, primary_term=2),
                _doc(older_index, "doc-1", found=False),
                _doc(newer_index, "doc-2", found=False),
                _doc(older_index, "doc-2", "only-old", seq_no=2, primary_term=1),
            ]
        }

        with patch.object(col, "normalize", side_effect=_identity_normalize):
            result = col.multiget(["doc-1", "doc-2", "doc-1", "doc-missing"], error_on_missing=False, version=True)

        assert result == {
            "doc-1": ({"value": "in-new"}, f"{newer_index}---4---2"),
            "doc-2": ({"value": "only-old"}, f"{older_index}---2---1"),
        }
        assert mock_datastore.client.mget.call_count == 1

    def test_multiget_version_true_non_ilm_uses_one_realtime_mget(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(col.name, "doc-1", "legacy", seq_no=7, primary_term=3), _doc(col.name, "doc-2", found=False)]
        }

        with patch.object(col, "normalize", side_effect=_identity_normalize):
            result = col.multiget(["doc-1", "doc-2", "doc-1"], error_on_missing=False, version=True)

        assert result == {"doc-1": ({"value": "legacy"}, "7---3")}
        mock_datastore.client.mget.assert_called_once_with(index=col.name, ids=["doc-1", "doc-2"], realtime=True)

    def test_multiget_deduplicates_duplicate_keys_when_returning_list(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(col.name, "doc-1", "first"), _doc(col.name, "doc-2", "second")]
        }

        result = col.multiget(["doc-1", "doc-2", "doc-1"], as_dictionary=False, as_obj=False)

        assert result == [{"value": "first"}, {"value": "second"}]
        mock_datastore.client.mget.assert_called_once_with(index=col.name, ids=["doc-1", "doc-2"], realtime=True)

    def test_multiget_empty_skips_datastore(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=None)

        assert col.multiget([], error_on_missing=False, version=True) == {}
        mock_datastore.client.mget.assert_not_called()

    def test_multiget_non_ilm_raises_on_per_document_error(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.mget.return_value = {"docs": [_doc(col.name, "doc-1", error={"type": "boom"})]}

        with pytest.raises(DataStoreException, match="boom"):
            col.multiget(["doc-1"], error_on_missing=False)

    @pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}])
    def test_multiget_non_ilm_raises_on_incomplete_response(self, mock_datastore: MagicMock, partial: dict[str, Any]):
        col: Any = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.mget.return_value = {"docs": [_doc(col.name, "doc-1", "val")], **partial}

        with pytest.raises(DataStoreException, match="Incomplete Elasticsearch multi-get response"):
            col.multiget(["doc-1"], error_on_missing=False)

    def test_existing_ids_uses_source_free_realtime_mget_for_non_ilm(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(col.name, "doc-1", found=True), _doc(col.name, "doc-2", found=False)]
        }

        assert col.existing_ids(["doc-1", "doc-2", "doc-1"]) == {"doc-1"}
        mock_datastore.client.mget.assert_called_once_with(
            index=col.name,
            ids=["doc-1", "doc-2"],
            realtime=True,
            source=False,
        )

    @pytest.mark.parametrize("ilm_config", [ILMIndexConfig(warm="30d"), None])
    @pytest.mark.parametrize("partial", [{"timed_out": True}, {"_shards": {"failed": 1}}])
    def test_existing_ids_raises_on_incomplete_response(
        self, mock_datastore: MagicMock, ilm_config: ILMIndexConfig | None, partial: dict[str, Any]
    ):
        col: Any = _make_collection(mock_datastore, ilm_config=ilm_config)
        concrete_index = f"{col.name}-000001"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, concrete_index)
        mock_datastore.client.mget.return_value = {"docs": [_doc(concrete_index, "doc-1", found=True)], **partial}

        with pytest.raises(DataStoreException, match="Incomplete"):
            col.existing_ids(["doc-1"])

    def test_existing_ids_non_ilm_raises_on_per_document_error(self, mock_datastore: MagicMock):
        col: Any = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.mget.return_value = {
            "docs": [_doc(col.name, "doc-1", error={"type": "shard_not_available_exception", "reason": "shard down"})]
        }

        with pytest.raises(DataStoreException, match="shard_not_available_exception"):
            col.existing_ids(["doc-1"])


class TestCreateILMPolicy:
    """Tests for _create_ilm_policy."""

    def test_hot_only(self, mock_datastore):
        """No warm or cold phases configured — only hot with rollover."""
        ilm_index = ILMIndexConfig()  # no warm/cold
        col = _make_collection(mock_datastore, ilm_config=ilm_index)
        ilm_global = ILMConfig(enabled=True, rollover_max_age="7d", rollover_max_size="25gb")

        col._create_ilm_policy(ilm_global)

        mock_datastore.client.ilm.put_lifecycle.assert_called_once()
        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert "hot" in policy["phases"]
        assert policy["phases"]["hot"]["actions"]["rollover"]["max_age"] == "7d"
        assert policy["phases"]["hot"]["actions"]["rollover"]["max_primary_shard_size"] == "25gb"
        assert "warm" not in policy["phases"]
        assert "cold" not in policy["phases"]
        assert "delete" not in policy["phases"]

    def test_warm_and_cold(self, mock_datastore, ilm_global):
        """Both warm and cold phases configured with default forcemerge segments."""
        ilm_index = ILMIndexConfig(warm="30d", cold="90d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert "hot" in policy["phases"]
        assert "warm" in policy["phases"]
        assert policy["phases"]["warm"]["min_age"] == "30d"
        assert policy["phases"]["warm"]["actions"]["forcemerge"]["max_num_segments"] == 3  # default
        assert "cold" in policy["phases"]
        assert policy["phases"]["cold"]["min_age"] == "90d"
        assert policy["phases"]["cold"]["actions"] == {}  # no forcemerge allowed in cold
        assert "delete" not in policy["phases"]

    def test_custom_forcemerge_segments(self, mock_datastore, ilm_global):
        """Custom forcemerge segment count in warm phase."""
        ilm_index = ILMIndexConfig(warm="30d", warm_forcemerge_segments=5, cold="90d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert policy["phases"]["warm"]["actions"]["forcemerge"]["max_num_segments"] == 5
        assert policy["phases"]["cold"]["actions"] == {}  # no forcemerge in cold

    def test_skip_forcemerge_with_none(self, mock_datastore, ilm_global):
        """Setting forcemerge segments to None skips forcemerge action in warm."""
        ilm_index = ILMIndexConfig(warm="30d", warm_forcemerge_segments=None, cold="90d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert "warm" in policy["phases"]
        assert "forcemerge" not in policy["phases"]["warm"]["actions"]
        assert "cold" in policy["phases"]
        assert policy["phases"]["cold"]["actions"] == {}

    def test_warm_only_no_cold(self, mock_datastore, ilm_global):
        """Warm phase configured but no cold phase."""
        ilm_index = ILMIndexConfig(warm="14d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert "warm" in policy["phases"]
        assert "cold" not in policy["phases"]

    def test_cold_only_no_warm(self, mock_datastore, ilm_global):
        """Cold phase configured but no warm phase."""
        ilm_index = ILMIndexConfig(cold="60d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert "warm" not in policy["phases"]
        assert "cold" in policy["phases"]
        assert policy["phases"]["cold"]["min_age"] == "60d"

    def test_policy_name(self, mock_datastore, ilm_global):
        """Policy name follows the {APP_NAME}-{collection}_policy convention."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        assert call_kwargs.kwargs["name"] == f"{col.name}_policy"

    def test_no_readonly_in_warm(self, mock_datastore, ilm_global):
        """Warm phase must NOT have readonly — retention cronjob needs write access."""
        ilm_index = ILMIndexConfig(warm="30d", cold="90d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert "readonly" not in policy["phases"]["warm"]["actions"]
        assert "readonly" not in policy["phases"]["cold"].get("actions", {})

    def test_no_delete_phase(self, mock_datastore, ilm_global):
        """Delete phase must never be present — retention cronjob handles deletion."""
        ilm_index = ILMIndexConfig(warm="30d", cold="90d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_ilm_policy(ilm_global)

        call_kwargs = mock_datastore.client.ilm.put_lifecycle.call_args
        policy = call_kwargs.kwargs["policy"]

        assert "delete" not in policy["phases"]


class TestCreateIndexTemplate:
    """Tests for _create_index_template."""

    def test_template_name_and_pattern(self, mock_datastore, ilm_global):
        """Template name and index pattern follow naming convention."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_index_template(ilm_global)

        call_kwargs = mock_datastore.client.indices.put_index_template.call_args
        assert call_kwargs.kwargs["name"] == f"{col.name}_template"
        assert call_kwargs.kwargs["index_patterns"] == [f"{col.name}-*"]

    def test_template_includes_ilm_settings(self, mock_datastore, ilm_global):
        """Template includes lifecycle.name and lifecycle.rollover_alias."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_index_template(ilm_global)

        call_kwargs = mock_datastore.client.indices.put_index_template.call_args
        template = call_kwargs.kwargs["template"]

        assert template["settings"]["index"]["lifecycle.name"] == f"{col.name}_policy"
        assert template["settings"]["index"]["lifecycle.rollover_alias"] == col.name

    def test_template_includes_mappings(self, mock_datastore, ilm_global):
        """Template includes the mappings (id field at minimum)."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        col._create_index_template(ilm_global)

        call_kwargs = mock_datastore.client.indices.put_index_template.call_args
        template = call_kwargs.kwargs["template"]

        assert "mappings" in template
        assert "id" in template["mappings"]["properties"]


class TestEnsureCollectionILM:
    """Tests for _ensure_collection_ilm bootstrap logic."""

    def test_refresh_ilm_index_name_uses_latest_existing_index(self, mock_datastore):
        """Maintenance commands select the active ILM index when bootstrap is skipped."""
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        mock_datastore.client.indices.get.return_value = {
            f"{col.name}-000001": {},
            f"{col.name}-000002": {},
            f"{col.name}-000002__reindex": {},
        }

        col._refresh_ilm_index_name()

        assert col.index_name == f"{col.name}-000002"
        assert col.index_list_full == [f"{col.name}-000002", f"{col.name}-000001"]

    def test_reindex_uses_discovered_ilm_indexes_when_ilm_is_disabled(self, mock_datastore):
        """Reindex must migrate existing rollover indexes even if ILM is no longer configured."""
        col = _make_collection(mock_datastore)
        ilm_index_name = f"{col.name}-000001"

        mock_datastore.client.indices.get.side_effect = [
            {ilm_index_name: {}},
            {ilm_index_name: {"aliases": {}}},
        ]
        mock_datastore.client.indices.exists.side_effect = [False, False, True, False, False, True]

        with (
            patch.object(col, "_index_doc_count", side_effect=[1, 1]),
            patch.object(col, "_get_task_results", return_value={"failures": [], "version_conflicts": 0}),
            patch.object(col, "_safe_index_copy"),
        ):
            assert col.reindex() is True

        assert mock_datastore.client.reindex.call_args.kwargs["source"] == {"index": ilm_index_name}

    def test_reindex_settings_preserve_ilm_lifecycle(self, mock_datastore):
        """Reindex targets retain lifecycle settings from the physical source index."""
        col = _make_collection(mock_datastore)
        lifecycle = {"name": "howler-testcol_policy", "rollover_alias": col.name}

        settings = col._get_reindex_settings({"settings": {"index": {"lifecycle": lifecycle}}})

        assert settings["index"]["lifecycle"] == lifecycle

    def test_refresh_ilm_index_name_does_not_bootstrap_when_indices_are_missing(self, mock_datastore):
        """Maintenance probes tolerate missing ILM indexes without ensuring the collection."""
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        mock_datastore.client.indices.get.side_effect = elasticsearch.exceptions.NotFoundError(
            "404", "index not found", {"error": {"type": "index_not_found_exception"}}
        )

        with patch.object(col, "_ensure_collection") as mock_ensure:
            col._refresh_ilm_index_name()

        assert col.index_name == f"{col.name}_hot"
        mock_ensure.assert_not_called()

    def test_fresh_install_creates_initial_index(self, mock_datastore, ilm_global):
        """On a fresh install, creates {name}-000001 with alias and ILM settings."""
        ilm_index = ILMIndexConfig(warm="30d", cold="90d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        # No ILM indices exist, no legacy _hot index
        mock_datastore.client.indices.get.return_value = {}
        mock_datastore.client.indices.exists.return_value = False
        mock_datastore.client.indices.exists_alias.return_value = False

        with (
            patch.object(col, "_create_ilm_policy") as mock_policy,
            patch.object(col, "_create_index_template") as mock_template,
            patch.object(col, "_check_fields"),
        ):
            col._ensure_collection_ilm()

            mock_policy.assert_called_once()
            mock_template.assert_called_once()

            # Should create the initial index
            mock_datastore.client.indices.create.assert_called_once()
            create_kwargs = mock_datastore.client.indices.create.call_args.kwargs
            assert create_kwargs["index"] == f"{col.name}-000001"
            assert col.name in create_kwargs["aliases"]
            assert create_kwargs["aliases"][col.name]["is_write_index"] is True
            assert "lifecycle.name" in create_kwargs["settings"]["index"]

        # index_name should be updated
        assert col.index_name == f"{col.name}-000001"

    def test_existing_ilm_indices_skips_creation(self, mock_datastore, ilm_global):
        """When ILM indices already exist, no new index is created."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        mock_datastore.client.indices.get.return_value = {
            f"{col.name}-000001": {},
            f"{col.name}-000002": {},
        }
        mock_datastore.client.indices.exists_alias.return_value = True

        with (
            patch.object(col, "_create_ilm_policy"),
            patch.object(col, "_create_index_template"),
            patch.object(col, "_check_fields"),
        ):
            col._ensure_collection_ilm()

            # Should not create or clone any index
            mock_datastore.client.indices.create.assert_not_called()
            mock_datastore.client.indices.clone.assert_not_called()

        # index_name should be updated to the latest ILM index
        assert col.index_name == f"{col.name}-000002"

    def test_existing_ilm_indices_without_alias_creates_alias(self, mock_datastore, ilm_global):
        """When ILM indices exist but alias is missing, creates the alias."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        mock_datastore.client.indices.get.return_value = {
            f"{col.name}-000001": {},
            f"{col.name}-000002": {},
        }
        mock_datastore.client.indices.exists_alias.return_value = False

        with (
            patch.object(col, "_create_ilm_policy"),
            patch.object(col, "_create_index_template"),
            patch.object(col, "_check_fields"),
        ):
            col._ensure_collection_ilm()

            # Should put alias on the latest index
            mock_datastore.client.indices.put_alias.assert_called_once()
            put_alias_kwargs = mock_datastore.client.indices.put_alias.call_args.kwargs
            assert put_alias_kwargs["index"] == f"{col.name}-000002"
            assert put_alias_kwargs["name"] == col.name
            assert put_alias_kwargs["is_write_index"] is True

        # index_name should be updated to the latest ILM index
        assert col.index_name == f"{col.name}-000002"

    def test_existing_ilm_indices_replace_legacy_hot_alias(self, mock_datastore, ilm_global):
        """An existing legacy write alias is moved to the latest ILM index."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)
        hot_index_name = col.index_name
        latest_index_name = f"{col.name}-000001"

        mock_datastore.client.indices.get.return_value = {latest_index_name: {}}
        mock_datastore.client.indices.exists_alias.return_value = True
        mock_datastore.client.indices.get_alias.return_value = {
            hot_index_name: {"aliases": {col.name: {"is_write_index": True}}}
        }

        with (
            patch.object(col, "_create_ilm_policy"),
            patch.object(col, "_create_index_template"),
            patch.object(col, "_check_fields"),
        ):
            col._ensure_collection_ilm()

        alias_actions = mock_datastore.client.indices.update_aliases.call_args.kwargs["actions"]
        assert {"remove": {"index": hot_index_name, "alias": col.name}} in alias_actions
        assert {"add": {"index": latest_index_name, "alias": col.name, "is_write_index": True}} in alias_actions
        assert col.index_name == latest_index_name

    def test_existing_ilm_indices_remove_legacy_alias_after_reentry(self, mock_datastore, ilm_global):
        """Re-entering ensure does not remove the alias from the active ILM index."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)
        legacy_hot_index = f"{col.name}_hot"
        latest_index_name = f"{col.name}-000001"
        col.index_name = latest_index_name

        mock_datastore.client.indices.get.return_value = {latest_index_name: {}}
        mock_datastore.client.indices.exists_alias.return_value = True
        mock_datastore.client.indices.get_alias.return_value = {
            legacy_hot_index: {"aliases": {col.name: {}}},
            latest_index_name: {"aliases": {col.name: {"is_write_index": True}}},
        }

        with (
            patch.object(col, "_create_ilm_policy"),
            patch.object(col, "_create_index_template"),
            patch.object(col, "_check_fields"),
        ):
            col._ensure_collection_ilm()

        alias_actions = mock_datastore.client.indices.update_aliases.call_args.kwargs["actions"]
        assert {"remove": {"index": legacy_hot_index, "alias": col.name}} in alias_actions
        assert {"remove": {"index": latest_index_name, "alias": col.name}} not in alias_actions

    def test_existing_ilm_indices_preserve_alias_metadata_when_updating_write_index(self, mock_datastore, ilm_global):
        """Write-index corrections retain alias filters and routing settings."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)
        old_index_name = f"{col.name}-000001"
        latest_index_name = f"{col.name}-000002"
        old_alias_data = {
            "filter": {"term": {"tenant": "alpha"}},
            "routing": "alpha",
            "is_write_index": True,
        }
        latest_alias_data = {
            "filter": {"term": {"tenant": "alpha"}},
            "search_routing": "alpha",
        }

        mock_datastore.client.indices.get.return_value = {
            old_index_name: {},
            latest_index_name: {},
        }
        mock_datastore.client.indices.exists_alias.return_value = True
        mock_datastore.client.indices.get_alias.return_value = {
            old_index_name: {"aliases": {col.name: old_alias_data}},
            latest_index_name: {"aliases": {col.name: latest_alias_data}},
        }

        with (
            patch.object(col, "_create_ilm_policy"),
            patch.object(col, "_create_index_template"),
            patch.object(col, "_check_fields"),
        ):
            col._ensure_collection_ilm()

        alias_actions = mock_datastore.client.indices.update_aliases.call_args.kwargs["actions"]
        assert {
            "add": {
                "index": old_index_name,
                "alias": col.name,
                "filter": {"term": {"tenant": "alpha"}},
                "routing": "alpha",
                "is_write_index": False,
            }
        } in alias_actions
        assert {
            "add": {
                "index": latest_index_name,
                "alias": col.name,
                "filter": {"term": {"tenant": "alpha"}},
                "search_routing": "alpha",
                "is_write_index": True,
            }
        } in alias_actions

    def test_reindex_cleanup_does_not_restore_missing_collection_alias(self, mock_datastore):
        """Cleanup must not make an alias writable when the source did not own it."""
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig(warm="30d"))
        col.index_name = f"{col.name}-000001"
        reindex_index_name = f"{col.index_name}__reindex"

        mock_datastore.client.indices.exists.side_effect = [True, True]
        mock_datastore.client.indices.get.side_effect = [
            {col.index_name: {}},
            {col.index_name: {"aliases": {}}},
            {reindex_index_name: {"aliases": {}}},
        ]

        assert col.reindex_cleanup() is True
        mock_datastore.client.indices.update_aliases.assert_not_called()
        mock_datastore.client.indices.delete.assert_called_once_with(index=reindex_index_name)

    def test_legacy_hot_index_migration(self, mock_datastore, ilm_global):
        """Legacy _hot index gets cloned to -000001 and alias is swapped."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)
        hot_index_name = col.index_name  # e.g. howler-testcol_hot

        # No ILM indices, but legacy _hot exists
        mock_datastore.client.indices.get.return_value = {}
        mock_datastore.client.indices.exists.return_value = True  # _hot exists
        mock_datastore.client.indices.exists_alias.return_value = True  # alias on _hot

        with (
            patch.object(col, "_create_ilm_policy"),
            patch.object(col, "_create_index_template"),
            patch.object(col, "_safe_index_copy") as mock_copy,
            patch.object(col, "_check_fields"),
        ):
            col._ensure_collection_ilm()

            # Should block writes on _hot
            mock_datastore.client.indices.put_settings.assert_any_call(
                index=hot_index_name,
                settings={"index.blocks.write": True},
            )

            # Should clone _hot to -000001
            mock_copy.assert_called_once()
            clone_args = mock_copy.call_args
            assert clone_args.args[1] == hot_index_name
            assert clone_args.args[2] == f"{col.name}-000001"

            # Should update aliases
            mock_datastore.client.indices.update_aliases.assert_called_once()
            alias_actions = mock_datastore.client.indices.update_aliases.call_args.kwargs["actions"]
            # Should have an add action for the new index
            add_action = [a for a in alias_actions if "add" in a][0]
            assert add_action["add"]["index"] == f"{col.name}-000001"
            assert add_action["add"]["is_write_index"] is True

        assert col.index_name == f"{col.name}-000001"


class TestEnsureCollectionILMDispatch:
    """Tests that _ensure_collection dispatches to ILM path when ilm_config is set."""

    def test_dispatches_to_ilm_when_configured(self, mock_datastore):
        """When ilm_config is set, _ensure_collection calls _ensure_collection_ilm."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)

        with patch.object(col, "_ensure_collection_ilm") as mock_ilm, patch.object(col, "_check_fields"):
            col._ensure_collection()
            mock_ilm.assert_called_once()

    def test_does_not_dispatch_without_ilm(self, mock_datastore):
        """When ilm_config is None, _ensure_collection uses legacy path."""
        col = _make_collection(mock_datastore, ilm_config=None)

        # Mock away the ES calls for the legacy path
        mock_datastore.client.indices.exists.return_value = True
        mock_datastore.client.indices.exists_alias.return_value = True

        with patch.object(col, "_ensure_collection_ilm") as mock_ilm, patch.object(col, "_check_fields"):
            col._ensure_collection()
            mock_ilm.assert_not_called()

    def test_legacy_creation_includes_alias(self, mock_datastore):
        """Legacy collection creation creates its hot index and alias atomically."""
        col = _make_collection(mock_datastore, ilm_config=None)
        mock_datastore.client.indices.exists.return_value = False

        with patch.object(col, "_check_fields"):
            col._ensure_collection()

        create_kwargs = mock_datastore.client.indices.create.call_args.kwargs
        assert create_kwargs["index"] == col.index_name
        assert create_kwargs["aliases"] == {col.name: {}}
        mock_datastore.client.indices.put_alias.assert_not_called()


class TestAddFieldsILMTemplateSync:
    """Tests that _add_fields updates the index template when ILM is active."""

    def test_add_fields_updates_template_when_ilm(self, mock_datastore, ilm_global):
        """When ILM is configured, _add_fields re-creates the index template."""
        ilm_index = ILMIndexConfig(warm="30d")
        col = _make_collection(mock_datastore, ilm_config=ilm_index)
        col._index_list = []

        # Mock the fields that need to be added
        mock_field = MagicMock()
        mock_field.name = None

        # Make build_mapping return valid properties
        with (
            patch("howler.datastore.collection.build_mapping", return_value=({"new_field": {"type": "keyword"}}, [])),
            patch.object(col, "_create_index_template") as mock_template,
            patch.object(
                ESCollection, "index_list_full", new_callable=lambda: property(lambda self: [self.index_name])
            ),
        ):
            col._add_fields({"test_field": mock_field})

            # Should have updated the template
            mock_template.assert_called_once()

    def test_add_fields_does_not_update_template_without_ilm(self, mock_datastore):
        """Without ILM, _add_fields does not touch any index template."""
        col = _make_collection(mock_datastore, ilm_config=None)
        col._index_list = []

        mock_field = MagicMock()
        mock_field.name = None

        with (
            patch("howler.datastore.collection.build_mapping", return_value=({"new_field": {"type": "keyword"}}, [])),
            patch.object(
                ESCollection, "index_list_full", new_callable=lambda: property(lambda self: [self.index_name])
            ),
        ):
            # Ensure no legacy template exists
            mock_datastore.client.indices.exists_template.return_value = False

            col._add_fields({"test_field": mock_field})

            mock_datastore.client.indices.put_index_template.assert_not_called()


class TestILMBulkOverwrite:
    """Bulk overwrites must not duplicate a record held by an older rollover index (ADR-0013)."""

    @pytest.mark.parametrize(
        ("service", "write", "model"),
        [
            (hit_service, hit_service.overwrite_hits, Hit),
            (hit_service, partial(hit_service.create_hits, overwrite=True), Hit),
            (event_service, partial(event_service.create_events, overwrite=True), Event),
        ],
        ids=["overwrite_hits", "create_hits", "create_events"],
    )
    def test_mixed_batch_replaces_old_records_in_place_and_creates_new_ones_through_the_alias(
        self, mock_datastore, service, write, model
    ):
        col = _make_collection(mock_datastore, ilm_config=ILMIndexConfig())
        col.model_class = model
        old_index, write_index = f"{col.name}-000001", f"{col.name}-000002"
        mock_datastore.client.indices.get_alias.return_value = _alias(col.name, old_index, write_index)
        mock_datastore.client.mget.return_value = {
            "docs": [
                _doc(old_index, "old-record"),
                _doc(write_index, "old-record", found=False),
                _doc(old_index, "current-record", found=False),
                _doc(write_index, "current-record"),
                _doc(old_index, "new-record", found=False),
                _doc(write_index, "new-record", found=False),
            ]
        }
        mock_datastore.client.bulk.return_value = {"errors": False, "items": []}
        records = [
            model({"howler": {"id": record_id, "analytic": "analytic", "hash": "1234567890abcdef"}})
            for record_id in ("old-record", "current-record", "new-record")
        ]

        with patch.object(service, "datastore") as datastore:
            datastore.return_value.hit = datastore.return_value.event = col
            write(records)

        lines = mock_datastore.client.bulk.call_args.kwargs["operations"].splitlines()
        assert [json.loads(line)["index"] for line in lines[::2]] == [
            {"_index": old_index, "_id": "old-record"},
            {"_index": write_index, "_id": "current-record"},
            {"_index": col.name, "_id": "new-record"},
        ]
