"""Field-safety checks for user-index searches, covering comma strings, JSON lists, wildcards, and defaults."""

from types import SimpleNamespace
from unittest.mock import patch

import elasticsearch
import pytest

from howler.api.search_utils import issue_scroll_token
from howler.datastore.exceptions import SearchException, SearchRetryException
from howler.models.annotation import Annotation
from howler.models.case import Case
from howler.models.hit import Hit
from howler.models.registry import model_registry
from howler.models.user import User
from howler.services import user_service
from howler.services.search_service import (
    USER_STORED_FIELDS,
    SensitiveUserFieldsException,
    apply_search_policy,
    facet,
    prepare_search_policy,
    scroll_search,
    search,
    user_fields_allowed,
)


class _Caller(dict):
    """A dict-backed caller that also exposes model-like attributes."""

    def __getattr__(self, name):
        return self[name]


def _stored_field(_name: str):
    return SimpleNamespace(metadata=SimpleNamespace(kind="Keyword", store=True))


def _caller(access_control: str | None = None, classification: str | None = None) -> _Caller:
    return _Caller(uname="alice", type=["user"], access_control=access_control, classification=classification)


def _collection(model):
    return SimpleNamespace(
        model_class=model,
        stored_fields={
            name: field
            for name, field in model_registry.flat_fields(model).items()
            if field.metadata is not None and field.metadata.store
        },
    )


@pytest.mark.parametrize(
    ("indexes", "fl"),
    [
        ("user", "password"),
        ("user", "apikeys"),
        ("user", "*"),
        ("user", ["*"]),
        ("user", ["pass*"]),
        ("user", ["apik*"]),
        ("user", ["*word"]),
        ("user", "uname,pass*"),
        ("user", ["uname", "password"]),
        ("user", ["password.hash"]),
        ("user", ["apikeys.name.password"]),
        ("user", "access_control"),
        ("user", ["uname", "api_quota"]),
        ("user", "dashboard.config"),
        ("user", "dashboard.unknown"),
        ("user", "unknown_field"),
        ("user", "name.internal"),
        ("user", "__access_lvl__"),
        ("user", {"password": 1}),
        ("user", {"password"}),
        ("user", 5),
        ("user", [["password"]]),
        ("user", [5]),
        ("hit,user", ["*"]),
        ("hit, user", ["apikeys"]),
        ("hit,user", ["uname", "access_control"]),
    ],
)
def test_user_index_rejects_credential_wildcard_or_non_stored_fields(indexes, fl):
    assert user_fields_allowed(indexes, fl) is False


@pytest.mark.parametrize(
    ("indexes", "fl"),
    [
        ("user", None),
        ("user", ""),
        ("user", []),
        ("user", "uname,email"),
        ("user", ["uname", "groups"]),
        ("hit", ["*"]),
        ("hit,event", ["password"]),
    ],
)
def test_safe_or_non_user_requests_are_allowed(indexes, fl):
    assert user_fields_allowed(indexes, fl) is True


def test_mixed_index_guard_rejects_fields_from_other_indexes():
    assert user_fields_allowed("hit,user", ["howler.id", "uname"]) is False


def test_user_field_allowlist_rejects_unstored_compound_fields():
    assert user_fields_allowed("user", "uname") is True
    assert user_fields_allowed("user", "dashboard") is False
    assert user_fields_allowed("user", "dashboard.unknown") is False


def test_public_synthetic_document_id_is_allowed_for_user_search():
    assert user_fields_allowed("user", "id") is True


def test_mixed_index_search_only_returns_stored_user_fields_from_user_documents():
    hit_collection = SimpleNamespace(
        model_class=None,
        stored_fields={"howler.id": _stored_field("howler.id")},
    )
    user_collection = _collection(User)
    collections = {"hit": hit_collection, "user": user_collection}

    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.get_collection",
            side_effect=lambda index, user: lambda: collections[index],
        ),
    ):
        storage = mock_datastore.return_value
        client = storage.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 2},
                "hits": [
                    {
                        "_index": "howler-user_hot",
                        "_source": {"uname": "alice", "howler": {"id": "unexpected-user-data"}},
                    },
                    {"_index": "howler-hit_hot", "_source": {"howler": {"id": "hit-1"}}},
                ],
            }
        }

        result = search(["hit", "user"], query="*:*", fl=["howler.id", "uname"], user=_caller())

    assert result["items"] == [
        {"__index": "user", "uname": "alice"},
        {"__index": "hit", "howler": {"id": "hit-1"}},
    ]


