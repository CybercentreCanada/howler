# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false, reportUnknownMemberType=false
import json
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from howler.datastore.collection import ESCollection
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.utils import project_stored_fields
from howler.odm.constants import BANNED_FIELDS
from howler.odm.models.hit import Hit
from test.conftest import APIError, get_api_data
from test.utils.seed import add_cloned_users, delete_docs, ensure_readonly_search_data

TEST_SIZE = 10
collections = ["user"]


def _make_collection():
    mock_datastore = MagicMock()
    with patch.object(ESCollection, "_ensure_collection"), patch.object(ESCollection, "_check_fields"):
        coll = ESCollection(mock_datastore, "hit")
    coll.with_retries = MagicMock(return_value={"count": 7})
    return coll


@pytest.fixture(scope="module")
def datastore(datastore_connection):
    ds = datastore_connection
    created_user_ids: list[str] = []
    try:
        ensure_readonly_search_data(
            ds,
            hit_count=40,
            event_count=40,
            with_templates=True,
            with_overviews=True,
            ensure_analytic="Password Checker",
            require_detection=True,
        )
        created_user_ids = add_cloned_users(
            ds,
            [(f"TEST_{x}", f"TEST_{x}", None) for x in range(TEST_SIZE - 2)],
        )
        yield ds
    finally:
        delete_docs(ds.user, created_user_ids)


def test_deep_search(datastore, login_session):
    session, host = login_session

    params = {"query": "id:*", "rows": 5}
    for collection in collections:
        params["deep_paging_id"] = "*"
        res = []
        while True:
            resp = get_api_data(session, f"{host}/api/v1/search/{collection}/", params=params)
            res.extend(resp["items"])
            if len(resp["items"]) == 0 or "next_deep_paging_id" not in resp:
                break
            params["deep_paging_id"] = resp["next_deep_paging_id"]
        assert len(res) >= TEST_SIZE


def test_search_scroll_keepalive_until_terminal_batch(datastore, login_session):
    """The v1 endpoint can advance a custom scroll until Elasticsearch returns a terminal batch."""
    session, host = login_session

    count = get_api_data(
        session,
        f"{host}/api/v1/search/count/user/",
        method="POST",
        data=json.dumps({"query": "id:*"}),
    )["count"]
    assert count > 0

    params = {"query": "id:*", "rows": count, "deep_paging_id": "*", "scroll": "1m"}
    first_page = get_api_data(
        session,
        f"{host}/api/v1/search/user/",
        method="POST",
        data=json.dumps(params),
    )
    first_page_items = first_page["items"]
    assert len(first_page_items) == count
    assert first_page.get("next_deep_paging_id")

    item_count = len(first_page_items)
    for item in first_page_items:
        assert "id" in item
        assert "uname" in item
        assert "password" not in item
        assert "apikeys" not in item
        assert "apikeys.password" not in item

    params["deep_paging_id"] = first_page["next_deep_paging_id"]
    received_empty_batch = False
    while True:
        response = get_api_data(
            session,
            f"{host}/api/v1/search/user/",
            method="POST",
            data=json.dumps(params),
        )

        page_items = response["items"]
        item_count += len(page_items)
        for item in page_items:
            assert "id" in item
            assert "uname" in item
            assert "password" not in item
            assert "apikeys" not in item
            assert "apikeys.password" not in item

        if not page_items:
            received_empty_batch = True
            break

        next_scroll_id = response.get("next_deep_paging_id")
        if not next_scroll_id:
            break

        params["deep_paging_id"] = next_scroll_id

    assert received_empty_batch
    assert item_count == count


@pytest.mark.parametrize("fl", [["password"], ["uname", "apikeys.password"]])
def test_scroll_user_field_selection_rejects_credential_fields(datastore, login_session, fl):
    """Explicit non-stored fields are refused by the common search policy."""
    session, host = login_session

    with pytest.raises(APIError) as api_err:
        get_api_data(
            session,
            f"{host}/api/v1/search/user/",
            method="POST",
            data=json.dumps({"query": "id:*", "rows": 1, "deep_paging_id": "*", "scroll": "1m", "fl": fl}),
        )

    assert "400" in str(api_err)


@pytest.mark.parametrize("fl", [["uname", "apikeys.*"], ["pass*"], ["*"]])
def test_scroll_user_wildcards_cannot_expose_credentials(datastore, login_session, fl):
    session, host = login_session
    result = get_api_data(
        session,
        f"{host}/api/v1/search/user/",
        method="POST",
        data=json.dumps({"query": "id:*", "rows": 1, "deep_paging_id": "*", "fl": fl}),
    )
    assert result["items"]
    for item in result["items"]:
        assert "password" not in item
        assert "apikeys" not in item
    if token := result.get("next_deep_paging_id"):
        get_api_data(session, f"{host}/api/v1/search/scroll", method="DELETE", data=json.dumps({"scroll_id": token}))


