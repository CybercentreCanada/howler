import json
import struct
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests
from flask import Flask
from websocket import ABNF, create_connection

from howler.api.v2.annotation import annotation_api
from howler.common import loader
from howler.config import CLASSIFICATION
from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import VersionConflictException
from howler.odm.models.annotation import AnnotationVerdict
from howler.odm.models.config import ILMIndexConfig
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.odm.random_data import create_annotations
from howler.security.socket import _reader_lookup
from howler.services import (
    annotation_queue_service,
    annotation_service,
    auth_service,
    comms_service,
    config_service,
    user_service,
)
from howler.services.auth_service import create_token
from howler.utils.dispatch_context import dispatch_cache_scope
from howler.utils.uid import get_random_id


def _create_target(datastore_connection, message: str = "a😀bc") -> Hit:
    hit_id = get_random_id()
    hit = Hit({"howler": {"id": hit_id, "analytic": "Test analytic", "hash": "a"}, "message": message})
    datastore_connection.hit.save(hit_id, hit, refresh="wait_for")
    return hit


def _create_event_target(datastore_connection) -> str:
    event_id = get_random_id()
    event = Event({"howler": {"id": event_id, "hash": "a"}})
    datastore_connection.event.save(event_id, event, refresh="wait_for")
    return event_id


@pytest.fixture
def annotation_target(datastore_connection):
    hit_id = _create_target(datastore_connection).howler.id
    try:
        yield hit_id
    finally:
        datastore_connection.hit.delete(hit_id)


@pytest.fixture
def annotation_reader(datastore_connection):
    username = f"annotation-reader-{get_random_id()}"
    user_data = User(
        {"uname": username, "name": "Annotation reader", "type": ["user"], "password": "unused"}
    ).as_primitives()
    user_service.add_access_control(user_data)
    datastore_connection.user.save(username, user_data)
    try:
        token = create_token(username, ["R", "W"])
        with requests.Session() as session:
            session.headers["Authorization"] = f"Bearer {username}:{token}"
            yield session
    finally:
        datastore_connection.user.delete(username)


def _whole_hit_note(hit_id, **fields):
    return {"link": f"$hit:{hit_id}", "rationale": "A note", "source": {"method": "analyst"}, **fields}


def test_bulk_create_rejects_every_item_when_one_item_is_invalid(
    datastore_connection, login_session, annotation_target
):
    session, host = login_session
    response = session.post(
        f"{host}/api/v2/annotation",
        params={"refresh": "wait_for"},
        json=[
            _whole_hit_note(annotation_target),
            _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:missing.field"),
        ],
    )

    assert response.status_code == 400, response.text
    body = response.json()
    assert set(body["api_response"]["errors"]) == {"1"}
    assert "link.field" in body["api_response"]["errors"]["1"]
    assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == 0


def test_bulk_create_writes_once_and_emits_one_event_per_annotation(
    datastore_connection, annotation_target, monkeypatch
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    bulk = Mock(wraps=datastore_connection.annotation.bulk)
    target_multiget = Mock(wraps=datastore_connection.hit.multiget)
    enqueue = Mock()
    emit = Mock()
    monkeypatch.setattr(datastore_connection.annotation, "bulk", bulk)
    monkeypatch.setattr(datastore_connection.hit, "multiget", target_multiget)
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", enqueue)
    monkeypatch.setattr(comms_service, "emit", emit)
    annotation_ids = []

    try:
        response = client.post(
            "/api/v2/annotation",
            json=[_whole_hit_note(annotation_target), _whole_hit_note(annotation_target, context="Second")],
            headers={"Authorization": "Basic mocked"},
        )
        assert response.status_code == 201, response.json
        annotations = response.json["api_response"]
        annotation_ids = [annotation["annotation_id"] for annotation in annotations]

        assert len(annotations) == 2
        assert bulk.call_count == 1
        target_batches = [call.args[0] for call in target_multiget.call_args_list]
        assert target_batches
        assert all(len(batch) <= 200 for batch in target_batches)
        assert {target_id for batch in target_batches for target_id in batch} == {annotation_target}
        enqueue.assert_called_once_with([{"type": "hit", "id": annotation_target}])
        assert [event.args[1]["action"] for event in emit.call_args_list] == ["created", "created"]
        assert {event.args[1]["annotation"]["annotation_id"] for event in emit.call_args_list} == set(annotation_ids)
        assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == 2
    finally:
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)