def test_mixed_index_facet_rejects_fields_without_a_user_allowlist_entry():
    with patch("howler.services.search_service.datastore") as mock_datastore:
        with pytest.raises(SensitiveUserFieldsException):
            facet(["hit", "user"], ["howler.id"], user=_caller())

    mock_datastore.assert_not_called()


def test_stored_user_fields_exclude_credentials_and_non_stored_fields():
    assert {"uname", "email", "groups"} <= USER_STORED_FIELDS
    assert not {"password", "apikeys", "access_control", "api_quota"} & USER_STORED_FIELDS


@pytest.mark.parametrize("fl", [["password"], ["apikeys.token.password"], ["access_control"], ["dashboard.config"]])
def test_search_rejects_non_stored_user_fields_before_querying(fl):
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"user": lambda: _collection(User)}),
    ):
        with pytest.raises(SearchException, match="not stored"):
            search("user", query="uname:*", fl=fl)

    mock_datastore.assert_not_called()


def test_user_search_cannot_bypass_stored_field_filtering():
    with patch("howler.services.search_service.datastore") as mock_datastore:
        with pytest.raises(SensitiveUserFieldsException, match="user indexes"):
            search("user", query="uname:*", include_unstored_fields=True)

    mock_datastore.assert_not_called()


@pytest.mark.parametrize("fl", [None, "", []])
def test_user_search_without_fields_returns_only_stored_fields(fl):
    collection = _collection(User)
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"user": lambda: collection}),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 0}, "hits": []}}

        search("user", query="uname:*", fl=fl)

    source = client.search.call_args.kwargs["_source"]
    assert set(source) == USER_STORED_FIELDS
    assert not {"password", "apikeys", "access_control", "api_quota"} & set(source)


def test_user_search_returns_public_synthetic_document_id_when_requested():
    collection = _collection(User)
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.get_collection", return_value=lambda: collection),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 1},
                "hits": [{"_index": "howler-user_hot", "_id": "user-1", "_source": {}}],
            }
        }

        result = search("user", query="uname:alice", fl="id", user=_caller())

    assert client.search.call_args.kwargs["_source"] == []
    assert result["items"] == [{"__index": "user", "id": "user-1"}]


@pytest.mark.parametrize("fl", ["*", "pass*"])
def test_projected_user_wildcards_cannot_return_credentials(fl):
    collection = _collection(User)
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.get_collection", return_value=lambda: collection),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 1},
                "hits": [
                    {
                        "_index": "howler-user_hot",
                        "_id": "user-1",
                        "_source": {"uname": "alice", "password": "secret", "apikeys": {"k": "secret"}},
                    }
                ],
            }
        }

        result = search("user", query="uname:alice", fl=fl, user=_caller())

    assert "password" not in result["items"][0]
    assert "apikeys" not in result["items"][0]
    assert set(client.search.call_args.kwargs["_source"]) <= USER_STORED_FIELDS


def test_search_projects_non_user_defaults_to_stored_fields():
    collection = SimpleNamespace(model_class=None, stored_fields={"name": _stored_field("name")})
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"hit": lambda: collection}),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 1},
                "hits": [
                    {
                        "_index": "howler-hit_hot",
                        "_source": {"name": "stored", "howler": {"data": "not-stored"}},
                    }
                ],
            }
        }

        result = search("hit", query="id:*")

    assert client.search.call_args.kwargs["_source"] == ["name"]
    assert result["items"] == [{"name": "stored", "__index": "hit"}]


def test_search_can_include_unstored_fields_for_internal_callers():
    collection = _collection(Hit)
    assert "howler.data" not in collection.stored_fields

    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"hit": lambda: collection}),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 1},
                "hits": [
                    {
                        "_index": "howler-hit_hot",
                        "_source": {"howler": {"id": "hit-1", "data": "template value"}},
                    }
                ],
            }
        }

        result = search("hit", query="howler.id:hit-1", include_unstored_fields=True)

    assert "_source" not in client.search.call_args.kwargs
    assert result["items"] == [{"howler": {"id": "hit-1", "data": "template value"}, "__index": "hit"}]