def test_scroll_hit_default_fields_exclude_unstored_data(datastore, login_session):
    """A hit scroll without fl returns stored fields only and preserves the document ID."""
    session, host = login_session

    hit = datastore.hit.search("howler.id:*", rows=1, as_obj=False)["items"][0]
    hit_id = hit["howler"]["id"]
    original_hit = datastore.hit.datastore.client.get(index=datastore.hit.name, id=hit_id)
    original_howler = original_hit["_source"].get("howler", {})
    had_data = "data" in original_howler
    original_data = original_howler.get("data")

    try:
        datastore.hit.datastore.client.update(
            index=datastore.hit.name,
            id=hit_id,
            doc={"howler": {"data": ["scroll projection regression secret"]}},
            refresh="wait_for",
        )

        raw_hit = datastore.hit.datastore.client.get(index=datastore.hit.name, id=hit_id)
        assert raw_hit["_source"]["howler"]["data"] == ["scroll projection regression secret"]

        response = get_api_data(
            session,
            f"{host}/api/v1/search/hit/",
            method="POST",
            data=json.dumps({"query": f"howler.id:{hit_id}", "rows": 1, "deep_paging_id": "*", "scroll": "1m"}),
        )
        scroll_id = response.get("next_deep_paging_id")
        if scroll_id:
            get_api_data(
                session,
                f"{host}/api/v1/search/scroll",
                method="DELETE",
                data=json.dumps({"scroll_id": scroll_id}),
            )

        assert response["items"]
        item = response["items"][0]
        assert item["id"] == hit_id
        assert "data" not in item.get("howler", {})
    finally:
        if had_data:
            datastore.hit.datastore.client.update(
                index=datastore.hit.name,
                id=hit_id,
                doc={"howler": {"data": original_data}},
                refresh=True,
            )
        else:
            datastore.hit.datastore.client.update(
                index=datastore.hit.name,
                id=hit_id,
                script={"source": "if (ctx._source.howler != null) { ctx._source.howler.remove('data'); }"},
                refresh=True,
            )


@pytest.mark.parametrize("fl,include_id", [("howler.id", False), ("id,howler.id", True)])
def test_scroll_hit_explicit_fields_follow_collection_projection(datastore, login_session, fl, include_id):
    """An explicit scroll field list keeps the collection's projection and ID behavior."""
    session, host = login_session
    hit_id = datastore.hit.search("howler.id:*", rows=1, as_obj=False)["items"][0]["howler"]["id"]

    response = get_api_data(
        session,
        f"{host}/api/v1/search/hit/",
        method="POST",
        data=json.dumps({"query": f"howler.id:{hit_id}", "rows": 1, "deep_paging_id": "*", "scroll": "1m", "fl": fl}),
    )
    scroll_id = response.get("next_deep_paging_id")
    if scroll_id:
        get_api_data(
            session,
            f"{host}/api/v1/search/scroll",
            method="DELETE",
            data=json.dumps({"scroll_id": scroll_id}),
        )

    assert response["items"]
    item = response["items"][0]
    assert item["howler"] == {"id": hit_id}
    assert ("id" in item) is include_id
    if include_id:
        assert item["id"] == hit_id


