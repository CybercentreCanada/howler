from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import DataStoreException
from howler.odm.models.case import CaseItemTypes
from howler.odm.models.config import ILMIndexConfig
from howler.services import annotation_deletion_service, hit_service


@pytest.fixture(autouse=True)
def skip_ensure_collection():
    original = ESCollection.IGNORE_ENSURE_COLLECTION
    ESCollection.IGNORE_ENSURE_COLLECTION = True
    yield
    ESCollection.IGNORE_ENSURE_COLLECTION = original


def _make_ilm_collection() -> tuple[ESCollection[Any], MagicMock]:
    datastore = MagicMock()
    datastore._models = {"testcol": None}
    collection: ESCollection[Any] = ESCollection(
        datastore, "testcol", model_class=None, ilm_config=ILMIndexConfig(warm="30d")
    )
    return collection, datastore


def _alias(collection_name: str, *indices: str) -> dict[str, Any]:
    return {index: {"aliases": {collection_name: {"is_write_index": index == indices[0]}}} for index in indices}


@pytest.mark.parametrize(
    ("found", "delete_result", "expected"), [(True, "deleted", True), (False, None, False), (True, "not_found", False)]
)
def test_ilm_delete_targets_the_concrete_index_and_reports_actual_deletion(found, delete_result, expected):
    collection, datastore = _make_ilm_collection()
    concrete_index = f"{collection.name}-000003"
    collection.index_name = concrete_index
    datastore.client.indices.get_alias.return_value = _alias(collection.name, concrete_index)
    datastore.client.mget.return_value = {
        "docs": [
            {
                "_index": concrete_index,
                "_id": "hit-1",
                "found": found,
                "_source": {"value": "record"} if found else None,
                "_seq_no": 7,
                "_primary_term": 2,
            }
        ]
    }
    if delete_result is not None:
        datastore.client.delete.return_value = {"result": delete_result}

    delete_outcome = collection.delete("hit-1")
    assert delete_outcome is expected

    if found:
        assert datastore.client.delete.call_args.kwargs["index"] == concrete_index
    else:
        datastore.client.delete.assert_not_called()


def test_ilm_update_of_a_missing_document_returns_false_without_issuing_a_request():
    collection, datastore = _make_ilm_collection()
    concrete_index = f"{collection.name}-000003"
    collection.index_name = concrete_index
    datastore.client.indices.get_alias.return_value = _alias(collection.name, concrete_index)
    datastore.client.mget.return_value = {
        "docs": [
            {
                "_index": concrete_index,
                "_id": "hit-1",
                "found": False,
                "_source": None,
                "_seq_no": 7,
                "_primary_term": 2,
            }
        ]
    }

    assert collection.update("hit-1", [(collection.UPDATE_SET, "value", "x")]) is False
    datastore.client.update.assert_not_called()


@pytest.mark.parametrize(
    ("deleted_ids", "expected"),
    [(set(), False), ({"hit-success"}, False), ({"hit-failed", "hit-success"}, True)],
)
def test_delete_hits_cleans_annotations_only_for_confirmed_deletions(monkeypatch, deleted_ids, expected):
    datastore = MagicMock()
    datastore.hit.delete.side_effect = lambda hit_id, **_kwargs: hit_id in deleted_ids
    cleanup = MagicMock()
    monkeypatch.setattr(hit_service, "datastore", lambda: datastore)
    monkeypatch.setattr(annotation_deletion_service, "delete_target_annotations", cleanup)

    assert hit_service.delete_hits({"hit-failed", "hit-success"}, refresh="wait_for") is expected

    assert datastore.hit.delete.call_count == 2
    if deleted_ids:
        (target_type, cleaned), kwargs = cleanup.call_args
        assert (target_type, sorted(cleaned)) == ("hit", sorted(deleted_ids))
        assert kwargs == {"refresh": "wait_for", "ds": datastore}
    else:
        cleanup.assert_not_called()


