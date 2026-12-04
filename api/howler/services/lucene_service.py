from collections.abc import Mapping, Sequence
from typing import Any

import elasticsearch

from howler.api import get_logger
from howler.common.loader import datastore
from howler.datastore.exceptions import SearchException, SearchRetryException

logger = get_logger(__file__)

MAX_QUERIES_PER_SEARCH = 50
MAX_HITS_PER_SEARCH = 1000
DEFAULT_SEARCH_FIELD = "__text__"
RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 503, 504})


def _response_body(response: Any) -> dict[str, Any]:
    """Return a decoded object response from a client wrapper or mapping."""
    body = getattr(response, "body", response)
    if not isinstance(body, Mapping):
        raise TypeError(f"Expected an Elasticsearch object response, got {type(body).__name__}")
    return dict(body)


def explain_query(query: str, index_name: str) -> dict[str, Any]:
    """Ask Elasticsearch to validate and explain a Lucene query for one index."""
    result = _response_body(
        datastore().hit.datastore.client.indices.validate_query(
            q=query,
            explain=True,
            index=index_name,
        )
    )
    result.pop("_shards", None)
    for explanation in result.get("explanations", []):
        explanation.pop("index", None)
    return result


def validation_error(query: str, timeout: float | None = None) -> str | None:
    """Return why Elasticsearch rejects a hit query, or ``None`` when the query is valid.

    The query is validated as written, with the same default field as hit searches.

    Args:
        query: The Lucene query to validate against the hit index.
        timeout: Optional Elasticsearch request timeout in seconds.
    """
    collection = datastore().hit
    client = collection.datastore.client
    if timeout is not None:
        if timeout <= 0:
            raise TimeoutError("No time is left to validate the query")
        client = client.options(request_timeout=timeout, max_retries=0)

    result = _response_body(
        client.indices.validate_query(q=query, explain=True, index=collection.index_name, df=DEFAULT_SEARCH_FIELD)
    )
    if result.get("valid"):
        return None

    errors = "; ".join(
        explanation["error"] for explanation in result.get("explanations", []) if explanation.get("error")
    )
    return errors or "invalid query"