def test_projected_search_uses_each_index_schema_for_mixed_fields():
    hit_collection = SimpleNamespace(
        model_class=None,
        stored_fields={
            "shared": _stored_field("shared"),
            "hit_only": _stored_field("hit_only"),
        },
    )
    event_collection = SimpleNamespace(
        model_class=None,
        stored_fields={
            "shared": _stored_field("shared"),
            "event_only": _stored_field("event_only"),
        },
    )
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.INDEX_MAP",
            {"hit": lambda: hit_collection, "event": lambda: event_collection},
        ),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 2},
                "hits": [
                    {
                        "_index": "howler-hit_hot",
                        "_source": {"shared": "hit", "hit_only": "hit-value", "event_only": "filtered"},
                    },
                    {
                        "_index": "howler-event_hot",
                        "_source": {"shared": "event", "hit_only": "filtered", "event_only": "event-value"},
                    },
                ],
            }
        }

        result = search(
            "hit,event",
            query="*:*",
            fl="shared,hit_only,event_only",
        )

    assert client.search.call_args.kwargs["_source"] == ["shared", "hit_only", "event_only"]
    assert result["items"] == [
        {"shared": "hit", "hit_only": "hit-value", "__index": "hit"},
        {"shared": "event", "event_only": "event-value", "__index": "event"},
    ]


def test_mixed_projection_uses_elasticsearch_index_not_source_metadata():
    collection = SimpleNamespace(model_class=None, stored_fields={"shared": _stored_field("shared")})
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.INDEX_MAP",
            {"hit": lambda: collection, "event": lambda: collection},
        ),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 2},
                "hits": [
                    {"_index": "howler-event_hot", "_source": {"__index": "hit", "shared": "event-value"}},
                    {"_source": {"__index": "hit", "shared": "untrusted-index"}},
                ],
            }
        }

        result = search("hit,event", query="*:*", fl="shared")

    assert result["items"] == [{"shared": "event-value", "__index": "event"}, {}]


def test_mixed_index_search_without_fields_selects_stored_defaults_per_index():
    hit_collection = SimpleNamespace(model_class=None, stored_fields={"howler.id": _stored_field("howler.id")})
    user_collection = _collection(User)
    collections = {"hit": hit_collection, "user": user_collection}

    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.get_collection",
            side_effect=lambda index, user: lambda: collections[index],
        ),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 0}, "hits": []}}

        search("hit,user", query="id:*", user=_caller())

    assert set(client.search.call_args.kwargs["_source"]) == USER_STORED_FIELDS | {"howler.id"}


def test_scroll_search_delegates_projection_without_resolving_collections():
    params = {"deep_paging_id": "*", "fl": "uname", "rows": 10}

    with (
        patch("howler.services.search_service.get_collection") as mock_get_collection,
        patch("howler.services.search_service.search") as mock_search,
    ):
        mock_search.return_value = {
            "items": [{"__index": "user", "uname": "alice"}],
            "next_deep_paging_id": "raw-scroll-id",
            "offset": 0,
            "rows": 1,
            "total": 1,
        }

        result = scroll_search("user", "uname:*", _caller(), params, "1m")

    mock_get_collection.assert_not_called()
    assert mock_search.call_args.kwargs["include_id"] is False
    assert "resolved_collections" not in mock_search.call_args.kwargs
    assert result["items"] == [{"__index": "user", "uname": "alice"}]
    assert params == {"deep_paging_id": "*", "fl": "uname", "rows": 10}