@pytest.mark.parametrize(
    ("fl", "expected_labels"),
    [
        ("labels.team", {"team": "pr652-cleanup"}),
        ("labels.*", {"team": "pr652-cleanup", "other": "must-not-leak"}),
        ("labels.t*", {"team": "pr652-cleanup"}),
        ("*.team", {"team": "pr652-cleanup"}),
        ("*team", {"team": "pr652-cleanup"}),
        ("labels.missing*", None),
    ],
)
def test_v2_search_and_scroll_project_a_stored_mapping_key(datastore, login_session, fl, expected_labels):
    """Ordinary searches and continuations select dynamic Mapping keys without widening their scope."""
    session, host = login_session
    hits = datastore.hit.search("howler.id:*", rows=2, as_obj=False)["items"]
    hit_ids = [hit["howler"]["id"] for hit in hits]
    assert len(hit_ids) == 2

    originals = {
        hit_id: datastore.hit.datastore.client.get(index=datastore.hit.name, id=hit_id)["_source"] for hit_id in hit_ids
    }

    try:
        for hit_id in hit_ids:
            datastore.hit.datastore.client.update(
                index=datastore.hit.name,
                id=hit_id,
                script={
                    "source": "ctx._source.labels = params.labels",
                    "params": {"labels": {"team": "pr652-cleanup", "other": "must-not-leak"}},
                },
                refresh="wait_for",
            )

        query = "labels.team:pr652-cleanup"
        ordinary = get_api_data(
            session,
            f"{host}/api/v2/search/hit",
            method="POST",
            data=json.dumps({"query": query, "rows": 5, "fl": fl}),
        )
        assert len(ordinary["items"]) == 2
        assert all(item.get("labels") == expected_labels for item in ordinary["items"])

        first_page = get_api_data(
            session,
            f"{host}/api/v2/search/hit",
            method="POST",
            data=json.dumps({"query": query, "rows": 1, "fl": "labels", "deep_paging_id": "*", "scroll": "1m"}),
        )
        assert first_page["items"] == [
            {"labels": {"team": "pr652-cleanup", "other": "must-not-leak"}, "__index": "hit"}
        ]
        next_scroll_id = first_page.get("next_deep_paging_id")
        assert next_scroll_id

        second_page = get_api_data(
            session,
            f"{host}/api/v2/search/hit",
            method="POST",
            data=json.dumps({"query": query, "rows": 1, "fl": fl, "deep_paging_id": next_scroll_id, "scroll": "1m"}),
        )
        assert len(second_page["items"]) == 1
        assert second_page["items"][0].get("labels") == expected_labels

        terminal_scroll_id = second_page.get("next_deep_paging_id")
        if terminal_scroll_id:
            get_api_data(
                session,
                f"{host}/api/v2/search/scroll",
                method="DELETE",
                data=json.dumps({"scroll_id": terminal_scroll_id}),
            )
    finally:
        restore_ops = []
        for hit_id, source in originals.items():
            restore_ops.append({"update": {"_index": datastore.hit.name, "_id": hit_id}})
            if "labels" in source:
                restore_ops.append(
                    {
                        "script": {
                            "source": "ctx._source.labels = params.labels",
                            "params": {"labels": source["labels"]},
                        }
                    }
                )
            else:
                restore_ops.append({"script": {"source": "ctx._source.remove('labels')"}})
        datastore.hit.datastore.client.bulk(operations=restore_ops, refresh=True)


def test_scroll_item_pruning_removes_top_level_and_nested_banned_fields():
    """The scroll response pruner removes banned keys recursively without losing allowed fields."""
    top_level_banned = "__access_lvl__"
    nested_banned = "__access_req__"
    assert top_level_banned in BANNED_FIELDS
    assert nested_banned in BANNED_FIELDS

    items = [
        {
            "id": "scroll-hit-id",
            "__index": "hit",
            "name": "allowed top-level value",
            top_level_banned: "restricted",
            "nested": {"name": "allowed nested value", nested_banned: "restricted"},
            "action": {
                "operations": [
                    {"operation_id": "add_label", "data_json": "restricted"},
                    {"operation_id": "promote", "data_json": "also restricted"},
                ]
            },
        }
    ]

    pruned_items = project_stored_fields(
        items,
        {"hit": ["name", "nested.name", "action.operations.operation_id"]},
        include_id=True,
        fields=None,
    )

    assert pruned_items == [
        {
            "name": "allowed top-level value",
            "nested": {"name": "allowed nested value"},
            "action": {"operations": [{"operation_id": "add_label"}, {"operation_id": "promote"}]},
            "id": "scroll-hit-id",
            "__index": "hit",
        }
    ]


def test_clear_scroll(datastore, login_session):
    """A caller can clear an open scroll using the v1 clear endpoint."""
    session, host = login_session

    opened_scroll = get_api_data(
        session,
        f"{host}/api/v1/search/user/",
        method="POST",
        data=json.dumps({"query": "id:*", "rows": 1, "deep_paging_id": "*", "scroll": "1m"}),
    )
    scroll_id = opened_scroll.get("next_deep_paging_id")
    assert scroll_id

    clear_result = get_api_data(
        session,
        f"{host}/api/v1/search/scroll",
        method="DELETE",
        data=json.dumps({"scroll_id": scroll_id}),
    )
    assert clear_result["succeeded"] is True


def test_clear_scroll_requires_scroll_id(datastore, login_session):
    session, host = login_session

    with pytest.raises(APIError) as api_err:
        get_api_data(
            session,
            f"{host}/api/v1/search/scroll",
            method="DELETE",
            data=json.dumps({}),
        )

    assert "400" in str(api_err)


def test_clear_scroll_rejects_reserved_all_id(datastore, login_session):
    session, host = login_session

    with pytest.raises(APIError) as api_err:
        get_api_data(
            session,
            f"{host}/api/v1/search/scroll",
            method="DELETE",
            data=json.dumps({"scroll_id": "_all"}),
        )

    assert "403" in str(api_err)
    assert "Invalid scroll ID" in str(api_err.value)


