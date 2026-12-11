from types import SimpleNamespace
from unittest.mock import MagicMock

import elasticsearch
import pytest
from elastic_transport import ApiResponseMeta, ObjectApiResponse

from howler.datastore.exceptions import SearchException, SearchRetryException
from howler.services import lucene_service


def _make_response(body: dict):
    return ObjectApiResponse(
        body,
        ApiResponseMeta(status=200, http_version="1.1", headers={}, duration=0.0, node=SimpleNamespace()),
    )


@pytest.fixture
def mock_es_client(monkeypatch):
    client = SimpleNamespace(
        search=MagicMock(),
        msearch=MagicMock(),
        indices=SimpleNamespace(validate_query=MagicMock()),
    )
    hit_collection = SimpleNamespace(
        name="hit",
        index_name="hit-000002",
        datastore=SimpleNamespace(client=client),
    )
    monkeypatch.setattr(lucene_service, "datastore", lambda: SimpleNamespace(hit=hit_collection))
    return client


def test_explain_query_strips_shards_and_index(mock_es_client):
    mock_es_client.indices.validate_query.return_value = _make_response(
        {
            "_shards": {"total": 1},
            "valid": True,
            "explanations": [{"index": "hit", "valid": True, "explanation": "howler.id:*"}],
        }
    )

    result = lucene_service.explain_query('howler.analytic:"Test: Analytic"', "hit")

    mock_es_client.indices.validate_query.assert_called_once_with(
        index="hit", query={"query_string": {"query": 'howler.analytic:"Test: Analytic"'}}, explain=True
    )
    assert result == {"valid": True, "explanations": [{"valid": True, "explanation": "howler.id:*"}]}

    # No shard checked the query, so it isn't known to be valid
    mock_es_client.indices.validate_query.return_value = _make_response({"_shards": {"failed": 1}, "valid": True})
    with pytest.raises(SearchRetryException, match="1 shard"):
        lucene_service.explain_query("howler.id:(", "hit")


def test_match_queries_empty_inputs_skip_es(mock_es_client):
    assert lucene_service.match_queries([], {"0": "howler.status:open"}) == {}
    assert lucene_service.match_queries(["hit-1"], {}) == {"hit-1": set()}
    assert lucene_service.match_queries(["hit-1"], {"0": "", "1": "   "}) == {"hit-1": set()}
    mock_es_client.search.assert_not_called()
    mock_es_client.msearch.assert_not_called()


def test_match_queries_single_batch_named_queries(mock_es_client):
    mock_es_client.search.return_value = _make_response(
        {
            "hits": {
                "hits": [
                    {"_id": "hit-1", "matched_queries": ["d0", "d2"]},
                    {"_id": "hit-2", "matched_queries": ["d1"]},
                ]
            }
        }
    )

    result = lucene_service.match_queries(
        ["hit-1", "hit-2", "hit-3", "hit-1"],
        {"d0": "howler.status:open", "d1": "howler.score:[80 TO *]", "d2": "tags:network", "blank": "  "},
    )

    assert result == {"hit-1": {"d0", "d2"}, "hit-2": {"d1"}, "hit-3": set()}
    mock_es_client.search.assert_called_once_with(
        index="hit",
        query={
            "bool": {
                "filter": [{"ids": {"values": ["hit-1", "hit-2", "hit-3"]}}],
                "should": [
                    {"query_string": {"query": "howler.status:open", "default_field": "__text__", "_name": "d0"}},
                    {"query_string": {"query": "howler.score:[80 TO *]", "default_field": "__text__", "_name": "d1"}},
                    {"query_string": {"query": "tags:network", "default_field": "__text__", "_name": "d2"}},
                ],
                "minimum_should_match": 1,
            }
        },
        source=False,
        size=3,
    )
    mock_es_client.msearch.assert_not_called()


def test_match_queries_bad_request_falls_back_to_individual_msearch(mock_es_client):
    bad_request = elasticsearch.exceptions.BadRequestError(
        "query_shard_exception",
        ApiResponseMeta(status=400, http_version="1.1", headers={}, duration=0.0, node=SimpleNamespace()),
        {"error": {"reason": "Failed to parse query"}},
    )
    mock_es_client.search.side_effect = bad_request
    mock_es_client.msearch.return_value = _make_response(
        {
            "responses": [
                {"hits": {"hits": [{"_id": "hit-1"}]}},
                {"status": 400, "error": {"type": "search_phase_execution_exception", "reason": "syntax error"}},
                {"hits": {"hits": []}},
            ]
        }
    )

    result = lucene_service.match_queries(
        ["hit-1", "hit-2"],
        {"good": "howler.status:open", "broken": "howler.status:[unclosed", "miss": "howler.status:closed"},
    )

    assert result == {"hit-1": {"good"}, "hit-2": set()}
    mock_es_client.msearch.assert_called_once()
    searches = mock_es_client.msearch.call_args.kwargs["searches"]
    assert len(searches) == 6  # 3 queries * (header + body)
    assert searches[1]["query"]["bool"]["must"] == [
        {"query_string": {"query": "howler.status:open", "default_field": "__text__"}}
    ]


