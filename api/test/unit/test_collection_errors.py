"""Tests for how ESCollection searches handle errors raised by the Elasticsearch client."""

from unittest.mock import MagicMock

import elasticsearch
import pytest
from elastic_transport import ApiResponseMeta, HttpHeaders, SerializationError

from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import SearchException

EMPTY_RESULT = {"hits": {"total": {"value": 0}, "hits": [], "events": []}}


def _api_error(error_class: type[elasticsearch.ApiError], status: int, body) -> elasticsearch.ApiError:
    """Build an HTTP error the way the Elasticsearch client does."""
    meta = ApiResponseMeta(status=status, http_version="1.1", headers=HttpHeaders(), duration=0.0, node=None)
    return error_class("request failed", meta, body)


@pytest.fixture(params=["search", "raw_eql_search"])
def run_search(request, monkeypatch):
    """Run a search method against a client that raises or returns each response in order."""
    monkeypatch.setattr(ESCollection, "IGNORE_ENSURE_COLLECTION", True)
    collection = ESCollection(MagicMock(), "hit")

    def _run(*responses):
        client = collection.datastore.client
        endpoint = client.search if request.param == "search" else client.eql.search
        endpoint.side_effect = list(responses)
        return getattr(collection, request.param)("any where true", fl="howler.id")

    return _run


def test_transport_error_message_reaches_the_caller(run_search):
    with pytest.raises(SearchException) as error:
        run_search(SerializationError("Unable to deserialize response"))

    assert str(error.value) == "Unable to deserialize response"


@pytest.mark.parametrize("body", [{"error": "plain text"}, "plain text", None])
def test_bad_request_without_a_root_cause_raises_search_exception(run_search, body):
    with pytest.raises(SearchException, match="request failed"):
        run_search(_api_error(elasticsearch.BadRequestError, 400, body))


def test_bad_request_reports_the_root_cause(run_search):
    body = {"error": {"root_cause": [{"reason": "Unknown column [foo]"}]}}

    with pytest.raises(SearchException) as error:
        run_search(_api_error(elasticsearch.BadRequestError, 400, body))

    assert str(error.value) == "Unknown column [foo]"


@pytest.mark.parametrize(
    ("error_class", "status"),
    [(elasticsearch.ApiError, 503), (elasticsearch.ApiError, 429), (elasticsearch.AuthorizationException, 403)],
)
def test_search_recovers_from_temporary_http_errors(run_search, error_class, status):
    result = run_search(_api_error(error_class, status, {"error": "try again"}), EMPTY_RESULT)

    assert result["total"] == 0


def test_other_http_errors_are_not_retried(run_search):
    with pytest.raises(SearchException, match="500"):
        run_search(_api_error(elasticsearch.ApiError, 500, {"error": "broken"}), EMPTY_RESULT)