@pytest.mark.parametrize("path", ["histogram/user/api_quota", "stats/user/api_quota", "grouped/user/api_quota"])
def test_user_aggregations_refuse_non_stored_fields(datastore, login_session, path):
    """Aggregations over non-stored user fields would return their values, so the API refuses them."""
    session, host = login_session

    with pytest.raises(APIError) as api_err:
        get_api_data(session, f"{host}/api/v1/search/{path}/", params={"query": "id:*"})

    assert "403" in str(api_err)


@pytest.mark.parametrize("index", ["howler-user", "*", "_all"])
def test_v2_search_refuses_physical_alias_and_wildcard_indexes(datastore, login_session, index):
    """Only logical index names are searchable, so physical names and wildcards cannot bypass user field rules."""
    session, host = login_session

    with pytest.raises(APIError) as api_err:
        get_api_data(
            session,
            f"{host}/api/v2/search/{index}",
            method="POST",
            data=json.dumps({"query": "uname:*", "fl": ["password"]}),
        )

    assert "400" in str(api_err)


def test_facet_search(datastore, login_session):
    session, host = login_session

    for collection in collections:
        resp = get_api_data(session, f"{host}/api/v1/search/facet/{collection}/name/")
        assert len(resp) == TEST_SIZE
        for v in resp.values():
            assert isinstance(v, int)

        resp = get_api_data(
            session, f"{host}/api/v1/search/facet/{collection}", method="POST", data=json.dumps({"fields": ["name"]})
        )
        assert len(resp) == 1
        assert len(resp["name"]) == TEST_SIZE
        for v in resp["name"].values():
            assert isinstance(v, int)


def test_grouped_search(datastore, login_session):
    session, host = login_session

    for collection in collections:
        resp = get_api_data(session, f"{host}/api/v1/search/grouped/{collection}/name/")
        assert resp["total"] >= TEST_SIZE
        for v in resp["items"]:
            assert v["total"] == 1 and "value" in v


def test_histogram_search(datastore, login_session):
    session, host = login_session

    # TODO: Data histogram can't be tested until we have an index witha date
    date_hist_map: dict[str, str] = {}

    for collection in collections:
        hist_field = date_hist_map.get(collection, None)
        if not hist_field:
            continue

        resp = get_api_data(session, f"{host}/api/v1/search/histogram/{collection}/{hist_field}/")
        for k, v in resp.items():
            assert k.startswith("2") and k.endswith("Z") and isinstance(v, int)

    int_hist_map = {"user": "refresh_rate"}

    for collection in collections:
        hist_field = int_hist_map.get(collection, "archive_ts")
        if not hist_field:
            continue

        resp = get_api_data(session, f"{host}/api/v1/search/histogram/{collection}/{hist_field}/")
        for k, v in resp.items():
            assert isinstance(int(k), int) and isinstance(v, int)


def test_search(datastore, login_session):
    session, host = login_session

    for collection in collections:
        resp = get_api_data(session, f"{host}/api/v1/search/{collection}/", params={"query": "id:*"})
        assert TEST_SIZE <= resp["total"] >= len(resp["items"])


def test_get_fields(datastore, login_session):
    session, host = login_session

    for collection in collections:
        resp = get_api_data(session, f"{host}/api/v1/search/fields/{collection}/")
        for v in resp.values():
            assert sorted(list(v.keys())) == sorted(
                [
                    "default",
                    "indexed",
                    "list",
                    "stored",
                    "type",
                    "description",
                    "deprecated",
                    "deprecated_description",
                    "regex",
                    "values",
                ]
            )


def test_count(datastore, login_session):
    session, host = login_session

    for collection in collections:
        search_resp = get_api_data(session, f"{host}/api/v1/search/{collection}/", params={"query": "id:*"})
        count_resp = get_api_data(
            session,
            f"{host}/api/v1/search/count/{collection}/",
            params={"query": "id:*"},
        )
        assert search_resp["total"] == count_resp["count"]


def test_count_via_post(datastore, login_session):
    session, host = login_session

    for collection in collections:
        get_resp = get_api_data(
            session,
            f"{host}/api/v1/search/count/{collection}/",
            method="GET",
            params={"query": "id:*"},
        )

        post_resp = get_api_data(
            session,
            f"{host}/api/v1/search/count/{collection}/",
            method="POST",
            data=json.dumps({"query": "id:*"}),
        )
        assert "count" in post_resp
        assert get_resp["count"] == post_resp["count"]