def test_match_queries_chunks_into_msearch_and_isolates_failed_batch(mock_es_client, monkeypatch):
    monkeypatch.setattr(lucene_service, "MAX_QUERIES_PER_SEARCH", 2)
    mock_es_client.msearch.side_effect = [
        _make_response(
            {
                "responses": [
                    {"hits": {"hits": [{"_id": "hit-1", "matched_queries": ["q0"]}]}},
                    {
                        "status": 400,
                        "error": {"type": "query_shard_exception", "reason": "parse error in second batch"},
                    },
                ]
            }
        ),
        _make_response(
            {
                "responses": [
                    {"hits": {"hits": [{"_id": "hit-1"}]}},
                    {"status": 400, "error": {"type": "query_shard_exception", "reason": "broken query"}},
                ]
            }
        ),
    ]

    result = lucene_service.match_queries(
        ["hit-1"],
        {"q0": "a:1", "q1": "b:2", "q2": "c:3", "q3": "broken:[unclosed"},
    )

    assert result == {"hit-1": {"q0", "q2"}}
    mock_es_client.search.assert_not_called()
    assert mock_es_client.msearch.call_count == 2


@pytest.mark.parametrize(
    ("error_response", "expected_exception"),
    [
        (
            {"status": 429, "error": {"type": "es_rejected_execution_exception", "reason": "rejected"}},
            SearchRetryException,
        ),
        (
            {"status": 503, "error": {"type": "unavailable_shards_exception", "reason": "shards unavailable"}},
            SearchRetryException,
        ),
        (
            {"status": 500, "error": {"type": "search_phase_execution_exception", "reason": "internal error"}},
            SearchException,
        ),
        (
            {"status": 404, "error": {"type": "index_not_found_exception", "reason": "no such index"}},
            SearchException,
        ),
    ],
)
def test_match_queries_individual_msearch_propagates_operational_errors(
    mock_es_client, error_response, expected_exception
):
    bad_request = elasticsearch.exceptions.BadRequestError(
        "query_shard_exception",
        ApiResponseMeta(status=400, http_version="1.1", headers={}, duration=0.0, node=SimpleNamespace()),
        {"error": {"reason": "Failed to parse query"}},
    )
    mock_es_client.search.side_effect = bad_request
    mock_es_client.msearch.return_value = _make_response(
        {
            "responses": [
                {"hits": {"hits": [{"_id": "hit-1"}]}},
                error_response,
            ]
        }
    )

    with pytest.raises(expected_exception):
        lucene_service.match_queries(["hit-1"], {"good": "howler.status:open", "other": "howler.status:closed"})


@pytest.mark.parametrize(
    ("error_response", "expected_exception"),
    [
        (
            {"status": 429, "error": {"type": "es_rejected_execution_exception", "reason": "rejected"}},
            SearchRetryException,
        ),
        (
            {"status": 503, "error": {"type": "unavailable_shards_exception", "reason": "shards unavailable"}},
            SearchRetryException,
        ),
        (
            {"status": 500, "error": {"type": "search_phase_execution_exception", "reason": "internal error"}},
            SearchException,
        ),
    ],
)
def test_match_queries_batch_msearch_propagates_operational_errors_without_fallback(
    mock_es_client, monkeypatch, error_response, expected_exception
):
    monkeypatch.setattr(lucene_service, "MAX_QUERIES_PER_SEARCH", 1)
    mock_es_client.msearch.return_value = _make_response(
        {
            "responses": [
                {"hits": {"hits": [{"_id": "hit-1", "matched_queries": ["q0"]}]}},
                error_response,
            ]
        }
    )

    with pytest.raises(expected_exception):
        lucene_service.match_queries(["hit-1"], {"q0": "a:1", "q1": "b:2"})

    assert mock_es_client.msearch.call_count == 1


def test_match_queries_connection_timeout_raises_retry(mock_es_client):
    mock_es_client.search.side_effect = elasticsearch.exceptions.ConnectionTimeout("timed out")

    with pytest.raises(SearchRetryException):
        lucene_service.match_queries(["hit-1"], {"q0": "howler.status:open"})