@pytest.mark.parametrize("raise_after_partial_write", [False, True])
def test_bulk_create_removes_partial_writes_when_bulk_fails(
    datastore_connection, monkeypatch, raise_after_partial_write
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    target_id = _create_target(datastore_connection).howler.id
    real_bulk = datastore_connection.annotation.bulk
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)

    def partial_bulk(plan, refresh=None):
        partial_plan = datastore_connection.annotation.get_bulk_plan()
        partial_plan.operations = plan.operations[:2]
        assert real_bulk(partial_plan, refresh=refresh)
        plan.written_ids = partial_plan.written_ids
        if raise_after_partial_write:
            raise RuntimeError("bulk write failed after a partial success")
        return False

    monkeypatch.setattr(datastore_connection.annotation, "bulk", partial_bulk)
    try:
        response = client.post(
            "/api/v2/annotation",
            json=[_whole_hit_note(target_id), _whole_hit_note(target_id, context="Second")],
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 500
        assert datastore_connection.annotation.search(f"link.id:{target_id}", rows=0)["total"] == 0
        emit.assert_not_called()
    finally:
        datastore_connection.annotation.delete_by_query(f"link.id:{target_id}", refresh="wait_for")
        if datastore_connection.hit.exists(target_id):
            datastore_connection.hit.delete(target_id)


def test_bulk_create_removes_writes_when_version_multiget_fails(datastore_connection, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    target_id = _create_target(datastore_connection).howler.id
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    monkeypatch.setattr(
        datastore_connection.annotation,
        "multiget",
        Mock(side_effect=RuntimeError("version multiget failed")),
    )

    try:
        response = client.post(
            "/api/v2/annotation",
            json=[_whole_hit_note(target_id), _whole_hit_note(target_id, context="Second")],
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 500
        assert datastore_connection.annotation.search(f"link.id:{target_id}", rows=0)["total"] == 0
        emit.assert_not_called()
    finally:
        datastore_connection.annotation.delete_by_query(f"link.id:{target_id}", refresh="wait_for")
        if datastore_connection.hit.exists(target_id):
            datastore_connection.hit.delete(target_id)


def test_bulk_create_removes_writes_when_final_target_multiget_fails(datastore_connection, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    target_id = _create_target(datastore_connection).howler.id
    real_multiget = datastore_connection.hit.multiget
    emit = Mock()
    calls = 0
    monkeypatch.setattr(comms_service, "emit", emit)

    def fail_final_multiget(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("final target multiget failed")
        return real_multiget(*args, **kwargs)

    monkeypatch.setattr(datastore_connection.hit, "multiget", fail_final_multiget)
    try:
        response = client.post(
            "/api/v2/annotation",
            json=[_whole_hit_note(target_id), _whole_hit_note(target_id, context="Second")],
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 500
        assert calls == 2
        assert datastore_connection.annotation.search(f"link.id:{target_id}", rows=0)["total"] == 0
        emit.assert_not_called()
    finally:
        datastore_connection.annotation.delete_by_query(f"link.id:{target_id}", refresh="wait_for")
        if datastore_connection.hit.exists(target_id):
            datastore_connection.hit.delete(target_id)


def test_bulk_create_returns_indexed_errors_when_a_target_disappears(datastore_connection, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    target_id = _create_target(datastore_connection).howler.id
    real_bulk = datastore_connection.annotation.bulk
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)

    def delete_target_after_write(plan, refresh=None):
        succeeded = real_bulk(plan, refresh=refresh)
        datastore_connection.hit.delete(target_id, refresh="wait_for")
        return succeeded

    monkeypatch.setattr(datastore_connection.annotation, "bulk", delete_target_after_write)
    try:
        response = client.post(
            "/api/v2/annotation",
            json=[_whole_hit_note(target_id), _whole_hit_note(target_id, context="Second")],
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 400
        assert set(response.json["api_response"]["errors"]) == {"0", "1"}
        assert all("target does not exist" in error for error in response.json["api_response"]["errors"].values())
        assert datastore_connection.annotation.search(f"link.id:{target_id}", rows=0)["total"] == 0
        emit.assert_not_called()
    finally:
        datastore_connection.annotation.delete_by_query(f"link.id:{target_id}", refresh="wait_for")
        if datastore_connection.hit.exists(target_id):
            datastore_connection.hit.delete(target_id)


def test_bulk_create_marks_annotations_stale_when_a_target_changes_during_the_write(datastore_connection, monkeypatch):
    changed_id, unchanged_id = (_create_target(datastore_connection).howler.id for _ in range(2))
    real_bulk = datastore_connection.annotation.bulk
    emitted = []
    source = {"method": "analyst"}

    def change_target_after_write(plan, refresh=None):
        succeeded = real_bulk(plan, refresh=refresh)
        target = datastore_connection.hit.get(changed_id)
        target.message = "changed while the annotations were being written"
        datastore_connection.hit.save(changed_id, target, refresh="wait_for")
        return succeeded

    monkeypatch.setattr(datastore_connection.annotation, "bulk", change_target_after_write)
    monkeypatch.setattr(annotation_service.comms_service, "emit", lambda event, payload: emitted.append(payload))
    created = []

    try:
        created, errors = annotation_service.create_annotations(
            [
                {
                    "link": f"$hit:{changed_id}:message",
                    "rationale": "Target changes during the write",
                    "source": source,
                },
                {"link": f"$hit:{unchanged_id}:message", "rationale": "Target does not change", "source": source},
            ],
            user=datastore_connection.user.get("admin"),
            ds=datastore_connection,
        )

        assert errors == {}
        assert [annotation["stale"] for annotation in created] == [True, False]
        payloads = [payload for payload in emitted if payload.get("action") == "created"]
        assert [payload["annotation"]["stale"] for payload in payloads] == [True, False]
        for payload in payloads:
            stored, version = datastore_connection.annotation.get(payload["annotation"]["annotation_id"], version=True)
            assert stored.stale is payload["annotation"]["stale"]
            assert payload["version"] == version
    finally:
        for annotation in created:
            datastore_connection.annotation.delete(annotation["annotation_id"], refresh="wait_for")
        for hit_id in (changed_id, unchanged_id):
            datastore_connection.hit.delete(hit_id, refresh="wait_for")


def test_bulk_create_respects_the_configured_limit(datastore_connection, annotation_target, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    monkeypatch.setattr(annotation_service.config.system, "annotation_bulk_create_limit", 1)

    response = client.post(
        "/api/v2/annotation",
        json=[_whole_hit_note(annotation_target), _whole_hit_note(annotation_target)],
        headers={"Authorization": "Basic mocked"},
    )

    assert response.status_code == 400
    assert "maximum of 1" in response.json["api_error_message"]
    assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == 0


def test_list_annotations_by_record_pages_sorts_and_filters_by_field(
    datastore_connection, login_session, annotation_target
):
    session, host = login_session
    annotation_ids = []
    try:
        for field in ("message", "howler.analytic", "howler.hash"):
            response = session.post(
                f"{host}/api/v2/annotation",
                params={"refresh": "wait_for"},
                json=_whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:{field}"),
            )
            assert response.status_code == 201, response.text
            annotation_ids.append(response.json()["api_response"]["annotation_id"])

        ordered_ids = sorted(annotation_ids)
        url = f"{host}/api/v2/annotation/hit/{annotation_target}"
        first_page = session.get(url, params={"rows": 2, "sort": "annotation_id asc"})
        assert first_page.status_code == 200, first_page.text
        first_result = first_page.json()["api_response"]
        assert first_result["total"] == 3
        assert [item["annotation_id"] for item in first_result["items"]] == ordered_ids[:2]

        second_page = session.get(url, params={"offset": 1, "rows": 2, "sort": "annotation_id asc"})
        assert [item["annotation_id"] for item in second_page.json()["api_response"]["items"]] == ordered_ids[1:]

        filtered = session.get(url, params={"field": "message", "fl": "annotation_id,link.*"})
        assert filtered.status_code == 200, filtered.text
        filtered_result = filtered.json()["api_response"]
        assert filtered_result["total"] == 1
        assert filtered_result["items"][0]["link"]["field"] == "message"
        assert set(filtered_result["items"][0]) == {"annotation_id", "link"}
    finally:
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)


def test_list_annotations_by_record_hides_unreadable_targets(datastore_connection, login_session, annotation_reader):
    reader = annotation_reader
    _, host = login_session
    target_id = get_random_id()
    datastore_connection.hit.save(
        target_id,
        Hit(
            {
                "classification": CLASSIFICATION.RESTRICTED,
                "howler": {"id": target_id, "analytic": "Private analytic", "hash": "a"},
            }
        ),
        refresh="wait_for",
    )

    try:
        url = f"{host}/api/v2/annotation/hit/{target_id}"
        response = reader.get(url)
        missing = reader.get(f"{host}/api/v2/annotation/hit/{get_random_id()}")
        assert response.status_code == missing.status_code == 404
    finally:
        datastore_connection.hit.delete(target_id)


def test_annotation_metadata_is_opt_in_filtered_and_supported_for_hits_and_events(
    datastore_connection, login_session, annotation_reader, annotation_target
):
    admin, host = login_session
    reader = annotation_reader
    event_id = get_random_id()
    datastore_connection.event.save(
        event_id,
        Event({"howler": {"id": event_id, "hash": "a"}, "tags": ["event-tag"]}),
        refresh="wait_for",
    )
    annotation_ids = []

    def create_annotation(data):
        response = admin.post(f"{host}/api/v2/annotation", json=data, params={"refresh": "wait_for"})
        assert response.status_code == 201, response.text
        annotation_id = response.json()["api_response"]["annotation_id"]
        annotation_ids.append(annotation_id)
        return annotation_id

    try:
        readable_hit_id = create_annotation(
            _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message")
        )
        readable_hit_second_id = create_annotation(
            _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message", context="Second")
        )
        hidden_hit_id = create_annotation(
            _whole_hit_note(
                annotation_target,
                link=f"$hit:{annotation_target}:message",
                classification=CLASSIFICATION.RESTRICTED,
            )
        )
        readable_event_id = create_annotation(_whole_hit_note(event_id, link=f"$event:{event_id}"))
        hidden_event_id = create_annotation(
            _whole_hit_note(
                event_id,
                link=f"$event:{event_id}",
                classification=CLASSIFICATION.RESTRICTED,
            )
        )

        hit_url = f"{host}/api/v1/hit/{annotation_target}"
        hit_without_metadata = reader.get(hit_url)
        assert hit_without_metadata.status_code == 200, hit_without_metadata.text
        assert "__annotations" not in hit_without_metadata.json()["api_response"]
        hit_with_metadata = reader.get(
            hit_url,
            params={"metadata": "annotations", "fl": "annotation_id,link.*,classification,created"},
        )
        assert hit_with_metadata.status_code == 200, hit_with_metadata.text
        hit_annotations = hit_with_metadata.json()["api_response"]["__annotations"]
        assert [annotation["annotation_id"] for annotation in hit_annotations] == [
            readable_hit_id,
            readable_hit_second_id,
        ]
        assert [annotation["created"] for annotation in hit_annotations] == sorted(
            annotation["created"] for annotation in hit_annotations
        )
        assert not {"log", "original_state", "original_version"}.intersection(hit_annotations[0])
        assert set(hit_annotations[0]) == {"annotation_id", "link", "classification", "created"}
        assert hit_annotations[0]["link"].get("field") == "message", hit_annotations[0]
        assert reader.get(hit_url).json()["api_response"] == hit_without_metadata.json()["api_response"]

        hit_search_url = f"{host}/api/v2/search/hit"
        hit_search_without_metadata = reader.get(hit_search_url, params={"query": f"howler.id:{annotation_target}"})
        assert hit_search_without_metadata.status_code == 200, hit_search_without_metadata.text
        (plain_hit,) = hit_search_without_metadata.json()["api_response"]["items"]
        assert "__annotations" not in plain_hit
        hit_search = reader.get(
            hit_search_url,
            params={"query": f"howler.id:{annotation_target}", "metadata": "annotations"},
        )
        assert hit_search.status_code == 200, hit_search.text
        (annotated_hit,) = hit_search.json()["api_response"]["items"]
        assert [annotation["created"] for annotation in annotated_hit["__annotations"]] == sorted(
            annotation["created"] for annotation in annotated_hit["__annotations"]
        )
        assert not {"log", "original_state", "original_version"}.intersection(annotated_hit["__annotations"][0])
        projected_hit = reader.get(
            hit_search_url,
            params={
                "query": f"howler.id:{annotation_target}",
                "metadata": "annotations",
                "fl": "howler.id,annotation_id",
            },
        )
        assert projected_hit.status_code == 200, projected_hit.text
        (projected_hit_item,) = projected_hit.json()["api_response"]["items"]
        assert set(projected_hit_item["__annotations"][0]) == {"annotation_id"}
        record_only_hit = reader.get(
            hit_search_url,
            params={"query": f"howler.id:{annotation_target}", "metadata": "annotations", "fl": "howler.id"},
        )
        assert record_only_hit.status_code == 200, record_only_hit.text
        (record_only_item,) = record_only_hit.json()["api_response"]["items"]
        assert record_only_item["__annotations"] == [{}, {}]
        for paging in ({}, {"deep_paging_id": "*"}):
            annotation_only_hit = reader.get(
                hit_search_url,
                params={
                    "query": f"howler.id:{annotation_target}",
                    "metadata": "annotations",
                    "fl": "annotation_id",
                    **paging,
                },
            )
            assert annotation_only_hit.status_code == 200, annotation_only_hit.text
            (annotation_only_item,) = annotation_only_hit.json()["api_response"]["items"]
            assert set(annotation_only_item) - {"__index"} == {"__annotations"}
            assert [annotation["annotation_id"] for annotation in annotation_only_item["__annotations"]] == [
                readable_hit_id,
                readable_hit_second_id,
            ]
        after_hit_search = reader.get(hit_search_url, params={"query": f"howler.id:{annotation_target}"})
        assert (
            after_hit_search.json()["api_response"]["items"]
            == hit_search_without_metadata.json()["api_response"]["items"]
        )

        event_search_url = f"{host}/api/v2/search/event"
        event_search = reader.get(
            event_search_url,
            params={"query": f"howler.id:{event_id}", "metadata": "annotations"},
        )
        assert event_search.status_code == 200, event_search.text
        (annotated_event,) = event_search.json()["api_response"]["items"]
        assert [annotation["annotation_id"] for annotation in annotated_event["__annotations"]] == [readable_event_id]
        assert hidden_hit_id not in {annotation["annotation_id"] for annotation in hit_annotations}
        assert hidden_event_id not in {annotation["annotation_id"] for annotation in annotated_event["__annotations"]}
    finally:
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.event.delete(event_id)


def test_create_and_read_substring_annotation(datastore_connection, login_session, annotation_target):
    session, host = login_session
    collection = datastore_connection.annotation
    hit_id = annotation_target

    annotation_id = None
    try:
        response = session.post(
            f"{host}/api/v2/annotation",
            params={"refresh": "wait_for"},
            json={
                "link": {"type": "hit", "id": hit_id, "field": "message", "start": 1, "end": 3, "ref": "ignored"},
                "source": {"method": "analyst", "name": "ignored"},
                "opinion": {
                    "criteria": "behaviour",
                    "sentiment": "malicious",
                    "factor": "Deception",
                    "rating": {"sign": "assurance", "scale": 4},
                    "confidence": 0.5,
                    "label": "ignored",
                    "weight": "ignored",
                },
                "efficacy": {"outcome": "partial", "value": "ignored"},
                "annotation_id": str(uuid4()),
                "owner": "ignored",
                "value": "ignored",
                "context": "Context kept as supplied",
                "stale": True,
                "stale_checked": "ignored",
            },
        )
        assert response.status_code == 201, response.text
        annotation = response.json()["api_response"]
        annotation_id = annotation["annotation_id"]
        assert annotation["classification"] == CLASSIFICATION.UNRESTRICTED
        assert annotation["link"]["ref"] == f"$hit:{hit_id}:message:1-3"
        assert annotation["value"] == "😀b"
        assert annotation["context"] == "Context kept as supplied"
        assert annotation["owner"] == annotation["modified_by"] == annotation["source"]["name"] == "admin"
        assert annotation["opinion"]["label"] == "behaviour:malicious.deception"
        assert annotation["opinion"]["weight"] == -8.0
        assert annotation["efficacy"]["value"] == 0.8
        assert annotation["stale"] is False
        assert annotation["stale_checked"] == annotation["created"] == annotation["timestamp"]

        url = f"{host}/api/v2/annotation/{annotation_id}"
        response = session.get(url)
        assert response.status_code == 200, response.text
        saved = response.json()["api_response"]
        assert saved["snapshot"]["original_state"] == "a😀bc"
        assert "original_version" not in saved["snapshot"]
        assert saved["log"] == []
        assert session.get(url, headers={"If-Match": response.headers["ETag"]}).status_code == 304
        response = session.get(
            f"{host}/api/v2/search/annotation",
            params={"query": f"annotation_id:{annotation_id}", "fl": "snapshot.original_state"},
        )
        assert response.status_code == 200, response.text
        (item,) = response.json()["api_response"]["items"]
        assert item["snapshot"]["original_state"] == "a😀bc"
    finally:
        if annotation_id:
            collection.delete(annotation_id)


def test_v1_search_hides_snapshot_details_unless_requested(datastore_connection, login_session, annotation_target):
    session, host = login_session
    annotation_id = None
    try:
        response = session.post(
            f"{host}/api/v2/annotation",
            params={"refresh": "wait_for"},
            json=_whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message"),
        )
        assert response.status_code == 201, response.text
        annotation_id = response.json()["api_response"]["annotation_id"]

        for path, grouped in (("annotation", False), ("grouped/annotation/annotation_id", True)):
            for fl in (None, "snapshot.original_state"):
                params = {"query": f"annotation_id:{annotation_id}", **({"fl": fl} if fl else {})}
                response = session.get(f"{host}/api/v1/search/{path}", params=params)
                assert response.status_code == 200, response.text
                (item,) = response.json()["api_response"]["items"]
                if grouped:
                    (item,) = item["items"]
                if fl:
                    assert item["snapshot"]["original_state"] == "a😀bc"
                else:
                    assert item["annotation_id"] == annotation_id
                    assert not {"original_state", "original_version"}.intersection(item.get("snapshot", {}))
                    assert "log" not in item
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)


def test_custom_filter_matches_revision_written_without_refresh(datastore_connection, annotation_target):
    collection = datastore_connection.hit
    hit = collection.get(annotation_target)
    hit.message = "updated"
    version = collection.save(annotation_target, hit, refresh="false")

    assert collection.exists(annotation_target, access_control='howler.analytic:"Test analytic"', version=version)
    assert not collection.exists(annotation_target, access_control="howler.analytic:other", version=version)

    collection.save(annotation_target, hit, refresh="true")
    assert not collection.exists(annotation_target, access_control='howler.analytic:"Test analytic"', version=version)


def test_search_count_and_facet_filter_classification(
    datastore_connection, login_session, annotation_reader, annotation_target
):
    admin, host = login_session
    reader = annotation_reader
    annotation_ids = []
    query = f"link.id:{annotation_target}"
    try:
        for classification in (CLASSIFICATION.UNRESTRICTED, CLASSIFICATION.RESTRICTED):
            response = admin.post(
                f"{host}/api/v2/annotation",
                params={"refresh": "wait_for"},
                json=_whole_hit_note(
                    annotation_target,
                    source={"method": "analyst", "details": {"batch": 1}},
                    classification=classification,
                ),
            )
            assert response.status_code == 201, response.text
            annotation_ids.append(response.json()["api_response"]["annotation_id"])

        visible_id, hidden_id = annotation_ids
        hidden_url = f"{host}/api/v2/annotation/{hidden_id}"
        hidden = reader.get(hidden_url, headers={"If-Match": admin.get(hidden_url).headers["ETag"]})
        missing = reader.get(f"{host}/api/v2/annotation/{get_random_id()}")
        assert hidden.status_code == missing.status_code == 404
        assert hidden.json()["api_error_message"] == missing.json()["api_error_message"]
        assert "ETag" not in hidden.headers

        search_url = f"{host}/api/v2/search/annotation"
        for extra in ({}, {"include_unstored_fields": "true"}, {"deep_paging_id": "*"}):
            response = reader.get(search_url, params={"query": query, **extra})
            assert response.status_code == 200, response.text
            (item,) = response.json()["api_response"]["items"]
            assert item["annotation_id"] == visible_id
            assert item["source"]["details"] == {"batch": 1}
            assert not {"original_state", "original_version"}.intersection(item.get("snapshot", {}))
            assert "log" not in item

        response = reader.get(
            search_url, params={"query": query, "fl": "snapshot.original_state,snapshot.original_version,log"}
        )
        assert response.status_code == 200, response.text
        (item,) = response.json()["api_response"]["items"]
        assert "original_state" not in item["snapshot"]
        assert item["log"] == []
        assert item["snapshot"]["original_version"] == datastore_connection.hit.get(annotation_target, version=True)[1]

        for session, count in ((admin, 2), (reader, 1)):
            response = session.get(f"{host}/api/v2/search/count/annotation", params={"query": query})
            assert response.status_code == 200, response.text
            assert response.json()["api_response"] == {"count": count}
            response = session.get(f"{host}/api/v2/search/facet/annotation", params={"query": query, "fields": "owner"})
            assert response.status_code == 200, response.text
            assert response.json()["api_response"] == {"owner": {"admin": count}}

        # Existing non-admin account with missing access_control fails closed to its classification.
        reader_username = reader.headers["Authorization"].split(" ", 1)[1].split(":", 1)[0]
        reader_user = datastore_connection.user.get(reader_username)
        original_reader_acl = reader_user.access_control
        try:
            reader_user.access_control = None
            datastore_connection.user.save(reader_username, reader_user, refresh="wait_for")
            response = reader.get(f"{host}/api/v2/search/annotation", params={"query": query})
            assert response.status_code == 200, response.text
            assert [item["annotation_id"] for item in response.json()["api_response"]["items"]] == [visible_id]
            response = reader.get(f"{host}/api/v2/search/count/annotation", params={"query": query})
            assert response.status_code == 200, response.text
            assert response.json()["api_response"] == {"count": 1}
            response = reader.get(f"{host}/api/v2/search/facet/annotation", params={"query": query, "fields": "owner"})
            assert response.status_code == 200, response.text
            assert response.json()["api_response"] == {"owner": {"admin": 1}}

            # A custom filter matching both annotations cannot widen the reader's clearance.
            reader_user.access_control = "owner:admin"
            datastore_connection.user.save(reader_username, reader_user, refresh="wait_for")
            response = reader.get(f"{host}/api/v2/search/annotation", params={"query": query})
            assert [item["annotation_id"] for item in response.json()["api_response"]["items"]] == [visible_id]
            response = reader.get(f"{host}/api/v2/search/count/annotation", params={"query": query})
            assert response.json()["api_response"] == {"count": 1}
            response = reader.get(f"{host}/api/v2/search/facet/annotation", params={"query": query, "fields": "owner"})
            assert response.json()["api_response"] == {"owner": {"admin": 1}}
        finally:
            reader_user.access_control = original_reader_acl
            datastore_connection.user.save(reader_username, reader_user, refresh="wait_for")

        # A stored access_control filter applies uniformly across mixed-index requests.
        admin_user = datastore_connection.user.get("admin")
        original_filter = admin_user.access_control
        mixed_params = {"query": f"howler.id:{annotation_target} OR {query}", "sort": "timestamp desc"}
        mixed_url = f"{host}/api/v2/search/hit,annotation"
        try:
            scroll = admin.get(mixed_url, params={**mixed_params, "deep_paging_id": "*", "rows": 1})
            assert scroll.status_code == 200, scroll.text
            token = scroll.json()["api_response"]["next_deep_paging_id"]

            admin_user.access_control = f"howler.id:{get_random_id()}"
            datastore_connection.user.save("admin", admin_user)
            response = admin.get(mixed_url, params=mixed_params)
            assert response.status_code == 200, response.text
            assert response.json()["api_response"]["items"] == []
            response = admin.get(
                f"{host}/api/v2/search/facet/hit,annotation",
                params={"query": mixed_params["query"], "fields": "classification"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["api_response"]["classification"] == {}
            continued = admin.get(mixed_url, params={**mixed_params, "deep_paging_id": token, "rows": 1})
            assert continued.status_code == 403, continued.text
            admin.delete(f"{host}/api/v2/search/scroll", json={"scroll_id": token})
        finally:
            admin_user.access_control = original_filter
            datastore_connection.user.save("admin", admin_user)
    finally:
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"link": "missing-prefix"}, "link"),
        ({"link": ["$hit:id", {"type": "hit", "id": "id"}]}, "link"),
        ({"link": "$hit:{id}:missing.field"}, "link.field"),
        ({"link": "$hit:{id}:tags:0-1"}, "link.range"),
        ({"link": "$hit:{id}:message:0-10"}, "link.range"),
        ({"descriptor": {"framework": "mitre att&ck", "code": "NOT_A_TECHNIQUE"}}, "descriptor.code"),
        (
            {
                "opinion": {
                    "criteria": "behaviour",
                    "sentiment": "malicious",
                    "factor": "Deception",
                    "rating": {"sign": "concern", "scale": 1},
                    "rating.scale": 5,
                }
            },
            "opinion.rating.scale",
        ),
        (
            {"descriptor": {"framework": "MITRE ATT&CK", "code": "TA0001", "code.extra": "bad"}},
            "descriptor.code.extra",
        ),
        ({"source": {"method": "analyst", "name.extra": "forged"}}, "source.name.extra"),
        ({"entity": {"persona": "threat", "name": "apt", "name.extra": "bad"}}, "entity.name.extra"),
        ({"presentation": {"icon": "mdi:alert", "style": [], "icon.extra": "bad"}}, "presentation.icon.extra"),
        ({"rationale": None}, "opinion, descriptor, entity or rationale"),
    ],
)
def test_create_rejects_invalid_annotation(login_session, annotation_target, overrides, field):
    session, host = login_session
    data = _whole_hit_note(annotation_target, **overrides)
    if isinstance(data["link"], str):
        data["link"] = data["link"].replace("{id}", annotation_target)
    response = session.post(f"{host}/api/v2/annotation", json=data)
    assert response.status_code == 400, response.text
    assert field in response.json()["api_error_message"]


def test_create_rejects_both_link_forms_in_one_request(login_session, annotation_target):
    session, host = login_session
    response = session.post(
        f"{host}/api/v2/annotation",
        data=(
            f'{{"link":"$hit:{annotation_target}","link":{{"type":"hit","id":"{annotation_target}"}},'
            '"rationale":"A note","source":{"method":"analyst"}}'
        ),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400, response.text
    assert "link" in response.json()["api_error_message"]


def _mocked_annotation_client(datastore_connection, monkeypatch, users=None):
    app = Flask(__name__)
    app.secret_key = "test-annotation-key"
    app.register_blueprint(annotation_api)
    users = users or {"mocked": datastore_connection.user.get("admin")}

    def authenticate(data, **kwargs):
        actor = users[data]
        if isinstance(actor, tuple):
            return actor
        return actor, ["R", "W"]

    monkeypatch.setattr(auth_service, "basic_auth", Mock(side_effect=authenticate))
    monkeypatch.setattr(annotation_service, "datastore", lambda: datastore_connection)
    return app.test_client()


def _save_annotation_user(datastore_connection, username, classification=None):
    values = {"uname": username, "name": username, "type": ["user"], "password": "unused"}
    if classification is not None:
        values["classification"] = classification
    user_data = User(values).as_primitives()
    user_service.add_access_control(user_data)
    datastore_connection.user.save(username, user_data)
    return User(user_data)


def _append_annotation_verdict(datastore_connection, annotation_id):
    annotation, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
    annotation.verdicts.append(AnnotationVerdict({"vote": "support", "voter": "reviewer"}))
    datastore_connection.annotation.save(annotation_id, annotation, version=version, refresh="wait_for")


def test_automation_account_can_replace_a_vote_on_a_locked_annotation(
    datastore_connection, annotation_target, monkeypatch
):
    owner = datastore_connection.user.get("admin")
    bot_name = f"annotation-voter-{get_random_id()}"
    bot_data = User(
        {
            "uname": bot_name,
            "name": "Annotation voter",
            "type": ["automation_basic"],
            "password": "unused",
            "classification": CLASSIFICATION.RESTRICTED,
        }
    ).as_primitives()
    user_service.add_access_control(bot_data)
    bot = User(bot_data)
    datastore_connection.user.save(bot_name, bot_data)
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"owner": owner, "bot": bot})
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    created, version = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=owner, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]
    locked_annotation, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
    _, version = annotation_service.lock_annotation(locked_annotation, version, user=owner)
    emit.reset_mock()

    # Seed the bot's previous vote as outdated to verify that replacement revives it.
    saved, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
    saved.verdicts.append(AnnotationVerdict({"vote": "support", "voter": bot_name, "outdated": True}))
    datastore_connection.annotation.save(annotation_id, saved, version=version, refresh="wait_for")

    try:
        response = client.put(
            f"/api/v2/annotation/{annotation_id}/verdict",
            json={
                "vote": "refute",
                "rationale": "Changed evidence",
                "voter": "forged",
                "timestamp": "2000-01-01T00:00:00Z",
                "outdated": True,
            },
            headers={"Authorization": "Basic bot"},
        )

        assert response.status_code == 200, response.json
        updated = response.json["api_response"]
        assert updated["snapshot"]["locked"] is True
        assert len(updated["verdicts"]) == 1
        assert updated["verdicts"][0]["vote"] == "refute"
        assert updated["verdicts"][0]["voter"] == bot_name
        assert updated["verdicts"][0]["rationale"] == "Changed evidence"
        assert updated["verdicts"][0]["timestamp"] != "2000-01-01T00:00:00Z"
        assert updated["verdicts"][0]["outdated"] is False
        assert updated["modified_by"] == bot_name
        assert updated["log"][-1]["user"] == bot_name
        assert "verdict" in updated["log"][-1]["key"]
        assert updated["log"][-1]["previous_value"] == "support"
        assert updated["log"][-1]["new_value"] == "refute"
        assert response.headers["ETag"]
        assert emit.call_args.args == (
            "annotations",
            {"action": "updated", "annotation": updated, "version": response.headers["ETag"]},
        )
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(bot_name)


def test_annotation_owner_cannot_vote(datastore_connection, annotation_target, monkeypatch):
    owner = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=owner, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]

    try:
        response = client.put(
            f"/api/v2/annotation/{annotation_id}/verdict",
            json={"vote": "support"},
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 403
        saved = datastore_connection.annotation.get(annotation_id)
        assert saved.verdicts == []
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_voting_requires_read_and_write_privileges(datastore_connection, annotation_target, monkeypatch):
    admin = datastore_connection.user.get("admin")
    reader = User({"uname": "annotation-reader-only", "name": "Reader", "type": ["user"], "password": "unused"})
    writer = User({"uname": "annotation-writer-only", "name": "Writer", "type": ["user"], "password": "unused"})
    client = _mocked_annotation_client(
        datastore_connection, monkeypatch, {"reader": (reader, ["R"]), "writer": (writer, ["W"])}
    )
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=admin, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]

    try:
        for username in ("reader", "writer"):
            response = client.put(
                f"/api/v2/annotation/{annotation_id}/verdict",
                json={"vote": "support"},
                headers={"Authorization": f"Basic {username}"},
            )
            assert response.status_code == 403
        assert datastore_connection.annotation.get(annotation_id).verdicts == []
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_vote_write_survives_socket_delivery_failure(datastore_connection, annotation_target, monkeypatch):
    admin = datastore_connection.user.get("admin")
    peer_name = f"annotation-peer-{get_random_id()}"
    peer = _save_annotation_user(datastore_connection, peer_name)
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"peer": peer})
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", Mock())
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=admin, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]
    emit = Mock(side_effect=RuntimeError("socket unavailable"))
    monkeypatch.setattr(comms_service, "emit", emit)

    try:
        response = client.put(
            f"/api/v2/annotation/{annotation_id}/verdict",
            json={"vote": "support"},
            headers={"Authorization": "Basic peer"},
        )

        assert response.status_code == 200, response.json
        saved = datastore_connection.annotation.get(annotation_id)
        assert [(verdict.voter, verdict.vote) for verdict in saved.verdicts] == [(peer_name, "support")]
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(peer_name)