def _build_named_query_body(hit_ids: Sequence[str], query_items: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {
        "query": {
            "bool": {
                "filter": [{"ids": {"values": list(hit_ids)}}],
                "should": [
                    {"query_string": {"query": query, "default_field": DEFAULT_SEARCH_FIELD, "_name": key}}
                    for key, query in query_items
                ],
                "minimum_should_match": 1,
            }
        },
        "_source": False,
        "size": len(hit_ids),
    }


def _validate_search_response(response: Mapping[str, Any]) -> None:
    """Reject timed-out or shard-failed Elasticsearch search responses."""
    if response.get("timed_out") is True:
        raise SearchRetryException("Unable to evaluate Lucene queries: search timed out")

    shards = response.get("_shards")
    if isinstance(shards, Mapping):
        failed = shards.get("failed", 0)
        if isinstance(failed, int) and not isinstance(failed, bool) and failed > 0:
            raise SearchRetryException(f"Unable to evaluate Lucene queries: {failed} shard(s) failed")


def _collect_named_matches(response: Mapping[str, Any], matches: dict[str, set[str]]) -> None:
    _validate_search_response(response)
    hits_section = response.get("hits")
    if not isinstance(hits_section, Mapping):
        return
    for es_hit in hits_section.get("hits", ()):
        if not isinstance(es_hit, Mapping):
            continue
        hit_id = es_hit.get("_id")
        if hit_id in matches:
            matched_queries = es_hit.get("matched_queries", ())
            if isinstance(matched_queries, list):
                matches[hit_id].update(str(name) for name in matched_queries)


def _collect_single_query_matches(key: str, response: Mapping[str, Any], matches: dict[str, set[str]]) -> None:
    _validate_search_response(response)
    hits_section = response.get("hits")
    if not isinstance(hits_section, Mapping):
        return
    for es_hit in hits_section.get("hits", ()):
        if isinstance(es_hit, Mapping) and (hit_id := es_hit.get("_id")) in matches:
            matches[hit_id].add(key)


def _raise_for_non_validation_msearch_error(item_response: Mapping[str, Any]) -> None:
    """Propagate operational msearch item errors and allow only HTTP 400 validation failures to be skipped."""
    status = item_response.get("status")
    error = item_response.get("error")
    if status == 400:
        return
    if status in RETRYABLE_HTTP_STATUSES:
        raise SearchRetryException(f"Unable to evaluate Lucene queries: {error}")
    raise SearchException(f"Unable to evaluate Lucene queries: {error}")


def _classify_es_error(
    error: elasticsearch.exceptions.ApiError | elasticsearch.exceptions.TransportError,
) -> SearchException | SearchRetryException:
    if getattr(error, "status_code", None) in RETRYABLE_HTTP_STATUSES:
        return SearchRetryException(f"Unable to evaluate Lucene queries: {error}")
    return SearchException(str(error))


def _execute_msearch(client: Any, searches: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        return _response_body(client.msearch(searches=searches))
    except (elasticsearch.exceptions.ConnectionError, elasticsearch.exceptions.ConnectionTimeout) as error:
        raise SearchRetryException(f"Unable to evaluate Lucene queries: {error}") from error
    except (elasticsearch.exceptions.ApiError, elasticsearch.exceptions.TransportError) as error:
        raise _classify_es_error(error) from error
    except Exception as error:
        raise SearchException(f"Unable to evaluate Lucene queries: {error}") from error


def _match_queries_individually(
    client: Any,
    index_name: str,
    hit_ids: Sequence[str],
    query_items: Sequence[tuple[str, str]],
    matches: dict[str, set[str]],
) -> None:
    """Evaluate each query in its own msearch item so malformed queries do not fail valid ones."""
    searches: list[dict[str, Any]] = []
    for _key, query in query_items:
        searches.append({"index": index_name})
        searches.append(
            {
                "query": {
                    "bool": {
                        "filter": [{"ids": {"values": list(hit_ids)}}],
                        "must": [{"query_string": {"query": query, "default_field": DEFAULT_SEARCH_FIELD}}],
                    }
                },
                "_source": False,
                "size": len(hit_ids),
            }
        )

    result = _execute_msearch(client, searches)
    for (key, query), item_response in zip(query_items, result.get("responses", ())):
        if not isinstance(item_response, Mapping):
            continue
        if "error" in item_response:
            _raise_for_non_validation_msearch_error(item_response)
            logger.error("Invalid lucene query %r:\n%s", query, item_response["error"])
            continue
        _collect_single_query_matches(key, item_response, matches)


def _match_single_batch(
    client: Any,
    index_name: str,
    hit_ids: Sequence[str],
    query_items: Sequence[tuple[str, str]],
    matches: dict[str, set[str]],
) -> None:
    body = _build_named_query_body(hit_ids, query_items)
    try:
        result = _response_body(
            client.search(
                index=index_name,
                query=body["query"],
                source=False,
                size=body["size"],
            )
        )
    except (elasticsearch.exceptions.ConnectionError, elasticsearch.exceptions.ConnectionTimeout) as error:
        raise SearchRetryException(f"Unable to evaluate Lucene queries: {error}") from error
    except (elasticsearch.exceptions.BadRequestError, elasticsearch.exceptions.RequestError):
        _match_queries_individually(client, index_name, hit_ids, query_items, matches)
        return
    except (elasticsearch.exceptions.ApiError, elasticsearch.exceptions.TransportError) as error:
        raise _classify_es_error(error) from error
    except Exception as error:
        raise SearchException(f"Unable to evaluate Lucene queries: {error}") from error

    _collect_named_matches(result, matches)


def match_queries(hit_ids: Sequence[str], queries: Mapping[str, str]) -> dict[str, set[str]]:
    """Evaluate named Lucene queries against indexed hits using Elasticsearch named queries.

    Returns a mapping from each hit ID to the set of query keys that matched it.
    """
    unique_hit_ids = list(dict.fromkeys(hit_id for hit_id in hit_ids if hit_id))
    matches: dict[str, set[str]] = {hit_id: set() for hit_id in unique_hit_ids}

    query_items = [(key, query) for key, query in queries.items() if isinstance(query, str) and query.strip()]
    if not unique_hit_ids or not query_items:
        return matches

    hit_collection = datastore().hit
    client = hit_collection.datastore.client
    index_name = hit_collection.name

    batches: list[tuple[list[str], list[tuple[str, str]]]] = [
        (
            unique_hit_ids[hit_start : hit_start + MAX_HITS_PER_SEARCH],
            query_items[query_start : query_start + MAX_QUERIES_PER_SEARCH],
        )
        for hit_start in range(0, len(unique_hit_ids), MAX_HITS_PER_SEARCH)
        for query_start in range(0, len(query_items), MAX_QUERIES_PER_SEARCH)
    ]

    if len(batches) == 1:
        _match_single_batch(client, index_name, batches[0][0], batches[0][1], matches)
        return matches

    searches: list[dict[str, Any]] = []
    for batch_hit_ids, batch_queries in batches:
        searches.append({"index": index_name})
        searches.append(_build_named_query_body(batch_hit_ids, batch_queries))

    result = _execute_msearch(client, searches)
    for (batch_hit_ids, batch_queries), batch_response in zip(batches, result.get("responses", ())):
        if not isinstance(batch_response, Mapping):
            continue
        if "error" in batch_response:
            _raise_for_non_validation_msearch_error(batch_response)
            _match_queries_individually(client, index_name, batch_hit_ids, batch_queries, matches)
        else:
            _collect_named_matches(batch_response, matches)

    return matches