def test_count_with_filters_vs_total(datastore, login_session):
    session, host = login_session

    total_resp = get_api_data(
        session,
        f"{host}/api/v1/search/count/hit/",
        method="POST",
        data=json.dumps({"query": "id:*"}),
    )
    assert total_resp["count"] > 0

    filtered_resp = get_api_data(
        session,
        f"{host}/api/v1/search/count/hit/",
        method="POST",
        data=json.dumps({"query": "id:*", "filters": ["howler.status:open"]}),
    )
    assert "count" in filtered_resp
    assert filtered_resp["count"] <= total_resp["count"]


def test_count_zero_results(datastore, login_session):
    session, host = login_session

    for collection in collections:
        resp = get_api_data(
            session,
            f"{host}/api/v1/search/count/{collection}/",
            method="POST",
            data=json.dumps({"query": "name:not_real_value"}),
        )
        assert "count" in resp
        assert resp["count"] == 0


def test_count_with_filters(datastore, login_session):
    session, host = login_session

    total_resp = get_api_data(
        session,
        f"{host}/api/v1/search/count/hit/",
        method="POST",
        data=json.dumps({"query": "id:*"}),
    )
    assert total_resp["count"] > 0

    filtered_resp = get_api_data(
        session,
        f"{host}/api/v1/search/count/hit/",
        method="POST",
        data=json.dumps({"query": "id:*", "filters": ["howler.status:open"]}),
    )
    assert "count" in filtered_resp
    assert filtered_resp["count"] <= total_resp["count"]


def test_count_missing_query(datastore, login_session):
    """Omitting the query parameter returns a 400 error for both GET and POST."""
    session, host = login_session

    with pytest.raises(APIError) as api_err:
        get_api_data(session, f"{host}/api/v1/search/count/user/")
    assert "400" in str(api_err)

    with pytest.raises(APIError) as api_err:
        get_api_data(
            session,
            f"{host}/api/v1/search/count/user/",
            method="POST",
            data=json.dumps({}),
        )
    assert "400" in str(api_err)


def test_count_invalid_index(datastore, login_session):
    session, host = login_session

    with pytest.raises(APIError) as api_err:
        get_api_data(
            session,
            f"{host}/api/v1/search/count/nonexistent_index/",
            params={"query": "id:*"},
        )
    assert "400" in str(api_err)


def test_count_hit_matches_search_total(datastore, login_session):
    """Count result for the hit index is consistent with the total from a full search."""
    session, host = login_session

    search_resp = get_api_data(
        session,
        f"{host}/api/v1/search/hit/",
        params={"query": "id:*", "track_total_hits": "true"},
    )
    count_resp = get_api_data(
        session,
        f"{host}/api/v1/search/count/hit/",
        params={"query": "id:*"},
    )
    assert count_resp["count"] == search_resp["total"]


def test_count_filters_none_becomes_empty_list():
    coll = _make_collection()

    result = coll.count(query="id:*", filters=None)

    assert result == {"count": 7}
    # Verify the filter list in the query body is empty
    _, kwargs = coll.with_retries.call_args
    assert kwargs["query"]["bool"]["filter"] == []


def test_count_single_filter():
    coll = _make_collection()

    result = coll.count(query="id:*", filters="howler.status:open")

    assert result == {"count": 7}
    _, kwargs = coll.with_retries.call_args
    assert kwargs["query"]["bool"]["filter"] == [{"query_string": {"query": "howler.status:open"}}]


def test_count_multiple_filters():
    coll = _make_collection()

    result = coll.count(query="id:*", filters=["howler.status:open", "id:*"])

    assert result == {"count": 7}
    _, kwargs = coll.with_retries.call_args
    assert kwargs["query"]["bool"]["filter"] == [
        {"query_string": {"query": "howler.status:open"}},
        {"query_string": {"query": "id:*"}},
    ]


def test_stats_search(datastore, login_session):
    session, host = login_session

    int_map = {"user": "refresh_rate"}

    for collection in collections:
        field = int_map.get(collection, False)
        if not field:
            continue

        resp = get_api_data(session, f"{host}/api/v1/search/stats/{collection}/{field}/")
        assert sorted(list(resp.keys())) == ["avg", "count", "max", "min", "sum"]
        for v in resp.values():
            assert isinstance(v, int) or isinstance(v, float)


def test_search_fail(datastore, login_session):
    session, host = login_session

    urls = [
        "api/v1/search/stats/hit/howler.score",
        "api/v1/search/histogram/hit/howler.score",
        "api/v1/search/facet/hit/howler.status",
        "api/v1/search/count/hit",
        "api/v1/search/grouped/hit/howler.status",
        "api/v1/search/hit",
    ]

    for url in urls:
        with pytest.raises(APIError) as api_err:
            get_api_data(
                session,
                f"{host}/{url}",
                params={"query": "--1123!@#21123!@#9sfg8d76dfvhjkln543"},
            )

        assert "400" in str(api_err)