def test_verdict_removal_is_scoped_and_admins_can_remove_others(datastore_connection, annotation_target, monkeypatch):
    admin = datastore_connection.user.get("admin")
    peer_name = f"annotation-peer-{get_random_id()}"
    other_name = f"annotation-other-{get_random_id()}"
    peer = _save_annotation_user(datastore_connection, peer_name)
    other = _save_annotation_user(datastore_connection, other_name)
    client = _mocked_annotation_client(
        datastore_connection, monkeypatch, {"admin": admin, "peer": peer, "other": other}
    )
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", Mock())
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=admin, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]
    emit.reset_mock()

    try:
        voted = client.put(
            f"/api/v2/annotation/{annotation_id}/verdict",
            json={"vote": "support"},
            headers={"Authorization": "Basic peer"},
        )
        assert voted.status_code == 200, voted.json
        emit.reset_mock()

        denied = client.delete(
            f"/api/v2/annotation/{annotation_id}/verdict/{peer_name}",
            headers={"Authorization": "Basic other"},
        )
        assert denied.status_code == 403

        other_removal = client.delete(
            f"/api/v2/annotation/{annotation_id}/verdict", headers={"Authorization": "Basic other"}
        )
        assert other_removal.status_code == 200, other_removal.json
        assert [verdict["voter"] for verdict in other_removal.json["api_response"]["verdicts"]] == [peer_name]
        assert not emit.called

        own_removal = client.delete(
            f"/api/v2/annotation/{annotation_id}/verdict", headers={"Authorization": "Basic peer"}
        )
        assert own_removal.status_code == 200, own_removal.json
        removed = own_removal.json["api_response"]
        assert removed["verdicts"] == []
        assert removed["log"][-1]["user"] == peer_name
        assert own_removal.headers["ETag"]
        assert emit.call_args.args == (
            "annotations",
            {"action": "updated", "annotation": removed, "version": own_removal.headers["ETag"]},
        )

        emit.reset_mock()
        voted_again = client.put(
            f"/api/v2/annotation/{annotation_id}/verdict",
            json={"vote": "refute"},
            headers={"Authorization": "Basic peer"},
        )
        assert voted_again.status_code == 200, voted_again.json
        admin_removal = client.delete(
            f"/api/v2/annotation/{annotation_id}/verdict/{peer_name}",
            headers={"Authorization": "Basic admin"},
        )
        assert admin_removal.status_code == 200, admin_removal.json
        removed_by_admin = admin_removal.json["api_response"]
        assert removed_by_admin["verdicts"] == []
        assert removed_by_admin["log"][-1]["user"] == "admin"
        assert admin_removal.headers["ETag"]
        assert emit.call_args.args == (
            "annotations",
            {"action": "updated", "annotation": removed_by_admin, "version": admin_removal.headers["ETag"]},
        )
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(peer_name)
        datastore_connection.user.delete(other_name)