@pytest.mark.parametrize(
    ("error", "expected_exception"),
    [
        (elasticsearch.exceptions.ConnectionError("raw-scroll-id"), SearchRetryException),
        (elasticsearch.exceptions.ConnectionTimeout("raw-scroll-id"), SearchRetryException),
        (elasticsearch.exceptions.TransportError("raw-scroll-id"), SearchException),
        (RuntimeError("raw-scroll-id"), SearchException),
    ],
)
def test_scroll_continuation_errors_do_not_expose_raw_id(error, expected_exception):
    caller = _caller()
    token = issue_scroll_token(caller, "hit", "raw-scroll-id", "id:*")
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.get_collection", return_value=lambda: _collection(Hit)),
    ):
        client = mock_datastore.return_value.ds.client
        client.scroll.side_effect = error
        with pytest.raises(expected_exception, match="scroll context could not be continued") as raised:
            scroll_search("hit", "id:*", caller, {"deep_paging_id": token}, None)

    client.scroll.assert_called_once_with(scroll_id="raw-scroll-id", scroll="5m")
    assert "raw-scroll-id" not in str(raised.value)
    assert raised.value.__cause__ is error


@pytest.mark.parametrize("deep_paging_id", [None, "*"])
def test_non_continuation_search_errors_keep_backend_details(deep_paging_id):
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"hit": lambda: _collection(Hit)}),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.side_effect = elasticsearch.exceptions.TransportError("backend details")
        with pytest.raises(SearchException, match="backend details"):
            search("hit", "id:*", deep_paging_id=deep_paging_id)


@pytest.mark.parametrize("continuation", [False, True])
@pytest.mark.parametrize(
    ("fl", "expected_labels"),
    [
        ("labels.team", {"team": "blue"}),
        ("labels.*", {"team": "blue", "department": "ops", "team.name": "literal"}),
        ("labels.t*", {"team": "blue", "team.name": "literal"}),
        ("*.team", {"team": "blue"}),
        ("*team", {"team": "blue"}),
        ("labels.team.name", {"team.name": "literal"}),
        ("labels.missing*", None),
    ],
)
def test_mixed_user_mapping_selection_uses_common_policy(fl, expected_labels, continuation):
    collections = {"hit": _collection(Hit), "user": _collection(User)}
    caller = _caller()
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.get_collection",
            side_effect=lambda index, _user: lambda: collections[index],
        ) as mock_get_collection,
    ):
        client = mock_datastore.return_value.ds.client
        response = {
            "_scroll_id": "next-scroll",
            "hits": {
                "total": {"value": 2},
                "hits": [
                    {
                        "_index": "howler-hit_hot",
                        "_source": {"labels": {"team": "blue", "department": "ops", "team.name": "literal"}},
                    },
                    {
                        "_index": "howler-user_hot",
                        "_source": {"labels": {"team": "must not leak"}, "password": "must not leak"},
                    },
                ],
            },
        }
        client.search.return_value = response
        client.scroll.return_value = response
        if continuation:
            token = issue_scroll_token(caller, "hit,user", "original-scroll", "id:*")
            result = scroll_search("hit,user", "id:*", caller, {"deep_paging_id": token, "fl": fl, "rows": 2}, None)
            client.scroll.assert_called_once_with(scroll_id="original-scroll", scroll="5m")
        else:
            result = search("hit,user", query="id:*", fl=fl, rows=2, user=caller)

    expected_hit = {"__index": "hit"}
    if expected_labels is not None:
        expected_hit["labels"] = expected_labels
    assert result["items"] == [expected_hit, {"__index": "user"}]
    assert mock_get_collection.call_count == 2


@pytest.mark.parametrize("fields", [["password"], ["apikeys"], ["access_control"], ["pass*"]])
def test_facet_on_credential_or_non_stored_user_fields_is_rejected(fields):
    with patch("howler.services.search_service.datastore") as mock_datastore:
        with pytest.raises(SensitiveUserFieldsException):
            facet("user", fields)

    mock_datastore.assert_not_called()


@pytest.mark.parametrize(
    "indexes",
    ["howler-user", "howler-user_hot", "*", "_all", "*user*", "howler-*", "hit,howler-user", ""],
)
@pytest.mark.parametrize("fl", [None, ["password"], ["uname"]])
def test_physical_alias_and_wildcard_indexes_are_refused_before_querying(indexes, fl):
    with patch("howler.services.search_service.datastore") as mock_datastore:
        with pytest.raises(SearchException):
            search(indexes, query="uname:*", fl=fl, user=_caller())

    mock_datastore.assert_not_called()