@pytest.mark.parametrize("cleanup_error", [None, RuntimeError("cleanup failed")])
@pytest.mark.parametrize("failing_call", ["delete", "update_by_query"])
def test_delete_hits_cleans_confirmed_deletions_when_a_later_step_fails(monkeypatch, failing_call, cleanup_error):
    datastore = MagicMock()
    if failing_call == "delete":
        datastore.hit.delete.side_effect = [True, RuntimeError("delete failed")]
    else:
        datastore.hit.delete.return_value = True
        datastore.hit.update_by_query.side_effect = RuntimeError("update_by_query failed")
    cleanup = MagicMock(side_effect=cleanup_error)
    monkeypatch.setattr(hit_service, "datastore", lambda: datastore)
    monkeypatch.setattr(annotation_deletion_service, "delete_target_annotations", cleanup)

    with pytest.raises(RuntimeError, match=f"{failing_call} failed"):
        hit_service.delete_hits({"hit-1", "hit-2"})

    (_, cleaned), _ = cleanup.call_args
    assert len(cleaned) == (1 if failing_call == "delete" else 2)


@pytest.mark.parametrize("failing_step", ["case-item", "related-hit"])
def test_retention_attempts_annotation_cleanup_after_reference_cleanup_failure(monkeypatch, failing_step):
    from howler.cronjobs import retention

    datastore = MagicMock()
    case = SimpleNamespace(
        case_id="case-1",
        items=[SimpleNamespace(id="item-1", type=CaseItemTypes.HIT, value="hit-1")],
    )
    datastore.case.stream_search.return_value = [case]
    datastore.case.get.return_value = (case, "version-1")
    if failing_step == "case-item":
        monkeypatch.setattr(retention.case_service, "remove_case_items", MagicMock(side_effect=RuntimeError("case")))
    else:
        datastore.hit.update_by_query.return_value = False

    def delete_page(_ds, page_ids, _predicate, deleted):
        deleted.extend(page_ids)

    monkeypatch.setattr(retention, "_delete_hit_page", delete_page)
    outcome = retention._Outcome()

    retention._process_hit_page(datastore, 1, ["hit-1"], {}, "*:*", set(), outcome)

    assert outcome.deleted == 1
    assert outcome.failed_pages == 1
    datastore.annotation.delete_by_search_object.assert_called_once()


@pytest.mark.parametrize(("missed_delete_raises", "status"), [(False, 204), (True, 500)])
def test_ingest_delete_cleans_annotations_only_for_confirmed_deletions(monkeypatch, missed_delete_raises, status):
    from flask import Flask

    from howler.api.v2 import ingest as ingest_api
    from howler.odm.models.user import User

    app = Flask("test_ingest_delete")
    app.config.update(SECRET_KEY="test-secret", TESTING=True)
    admin = User(
        {
            "uname": "admin",
            "name": "Admin",
            "type": ["admin"],
            "access_control": None,
            "api_quota": 1000,
            "is_active": True,
            "password": "unused",
        }
    )

    hit_collection = MagicMock()
    hit_collection.exists.return_value = True

    calls: list[str] = []

    def delete(record_id, refresh=None):
        # The first delete always succeeds; the second fails or raises, regardless of set ordering.
        calls.append(record_id)
        if len(calls) == 1:
            return True
        if missed_delete_raises:
            raise DataStoreException("delete failed")
        return False

    hit_collection.delete.side_effect = delete
    ds = MagicMock()
    ds.__getitem__.return_value = hit_collection
    resolver = MagicMock(return_value=None)
    cleanup = MagicMock()
    monkeypatch.setattr(ingest_api, "datastore", lambda: ds)
    monkeypatch.setattr(ingest_api.user_service, "resolve_user_access_control", resolver)
    monkeypatch.setattr(annotation_deletion_service, "delete_target_annotations", cleanup)

    with (
        patch("howler.security.login.auth_service") as auth_service,
        patch("howler.security.login.audit"),
        patch("howler.security.login.QUOTA_TRACKER.begin", return_value=True),
        patch("howler.api.QUOTA_TRACKER.end"),
    ):
        auth_service.bearer_auth.return_value = (admin, ["R", "W"])
        with app.test_request_context(
            method="DELETE",
            json=["hit-deleted", "hit-missed"],
            headers={"Authorization": "Bearer test-token"},
        ):
            response = ingest_api.delete(indexes="hit", user=admin)

    assert response.status_code == status
    resolver.assert_called_once_with(admin)
    cleanup.assert_called_once_with("hit", calls[:1], refresh=None, ds=ds)
