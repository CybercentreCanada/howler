from collections.abc import Mapping, Sequence
from typing import Any, NoReturn

import elasticsearch

from howler.api import get_logger
from howler.common.loader import datastore
from howler.datastore.exceptions import SearchException, SearchRetryException

logger = get_logger(__file__)

MAX_QUERIES_PER_SEARCH = 50
MAX_HITS_PER_SEARCH = 1000
RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 503, 504})
RETRYABLE_ES_ERROR_TYPES = frozenset(
    {
        "es_rejected_execution_exception",
        "unavailable_shards_exception",
        "no_shard_available_action_exception",
        "timeout_exception",
        "circuit_breaking_exception",
    }
)
QUERY_VALIDATION_ES_ERROR_TYPES = frozenset(
    {
        "parsing_exception",
        "parse_exception",
        "query_shard_exception",
        "x_content_parse_exception",
        "number_format_exception",
        "illegal_argument_exception",
        "too_many_nested_clauses",
        "too_many_clauses",
    }
)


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


def _build_named_query_body(hit_ids: Sequence[str], query_items: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {
        "query": {
            "bool": {
                "filter": [{"ids": {"values": list(hit_ids)}}],
                "should": [{"query_string": {"query": query, "_name": key}} for key, query in query_items],
                "minimum_should_match": 1,
            }
        },
        "_source": False,
        "size": len(hit_ids),
    }


def _collect_named_matches(response: Mapping[str, Any], matches: dict[str, set[str]]) -> None:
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
    hits_section = response.get("hits")
    if not isinstance(hits_section, Mapping):
        return
    for es_hit in hits_section.get("hits", ()):
        if isinstance(es_hit, Mapping) and (hit_id := es_hit.get("_id")) in matches:
            matches[hit_id].add(key)


def _extract_error_types(error: Any) -> set[str]:
    """Collect Elasticsearch error types from an error payload, its root causes, and failed shards."""
    types: set[str] = set()
    if not isinstance(error, Mapping):
        return types
    if isinstance(error_type := error.get("type"), str):
        types.add(error_type)
    for root_cause in error.get("root_cause", ()):
        if isinstance(root_cause, Mapping) and isinstance(rc_type := root_cause.get("type"), str):
            types.add(rc_type)
    for shard in error.get("failed_shards", ()):
        if isinstance(shard, Mapping):
            reason = shard.get("reason")
            if isinstance(reason, Mapping):
                if isinstance(r_type := reason.get("type"), str):
                    types.add(r_type)
                caused_by = reason.get("caused_by")
                if isinstance(caused_by, Mapping) and isinstance(cb_type := caused_by.get("type"), str):
                    types.add(cb_type)
    return types


def _raise_for_non_validation_msearch_error(item_response: Mapping[str, Any]) -> None:
    """Propagate operational msearch item errors and allow only query-validation failures to be skipped."""
    error = item_response.get("error")
    status = item_response.get("status")
    error_types = _extract_error_types(error)

    if status in RETRYABLE_HTTP_STATUSES or bool(error_types & RETRYABLE_ES_ERROR_TYPES):
        raise SearchRetryException(f"Unable to evaluate Lucene queries: {error}")

    if status == 400 or (status is None and bool(error_types & QUERY_VALIDATION_ES_ERROR_TYPES)):
        return

    raise SearchException(f"Unable to evaluate Lucene queries: {error}")


def _raise_for_transport_error(error: elasticsearch.exceptions.TransportError) -> NoReturn:
    if getattr(error, "status_code", None) in RETRYABLE_HTTP_STATUSES:
        raise SearchRetryException(f"Unable to evaluate Lucene queries: {error}") from error
    raise SearchException(str(error)) from error


def _execute_msearch(client: Any, searches: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        return _response_body(client.msearch(searches=searches))
    except (elasticsearch.exceptions.ConnectionError, elasticsearch.exceptions.ConnectionTimeout) as error:
        raise SearchRetryException(f"Unable to evaluate Lucene queries: {error}") from error
    except elasticsearch.exceptions.TransportError as error:
        _raise_for_transport_error(error)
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
                        "must": [{"query_string": {"query": query}}],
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
    except elasticsearch.exceptions.TransportError as error:
        _raise_for_transport_error(error)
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