def test_leading_space_index_still_applies_the_access_control_filter():
    """An index segment with stray whitespace must not disable the access-control filter."""
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.get_collection",
            return_value=lambda: _collection(Hit),
        ),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 0}, "hits": []}}

        user = _caller(access_control="group:analysts")
        search(" hit", query="id:*", rows=1, user=user)

    filters = client.search.call_args.kwargs["query"]["bool"]["filter"]
    assert {"query_string": {"query": user_service.resolve_user_access_control(user)}} in filters


def _annotation_collection():
    return SimpleNamespace(
        model_class=None,
        stored_fields={
            "annotation_id": _stored_field("annotation_id"),
            "snapshot": _stored_field("snapshot"),
            "source": _stored_field("source"),
            "log": _stored_field("log"),
        },
    )


def _annotation_hit(log=None):
    return {
        "_index": "howler-annotation_hot",
        "_source": {
            "annotation_id": "ann-1",
            "snapshot": {"original_state": '{"a": 1}', "original_version": "v1", "current": "x"},
            "source": {"details": '{"b": 2}', "kind": "comment"},
            "log": [{"message": "hi"}] if log is None else log,
        },
    }


def test_annotation_search_hides_detail_fields_by_default_and_decodes_stored_json():
    collection = _annotation_collection()
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"annotation": lambda: collection}),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 1}, "hits": [_annotation_hit()]}}

        result = search("annotation", query="id:*")

    assert "log" not in client.search.call_args.kwargs["_source"]
    assert result["items"] == [
        {
            "annotation_id": "ann-1",
            "snapshot": {"current": "x"},
            "source": {"details": {"b": 2}, "kind": "comment"},
            "__index": "annotation",
        }
    ]


def test_annotation_search_fetches_log_whole_when_requested_and_keeps_empty_list():
    collection = _annotation_collection()
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"annotation": lambda: collection}),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 1}, "hits": [_annotation_hit(log=[])]}}

        result = search("annotation", query="id:*", fl="log")

    assert client.search.call_args.kwargs["_source"] == ["log"]
    assert result["items"] == [{"log": [], "__index": "annotation"}]


def test_annotation_search_include_all_source_drops_detail_fields_and_decodes_the_rest():
    collection = _annotation_collection()
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.INDEX_MAP", {"annotation": lambda: collection}),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 1}, "hits": [_annotation_hit()]}}

        result = search("annotation", query="id:*", include_unstored_fields=True)

    assert "_source" not in client.search.call_args.kwargs
    assert result["items"] == [
        {
            "annotation_id": "ann-1",
            "snapshot": {"current": "x"},
            "source": {"details": {"b": 2}, "kind": "comment"},
            "__index": "annotation",
        }
    ]


def test_mixed_hit_and_annotation_search_only_applies_policy_to_annotations():
    hit_collection = SimpleNamespace(
        model_class=None,
        stored_fields={"name": _stored_field("name")},
    )
    annotation_collection = _annotation_collection()
    hit_record = {"_index": "howler-hit_hot", "_source": {"name": "h"}}
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.INDEX_MAP",
            {"hit": lambda: hit_collection, "annotation": lambda: annotation_collection},
        ),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {"total": {"value": 2}, "hits": [hit_record, _annotation_hit()]},
        }

        result = search("hit,annotation", query="id:*")

    assert client.search.call_args.kwargs["_source"] == ["name", "annotation_id", "snapshot", "source"]
    assert result["items"] == [
        {"name": "h", "__index": "hit"},
        {
            "annotation_id": "ann-1",
            "snapshot": {"current": "x"},
            "source": {"details": {"b": 2}, "kind": "comment"},
            "__index": "annotation",
        },
    ]


@pytest.mark.parametrize(
    ("fl", "requested"),
    [(None, False), ("", False), ([], False), ("  ", False), ("log", True), (["snapshot.original_state"], True)],
)
def test_apply_search_policy_hides_only_when_fl_is_not_requested(fl, requested):
    item = {
        "snapshot": {"original_state": '{"a": 1}', "original_version": "v1", "current": "x"},
        "log": [],
        "source": {"details": '{"b": 2}'},
    }

    apply_search_policy([item], "annotation", fl)

    if requested:
        assert item["log"] == []
    else:
        assert "log" not in item
    assert ("original_state" in item["snapshot"]) is requested
    assert ("original_version" in item["snapshot"]) is requested