def test_create_conflict_does_not_emit_annotation(datastore_connection, annotation_target, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    monkeypatch.setattr(datastore_connection.annotation, "save", Mock(side_effect=VersionConflictException()))
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)

    response = client.post(
        "/api/v2/annotation",
        json=_whole_hit_note(annotation_target),
        headers={"Authorization": "Basic mocked"},
    )
    assert response.status_code == 409, response.text
    emit.assert_not_called()


def test_patch_replaces_insight_blocks_and_updates_plain_fields(datastore_connection, annotation_target, monkeypatch):
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    monkeypatch.setattr(comms_service, "emit", Mock())
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(
            annotation_target,
            context="Old context",
            source={"method": "analyst", "details": {"old": True}},
            opinion={
                "criteria": "behaviour",
                "sentiment": "suspicious",
                "factor": "Old factor",
                "rating": {"sign": "assurance", "scale": 4},
                "confidence": 0.5,
            },
            efficacy={"outcome": "partial"},
            entity={"persona": "threat", "name": "Old entity"},
            descriptor={
                "scope": "technique",
                "title": "Old title",
                "code": "T1000",
                "framework": "Example",
                "version": "1",
                "definition": "Old definition",
            },
            presentation={"style": ["bold"], "icon": "mdi:old", "tooltip": "Old tooltip"},
        ),
        user=admin,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]

    try:
        response = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={
                "context": "Updated context",
                "rationale": "Updated rationale",
                "opinion": {
                    "criteria": "statistics",
                    "sentiment": "anomalous",
                    "factor": "New factor",
                    "rating": {"sign": "concern", "scale": 3},
                },
                "efficacy": {"outcome": "failed", "value": 0.01},
                "entity": {"persona": "system", "name": "New entity"},
                "descriptor": {
                    "scope": "procedure",
                    "title": "New title",
                    "code": "X-1",
                    "framework": "Example",
                    "version": "2",
                    "definition": "New definition",
                },
                "presentation": {"style": ["italic"], "icon": "mdi:new"},
                "source": {"details": {"nested.key": "preserved"}},
            },
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 200, response.text
        updated = response.json["api_response"]
        assert response.headers["ETag"]
        assert updated["context"] == "Updated context"
        assert updated["rationale"] == "Updated rationale"
        assert updated["opinion"]["label"] == "statistics:anomalous.new factor"
        assert updated["opinion"]["weight"] == 9.0
        assert updated["opinion"]["confidence"] == 1.0
        assert updated["efficacy"] == {"outcome": "failed", "value": 0.5}
        assert updated["entity"] == {"persona": "system", "name": "New entity"}
        assert updated["descriptor"]["title"] == "New title"
        assert updated["presentation"]["style"] == ["italic"]
        assert updated["presentation"]["icon"] == "mdi:new"
        assert updated["presentation"].get("tooltip") != "Old tooltip"
        assert updated["source"]["details"] == {"nested.key": "preserved"}
        assert updated["owner"] == "admin"
        assert updated["modified_by"] == "admin"
        assert len(updated["log"]) == 1
        assert "opinion" in updated["log"][0]["key"]
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_patch_null_removes_optional_fields_and_ignores_server_computed_values(
    datastore_connection, annotation_target, monkeypatch
):
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    monkeypatch.setattr(comms_service, "emit", Mock())
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(
            annotation_target,
            link=f"$hit:{annotation_target}:message",
            context="Optional context",
            source={"method": "analyst", "details": {"discard": True}},
            opinion={
                "criteria": "behaviour",
                "sentiment": "suspicious",
                "factor": "review",
                "rating": {"sign": "concern", "scale": 2},
            },
            efficacy={"outcome": "partial"},
            entity={"persona": "user", "name": "Analyst"},
            descriptor={
                "scope": "technique",
                "title": "Example",
                "code": "T1000",
                "framework": "Example",
                "version": "1",
                "definition": "Example descriptor",
            },
            presentation={"style": ["bold"], "icon": "mdi:note"},
        ),
        user=admin,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]

    try:
        response = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={
                "context": None,
                "entity": None,
                "descriptor": None,
                "opinion": None,
                "efficacy": None,
                "presentation": None,
                "source": {"details": None},
                "value": "forged",
                "stale": True,
                "stale_checked": "forged",
            },
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 200, response.text
        updated = response.json["api_response"]
        assert updated.get("context") is None
        assert updated.get("entity") is None
        assert updated.get("descriptor") is None
        assert updated.get("opinion") is None
        assert updated.get("efficacy") is None
        assert updated.get("presentation") is None
        assert updated["source"].get("details") is None
        assert updated["rationale"] == "A note"
        assert updated["value"] == created["value"]
        assert updated["stale"] is False
        assert updated["stale_checked"] == created["stale_checked"]

        for body, field in (({"owner": "forged"}, "owner"), ({"source": {"method": "routine"}}, "source.method")):
            rejected = client.patch(
                f"/api/v2/annotation/{annotation_id}",
                json=body,
                headers={"Authorization": "Basic mocked"},
            )
            assert rejected.status_code == 400, rejected.text
            assert field in rejected.json["api_error_message"]
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_patch_validates_the_merged_annotation_before_saving(datastore_connection, annotation_target, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target),
        user=datastore_connection.user.get("admin"),
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]

    try:
        response = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={"rationale": None},
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 400
        assert "at least one of opinion, descriptor, entity or rationale" in response.json["api_error_message"]
        assert datastore_connection.annotation.get(annotation_id).as_primitives()["rationale"] == "A note"
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_patch_classification_can_only_be_raised_explicitly(datastore_connection, annotation_target, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, classification=CLASSIFICATION.UNRESTRICTED),
        user=datastore_connection.user.get("admin"),
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]

    try:
        raised = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={"classification": CLASSIFICATION.RESTRICTED},
            headers={"Authorization": "Basic mocked"},
        )
        assert raised.status_code == 200, raised.text
        updated = raised.json["api_response"]
        assert updated["classification"] == CLASSIFICATION.RESTRICTED
        assert "classification" in updated["log"][0]["key"]

        lowered = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={"classification": CLASSIFICATION.UNRESTRICTED},
            headers={"Authorization": "Basic mocked"},
        )
        assert lowered.status_code == 400
        assert "classification" in lowered.json["api_error_message"]
        assert datastore_connection.annotation.get(annotation_id).as_primitives()["classification"] == (
            CLASSIFICATION.RESTRICTED
        )
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_owner_can_lock_admin_can_unlock_and_each_change_is_logged(
    datastore_connection, annotation_target, monkeypatch
):
    owner_name = f"annotation-owner-{get_random_id()}"
    owner = _save_annotation_user(datastore_connection, owner_name)
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"owner": owner, "admin": admin})
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=owner, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]
    emit.reset_mock()

    try:
        locked_response = client.post(
            f"/api/v2/annotation/{annotation_id}/lock", headers={"Authorization": "Basic owner"}
        )

        assert locked_response.status_code == 200, locked_response.text
        locked = locked_response.json["api_response"]
        assert locked["snapshot"]["locked"] is True
        assert len(locked["log"]) == 1
        assert locked["log"][0]["user"] == owner_name
        assert "lock" in locked["log"][0]["explanation"].lower()
        assert emit.call_args.args == (
            "annotations",
            {"action": "updated", "annotation": locked, "version": locked_response.headers["ETag"]},
        )

        blocked_edit = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={"context": "locked edit"},
            headers={"Authorization": "Basic owner"},
        )
        assert blocked_edit.status_code == 409
        assert blocked_edit.json["api_error_message"] == "annotation is locked"
        blocked_recapture = client.post(
            f"/api/v2/annotation/{annotation_id}/recapture",
            json={},
            headers={"Authorization": "Basic owner"},
        )
        assert blocked_recapture.status_code == 409
        assert blocked_recapture.json["api_error_message"] == "annotation is locked"

        unlocked_response = client.delete(
            f"/api/v2/annotation/{annotation_id}/lock", headers={"Authorization": "Basic admin"}
        )
        assert unlocked_response.status_code == 200, unlocked_response.text
        unlocked = unlocked_response.json["api_response"]
        assert unlocked["snapshot"]["locked"] is False
        assert len(unlocked["log"]) == 2
        assert unlocked["log"][1]["user"] == "admin"
        assert "unlock" in unlocked["log"][1]["explanation"].lower()
        assert emit.call_count == 2
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(owner_name)