def test_match_queries_transport_error_raises_search_exception(mock_es_client):
    mock_es_client.search.side_effect = elasticsearch.exceptions.TransportError("boom")

    with pytest.raises(SearchException):
        lucene_service.match_queries(["hit-1"], {"q0": "howler.status:open"})


@pytest.mark.parametrize(
    ("status", "body", "expected_exception"),
    [
        (429, {"error": {"type": "es_rejected_execution_exception", "reason": "rejected"}}, SearchRetryException),
        (503, {"error": {"type": "unavailable_shards_exception", "reason": "unavailable"}}, SearchRetryException),
        (500, {"error": {"type": "exception", "reason": "internal error"}}, SearchException),
        (404, {"error": {"type": "index_not_found_exception", "reason": "missing"}}, SearchException),
    ],
)
def test_match_queries_single_batch_classifies_api_error(mock_es_client, status, body, expected_exception):
    mock_es_client.search.side_effect = elasticsearch.exceptions.ApiError(
        "api error",
        ApiResponseMeta(status=status, http_version="1.1", headers={}, duration=0.0, node=SimpleNamespace()),
        body,
    )

    with pytest.raises(expected_exception):
        lucene_service.match_queries(["hit-1"], {"q0": "howler.status:open"})

    mock_es_client.msearch.assert_not_called()


@pytest.mark.parametrize(
    ("status", "body", "expected_exception"),
    [
        (429, {"error": {"type": "es_rejected_execution_exception", "reason": "rejected"}}, SearchRetryException),
        (503, {"error": {"type": "unavailable_shards_exception", "reason": "unavailable"}}, SearchRetryException),
        (500, {"error": {"type": "exception", "reason": "internal error"}}, SearchException),
    ],
)
def test_match_queries_msearch_classifies_api_error(mock_es_client, monkeypatch, status, body, expected_exception):
    monkeypatch.setattr(lucene_service, "MAX_QUERIES_PER_SEARCH", 1)
    mock_es_client.msearch.side_effect = elasticsearch.exceptions.ApiError(
        "api error",
        ApiResponseMeta(status=status, http_version="1.1", headers={}, duration=0.0, node=SimpleNamespace()),
        body,
    )

    with pytest.raises(expected_exception):
        lucene_service.match_queries(["hit-1"], {"q0": "a:1", "q1": "b:2"})


def test_match_queries_rejects_timed_out_single_batch_response(mock_es_client):
    mock_es_client.search.return_value = _make_response(
        {"timed_out": True, "_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"hits": []}}
    )

    with pytest.raises(SearchRetryException):
        lucene_service.match_queries(["hit-1"], {"q0": "howler.status:open"})


def test_match_queries_rejects_timed_out_individual_msearch_response(mock_es_client):
    bad_request = elasticsearch.exceptions.BadRequestError(
        "query_shard_exception",
        ApiResponseMeta(status=400, http_version="1.1", headers={}, duration=0.0, node=SimpleNamespace()),
        {"error": {"reason": "Failed to parse query"}},
    )
    mock_es_client.search.side_effect = bad_request
    mock_es_client.msearch.return_value = _make_response(
        {
            "responses": [
                {"timed_out": True, "_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"hits": []}},
            ]
        }
    )

    with pytest.raises(SearchRetryException):
        lucene_service.match_queries(["hit-1"], {"q0": "howler.status:open"})


def test_match_queries_rejects_shard_failures_in_single_batch(mock_es_client):
    mock_es_client.search.return_value = _make_response(
        {"timed_out": False, "_shards": {"total": 2, "successful": 1, "failed": 1}, "hits": {"hits": []}}
    )

    with pytest.raises(SearchRetryException):
        lucene_service.match_queries(["hit-1"], {"q0": "howler.status:open"})

    mock_es_client.msearch.assert_not_called()


def test_match_queries_rejects_shard_failures_in_individual_msearch(mock_es_client):
    bad_request = elasticsearch.exceptions.BadRequestError(
        "query_shard_exception",
        ApiResponseMeta(status=400, http_version="1.1", headers={}, duration=0.0, node=SimpleNamespace()),
        {"error": {"reason": "Failed to parse query"}},
    )
    mock_es_client.search.side_effect = bad_request
    mock_es_client.msearch.return_value = _make_response(
        {
            "responses": [
                {"_shards": {"total": 2, "successful": 1, "failed": 1}, "hits": {"hits": []}},
            ]
        }
    )

    with pytest.raises(SearchRetryException):
        lucene_service.match_queries(["hit-1"], {"q0": "howler.status:open"})