def test_apply_search_policy_tolerates_missing_or_null_blocks_and_ignores_unknown_indexes():
    items = [{"snapshot": None}, {"source": None}, {"log": ["x"]}]
    before = [dict(item) for item in items]

    apply_search_policy(items, "annotation", None)
    apply_search_policy([{"name": "a", "log": 1}], "hit", None)

    assert items[0] == {"snapshot": None}
    assert items[1] == {"source": None}
    assert items[2] == {}
    assert before[2] == {"log": ["x"]}


def _case_hit():
    return {
        "_index": "howler-case_hot",
        "_source": {
            "title": "Example",
            "items": [
                {"id": "item-u", "name": "public", "classification": "UNRESTRICTED"},
                {"id": "item-r", "name": "secret", "classification": "RESTRICTED"},
                {"id": "item-n", "name": "unclassified"},
            ],
        },
    }


@pytest.mark.parametrize("fl", ["items.name", "items.n*"])
def test_case_search_fetches_items_classification_filters_and_strips_it(fl):
    caller = _caller(classification="UNRESTRICTED")
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.get_collection", return_value=lambda: _collection(Case)),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 1}, "hits": [_case_hit()]}}

        result = search("case", query="id:*", fl=fl, user=caller)

    assert client.search.call_args.kwargs["_source"] == ["items.name", "items.classification"]
    assert result["items"] == [
        {"items": [{"name": "public"}, {"name": "unclassified"}], "__index": "case"},
    ]


def test_case_search_with_items_wildcard_filters_and_keeps_classification():
    caller = _caller(classification="UNRESTRICTED")
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.get_collection", return_value=lambda: _collection(Case)),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {"hits": {"total": {"value": 1}, "hits": [_case_hit()]}}

        result = search("case", query="id:*", fl="items.*", user=caller)

    assert "items.classification" in client.search.call_args.kwargs["_source"]
    assert result["items"] == [
        {
            "items": [
                {"id": "item-u", "name": "public", "classification": "UNRESTRICTED"},
                {"id": "item-n", "name": "unclassified"},
            ],
            "__index": "case",
        }
    ]


def test_case_search_without_item_fields_does_not_fetch_items_classification():
    caller = _caller(classification="UNRESTRICTED")
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.get_collection", return_value=lambda: _collection(Case)),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {"total": {"value": 1}, "hits": [{"_index": "howler-case_hot", "_source": {"title": "Example"}}]}
        }

        result = search("case", query="id:*", fl="title", user=caller)

    assert client.search.call_args.kwargs["_source"] == ["title"]
    assert result["items"] == [{"title": "Example", "__index": "case"}]


@pytest.mark.parametrize("continuation", [False, True])
def test_case_scroll_filters_items_and_strips_classification(continuation):
    caller = _caller(classification="UNRESTRICTED")
    response = {"_scroll_id": "next-scroll", "hits": {"total": {"value": 1}, "hits": [_case_hit()]}}
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch("howler.services.search_service.get_collection", return_value=lambda: _collection(Case)),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = response
        client.scroll.return_value = response
        deep_paging_id = issue_scroll_token(caller, "case", "orig-scroll", "id:*") if continuation else "*"

        result = scroll_search(
            "case", "id:*", caller, {"deep_paging_id": deep_paging_id, "fl": "items.name", "rows": 1}, None
        )

    if not continuation:
        assert client.search.call_args.kwargs["_source"] == ["items.name", "items.classification"]
    else:
        client.scroll.assert_called_once_with(scroll_id="orig-scroll", scroll="5m")
    assert result["items"] == [
        {"items": [{"name": "public"}, {"name": "unclassified"}], "__index": "case"},
    ]