def test_recapture_updates_range_value_and_log_but_preserves_original_snapshot(
    datastore_connection, annotation_target, monkeypatch
):
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(
            annotation_target,
            link=f"$hit:{annotation_target}:message:0-2",
            opinion={
                "criteria": "behaviour",
                "sentiment": "suspicious",
                "factor": "recapture",
                "rating": {"sign": "concern", "scale": 2},
            },
        ),
        user=admin,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    _append_annotation_verdict(datastore_connection, annotation_id)
    emit.reset_mock()
    target = datastore_connection.hit.get(annotation_target)
    target.message = "changed value"
    datastore_connection.hit.save(annotation_target, target, refresh="wait_for")

    try:
        response = client.post(
            f"/api/v2/annotation/{annotation_id}/recapture",
            json={"start": 2, "end": 7},
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 200, response.text
        recaptured = response.json["api_response"]
        assert recaptured["link"]["ref"] == f"$hit:{annotation_target}:message:2-7"
        assert recaptured["value"] == "anged"
        assert recaptured["stale"] is False
        assert recaptured["snapshot"]["original_state"] == "a😀bc"
        assert len(recaptured["log"]) == 1
        assert recaptured["log"][0]["previous_value"] == "a😀"
        assert recaptured["log"][0]["new_value"] == "anged"
        assert recaptured["log"][0]["user"] == "admin"
        assert recaptured["verdicts"][0]["outdated"] is True
        assert emit.call_args.args == (
            "annotations",
            {"action": "updated", "annotation": recaptured, "version": response.headers["ETag"]},
        )
    finally:
        datastore_connection.annotation.delete(annotation_id)


@pytest.mark.parametrize(
    ("field", "replacement", "outdated"),
    [
        (
            "opinion",
            {
                "criteria": "statistics",
                "sentiment": "anomalous",
                "factor": "changed",
                "rating": {"sign": "concern", "scale": 3},
            },
            True,
        ),
        (
            "descriptor",
            {
                "scope": "procedure",
                "title": "Changed",
                "code": "X-1",
                "framework": "Example",
                "version": "2",
                "definition": "Changed descriptor",
            },
            True,
        ),
        ("entity", {"persona": "system", "name": "Changed"}, True),
        ("efficacy", {"outcome": "failed"}, True),
        ("context", "Non-meaning edit", False),
    ],
)
def test_patch_marks_verdicts_outdated_only_for_meaning_changes(
    datastore_connection, annotation_target, monkeypatch, field, replacement, outdated
):
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(
            annotation_target,
            opinion={
                "criteria": "behaviour",
                "sentiment": "suspicious",
                "factor": "review",
                "rating": {"sign": "concern", "scale": 2},
            },
            efficacy={"outcome": "partial"},
            entity={"persona": "user", "name": "Analyst"},
            descriptor={
                "scope": "technique",
                "title": "Example",
                "code": "T1000",
                "framework": "Example",
                "version": "1",
                "definition": "Example descriptor",
            },
        ),
        user=admin,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    _append_annotation_verdict(datastore_connection, annotation_id)

    try:
        response = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={field: replacement},
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 200, response.text
        assert response.json["api_response"]["verdicts"][0]["outdated"] is outdated
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_delete_returns_per_id_permission_results_and_minimal_socket_payload(
    datastore_connection, annotation_target, monkeypatch
):
    owner_name = f"annotation-owner-{get_random_id()}"
    other_name = f"annotation-reader-{get_random_id()}"
    owner = _save_annotation_user(datastore_connection, owner_name)
    other = _save_annotation_user(datastore_connection, other_name)
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(
        datastore_connection, monkeypatch, {"owner": owner, "other": other, "admin": admin}
    )
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    created, version = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=owner, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]
    second_created, second_version = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, context="Second"), user=owner, ds=datastore_connection
    )
    second_annotation_id = second_created["annotation_id"]
    emit.reset_mock()

    try:
        denied = client.delete(
            "/api/v2/annotation",
            json={"ids": [annotation_id]},
            headers={"Authorization": "Basic other"},
        )
        assert denied.status_code == 200, denied.text
        denied_result = denied.json["api_response"]["results"][0]
        assert denied_result["annotation_id"] == annotation_id
        assert denied_result["success"] is False
        assert "owner or an admin" in denied_result["error"]
        assert datastore_connection.annotation.get(annotation_id) is not None
        emit.assert_not_called()

        deleted = client.delete(
            "/api/v2/annotation",
            json={"ids": [annotation_id, second_annotation_id, get_random_id()]},
            headers={"Authorization": "Basic admin"},
        )
        assert deleted.status_code == 200, deleted.text
        results = deleted.json["api_response"]["results"]
        assert results[0] == {"annotation_id": annotation_id, "success": True}
        assert results[1] == {"annotation_id": second_annotation_id, "success": True}
        assert results[2]["success"] is False
        assert "does not exist" in results[2]["error"]
        assert datastore_connection.annotation.get(annotation_id) is None
        assert datastore_connection.annotation.get(second_annotation_id) is None
        emitted_events = {call.args[1]["annotation"]["annotation_id"]: call.args for call in emit.call_args_list}
        assert set(emitted_events) == {annotation_id, second_annotation_id}
        for expected, expected_version in ((created, version), (second_created, second_version)):
            event_name, event = emitted_events[expected["annotation_id"]]
            assert event_name == "annotations"
            assert event["action"] == "deleted"
            assert event["annotation"] == {
                "annotation_id": expected["annotation_id"],
                "link": expected["link"],
                "classification": expected["classification"],
            }
            assert event["version"] == expected_version
            assert isinstance(event["_authorized_filters"], list)
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.annotation.delete(second_annotation_id)
        datastore_connection.user.delete(owner_name)
        datastore_connection.user.delete(other_name)


def test_delete_keeps_annotations_when_their_socket_events_cannot_be_prepared(
    datastore_connection, annotation_target, monkeypatch
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target),
        user=datastore_connection.user.get("admin"),
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    monkeypatch.setattr(
        annotation_service.annotation_deletion_service,
        "capture_deleted_annotations",
        Mock(side_effect=RuntimeError("capture failed")),
    )

    try:
        response = client.delete(
            "/api/v2/annotation",
            json={"ids": [annotation_id]},
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 500
        assert datastore_connection.annotation.get(annotation_id) is not None
        emit.assert_not_called()
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_delete_does_not_emit_deleted_event_when_versioned_delete_fails(
    datastore_connection, annotation_target, monkeypatch
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target),
        user=datastore_connection.user.get("admin"),
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    emit = Mock()
    original_delete = datastore_connection.annotation.delete
    monkeypatch.setattr(comms_service, "emit", emit)
    monkeypatch.setattr(datastore_connection.annotation, "delete", Mock(side_effect=VersionConflictException()))

    try:
        response = client.delete(
            "/api/v2/annotation",
            json={"ids": [annotation_id]},
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 200
        assert response.json["api_response"]["results"] == [
            {"annotation_id": annotation_id, "success": False, "error": "Annotation version conflict"}
        ]
        assert datastore_connection.annotation.get(annotation_id) is not None
        emit.assert_not_called()
    finally:
        monkeypatch.setattr(datastore_connection.annotation, "delete", original_delete)
        datastore_connection.annotation.delete(annotation_id)


@pytest.mark.parametrize(
    ("operation", "actor", "expected_status", "expected_success"),
    [
        ("patch", "owner", 200, None),
        ("patch", "admin", 200, None),
        ("patch", "other", 403, None),
        ("delete", "owner", 200, True),
        ("delete", "admin", 200, True),
        ("delete", "other", 200, False),
        ("lock", "owner", 200, None),
        ("lock", "admin", 403, None),
        ("lock", "other", 403, None),
        ("unlock", "owner", 403, None),
        ("unlock", "admin", 200, None),
        ("unlock", "other", 403, None),
        ("recapture", "owner", 200, None),
        ("recapture", "admin", 200, None),
        ("recapture", "other", 403, None),
    ],
)
def test_annotation_mutation_permissions_for_each_route(
    datastore_connection, annotation_target, monkeypatch, operation, actor, expected_status, expected_success
):
    owner_name = f"annotation-owner-{get_random_id()}"
    other_name = f"annotation-reader-{get_random_id()}"
    owner = _save_annotation_user(datastore_connection, owner_name)
    other = _save_annotation_user(datastore_connection, other_name)
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(
        datastore_connection, monkeypatch, {"owner": owner, "other": other, "admin": admin}
    )
    target_link = f"$hit:{annotation_target}:message" if operation == "recapture" else None
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, **({"link": target_link} if target_link else {})),
        user=owner,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]

    try:
        if operation == "unlock":
            locked, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
            annotation_service.lock_annotation(locked, version, user=owner)

        headers = {"Authorization": f"Basic {actor}"}
        if operation == "patch":
            response = client.patch(
                f"/api/v2/annotation/{annotation_id}", json={"context": "Permission check"}, headers=headers
            )
        elif operation == "delete":
            response = client.delete("/api/v2/annotation", json={"ids": [annotation_id]}, headers=headers)
        elif operation == "lock":
            response = client.post(f"/api/v2/annotation/{annotation_id}/lock", headers=headers)
        elif operation == "unlock":
            response = client.delete(f"/api/v2/annotation/{annotation_id}/lock", headers=headers)
        else:
            response = client.post(f"/api/v2/annotation/{annotation_id}/recapture", json={}, headers=headers)

        assert response.status_code == expected_status, response.text
        if operation == "delete":
            assert response.json["api_response"]["results"][0]["success"] is expected_success
        elif expected_status == 200:
            assert response.json["api_response"]
        else:
            assert "only" in response.json["api_error_message"].lower()
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(owner_name)
        datastore_connection.user.delete(other_name)


def test_version_conflict_is_a_distinct_409_from_locked_annotation(
    datastore_connection, annotation_target, monkeypatch
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target),
        user=datastore_connection.user.get("admin"),
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    original_save = datastore_connection.annotation.save
    monkeypatch.setattr(datastore_connection.annotation, "save", Mock(side_effect=VersionConflictException()))

    try:
        response = client.patch(
            f"/api/v2/annotation/{annotation_id}",
            json={"context": "will conflict"},
            headers={"Authorization": "Basic mocked"},
        )

        assert response.status_code == 409
        assert response.json["api_error_message"] == "Annotation version conflict"
        assert response.json["api_error_message"] != "annotation is locked"
        assert datastore_connection.annotation.get(annotation_id).as_primitives().get("context") is None
    finally:
        monkeypatch.setattr(datastore_connection.annotation, "save", original_save)
        datastore_connection.annotation.delete(annotation_id)


@pytest.mark.parametrize("operation", ["patch", "lock", "unlock", "recapture"])
def test_stale_if_match_rejects_every_single_annotation_mutation_even_noops(
    datastore_connection, annotation_target, monkeypatch, operation
):
    admin = datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target), user=admin, ds=datastore_connection
    )
    annotation_id = created["annotation_id"]

    if operation == "lock":
        annotation, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
        annotation_service.lock_annotation(annotation, version, user=admin)

    before, _ = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
    before_values = before.as_primitives()
    emit.reset_mock()
    headers = {"Authorization": "Basic mocked", "If-Match": "not-the-current-version"}
    if operation == "patch":
        response = client.patch(f"/api/v2/annotation/{annotation_id}", json={}, headers=headers)
    elif operation == "lock":
        response = client.post(f"/api/v2/annotation/{annotation_id}/lock", headers=headers)
    elif operation == "unlock":
        response = client.delete(f"/api/v2/annotation/{annotation_id}/lock", headers=headers)
    else:
        response = client.post(f"/api/v2/annotation/{annotation_id}/recapture", json={}, headers=headers)

    try:
        assert response.status_code == 409, response.text
        assert response.json["api_error_message"] == "Annotation version conflict"
        after = datastore_connection.annotation.get(annotation_id, as_obj=True)
        assert after.as_primitives() == before_values
        emit.assert_not_called()
    finally:
        datastore_connection.annotation.delete(annotation_id)