def test_hit_analytic_search(datastore: HowlerDatastore, login_session):
    case_sensitive_total = datastore.hit.search('howler.analytic:"Password Checker"')["total"]

    case_insensitive_total_1 = datastore.hit.search('howler.analytic:"password checker"')["total"]
    assert case_sensitive_total == case_insensitive_total_1

    case_insensitive_total_2 = datastore.hit.search('howler.analytic:"PaSsWoRd ChEcKeR"')["total"]
    assert case_sensitive_total == case_insensitive_total_2


def test_hit_detection_search(datastore: HowlerDatastore, login_session):
    example_hit: Hit = datastore.hit.search("_exists_:howler.detection", rows=1, as_obj=True)["items"][0]
    detection = cast(str, example_hit.howler.detection)

    case_sensitive_total = datastore.hit.search(f'howler.detection:"{detection}"')["total"]

    case_insensitive_total_1 = datastore.hit.search(f'howler.detection:"{detection.lower()}"')["total"]
    assert case_sensitive_total == case_insensitive_total_1

    silly_detection = ""
    for i in range(len(detection)):
        if float(int(i / 2)) == i / 2:
            silly_detection += detection[i].upper()
        else:
            silly_detection += detection[i].lower()

    case_insensitive_total_2 = datastore.hit.search(f'howler.detection:"{silly_detection}"')["total"]
    assert case_sensitive_total == case_insensitive_total_2


def test_hit_search_with_metadata(datastore: HowlerDatastore, login_session):
    session, host = login_session

    # Test search without metadata first
    resp_without_metadata = get_api_data(session, f"{host}/api/v1/search/hit/", params={"query": "id:*", "rows": 5})

    # Ensure we have some hits to work with
    assert resp_without_metadata["total"] > 0
    assert len(resp_without_metadata["items"]) > 0

    # Verify no metadata fields are present initially
    for item in resp_without_metadata["items"]:
        assert "__template" not in item
        assert "__overview" not in item
        assert "__dossiers" not in item
        assert "__analytic" not in item

    # Test search with metadata using GET request
    resp_with_metadata_get = get_api_data(
        session,
        f"{host}/api/v1/search/hit/",
        params={"query": "id:*", "rows": 5, "metadata": ["template", "overview", "dossiers", "analytic"]},
    )

    # Should have same number of results
    assert resp_with_metadata_get["total"] == resp_without_metadata["total"]
    assert len(resp_with_metadata_get["items"]) == len(resp_without_metadata["items"])

    # Verify metadata fields are present
    for item in resp_with_metadata_get["items"]:
        assert "__template" in item
        assert "__overview" in item
        assert "__dossiers" in item
        assert "__analytic" in item

        if item["howler"]["analytic"] in ["Password Checker", "Bad Guy Finder"]:
            assert item["__template"]["analytic"] == item["howler"]["analytic"]
            assert item["__overview"]["analytic"] == item["howler"]["analytic"]

        assert isinstance(item["__dossiers"], list)

        # Verify analytic metadata structure
        if item["__analytic"]:
            assert isinstance(item["__analytic"], dict)
            assert "name" in item["__analytic"]
            assert item["__analytic"]["name"] == item["howler"]["analytic"]
            assert "analytic_id" in item["__analytic"]
        # __analytic can be None if no matching analytic record exists

    # Test search with metadata using POST request
    resp_with_metadata_post = get_api_data(
        session,
        f"{host}/api/v1/search/hit/",
        method="POST",
        data=json.dumps({"query": "id:*", "rows": 5, "metadata": ["template", "overview", "analytic"]}),
    )

    # Should have same number of results as other requests
    assert resp_with_metadata_post["total"] == resp_without_metadata["total"]
    assert len(resp_with_metadata_post["items"]) == len(resp_without_metadata["items"])

    # Verify metadata fields are present
    for item in resp_with_metadata_post["items"]:
        assert "__template" in item
        assert "__overview" in item
        assert "__analytic" in item
        assert "__dossiers" not in item

        # Verify analytic metadata structure for POST request
        if item["__analytic"]:
            assert isinstance(item["__analytic"], dict)
            assert "name" in item["__analytic"]
            assert item["__analytic"]["name"] == item["howler"]["analytic"]

    # Test that metadata is only added for hit index
    # First ensure user collection works normally without metadata
    resp_user = get_api_data(
        session, f"{host}/api/v1/search/user/", params={"query": "id:*", "rows": 5, "metadata": ["template"]}
    )

    # User search should work but metadata should be ignored (no error)
    assert resp_user["total"] >= 0
    if resp_user["items"]:
        for item in resp_user["items"]:
            assert "__template" not in item
            assert "__overview" not in item
            assert "__dossiers" not in item
            assert "__analytic" not in item