def test_mixed_hit_annotation_and_case_search_applies_each_policy_to_its_own_index():
    collections = {
        "hit": SimpleNamespace(model_class=None, stored_fields={"howler.id": _stored_field("howler.id")}),
        "annotation": _collection(Annotation),
        "case": _collection(Case),
    }
    caller = _caller(classification="UNRESTRICTED")
    with (
        patch("howler.services.search_service.datastore") as mock_datastore,
        patch(
            "howler.services.search_service.get_collection",
            side_effect=lambda index, _user: lambda: collections[index],
        ),
    ):
        client = mock_datastore.return_value.ds.client
        client.search.return_value = {
            "hits": {
                "total": {"value": 3},
                "hits": [
                    {"_index": "howler-hit_hot", "_source": {"howler": {"id": "hit-1"}}},
                    _annotation_hit(),
                    _case_hit(),
                ],
            }
        }

        result = search(
            "hit,annotation,case", query="id:*", fl="howler.id,snapshot.original_state,items.name", user=caller
        )

    assert client.search.call_args.kwargs["_source"] == [
        "howler.id",
        "snapshot.original_state",
        "items.name",
        "items.classification",
    ]
    assert result["items"] == [
        {"howler": {"id": "hit-1"}, "__index": "hit"},
        {"snapshot": {"original_state": {"a": 1}}, "__index": "annotation"},
        {"items": [{"name": "public"}, {"name": "unclassified"}], "__index": "case"},
    ]


@pytest.mark.parametrize(
    ("index", "fl", "user_classification", "expected_fl", "expected_drop"),
    [
        ("case", None, "UNRESTRICTED", None, []),
        ("case", "", "UNRESTRICTED", "", []),
        ("case", "title", "UNRESTRICTED", "title", []),
        ("case", "items", "UNRESTRICTED", "items", []),
        ("case", "items.*", "UNRESTRICTED", "items.*", []),
        ("case", "*", "UNRESTRICTED", "*", []),
        ("case", "items.name,items.classification", "UNRESTRICTED", "items.name,items.classification", []),
        ("case", "items.name", "UNRESTRICTED", "items.name,items.classification", ["items.classification"]),
        ("case", "items.n*", "UNRESTRICTED", "items.n*,items.classification", ["items.classification"]),
        ("case", "*name", "UNRESTRICTED", "*name,items.classification", ["items.classification"]),
        ("case", ["items.name"], "UNRESTRICTED", ["items.name", "items.classification"], ["items.classification"]),
        ("case", "items.name", None, "items.name", []),
        ("hit", "items.name", "UNRESTRICTED", "items.name", []),
    ],
)
def test_prepare_search_policy_handles_case_field_selection(index, fl, user_classification, expected_fl, expected_drop):
    params = {} if fl is None else {"fl": fl}
    policy = prepare_search_policy(index, params, _collection(Case), user_classification)

    assert params.get("fl") == expected_fl
    assert policy.drop_fields == tuple(expected_drop)


def test_apply_search_policy_case_drops_nested_classification_and_tolerates_missing_items():
    items = [
        {"items": [{"name": "pub", "classification": "UNRESTRICTED"}, {"name": "sec", "classification": "RESTRICTED"}]},
        {"items": []},
        {"title": "no items"},
    ]

    apply_search_policy(items, "case", "items.name", "UNRESTRICTED", drop_fields=["items.classification"])

    assert items == [{"items": [{"name": "pub"}]}, {"items": []}, {"title": "no items"}]


def test_admin_only_search_helpers_use_user_roles():
    from howler.helper.search import get_collection, get_default_sort

    def admin_collection():
        return "admin-index"

    admin_user = User.model_validate({"uname": "admin", "name": "Admin", "password": "hash", "type": ["admin"]})
    admin_mapping = {"type": ["admin"]}

    with (
        patch("howler.helper.search.INDEX_MAP", {}),
        patch("howler.helper.search.ADMIN_INDEX_MAP", {"restricted": admin_collection}),
        patch("howler.helper.search.ADMIN_INDEX_ORDER_MAP", {"restricted": "created desc"}),
    ):
        for user in (admin_user, admin_mapping):
            assert get_collection("restricted", user) is admin_collection
            assert get_default_sort("restricted", user) == "created desc"

        assert get_collection("restricted", {"type": ["user"]}) is None
        assert get_default_sort("restricted", {"type": ["user"]}) is None