def test_recapture_rejects_malformed_json_instead_of_treating_it_as_empty(
    datastore_connection, annotation_target, monkeypatch
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message"),
        user=datastore_connection.user.get("admin"),
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    before = datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives()

    try:
        response = client.post(
            f"/api/v2/annotation/{annotation_id}/recapture",
            data="{invalid",
            headers={"Authorization": "Basic mocked", "Content-Type": "application/json"},
        )

        assert response.status_code == 400
        assert datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives() == before
    finally:
        datastore_connection.annotation.delete(annotation_id)


@pytest.mark.parametrize("operation", ["patch", "lock", "unlock", "recapture"])
@pytest.mark.parametrize(("privileges", "expected_status"), [(["R"], 403), (["W"], 403), (["R", "W"], 200)])
def test_single_annotation_mutations_require_read_and_write_privileges(
    datastore_connection, annotation_target, monkeypatch, operation, privileges, expected_status
):
    owner_name = f"annotation-owner-{get_random_id()}"
    owner = _save_annotation_user(datastore_connection, owner_name)
    admin = datastore_connection.user.get("admin")
    actor = admin if operation == "unlock" else owner
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"actor": (actor, privileges)})
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message"),
        user=owner,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]

    try:
        if operation == "unlock":
            annotation, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
            annotation_service.lock_annotation(annotation, version, user=owner)

        headers = {"Authorization": "Basic actor"}
        if operation == "patch":
            response = client.patch(
                f"/api/v2/annotation/{annotation_id}", json={"context": "privilege check"}, headers=headers
            )
        elif operation == "lock":
            response = client.post(f"/api/v2/annotation/{annotation_id}/lock", headers=headers)
        elif operation == "unlock":
            response = client.delete(f"/api/v2/annotation/{annotation_id}/lock", headers=headers)
        else:
            response = client.post(f"/api/v2/annotation/{annotation_id}/recapture", json={}, headers=headers)

        assert response.status_code == expected_status, response.text
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(owner_name)


def test_recapture_hides_target_when_caller_cannot_read_its_current_classification(
    datastore_connection, annotation_target, monkeypatch
):
    owner_name = f"annotation-owner-{get_random_id()}"
    owner = _save_annotation_user(datastore_connection, owner_name)
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"owner": owner})
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message"),
        user=owner,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    target, target_version = datastore_connection.hit.get(annotation_target, as_obj=False, version=True)
    target["classification"] = CLASSIFICATION.RESTRICTED
    datastore_connection.hit.save(annotation_target, target, version=target_version, refresh="wait_for")
    before = datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives()

    try:
        response = client.post(
            f"/api/v2/annotation/{annotation_id}/recapture",
            json={},
            headers={"Authorization": "Basic owner"},
        )

        assert response.status_code == 404
        assert datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives() == before
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(owner_name)


def test_recapture_honors_target_access_filter_even_when_annotation_is_readable(
    datastore_connection, annotation_target, monkeypatch
):
    owner_name = f"annotation-owner-{get_random_id()}"
    owner = _save_annotation_user(datastore_connection, owner_name)
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"owner": owner})
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message"),
        user=owner,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    owner.access_control = f"annotation_id:{annotation_id}"
    before = datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives()

    try:
        response = client.post(
            f"/api/v2/annotation/{annotation_id}/recapture",
            json={},
            headers={"Authorization": "Basic owner"},
        )

        assert response.status_code == 404
        assert datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives() == before
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(owner_name)


def test_recapture_refuses_to_copy_target_data_into_lower_annotation_classification(
    datastore_connection, annotation_target, monkeypatch
):
    owner_name = f"annotation-owner-{get_random_id()}"
    owner = _save_annotation_user(datastore_connection, owner_name, CLASSIFICATION.RESTRICTED)
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"owner": owner})
    created, _ = annotation_service.create_annotation(
        _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message"),
        user=owner,
        ds=datastore_connection,
    )
    annotation_id = created["annotation_id"]
    target, target_version = datastore_connection.hit.get(annotation_target, as_obj=False, version=True)
    target["classification"] = CLASSIFICATION.RESTRICTED
    datastore_connection.hit.save(annotation_target, target, version=target_version, refresh="wait_for")
    before = datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives()

    try:
        response = client.post(
            f"/api/v2/annotation/{annotation_id}/recapture",
            json={},
            headers={"Authorization": "Basic owner"},
        )

        assert response.status_code == 400
        assert "classification:" in response.json["api_error_message"]
        assert "a😀bc" not in response.json["api_error_message"]
        assert datastore_connection.annotation.get(annotation_id, as_obj=True).as_primitives() == before
    finally:
        datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(owner_name)


def test_create_does_not_disclose_unreadable_targets(datastore_connection, login_session, annotation_reader):
    admin, host = login_session
    reader = annotation_reader
    reader_name = reader.headers["Authorization"].removeprefix("Bearer ").partition(":")[0]
    reader_token = create_token(reader_name, ["R", "W"])
    reader.headers["Authorization"] = f"Bearer {reader_name}:{reader_token}"
    event_id = get_random_id()
    datastore_connection.event.save(
        event_id,
        Event({"classification": CLASSIFICATION.RESTRICTED, "howler": {"id": event_id, "hash": "a"}, "tags": ["one"]}),
        refresh="wait_for",
    )
    annotation_id = None
    try:
        url = f"{host}/api/v2/annotation"
        data = {"link": f"$event:{event_id}:tags", "rationale": "A note", "source": {"method": "analyst"}}
        hidden = reader.post(url, json=data)
        missing = reader.post(url, json={**data, "link": f"$event:{get_random_id()}"})
        assert hidden.status_code == missing.status_code == 404
        assert hidden.json()["api_error_message"] == missing.json()["api_error_message"]

        downgrade = admin.post(url, json={**data, "classification": CLASSIFICATION.UNRESTRICTED})
        assert downgrade.status_code == 400, downgrade.text
        assert "classification" in downgrade.json()["api_error_message"]

        # Non-admins cannot create annotations above their own clearance.
        unrestricted_hit_id = get_random_id()
        datastore_connection.hit.save(
            unrestricted_hit_id,
            Hit({"howler": {"id": unrestricted_hit_id, "analytic": "Test", "hash": "a"}}),
            refresh="wait_for",
        )
        try:
            exceed = reader.post(
                url,
                json=_whole_hit_note(unrestricted_hit_id, classification=CLASSIFICATION.RESTRICTED),
            )
            assert exceed.status_code == 400, exceed.text
            assert "classification" in exceed.json()["api_error_message"]
        finally:
            datastore_connection.hit.delete(unrestricted_hit_id)

        response = admin.post(url, json=data)
        assert response.status_code == 201, response.text
        annotation = response.json()["api_response"]
        annotation_id = annotation["annotation_id"]
        assert annotation["classification"] == CLASSIFICATION.RESTRICTED
        assert annotation["value"] == '["one"]'
        assert annotation["snapshot"]["original_state"] == ["one"]
        assert "timestamp" in annotation["target"]
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.event.delete(event_id)


def test_create_requires_read_and_write_privilege(datastore_connection, login_session, annotation_target):
    admin, host = login_session
    url = f"{host}/api/v2/annotation"
    data = _whole_hit_note(annotation_target)
    created_ids = []
    try:
        for privileges, status in ((["W"], 403), (["R"], 403), (["R", "W"], 201)):
            token = create_token("admin", privileges)
            response = admin.post(
                url, json=data, headers={"Authorization": f"Bearer admin:{token}"}, params={"refresh": "wait_for"}
            )
            assert response.status_code == status, response.text
            if status == 201:
                created_ids.append(response.json()["api_response"]["annotation_id"])
        assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == len(
            created_ids
        )
    finally:
        for annotation_id in created_ids:
            datastore_connection.annotation.delete(annotation_id)


def test_create_reserves_analyst_source_and_requires_write_privilege(
    datastore_connection, login_session, annotation_target
):
    admin, host = login_session
    url = f"{host}/api/v2/annotation"
    automation_only_data = User(
        {"uname": "annotation-bot-only", "name": "Annotation bot", "type": ["automation_basic"], "password": "unused"}
        | {"classification": CLASSIFICATION.RESTRICTED}
    ).as_primitives()
    user_service.add_access_control(automation_only_data)
    automation_reader_data = User(
        {
            "uname": "annotation-bot",
            "name": "Annotation bot reader",
            "type": ["user", "automation_basic"],
            "classification": CLASSIFICATION.RESTRICTED,
            "password": "unused",
        }
    ).as_primitives()
    user_service.add_access_control(automation_reader_data)
    datastore_connection.user.save(automation_only_data["uname"], automation_only_data)
    datastore_connection.user.save(automation_reader_data["uname"], automation_reader_data)
    annotation_id = None
    write_annotation_id = None
    only_annotation_id = None
    try:
        analyst = _whole_hit_note(annotation_target)
        read_write_token = create_token("admin", ["R", "W"])
        response = admin.post(url, json=analyst, headers={"Authorization": f"Bearer admin:{read_write_token}"})
        assert response.status_code == 201, response.text
        write_annotation_id = response.json()["api_response"]["annotation_id"]

        # An automation_basic-only account can create non-analyst annotations, but cannot search.
        only_token = create_token(automation_only_data["uname"], ["R", "W"])
        only_headers = {"Authorization": f"Bearer {automation_only_data['uname']}:{only_token}"}
        response = admin.delete(
            f"{url}/{write_annotation_id}/verdict",
            headers=only_headers,
            params={"refresh": "wait_for"},
        )
        assert response.status_code == 404, response.text
        assert not {"value", "snapshot", "log"}.intersection(response.json()["api_response"])

        for path in (write_annotation_id, f"hit/{annotation_target}"):
            response = admin.get(f"{url}/{path}", headers=only_headers)
            assert response.status_code == 403, response.text

        response = admin.post(url, json=analyst, headers=only_headers)
        assert response.status_code == 400, response.text
        assert "source.method" in response.json()["api_error_message"]

        response = admin.post(
            url,
            json=_whole_hit_note(annotation_target, source={"method": "routine", "name": "Feed"}),
            headers=only_headers,
        )
        assert response.status_code == 201, response.text
        only_annotation_id = response.json()["api_response"]["annotation_id"]

        # An automation account with user role and RESTRICTED clearance can create routine annotations.
        reader_token = create_token(automation_reader_data["uname"], ["R", "W"])
        reader_headers = {"Authorization": f"Bearer {automation_reader_data['uname']}:{reader_token}"}
        response = admin.post(
            url,
            json=_whole_hit_note(annotation_target, source={"method": "routine", "name": "Feed"}),
            headers=reader_headers,
            params={"refresh": "wait_for"},
        )
        assert response.status_code == 201, response.text
        annotation = response.json()["api_response"]
        annotation_id = annotation["annotation_id"]
        assert annotation["owner"] == automation_reader_data["uname"]
        assert annotation["source"]["name"] == "Feed"

        # automation_basic-only is denied annotation and hit search without user/admin role.
        query = {"query": f"annotation_id:{annotation_id}"}
        assert admin.get(f"{host}/api/v2/search/annotation", headers=only_headers, params=query).status_code == 403
        assert admin.get(f"{host}/api/v2/search/hit", headers=only_headers, params=query).status_code == 403
        response = admin.get(f"{host}/api/v2/search/annotation", headers=reader_headers, params=query)
        assert response.status_code == 200, response.text
        assert response.json()["api_response"]["total"] == 1
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        if write_annotation_id:
            datastore_connection.annotation.delete(write_annotation_id)
        if only_annotation_id:
            datastore_connection.annotation.delete(only_annotation_id)
        datastore_connection.user.delete(automation_only_data["uname"])
        datastore_connection.user.delete(automation_reader_data["uname"])