def test_explain_query_get(datastore, login_session):
    """Test explain query functionality using GET request"""
    session, host = login_session

    # Test basic query explanation with GET request
    resp = get_api_data(session, f"{host}/api/v1/search/hit/explain", params={"query": "id:*"})

    # Basic structure validation - Elasticsearch validate_query response
    assert isinstance(resp, dict)
    assert "valid" in resp
    assert resp["valid"] is True

    assert "_shards" not in resp

    for explanation in resp["explanations"]:
        assert "index" not in explanation

    # TODO: Add more specific validation for Elasticsearch validation response structure
    # The exact structure depends on Elasticsearch version and configuration

    # Test with a more complex Lucene query
    resp_complex = get_api_data(
        session,
        f"{host}/api/v1/search/hit/explain",
        params={"query": 'howler.analytic:"Password Checker" AND howler.status:open'},
    )

    assert isinstance(resp_complex, dict)
    assert "valid" in resp_complex
    assert resp_complex["valid"] is True

    # Test with field-specific query
    resp_field = get_api_data(
        session, f"{host}/api/v1/search/hit/explain", params={"query": "howler.score:[50 TO 100]"}
    )

    assert isinstance(resp_field, dict)
    assert "valid" in resp_field
    assert resp_field["valid"] is True


def test_explain_query_post(datastore, login_session):
    """Test explain query functionality using POST request"""
    session, host = login_session

    # Test basic query explanation with POST request
    resp = get_api_data(session, f"{host}/api/v1/search/hit/explain", method="POST", data=json.dumps({"query": "id:*"}))

    assert isinstance(resp, dict)
    assert "valid" in resp
    assert resp["valid"] is True

    # Test with quoted phrases (tests Lucene phrase escaping)
    resp_phrase = get_api_data(
        session,
        f"{host}/api/v1/search/hit/explain",
        method="POST",
        data=json.dumps({"query": 'howler.analytic:"Example Analytic"'}),
    )

    assert isinstance(resp_phrase, dict)
    assert "valid" in resp_phrase
    assert resp_phrase["valid"] is True

    # Test with multiple quoted phrases
    resp_multi_phrase = get_api_data(
        session,
        f"{host}/api/v1/search/hit/explain",
        method="POST",
        data=json.dumps({"query": 'howler.analytic:"Password Checker" OR howler.detection:"Suspicious Activity"'}),
    )

    assert isinstance(resp_multi_phrase, dict)
    assert "valid" in resp_multi_phrase
    assert resp_multi_phrase["valid"] is True


def test_explain_query_invalid_syntax(datastore, login_session):
    """Test explain query with invalid Lucene syntax"""
    session, host = login_session

    # Test with malformed query - unmatched quotes
    resp_field = get_api_data(
        session, f"{host}/api/v1/search/hit/explain", params={"query": 'howler.analytic:"unmatched quote'}
    )

    assert isinstance(resp_field, dict)
    assert "valid" in resp_field
    assert resp_field["valid"] is False

    # Test with malformed query - invalid field syntax
    resp_field = get_api_data(
        session,
        f"{host}/api/v1/search/hit/explain",
        method="POST",
        data=json.dumps({"query": "invalid::field:syntax"}),
    )

    assert isinstance(resp_field, dict)
    assert "valid" in resp_field
    assert resp_field["valid"] is False

    # Test with malformed query - unbalanced brackets
    resp_field = get_api_data(session, f"{host}/api/v1/search/hit/explain", params={"query": "howler.score:[50 TO"})

    assert isinstance(resp_field, dict)
    assert "valid" in resp_field
    assert resp_field["valid"] is False


def test_explain_query_missing_query(datastore, login_session):
    """Test explain query with missing query parameter"""
    session, host = login_session

    # Test GET request without query parameter
    with pytest.raises(APIError) as api_err:
        get_api_data(session, f"{host}/api/v1/search/hit/explain", params={})
    assert "400" in str(api_err)

    # Test POST request without query in body
    with pytest.raises(APIError) as api_err:
        get_api_data(session, f"{host}/api/v1/search/hit/explain", method="POST", data=json.dumps({}))
    assert "400" in str(api_err)

    # Test POST request with empty query
    with pytest.raises(APIError) as api_err:
        get_api_data(session, f"{host}/api/v1/search/hit/explain", method="POST", data=json.dumps({"query": ""}))
    assert "400" in str(api_err)


def test_explain_query_invalid_index(datastore, login_session):
    """Test explain query with invalid index"""
    session, host = login_session

    # Test with non-existent index
    with pytest.raises(APIError) as api_err:
        get_api_data(session, f"{host}/api/v1/search/nonexistent/explain", params={"query": "id:*"})
    assert "400" in str(api_err)