def test_automation_owner_can_maintain_own_annotations(datastore_connection, login_session, annotation_target):
    admin, host = login_session
    username = f"annotation-maintainer-{get_random_id()}"
    user_data = User(
        {
            "uname": username,
            "name": "Annotation maintainer",
            "type": ["automation_basic"],
            "classification": CLASSIFICATION.RESTRICTED,
            "password": "unused",
        }
    ).as_primitives()
    user_service.add_access_control(user_data)
    datastore_connection.user.save(username, user_data)
    token = create_token(username, ["R", "W"])
    headers = {"Authorization": f"Bearer {username}:{token}"}
    annotation_id = None

    try:
        response = admin.post(
            f"{host}/api/v2/annotation",
            json=_whole_hit_note(annotation_target, source={"method": "routine", "name": "Feed"}),
            headers=headers,
            params={"refresh": "wait_for"},
        )
        assert response.status_code == 201, response.text
        annotation_id = response.json()["api_response"]["annotation_id"]

        response = admin.patch(
            f"{host}/api/v2/annotation/{annotation_id}", json={"rationale": "Updated by owner"}, headers=headers
        )
        assert response.status_code == 200, response.text

        response = admin.post(f"{host}/api/v2/annotation/{annotation_id}/recapture", headers=headers)
        assert response.status_code == 200, response.text

        response = admin.post(f"{host}/api/v2/annotation/{annotation_id}/lock", headers=headers)
        assert response.status_code == 200, response.text

        response = admin.delete(f"{host}/api/v2/annotation/{annotation_id}/lock", headers=headers)
        assert response.status_code == 403, response.text

        response = admin.delete(f"{host}/api/v2/annotation/{annotation_id}/lock")
        assert response.status_code == 200, response.text

        response = admin.delete(f"{host}/api/v2/annotation", json={"ids": [annotation_id]}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["api_response"]["results"] == [{"annotation_id": annotation_id, "success": True}]
        annotation_id = None
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(username)


def _connect(host, username, token=None):
    ws = create_connection(f"{host.replace('http', 'ws', 1)}/socket/v1/connect", timeout=5)
    ws.send(f"{username}:{token or create_token(username, ['R'])}")
    assert json.loads(ws.recv())["username"] == username
    # A broadcast round trip confirms the server registered the connection's listeners.
    ws.send(json.dumps({"id": get_random_id(), "action": "test", "broadcast": True}))
    assert json.loads(ws.recv())["type"] == "broadcast"
    return ws


def _next_annotation(ws, target_id):
    while True:
        event = json.loads(ws.recv())
        if event["type"] == "annotations" and event["annotation"]["link"]["id"] == target_id:
            return event


def _assert_annotation_skipped(admin, reader, annotation_id):
    marker = get_random_id()
    admin.send(json.dumps({"id": marker, "action": "test", "broadcast": True}))
    while True:
        msg = json.loads(reader.recv())
        if msg["type"] == "broadcast" and msg["event"]["id"] == marker:
            return
        assert msg["type"] != "annotations" or msg["annotation"]["annotation_id"] != annotation_id


def _assert_closed_unauthorized(reader, annotation_id):
    while True:
        frame = reader.recv_frame()
        if frame.opcode == ABNF.OPCODE_CLOSE:
            close_code = struct.unpack("!H", frame.data[:2])[0]
            close_payload = json.loads(frame.data[2:].decode("utf-8"))
            assert close_code == 1008
            assert close_payload["status"] == 401
            assert close_payload["error"] is True
            return
        msg = json.loads(frame.data.decode("utf-8"))
        assert msg["type"] != "annotations" or msg["annotation"]["annotation_id"] != annotation_id


def test_socket_only_delivers_readable_annotations(datastore_connection, login_session, annotation_target):
    session, host = login_session
    reader_user = datastore_connection.user.get("huey")
    original_clearance = reader_user.classification
    original_access_control = reader_user.access_control
    reader_user.classification = CLASSIFICATION.RESTRICTED
    _, reader_user.access_control = user_service.build_access_control(CLASSIFICATION.RESTRICTED)
    datastore_connection.user.save("huey", reader_user)
    reader_token = create_token("huey", ["R"])
    annotation_ids = []
    admin = reader = None
    try:
        admin = _connect(host, "admin")
        reader = _connect(host, "huey", reader_token)
        for classification, access in (
            (CLASSIFICATION.RESTRICTED, "allowed"),
            (CLASSIFICATION.RESTRICTED, "restricted"),
            (CLASSIFICATION.UNRESTRICTED, "allowed"),
        ):
            if access == "restricted":
                reader_user.classification = CLASSIFICATION.UNRESTRICTED
                _, reader_user.access_control = user_service.build_access_control(CLASSIFICATION.UNRESTRICTED)
                datastore_connection.user.save("huey", reader_user)
            response = session.post(
                f"{host}/api/v2/annotation",
                json=_whole_hit_note(annotation_target, classification=classification),
            )
            assert response.status_code == 201, response.text
            annotation = response.json()["api_response"]
            annotation_ids.append(annotation["annotation_id"])
            event = _next_annotation(admin, annotation_target)
            assert event["action"] == "created"
            assert event["annotation"] == annotation
            assert event["version"] == response.headers["ETag"]

            if access == "allowed":
                assert _next_annotation(reader, annotation_target)["annotation"]["annotation_id"] == annotation_ids[-1]
            elif access == "restricted":
                _assert_annotation_skipped(admin, reader, annotation_ids[-1])

        # When the connection credential expires or is revoked, the server closes the socket with 1008 / 401.
        auth_service._get_token_store("huey").remove(reader_token)
        response = session.post(
            f"{host}/api/v2/annotation",
            json=_whole_hit_note(annotation_target, classification=CLASSIFICATION.UNRESTRICTED),
        )
        assert response.status_code == 201, response.text
        annotation_ids.append(response.json()["api_response"]["annotation_id"])
        assert _next_annotation(admin, annotation_target)["annotation"]["annotation_id"] == annotation_ids[-1]
        _assert_closed_unauthorized(reader, annotation_ids[-1])
    finally:
        if admin:
            admin.close()
        if reader:
            reader.close()
        reader_user.classification = original_clearance
        reader_user.access_control = original_access_control
        datastore_connection.user.save("huey", reader_user)
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)


def test_deleted_socket_events_reach_permitted_readers_without_leaking_to_others(
    datastore_connection, login_session, annotation_reader, annotation_target
):
    admin, host = login_session
    allowed_session = annotation_reader
    allowed_name = allowed_session.headers["Authorization"].removeprefix("Bearer ").partition(":")[0]
    allowed_user = datastore_connection.user.get(allowed_name)
    allowed_user.access_control = "owner:admin"
    datastore_connection.user.save(allowed_name, allowed_user, refresh="wait_for")

    denied_name = f"annotation-denied-reader-{get_random_id()}"
    denied_user = _save_annotation_user(datastore_connection, denied_name)
    denied_user.access_control = "owner:never-match"
    datastore_connection.user.save(denied_name, denied_user, refresh="wait_for")

    annotation_id = None
    admin_ws = allowed_ws = denied_ws = None
    try:
        created = admin.post(
            f"{host}/api/v2/annotation",
            json=_whole_hit_note(annotation_target),
            params={"refresh": "wait_for"},
        )
        assert created.status_code == 201, created.text
        annotation = created.json()["api_response"]
        annotation_id = annotation["annotation_id"]

        admin_ws = _connect(host, "admin")
        allowed_ws = _connect(host, allowed_name, create_token(allowed_name, ["R"]))
        denied_ws = _connect(host, denied_name, create_token(denied_name, ["R"]))

        deleted = admin.delete(
            f"{host}/api/v2/annotation",
            json={"ids": [annotation_id]},
            params={"refresh": "wait_for"},
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["api_response"]["results"] == [{"annotation_id": annotation_id, "success": True}]

        admin_event = _next_annotation(admin_ws, annotation_target)
        allowed_event = _next_annotation(allowed_ws, annotation_target)
        assert admin_event["action"] == allowed_event["action"] == "deleted"
        assert (
            admin_event["annotation"]
            == allowed_event["annotation"]
            == {
                "annotation_id": annotation_id,
                "link": annotation["link"],
                "classification": annotation["classification"],
            }
        )
        assert set(admin_event["annotation"]) == {"annotation_id", "link", "classification"}
        _assert_annotation_skipped(admin_ws, denied_ws, annotation_id)
        assert admin.get(f"{host}/api/v2/annotation/{annotation_id}").status_code == 404
    finally:
        if admin_ws:
            admin_ws.close()
        if allowed_ws:
            allowed_ws.close()
        if denied_ws:
            denied_ws.close()
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(denied_name)


def test_random_data_can_seed_annotations(datastore_connection, login_session, annotation_target):
    session, host = login_session
    try:
        create_annotations(datastore_connection, hit_query=f"howler.id:{annotation_target}")
        response = session.get(
            f"{host}/api/v2/search/annotation",
            params={"query": f"link.id:{annotation_target}", "fl": "*"},
        )
        assert response.status_code == 200, response.text
        (item,) = response.json()["api_response"]["items"]
        assert item["source"]["method"] == "routine"
        assert item["link"]["type"] == "hit"
        assert item["entity"]["persona"] == "organization"
        assert item["descriptor"]["framework"] == "Example"
        assert item["opinion"]["rating"]["sign"] in {"concern", "assurance"}
        assert item["efficacy"]["outcome"] == "unknown"
        assert item["source"]["details"] == {"seed": "random_data"}
        assert item["presentation"]["style"] == ["bold"]
        assert item["verdicts"][0]["vote"] == "support"
        assert item["verdicts"][0]["voter"] == "admin"
        assert item["verdicts"][0]["voter"] != item["owner"]
        assert item["log"][0]["explanation"] == "Synthetic annotation seed"
    finally:
        datastore_connection.annotation.delete_by_query(f"link.id:{annotation_target}")


def test_create_accepts_hyphenated_uuid_hit_and_dotted_source_details(datastore_connection, login_session):
    session, host = login_session
    uuid_hit_id = str(uuid4())
    datastore_connection.hit.save(
        uuid_hit_id,
        Hit({"howler": {"id": uuid_hit_id, "analytic": "Sentinel analytic", "hash": "a"}, "message": "hello"}),
        refresh="wait_for",
    )
    annotation_ids = []
    try:
        for link in (f"$hit:{uuid_hit_id}:message", {"type": "hit", "id": uuid_hit_id, "field": "message"}):
            response = session.post(
                f"{host}/api/v2/annotation",
                params={"refresh": "wait_for"},
                json={
                    "link": link,
                    "rationale": "UUID target",
                    "source": {"method": "analyst", "details": {"nested.key": "preserved"}},
                },
            )
            assert response.status_code == 201, response.text
            created = response.json()["api_response"]
            annotation_ids.append(created["annotation_id"])
            assert created["link"]["id"] == uuid_hit_id
            assert created["value"] == "hello"
            assert created["source"]["details"] == {"nested.key": "preserved"}
    finally:
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.hit.delete(uuid_hit_id)


def test_create_reuses_loaded_lookups_for_mitre_descriptor(datastore_connection, annotation_target, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    monkeypatch.setattr(
        config_service,
        "lookups",
        {"tactics": {"TA0001": {"key": "TA0001", "name": "Initial Access"}}, "techniques": {}},
    )
    monkeypatch.setattr(loader, "get_lookups", Mock(side_effect=AssertionError("should reuse config_service.lookups")))

    annotation_id = None
    try:
        response = client.post(
            "/api/v2/annotation",
            json={
                "link": f"$hit:{annotation_target}",
                "descriptor": {
                    "framework": "mitre att&ck",
                    "code": "TA0001",
                    "scope": "tactic",
                    "version": "15",
                    "definition": "Initial access tactic",
                },
                "source": {"method": "analyst"},
            },
            headers={"Authorization": "Basic mocked"},
        )
        assert response.status_code == 201, response.text
        assert response.json is not None
        created = response.json["api_response"]
        annotation_id = created["annotation_id"]
        assert created["descriptor"]["title"] == "Initial Access"
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)


def test_ilm_annotation_create_records_target_index_and_waits_for_refresh(
    datastore_connection, annotation_target, monkeypatch
):
    admin_user = datastore_connection.user.get("admin")
    hit_col = datastore_connection.hit
    ann_col = datastore_connection.annotation

    monkeypatch.setattr(hit_col, "ilm_config", ILMIndexConfig(enabled=True))
    monkeypatch.setattr(ann_col, "ilm_config", ILMIndexConfig(enabled=True))
    save_spy = Mock(wraps=ann_col.save)
    monkeypatch.setattr(ann_col, "save", save_spy)
    monkeypatch.setattr(comms_service, "emit", Mock())

    annotation_id = None
    try:
        created, _ = annotation_service.create_annotation(
            _whole_hit_note(annotation_target),
            user=admin_user,
            ds=datastore_connection,
        )
        annotation_id = created["annotation_id"]
        assert save_spy.call_args.kwargs["refresh"] == "wait_for"
        assert created["snapshot"]["original_version"].startswith(f"{hit_col.index_name}---")
    finally:
        if annotation_id:
            ann_col.delete(annotation_id)


def test_dispatch_cache_scope_deduplicates_identical_credentials_per_event(datastore_connection, monkeypatch):
    app = Flask(__name__)
    token = create_token("admin", ["R"])
    credential = f"admin:{token}"
    user_get_spy = Mock(wraps=datastore_connection.user.get)
    monkeypatch.setattr(datastore_connection.user, "get", user_get_spy)
    monkeypatch.setattr("howler.security.socket.datastore", lambda: datastore_connection)

    lookup_a = _reader_lookup(app, "admin", credential)
    lookup_b = _reader_lookup(app, "admin", credential)

    with dispatch_cache_scope():
        assert lookup_a() is not None
        assert lookup_b() is not None
    assert user_get_spy.call_count == 1

    with dispatch_cache_scope():
        assert lookup_a() is not None
    assert user_get_spy.call_count == 2


def test_reader_lookup_jwt_revalidation_and_error_caching(datastore_connection, monkeypatch):
    from jwt import InvalidTokenError

    from howler.common.exceptions import HowlerException
    from howler.services import jwt_service

    app = Flask(__name__)
    jwt_credential = "header.payload.signature"
    user_get_spy = Mock(wraps=datastore_connection.user.get)
    monkeypatch.setattr(datastore_connection.user, "get", user_get_spy)
    monkeypatch.setattr("howler.security.socket.datastore", lambda: datastore_connection)

    decode_mock = Mock(return_value={"sub": "admin"})
    monkeypatch.setattr(jwt_service, "decode", decode_mock)

    lookup = _reader_lookup(app, "admin", jwt_credential)
    with dispatch_cache_scope():
        assert lookup() is not None
        assert lookup() is not None
    decode_mock.assert_called_once_with(jwt_credential, validate_audience=True)
    assert user_get_spy.call_count == 1

    for exc in (InvalidTokenError("expired"), HowlerException("bad jwks")):
        decode_mock = Mock(side_effect=exc)
        monkeypatch.setattr(jwt_service, "decode", decode_mock)
        user_get_spy.reset_mock()
        with dispatch_cache_scope():
            assert lookup() is None
            assert lookup() is None
        decode_mock.assert_called_once_with(jwt_credential, validate_audience=True)
        user_get_spy.assert_not_called()


def test_target_reclassification_preserves_annotation_classification(datastore_connection, login_session):
    admin, host = login_session
    hit_id = _create_target(datastore_connection, "Sensitive telemetry").howler.id
    reader_uname = f"reader-{get_random_id()}"
    datastore_connection.user.save(
        reader_uname,
        User(
            {
                "uname": reader_uname,
                "name": "Unrestricted Reader",
                "type": ["user"],
                "classification": CLASSIFICATION.UNRESTRICTED,
                "password": "unused",
            }
        ),
    )
    reader_headers = {"Authorization": f"Bearer {reader_uname}:{create_token(reader_uname, ['R'])}"}
    annotation_id = None

    def assert_reader_sees_annotation():
        response = admin.get(f"{host}/api/v2/annotation/{annotation_id}", headers=reader_headers)
        assert response.status_code == 200
        assert response.json()["api_response"]["classification"] == CLASSIFICATION.UNRESTRICTED
        assert response.json()["api_response"]["value"] == "Sensitive telemetry"
        search = admin.get(
            f"{host}/api/v2/search/annotation",
            headers=reader_headers,
            params={"query": f"annotation_id:{annotation_id}"},
        )
        assert search.status_code == 200
        assert search.json()["api_response"]["total"] == 1

    try:
        create_resp = admin.post(
            f"{host}/api/v2/annotation",
            json=_whole_hit_note(hit_id, link=f"$hit:{hit_id}:message"),
            params={"refresh": "wait_for"},
        )
        assert create_resp.status_code == 201, create_resp.text
        annotation_id = create_resp.json()["api_response"]["annotation_id"]
        assert_reader_sees_annotation()

        # Mismatched embedded howler.id is rejected during overwrite.
        mismatch = {"howler": {"id": "other-id"}, "classification": CLASSIFICATION.RESTRICTED}
        mismatch_v1 = admin.put(f"{host}/api/v1/hit/{hit_id}/overwrite", json=mismatch)
        assert mismatch_v1.status_code == 400
        mismatch_v2 = admin.patch(f"{host}/api/v2/ingest/hit/{hit_id}/overwrite", json=mismatch)
        assert mismatch_v2.status_code == 400

        # Reclassifying the target leaves the annotation's own classification readable.
        overwrite_resp = admin.put(
            f"{host}/api/v1/hit/{hit_id}/overwrite",
            json={"classification": CLASSIFICATION.RESTRICTED},
            params={"refresh": "wait_for"},
        )
        assert overwrite_resp.status_code == 200, overwrite_resp.text
        assert_reader_sees_annotation()

        lower_resp = admin.put(
            f"{host}/api/v1/hit/{hit_id}/overwrite",
            json={"classification": CLASSIFICATION.UNRESTRICTED},
            params={"refresh": "wait_for"},
        )
        assert lower_resp.status_code == 200, lower_resp.text
        assert_reader_sees_annotation()
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.hit.delete(hit_id)
        datastore_connection.user.delete(reader_uname)


@pytest.mark.parametrize("delete_path", ["/api/v1/hit", "/api/v2/ingest/hit"])
def test_hit_deletion_removes_linked_annotations(datastore_connection, login_session, delete_path):
    admin, host = login_session
    hit_id = _create_target(datastore_connection).howler.id
    other_hit_id = _create_target(datastore_connection).howler.id
    annotation_id = other_annotation_id = None
    try:
        resp = admin.post(
            f"{host}/api/v2/annotation",
            json=_whole_hit_note(hit_id, link=f"$hit:{hit_id}:message"),
            params={"refresh": "wait_for"},
        )
        assert resp.status_code == 201, resp.text
        annotation_id = resp.json()["api_response"]["annotation_id"]

        other_resp = admin.post(
            f"{host}/api/v2/annotation",
            json=_whole_hit_note(other_hit_id, link=f"$hit:{other_hit_id}:message"),
            params={"refresh": "wait_for"},
        )
        assert other_resp.status_code == 201, other_resp.text
        other_annotation_id = other_resp.json()["api_response"]["annotation_id"]

        delete_resp = admin.delete(f"{host}{delete_path}", json=[hit_id], params={"refresh": "wait_for"})
        assert delete_resp.status_code == 204
        assert admin.get(f"{host}/api/v2/annotation/{annotation_id}").status_code == 404
        search = admin.get(f"{host}/api/v2/search/annotation", params={"query": f"annotation_id:{annotation_id}"})
        assert search.json()["api_response"]["total"] == 0
        assert admin.get(f"{host}/api/v2/annotation/{other_annotation_id}").status_code == 200
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        if other_annotation_id:
            datastore_connection.annotation.delete(other_annotation_id)
        datastore_connection.hit.delete(hit_id)
        datastore_connection.hit.delete(other_hit_id)


def test_event_deletion_removes_only_its_linked_annotations(datastore_connection, login_session):
    admin, host = login_session
    event_id = _create_event_target(datastore_connection)
    other_event_id = _create_event_target(datastore_connection)
    annotation_id = other_annotation_id = None
    try:
        response = admin.post(
            f"{host}/api/v2/annotation",
            json={"link": f"$event:{event_id}", "rationale": "Event note", "source": {"method": "analyst"}},
            params={"refresh": "wait_for"},
        )
        assert response.status_code == 201, response.text
        annotation_id = response.json()["api_response"]["annotation_id"]

        other_response = admin.post(
            f"{host}/api/v2/annotation",
            json={
                "link": f"$event:{other_event_id}",
                "rationale": "Other event note",
                "source": {"method": "analyst"},
            },
            params={"refresh": "wait_for"},
        )
        assert other_response.status_code == 201, other_response.text
        other_annotation_id = other_response.json()["api_response"]["annotation_id"]

        deleted = admin.delete(f"{host}/api/v2/ingest/event", json=[event_id], params={"refresh": "wait_for"})
        assert deleted.status_code == 204
        assert admin.get(f"{host}/api/v2/annotation/{annotation_id}").status_code == 404
        assert admin.get(f"{host}/api/v2/annotation/{other_annotation_id}").status_code == 200
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        if other_annotation_id:
            datastore_connection.annotation.delete(other_annotation_id)
        datastore_connection.event.delete(event_id)
        datastore_connection.event.delete(other_event_id)


def test_deleted_annotation_socket_events_respect_custom_access_control(datastore_connection, login_session):
    admin, host = login_session
    hit_id = _create_target(datastore_connection).howler.id
    annotation_ids: list[str] = []
    reader_name = f"annotation-deleted-reader-{get_random_id()}"
    admin_ws = reader_ws = default_reader_ws = None
    try:
        for rationale in ("Visible deletion", "Hidden deletion"):
            response = admin.post(
                f"{host}/api/v2/annotation",
                json=_whole_hit_note(hit_id, rationale=rationale),
                params={"refresh": "wait_for"},
            )
            assert response.status_code == 201, response.text
            annotation_ids.append(response.json()["api_response"]["annotation_id"])

        reader = User(
            {
                "uname": reader_name,
                "name": "Annotation deletion reader",
                "type": ["user"],
                "classification": CLASSIFICATION.UNRESTRICTED,
                "password": "unused",
            }
        )
        reader.access_control = f'annotation_id:"{annotation_ids[0]}"'
        datastore_connection.user.save(reader_name, reader, refresh="wait_for")
        persisted_reader = datastore_connection.user.get(reader_name)
        _, annotation_version = datastore_connection.annotation.get(annotation_ids[0], as_obj=False, version=True)
        assert user_service.matches_access_control(
            persisted_reader,
            lambda: datastore_connection.annotation,
            annotation_ids[0],
            version=annotation_version,
        )
        admin_ws = _connect(host, "admin")
        reader_ws = _connect(host, reader_name, create_token(reader_name, ["R"]))
        default_reader_ws = _connect(host, "huey")

        deleted = admin.delete(f"{host}/api/v1/hit", json=[hit_id], params={"refresh": "wait_for"})
        assert deleted.status_code == 204

        admin_events = [_next_annotation(admin_ws, hit_id), _next_annotation(admin_ws, hit_id)]
        assert {event["annotation"]["annotation_id"] for event in admin_events} == set(annotation_ids)
        for event in admin_events:
            assert event["action"] == "deleted"
            assert "_authorized_filters" not in event
            assert set(event["annotation"]) == {"annotation_id", "link", "classification"}
            assert event["version"]

        visible_event = _next_annotation(reader_ws, hit_id)
        assert visible_event["action"] == "deleted"
        assert visible_event["annotation"]["annotation_id"] == annotation_ids[0]
        _assert_annotation_skipped(admin_ws, reader_ws, annotation_ids[1])
        default_event = _next_annotation(default_reader_ws, hit_id)
        assert default_event["action"] == "deleted"
        assert default_event["annotation"]["annotation_id"] in annotation_ids
    finally:
        if admin_ws:
            admin_ws.close()
        if reader_ws:
            reader_ws.close()
        if default_reader_ws:
            default_reader_ws.close()
        datastore_connection.user.delete(reader_name)
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.hit.delete(hit_id)


def test_reconciliation_picks_up_a_bulk_target_update(datastore_connection, monkeypatch):
    from howler.cronjobs import annotation_reconciliation

    target = _create_target(datastore_connection, "before")
    hit_id = target.howler.id
    admin = datastore_connection.user.get("admin")
    annotation_id = None
    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", False)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: datastore_connection)
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: datastore_connection)
    monkeypatch.setattr(comms_service, "emit", Mock())

    try:
        annotation, _ = annotation_service.create_annotation(
            _whole_hit_note(hit_id, link=f"$hit:{hit_id}:message"),
            user=admin,
            refresh="wait_for",
            ds=datastore_connection,
        )
        annotation_id = annotation["annotation_id"]
        updated_count = datastore_connection.hit.update_by_query(
            f'howler.id:"{hit_id}"', [(ESCollection.UPDATE_SET, "message", "after")], refresh="wait_for"
        )
        assert updated_count == 1

        annotation_reconciliation.execute()

        assert datastore_connection.annotation.get(annotation_id).stale is True
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.hit.delete(hit_id)