def test_explain_query_multiple_indexes(datastore, login_session):
    """Test explain query across different valid indexes"""
    session, host = login_session

    # Test with hit index (primary use case)
    resp_hit = get_api_data(session, f"{host}/api/v1/search/hit/explain", params={"query": "id:*"})
    assert isinstance(resp_hit, dict)
    assert "valid" in resp_hit
    assert resp_hit["valid"] is True

    # Test with user index
    resp_user = get_api_data(session, f"{host}/api/v1/search/user/explain", params={"query": "name:*"})
    assert isinstance(resp_user, dict)
    assert "valid" in resp_user
    assert resp_user["valid"] is True


def test_explain_query_lucene_phrase_escaping(datastore, login_session):
    """Test that Lucene phrase escaping works correctly in explain"""
    session, host = login_session

    # Test query with special characters that need escaping
    test_queries = [
        'howler.analytic:"Test: Analytic"',
        'howler.detection:"Alert (Suspicious)"',
        'howler.analytic:"Multi-Word Analytic Name"',
        'howler.detection:"Special & Characters"',
    ]

    for query in test_queries:
        resp = get_api_data(session, f"{host}/api/v1/search/hit/explain", params={"query": query})

        assert isinstance(resp, dict)
        assert "valid" in resp
        # The query should be valid after proper escaping
        assert resp["valid"] is True


def test_explain_query_response_structure(datastore, login_session):
    """Test the structure of explain query response"""
    session, host = login_session

    resp = get_api_data(session, f"{host}/api/v1/search/hit/explain", params={"query": "id:*"})

    # Basic response structure validation
    assert isinstance(resp, dict)
    assert "valid" in resp

    # For now, just ensure it's a valid response structure
    if "explanations" in resp:
        assert isinstance(resp["explanations"], list)

    if "error" in resp:
        assert isinstance(resp["error"], dict)


def test_explain_query_edge_cases(datastore, login_session):
    """Test explain query with edge cases and special scenarios"""
    session, host = login_session

    # Test with wildcard queries
    resp_wildcard = get_api_data(session, f"{host}/api/v1/search/hit/explain", params={"query": "*:*"})
    assert resp_wildcard["valid"] is True

    # Test with boolean queries
    resp_boolean = get_api_data(
        session,
        f"{host}/api/v1/search/hit/explain",
        params={"query": "howler.status:open AND NOT howler.status:closed"},
    )
    assert resp_boolean["valid"] is True

    # Test with range queries
    resp_range = get_api_data(
        session, f"{host}/api/v1/search/hit/explain", params={"query": "howler.timestamp:[2023-01-01 TO 2024-01-01]"}
    )
    assert resp_range["valid"] is True


def test_search_fl_wildcard_expands_prefix(datastore: HowlerDatastore, login_session):
    """Wildcard patterns in the fl parameter must be expanded to matching fields."""
    session, host = login_session

    # Request only the howler sub-fields
    resp = get_api_data(
        session,
        f"{host}/api/v1/search/hit/",
        params={"query": "id:*", "rows": 1, "fl": "howler.*"},
    )

    assert resp["total"] > 0
    item = resp["items"][0]

    # All returned keys must start with "howler." (or "id" which is always added)
    for key in item:
        if key == "id":
            continue
        assert key == "howler" or key.startswith("howler."), f"Unexpected key {key!r} returned when fl='howler.*'"

    # At least howler.id and howler.status should be present in the nested dict
    assert "howler" in item
    assert "id" in item["howler"] or "status" in item["howler"]


def test_search_fl_wildcard_mixed(datastore: HowlerDatastore, login_session):
    """Combining a wildcard pattern with an exact field name must work correctly."""
    session, host = login_session

    resp = get_api_data(
        session,
        f"{host}/api/v1/search/hit/",
        params={"query": "id:*", "rows": 1, "fl": "howler.id,event.*"},
    )

    assert resp["total"] > 0
    item = resp["items"][0]

    # The response must include howler.id ...
    assert "howler" in item
    assert "id" in item["howler"]

    # ... and at least some event sub-fields
    assert "event" in item or any(k.startswith("event.") for k in item), (
        "Expected event fields to be present when fl includes 'event.*'"
    )


def test_search_fl_wildcard_exact_match_fallback(datastore: HowlerDatastore, login_session):
    """A non-wildcard fl value must continue to work as before."""
    session, host = login_session

    resp = get_api_data(
        session,
        f"{host}/api/v1/search/hit/",
        params={"query": "id:*", "rows": 1, "fl": "howler.id"},
    )

    assert resp["total"] > 0
    item = resp["items"][0]
    assert "howler" in item
    assert "id" in item["howler"]
