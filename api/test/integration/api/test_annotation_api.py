import json
import struct
from contextlib import closing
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


@pytest.fixture
def annotation_target(datastore_connection):
    hit_id = _create_target(datastore_connection).howler.id
    try:
        yield hit_id
    finally:
        # Deletes by query conflict with documents the test already deleted until the index is refreshed.
        datastore_connection.annotation.refresh_all()
        datastore_connection.annotation.delete_by_query(f"link.id:{hit_id}")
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
    errors = response.json()["api_response"]["errors"]
    assert set(errors) == {"1"}
    assert "link.field" in errors["1"]
    assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == 0


def _two_notes(hit_id):
    return [_whole_hit_note(hit_id), _whole_hit_note(hit_id, context="Second")]


def test_bulk_create_writes_once_and_emits_one_event_per_annotation(
    datastore_connection, annotation_target, monkeypatch, emit
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    bulk = Mock(wraps=datastore_connection.annotation.bulk)
    target_multiget = Mock(wraps=datastore_connection.hit.multiget)
    enqueue = Mock()
    monkeypatch.setattr(datastore_connection.annotation, "bulk", bulk)
    monkeypatch.setattr(datastore_connection.hit, "multiget", target_multiget)
    monkeypatch.setattr(annotation_queue_service, "enqueue_targets", enqueue)

    response = client.post("/api/v2/annotation", json=_two_notes(annotation_target))

    assert response.status_code == 201, response.json
    annotation_ids = [annotation["annotation_id"] for annotation in response.json["api_response"]]
    assert len(annotation_ids) == 2
    assert bulk.call_count == 1
    assert target_multiget.call_args_list
    assert all(call.args[0] == [annotation_target] for call in target_multiget.call_args_list)
    enqueue.assert_called_once_with([{"type": "hit", "id": annotation_target}])
    assert [event.args[1]["action"] for event in emit.call_args_list] == ["created", "created"]
    assert {event.args[1]["annotation"]["annotation_id"] for event in emit.call_args_list} == set(annotation_ids)
    assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == 2


@pytest.mark.parametrize(
    "failure", ["partial-write", "partial-write-then-error", "version-multiget", "final-target-multiget"]
)
def test_bulk_create_removes_writes_when_a_step_fails(
    datastore_connection, annotation_target, monkeypatch, emit, failure
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotations, hits = datastore_connection.annotation, datastore_connection.hit
    real_bulk = annotations.bulk
    error = RuntimeError("bulk create step failed")

    def partial_bulk(plan, refresh=None):
        partial_plan = annotations.get_bulk_plan()
        partial_plan.operations = plan.operations[:2]
        assert real_bulk(partial_plan, refresh=refresh)
        plan.written_ids = partial_plan.written_ids
        if failure == "partial-write-then-error":
            raise error
        return False

    if failure == "version-multiget":
        monkeypatch.setattr(annotations, "multiget", Mock(side_effect=error))
    elif failure == "final-target-multiget":
        # The first read validates the targets; the second runs after the annotations are written.
        loaded = hits.multiget([annotation_target], as_dictionary=True, as_obj=False, version=True)
        monkeypatch.setattr(hits, "multiget", Mock(side_effect=[loaded, error]))
    else:
        monkeypatch.setattr(annotations, "bulk", partial_bulk)

    response = client.post("/api/v2/annotation", json=_two_notes(annotation_target))

    assert response.status_code == 500
    assert annotations.search(f"link.id:{annotation_target}", rows=0)["total"] == 0
    emit.assert_not_called()


def test_bulk_create_returns_indexed_errors_when_a_target_disappears(
    datastore_connection, annotation_target, monkeypatch, emit
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    real_bulk = datastore_connection.annotation.bulk

    def delete_target_after_write(plan, refresh=None):
        succeeded = real_bulk(plan, refresh=refresh)
        datastore_connection.hit.delete(annotation_target, refresh="wait_for")
        return succeeded

    monkeypatch.setattr(datastore_connection.annotation, "bulk", delete_target_after_write)
    response = client.post("/api/v2/annotation", json=_two_notes(annotation_target))

    assert response.status_code == 400
    errors = response.json["api_response"]["errors"]
    assert set(errors) == {"0", "1"}
    assert all("target does not exist" in error for error in errors.values())
    assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == 0
    emit.assert_not_called()


def test_bulk_create_marks_annotations_stale_when_a_target_changes_during_the_write(
    datastore_connection, annotation_target, monkeypatch, emit
):
    unchanged_id = _create_target(datastore_connection).howler.id
    real_bulk = datastore_connection.annotation.bulk

    def change_target_after_write(plan, refresh=None):
        succeeded = real_bulk(plan, refresh=refresh)
        target = datastore_connection.hit.get(annotation_target)
        target.message = "changed while the annotations were being written"
        datastore_connection.hit.save(annotation_target, target, refresh="wait_for")
        return succeeded

    monkeypatch.setattr(datastore_connection.annotation, "bulk", change_target_after_write)
    try:
        created, errors = annotation_service.create_annotations(
            [_whole_hit_note(hit_id, link=f"$hit:{hit_id}:message") for hit_id in (annotation_target, unchanged_id)],
            user=datastore_connection.user.get("admin"),
            ds=datastore_connection,
        )

        assert errors == {}
        assert [annotation["stale"] for annotation in created] == [True, False]
        payloads = [call.args[1] for call in emit.call_args_list]
        assert [payload["annotation"]["stale"] for payload in payloads] == [True, False]
        for payload in payloads:
            stored, version = datastore_connection.annotation.get(payload["annotation"]["annotation_id"], version=True)
            assert stored.stale is payload["annotation"]["stale"]
            assert payload["version"] == version
    finally:
        datastore_connection.annotation.delete_by_query(f"link.id:{unchanged_id}")
        datastore_connection.hit.delete(unchanged_id)


def test_bulk_create_respects_the_configured_limit(datastore_connection, annotation_target, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    monkeypatch.setattr(annotation_service.config.system, "annotation_bulk_create_limit", 1)

    response = client.post("/api/v2/annotation", json=_two_notes(annotation_target))

    assert response.status_code == 400
    assert "maximum of 1" in response.json["api_error_message"]
    assert datastore_connection.annotation.search(f"link.id:{annotation_target}", rows=0)["total"] == 0


def _post_annotation(session, host, data, **kwargs):
    response = session.post(f"{host}/api/v2/annotation", json=data, params={"refresh": "wait_for"}, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()["api_response"]


def _read(session, url, **params):
    response = session.get(url, params=params)
    assert response.status_code == 200, response.text
    return response.json()["api_response"]


def test_list_annotations_by_record_pages_sorts_and_filters_by_field(login_session, annotation_target):
    session, host = login_session
    ordered_ids = sorted(
        _post_annotation(session, host, _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:{field}"))[
            "annotation_id"
        ]
        for field in ("message", "howler.analytic", "howler.hash")
    )
    url = f"{host}/api/v2/annotation/hit/{annotation_target}"

    first_page = _read(session, url, rows=2, sort="annotation_id asc")
    assert first_page["total"] == 3
    assert [item["annotation_id"] for item in first_page["items"]] == ordered_ids[:2]
    second_page = _read(session, url, offset=1, rows=2, sort="annotation_id asc")
    assert [item["annotation_id"] for item in second_page["items"]] == ordered_ids[1:]

    filtered = _read(session, url, field="message", fl="annotation_id,link.*")
    assert filtered["total"] == 1
    assert filtered["items"][0]["link"]["field"] == "message"
    assert set(filtered["items"][0]) == {"annotation_id", "link"}


def _restrict_target(datastore_connection, hit_id):
    target = datastore_connection.hit.get(hit_id, as_obj=False)
    target["classification"] = CLASSIFICATION.RESTRICTED
    datastore_connection.hit.save(hit_id, target, refresh="wait_for")


def test_list_annotations_by_record_hides_unreadable_targets(
    datastore_connection, host, annotation_reader, annotation_target
):
    _restrict_target(datastore_connection, annotation_target)

    for target_id in (annotation_target, get_random_id()):
        assert annotation_reader.get(f"{host}/api/v2/annotation/hit/{target_id}").status_code == 404


def test_annotation_metadata_is_opt_in_filtered_and_supported_for_hits_and_events(
    datastore_connection, login_session, annotation_reader, annotation_target
):
    admin, host = login_session
    event_id = get_random_id()
    datastore_connection.event.save(
        event_id, Event({"howler": {"id": event_id, "hash": "a"}, "tags": ["event-tag"]}), refresh="wait_for"
    )
    hit_note = _whole_hit_note(annotation_target, link=f"$hit:{annotation_target}:message")
    event_note = _whole_hit_note(event_id, link=f"$event:{event_id}")
    restricted = {"classification": CLASSIFICATION.RESTRICTED}

    def search(index, record_id, **params):
        result = _read(annotation_reader, f"{host}/api/v2/search/{index}", query=f"howler.id:{record_id}", **params)
        (item,) = result["items"]
        return item

    try:
        readable_ids = [
            _post_annotation(admin, host, {**hit_note, "context": context})["annotation_id"]
            for context in ("First", "Second")
        ]
        readable_event_id = _post_annotation(admin, host, event_note)["annotation_id"]
        for note in (hit_note, event_note):
            _post_annotation(admin, host, {**note, **restricted})

        hit_url = f"{host}/api/v1/hit/{annotation_target}"
        plain_hit = _read(annotation_reader, hit_url)
        assert "__annotations" not in plain_hit
        annotations = _read(
            annotation_reader, hit_url, metadata="annotations", fl="annotation_id,link.*,classification,created"
        )["__annotations"]
        assert [annotation["annotation_id"] for annotation in annotations] == readable_ids
        assert annotations == sorted(annotations, key=lambda annotation: annotation["created"])
        assert set(annotations[0]) == {"annotation_id", "link", "classification", "created"}
        assert annotations[0]["link"].get("field") == "message", annotations[0]
        assert _read(annotation_reader, hit_url) == plain_hit

        plain_item = search("hit", annotation_target)
        assert "__annotations" not in plain_item
        annotations = search("hit", annotation_target, metadata="annotations")["__annotations"]
        assert annotations == sorted(annotations, key=lambda annotation: annotation["created"])
        assert not {"log", "original_state", "original_version"}.intersection(annotations[0])
        projected = search("hit", annotation_target, metadata="annotations", fl="howler.id,annotation_id")
        assert set(projected["__annotations"][0]) == {"annotation_id"}
        record_only = search("hit", annotation_target, metadata="annotations", fl="howler.id")
        assert record_only["__annotations"] == [{}, {}]
        for paging in ({}, {"deep_paging_id": "*"}):
            item = search("hit", annotation_target, metadata="annotations", fl="annotation_id", **paging)
            assert set(item) - {"__index"} == {"__annotations"}
            assert [annotation["annotation_id"] for annotation in item["__annotations"]] == readable_ids
        assert search("hit", annotation_target) == plain_item

        event_annotations = search("event", event_id, metadata="annotations")["__annotations"]
        assert [annotation["annotation_id"] for annotation in event_annotations] == [readable_event_id]
    finally:
        datastore_connection.annotation.delete_by_query(f"link.id:{event_id}")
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
        return actor if isinstance(actor, tuple) else (actor, ["R", "W"])

    monkeypatch.setattr(auth_service, "basic_auth", Mock(side_effect=authenticate))
    monkeypatch.setattr(annotation_service, "datastore", lambda: datastore_connection)
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Basic {next(iter(users))}"  # Requests default to the first user.
    return client


def _as(username):
    return {"Authorization": f"Basic {username}"}


@pytest.fixture
def emit(monkeypatch):
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)
    return emit


def _assert_updated_event(emit, response):
    assert response.headers["ETag"]
    assert emit.call_args.args == (
        "annotations",
        {"action": "updated", "annotation": response.json["api_response"], "version": response.headers["ETag"]},
    )


@pytest.fixture
def make_user(datastore_connection):
    """Create users with unique names, deleting them after the test."""
    usernames = []

    def create(**fields):
        username = f"annotation-user-{get_random_id()}"
        values = {"uname": username, "name": username, "type": ["user"], "password": "unused", **fields}
        user_data = User(values).as_primitives()
        user_service.add_access_control(user_data)
        datastore_connection.user.save(username, user_data, refresh="wait_for")
        usernames.append(username)
        return User(user_data)

    yield create
    for username in usernames:
        datastore_connection.user.delete(username)


@pytest.fixture
def annotate(datastore_connection, annotation_target):
    """Create an annotation on the target, owned by admin by default, and return its ID."""

    def create(owner=None, **fields):
        created, _ = annotation_service.create_annotation(
            _whole_hit_note(annotation_target, **fields),
            user=owner or datastore_connection.user.get("admin"),
            ds=datastore_connection,
        )
        return created["annotation_id"]

    return create


def _append_annotation_verdict(datastore_connection, annotation_id, **fields):
    annotation, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
    annotation.verdicts.append(AnnotationVerdict({"vote": "support", "voter": "reviewer", **fields}))
    datastore_connection.annotation.save(annotation_id, annotation, version=version, refresh="wait_for")


def _lock(datastore_connection, annotation_id, owner):
    annotation, version = datastore_connection.annotation.get(annotation_id, as_obj=True, version=True)
    annotation_service.lock_annotation(annotation, version, user=owner)


def test_automation_account_can_replace_a_vote_on_a_locked_annotation(
    datastore_connection, annotate, monkeypatch, emit, make_user
):
    bot = make_user(type=["automation_basic"], classification=CLASSIFICATION.RESTRICTED)
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"bot": bot})
    annotation_id = annotate()
    _lock(datastore_connection, annotation_id, datastore_connection.user.get("admin"))
    # Seed the bot's previous vote as outdated to verify that replacement revives it.
    _append_annotation_verdict(datastore_connection, annotation_id, voter=bot.uname, outdated=True)

    forged = {"voter": "forged", "timestamp": "2000-01-01T00:00:00Z", "outdated": True}
    response = client.put(
        f"/api/v2/annotation/{annotation_id}/verdict",
        json={"vote": "refute", "rationale": "Changed evidence", **forged},
    )

    assert response.status_code == 200, response.json
    updated = response.json["api_response"]
    assert updated["snapshot"]["locked"] is True
    (verdict,) = updated["verdicts"]
    assert verdict.pop("timestamp") != forged["timestamp"]
    assert verdict == {"vote": "refute", "voter": bot.uname, "rationale": "Changed evidence", "outdated": False}
    assert updated["modified_by"] == bot.uname
    log = updated["log"][-1]
    assert "verdict" in log["key"]
    assert (log["user"], log["previous_value"], log["new_value"]) == (bot.uname, "support", "refute")
    _assert_updated_event(emit, response)


def test_annotation_owner_cannot_vote(datastore_connection, annotate, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate()

    response = client.put(f"/api/v2/annotation/{annotation_id}/verdict", json={"vote": "support"})

    assert response.status_code == 403
    assert datastore_connection.annotation.get(annotation_id).verdicts == []


def test_vote_write_survives_socket_delivery_failure(datastore_connection, annotate, monkeypatch, emit, make_user):
    peer = make_user()
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"peer": peer})
    annotation_id = annotate()
    emit.side_effect = RuntimeError("socket unavailable")

    response = client.put(f"/api/v2/annotation/{annotation_id}/verdict", json={"vote": "support"})

    assert response.status_code == 200, response.json
    saved = datastore_connection.annotation.get(annotation_id)
    assert [(verdict.voter, verdict.vote) for verdict in saved.verdicts] == [(peer.uname, "support")]


def test_verdict_removal_is_scoped_and_admins_can_remove_others(
    datastore_connection, annotate, monkeypatch, emit, make_user
):
    admin, peer, other = datastore_connection.user.get("admin"), make_user(), make_user()
    client = _mocked_annotation_client(
        datastore_connection, monkeypatch, {"admin": admin, "peer": peer, "other": other}
    )
    url = f"/api/v2/annotation/{annotate()}/verdict"
    assert client.put(url, json={"vote": "support"}, headers=_as("peer")).status_code == 200
    emit.reset_mock()

    assert client.delete(f"{url}/{peer.uname}", headers=_as("other")).status_code == 403
    other_removal = client.delete(url, headers=_as("other"))
    assert other_removal.status_code == 200, other_removal.json
    assert [verdict["voter"] for verdict in other_removal.json["api_response"]["verdicts"]] == [peer.uname]
    emit.assert_not_called()

    for actor, removal_url, username in (("peer", url, peer.uname), ("admin", f"{url}/{peer.uname}", "admin")):
        assert client.put(url, json={"vote": "refute"}, headers=_as("peer")).status_code == 200
        removal = client.delete(removal_url, headers=_as(actor))
        assert removal.status_code == 200, removal.json
        assert removal.json["api_response"]["verdicts"] == []
        assert removal.json["api_response"]["log"][-1]["user"] == username
        _assert_updated_event(emit, removal)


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


INSIGHT = {
    "opinion": {
        "criteria": "behaviour",
        "sentiment": "suspicious",
        "factor": "review",
        "rating": {"sign": "concern", "scale": 2},
        "confidence": 0.5,
    },
    "efficacy": {"outcome": "partial"},
    "entity": {"persona": "user", "name": "Analyst"},
    "descriptor": {
        "scope": "technique",
        "title": "Example",
        "code": "T1000",
        "framework": "Example",
        "version": "1",
        "definition": "Example descriptor",
    },
}
CHANGED_INSIGHT = {
    "opinion": {
        "criteria": "statistics",
        "sentiment": "anomalous",
        "factor": "New factor",
        "rating": {"sign": "concern", "scale": 3},
    },
    "efficacy": {"outcome": "failed", "value": 0.01},
    "entity": {"persona": "system", "name": "New entity"},
    "descriptor": {**INSIGHT["descriptor"], "scope": "procedure", "title": "New title", "code": "X-1"},
}


def test_patch_replaces_insight_blocks_and_updates_plain_fields(datastore_connection, annotate, monkeypatch, emit):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate(
        **INSIGHT,
        context="Old context",
        source={"method": "analyst", "details": {"old": True}},
        presentation={"style": ["bold"], "icon": "mdi:old", "tooltip": "Old tooltip"},
    )

    response = client.patch(
        f"/api/v2/annotation/{annotation_id}",
        json={
            **CHANGED_INSIGHT,
            "context": "Updated context",
            "rationale": "Updated rationale",
            "presentation": {"style": ["italic"], "icon": "mdi:new"},
            "source": {"details": {"nested.key": "preserved"}},
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["ETag"]
    updated = response.json["api_response"]
    assert updated["context"] == "Updated context"
    assert updated["rationale"] == "Updated rationale"
    assert updated["opinion"]["label"] == "statistics:anomalous.new factor"
    assert updated["opinion"]["weight"] == 9.0
    assert updated["opinion"]["confidence"] == 1.0
    assert updated["efficacy"] == {"outcome": "failed", "value": 0.5}
    assert updated["entity"] == CHANGED_INSIGHT["entity"]
    assert updated["descriptor"]["title"] == "New title"
    assert updated["presentation"]["style"] == ["italic"]
    assert updated["presentation"]["icon"] == "mdi:new"
    assert updated["presentation"].get("tooltip") != "Old tooltip"
    assert updated["source"]["details"] == {"nested.key": "preserved"}
    assert updated["owner"] == updated["modified_by"] == "admin"
    (log,) = updated["log"]
    assert "opinion" in log["key"]


def test_patch_null_removes_optional_fields_and_ignores_server_computed_values(
    datastore_connection, annotation_target, annotate, monkeypatch
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    optional = {**INSIGHT, "context": "Optional", "presentation": {"style": ["bold"], "icon": "mdi:note"}}
    annotation_id = annotate(
        **optional,
        link=f"$hit:{annotation_target}:message",
        source={"method": "analyst", "details": {"discard": True}},
    )
    url = f"/api/v2/annotation/{annotation_id}"
    created = client.get(url).json["api_response"]

    response = client.patch(
        url,
        json={
            **dict.fromkeys(optional),
            "source": {"details": None},
            "value": "forged",
            "stale": True,
            "stale_checked": "forged",
        },
    )

    assert response.status_code == 200, response.text
    updated = response.json["api_response"]
    assert [field for field in optional if updated.get(field) is not None] == []
    assert updated["source"].get("details") is None
    assert updated["rationale"] == "A note"
    assert updated["stale"] is False
    assert (updated["value"], updated["stale_checked"]) == (created["value"], created["stale_checked"])

    for body, error in (
        ({"owner": "forged"}, "owner"),
        ({"source": {"method": "routine"}}, "source.method"),
        # The merged annotation is validated, and it now has no other insight left.
        ({"rationale": None}, "at least one of opinion, descriptor, entity or rationale"),
    ):
        rejected = client.patch(url, json=body)
        assert rejected.status_code == 400, rejected.text
        assert error in rejected.json["api_error_message"]
    assert datastore_connection.annotation.get(annotation_id).rationale == "A note"


def test_patch_classification_can_only_be_raised_explicitly(datastore_connection, annotate, monkeypatch):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate(classification=CLASSIFICATION.UNRESTRICTED)
    url = f"/api/v2/annotation/{annotation_id}"

    raised = client.patch(url, json={"classification": CLASSIFICATION.RESTRICTED})
    assert raised.status_code == 200, raised.text
    assert raised.json["api_response"]["classification"] == CLASSIFICATION.RESTRICTED
    assert "classification" in raised.json["api_response"]["log"][0]["key"]

    lowered = client.patch(url, json={"classification": CLASSIFICATION.UNRESTRICTED})
    assert lowered.status_code == 400
    assert "classification" in lowered.json["api_error_message"]
    saved = datastore_connection.annotation.get(annotation_id, as_obj=False)
    assert saved["classification"] == CLASSIFICATION.RESTRICTED


def test_owner_can_lock_admin_can_unlock_and_each_change_is_logged(
    datastore_connection, annotate, monkeypatch, emit, make_user
):
    owner, admin = make_user(), datastore_connection.user.get("admin")
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"owner": owner, "admin": admin})
    url = f"/api/v2/annotation/{annotate(owner)}"
    emit.reset_mock()

    lock = client.post(f"{url}/lock")
    assert lock.status_code == 200, lock.text
    assert lock.json["api_response"]["snapshot"]["locked"] is True
    _assert_updated_event(emit, lock)

    for blocked in (client.patch(url, json={"context": "locked edit"}), client.post(f"{url}/recapture", json={})):
        assert blocked.status_code == 409
        assert blocked.json["api_error_message"] == "annotation is locked"

    unlock = client.delete(f"{url}/lock", headers=_as("admin"))
    assert unlock.status_code == 200, unlock.text
    unlocked = unlock.json["api_response"]
    assert unlocked["snapshot"]["locked"] is False
    assert [(entry["user"], entry["explanation"]) for entry in unlocked["log"]] == [
        (owner.uname, "Locked annotation"),
        ("admin", "Unlocked annotation"),
    ]
    assert emit.call_count == 2


def test_recapture_updates_range_value_and_log_but_preserves_original_snapshot(
    datastore_connection, annotation_target, annotate, monkeypatch, emit
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate(link=f"$hit:{annotation_target}:message:0-2", opinion=INSIGHT["opinion"])
    _append_annotation_verdict(datastore_connection, annotation_id)
    target = datastore_connection.hit.get(annotation_target)
    target.message = "changed value"
    datastore_connection.hit.save(annotation_target, target, refresh="wait_for")

    response = client.post(f"/api/v2/annotation/{annotation_id}/recapture", json={"start": 2, "end": 7})

    assert response.status_code == 200, response.text
    recaptured = response.json["api_response"]
    assert recaptured["link"]["ref"] == f"$hit:{annotation_target}:message:2-7"
    assert recaptured["value"] == "anged"
    assert recaptured["stale"] is False
    assert recaptured["snapshot"]["original_state"] == "a😀bc"
    (log,) = recaptured["log"]
    assert (log["previous_value"], log["new_value"], log["user"]) == ("a😀", "anged", "admin")
    assert recaptured["verdicts"][0]["outdated"] is True
    _assert_updated_event(emit, response)


@pytest.mark.parametrize("field", [*CHANGED_INSIGHT, "context"])
def test_patch_marks_verdicts_outdated_only_for_meaning_changes(datastore_connection, annotate, monkeypatch, field):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate(**INSIGHT)
    _append_annotation_verdict(datastore_connection, annotation_id)

    response = client.patch(
        f"/api/v2/annotation/{annotation_id}", json={field: CHANGED_INSIGHT.get(field, "Non-meaning edit")}
    )

    assert response.status_code == 200, response.text
    assert response.json["api_response"]["verdicts"][0]["outdated"] is (field != "context")


def test_delete_returns_per_id_permission_results_and_minimal_socket_payload(
    datastore_connection, annotate, monkeypatch, emit, make_user
):
    users = {"admin": datastore_connection.user.get("admin"), "other": make_user()}
    client = _mocked_annotation_client(datastore_connection, monkeypatch, users)
    owner = make_user()
    annotation_ids = [annotate(owner), annotate(owner, context="Second")]
    stored = [datastore_connection.annotation.get(key, as_obj=False, version=True) for key in annotation_ids]
    emit.reset_mock()

    denied = client.delete("/api/v2/annotation", json={"ids": annotation_ids[:1]}, headers=_as("other"))
    assert denied.status_code == 200, denied.text
    (denied_result,) = denied.json["api_response"]["results"]
    assert (denied_result["annotation_id"], denied_result["success"]) == (annotation_ids[0], False)
    assert "owner or an admin" in denied_result["error"]
    assert datastore_connection.annotation.get(annotation_ids[0]) is not None
    emit.assert_not_called()

    deleted = client.delete("/api/v2/annotation", json={"ids": [*annotation_ids, get_random_id()]})
    assert deleted.status_code == 200, deleted.text
    *successes, missing = deleted.json["api_response"]["results"]
    assert successes == [{"annotation_id": key, "success": True} for key in annotation_ids]
    assert missing["success"] is False
    assert "does not exist" in missing["error"]
    assert [datastore_connection.annotation.get(key) for key in annotation_ids] == [None, None]
    events = {call.args[1]["annotation"]["annotation_id"]: call.args for call in emit.call_args_list}
    assert set(events) == set(annotation_ids)
    for annotation, version in stored:
        event_name, event = events[annotation["annotation_id"]]
        assert event_name == "annotations"
        assert isinstance(event.pop("_authorized_filters"), list)
        assert event == {
            "action": "deleted",
            "annotation": {key: annotation[key] for key in ("annotation_id", "link", "classification")},
            "version": version,
        }


def test_delete_keeps_annotations_when_their_socket_events_cannot_be_prepared(
    datastore_connection, annotate, monkeypatch, emit
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate()
    emit.reset_mock()
    monkeypatch.setattr(
        annotation_service.annotation_deletion_service,
        "capture_deleted_annotations",
        Mock(side_effect=RuntimeError("capture failed")),
    )

    response = client.delete("/api/v2/annotation", json={"ids": [annotation_id]})

    assert response.status_code == 500
    assert datastore_connection.annotation.get(annotation_id) is not None
    emit.assert_not_called()


def test_version_conflicts_are_reported_without_changing_the_annotation(
    datastore_connection, annotate, monkeypatch, emit
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate()
    emit.reset_mock()
    for method in ("save", "delete"):
        monkeypatch.setattr(datastore_connection.annotation, method, Mock(side_effect=VersionConflictException()))

    patched = client.patch(f"/api/v2/annotation/{annotation_id}", json={"context": "will conflict"})
    assert patched.status_code == 409
    assert patched.json["api_error_message"] == "Annotation version conflict"

    deleted = client.delete("/api/v2/annotation", json={"ids": [annotation_id]})
    assert deleted.status_code == 200
    assert deleted.json["api_response"]["results"] == [
        {"annotation_id": annotation_id, "success": False, "error": "Annotation version conflict"}
    ]
    assert datastore_connection.annotation.get(annotation_id, as_obj=False).get("context") is None
    emit.assert_not_called()


def _mutate(client, operation, annotation_id, headers, patch):
    if operation == "delete":
        return client.delete("/api/v2/annotation", json={"ids": [annotation_id]}, headers=headers)
    method, path, body = {
        "patch": ("PATCH", "", patch),
        "vote": ("PUT", "/verdict", {"vote": "support"}),
        "lock": ("POST", "/lock", None),
        "unlock": ("DELETE", "/lock", None),
        "recapture": ("POST", "/recapture", {}),
    }[operation]
    return client.open(f"/api/v2/annotation/{annotation_id}{path}", method=method, json=body, headers=headers)


@pytest.mark.parametrize("actor", ["owner", "admin", "other"])
@pytest.mark.parametrize(
    ("operation", "allowed"),
    [
        ("patch", {"owner", "admin"}),
        ("delete", {"owner", "admin"}),
        ("lock", {"owner"}),
        ("unlock", {"admin"}),
        ("recapture", {"owner", "admin"}),
    ],
)
def test_annotation_mutation_permissions_for_each_route(
    datastore_connection, annotation_target, annotate, monkeypatch, make_user, operation, allowed, actor
):
    owner = make_user()
    users = {"owner": owner, "other": make_user(), "admin": datastore_connection.user.get("admin")}
    client = _mocked_annotation_client(datastore_connection, monkeypatch, users)
    annotation_id = annotate(owner, link=f"$hit:{annotation_target}:message")
    if operation == "unlock":
        _lock(datastore_connection, annotation_id, owner)

    response = _mutate(client, operation, annotation_id, _as(actor), {"context": "Permission check"})

    if operation == "delete":
        assert response.status_code == 200, response.text
        assert response.json["api_response"]["results"][0]["success"] is (actor in allowed)
    elif actor in allowed:
        assert response.status_code == 200, response.text
        assert response.json["api_response"]
    else:
        assert response.status_code == 403, response.text
        assert "only" in response.json["api_error_message"].lower()


@pytest.mark.parametrize("operation", ["patch", "lock", "unlock", "recapture"])
def test_stale_if_match_rejects_every_single_annotation_mutation_even_noops(
    datastore_connection, annotate, monkeypatch, emit, operation
):
    client = _mocked_annotation_client(datastore_connection, monkeypatch)
    annotation_id = annotate()
    if operation == "lock":
        _lock(datastore_connection, annotation_id, datastore_connection.user.get("admin"))
    before = datastore_connection.annotation.get(annotation_id, as_obj=False)
    emit.reset_mock()

    response = _mutate(client, operation, annotation_id, {"If-Match": "not-the-current-version"}, {})

    assert response.status_code == 409, response.text
    assert response.json["api_error_message"] == "Annotation version conflict"
    assert datastore_connection.annotation.get(annotation_id, as_obj=False) == before
    emit.assert_not_called()


@pytest.mark.parametrize("operation", ["patch", "lock", "unlock", "recapture", "vote"])
@pytest.mark.parametrize("privilege", ["R", "W"])
def test_single_annotation_mutations_require_read_and_write_privileges(
    datastore_connection, annotate, monkeypatch, make_user, operation, privilege
):
    owner = make_user()
    # The actor could make the change with both privileges.
    actor = datastore_connection.user.get("admin") if operation in ("unlock", "vote") else owner
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"actor": (actor, [privilege])})
    annotation_id = annotate(owner)
    if operation == "unlock":
        _lock(datastore_connection, annotation_id, owner)
    before = datastore_connection.annotation.get(annotation_id, as_obj=False)

    response = _mutate(client, operation, annotation_id, None, {"context": "privilege check"})

    assert response.status_code == 403, response.text
    assert datastore_connection.annotation.get(annotation_id, as_obj=False) == before


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ("malformed-body", 400),
        ("unreadable-target-classification", 404),
        ("target-access-filter", 404),
        ("annotation-classification-too-low", 400),
    ],
)
def test_rejected_recapture_leaves_the_annotation_unchanged(
    datastore_connection, annotation_target, annotate, monkeypatch, make_user, reason, status
):
    cleared = reason == "annotation-classification-too-low"
    owner = make_user(classification=CLASSIFICATION.RESTRICTED if cleared else CLASSIFICATION.UNRESTRICTED)
    client = _mocked_annotation_client(datastore_connection, monkeypatch, {"owner": owner})
    annotation_id = annotate(owner, link=f"$hit:{annotation_target}:message")
    if reason == "target-access-filter":
        owner.access_control = f"annotation_id:{annotation_id}"
    elif reason != "malformed-body":
        _restrict_target(datastore_connection, annotation_target)
    before = datastore_connection.annotation.get(annotation_id, as_obj=False)

    response = client.post(
        f"/api/v2/annotation/{annotation_id}/recapture",
        data="{invalid" if reason == "malformed-body" else "{}",
        content_type="application/json",
    )

    assert response.status_code == status
    if cleared:
        assert "classification:" in response.json["api_error_message"]
        assert "a😀bc" not in response.json["api_error_message"]
    assert datastore_connection.annotation.get(annotation_id, as_obj=False) == before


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


def test_automation_owner_can_maintain_own_annotations(login_session, annotation_target, make_user):
    admin, host = login_session
    username = make_user(type=["automation_basic"], classification=CLASSIFICATION.RESTRICTED).uname
    headers = {"Authorization": f"Bearer {username}:{create_token(username, ['R', 'W'])}"}
    note = _whole_hit_note(annotation_target, source={"method": "routine", "name": "Feed"})
    annotation_id = _post_annotation(admin, host, note, headers=headers)["annotation_id"]
    url = f"{host}/api/v2/annotation/{annotation_id}"

    for method, path, body, status in (
        ("PATCH", "", {"rationale": "Updated by owner"}, 200),
        ("POST", "/recapture", None, 200),
        ("POST", "/lock", None, 200),
        ("DELETE", "/lock", None, 403),
    ):
        response = admin.request(method, f"{url}{path}", json=body, headers=headers)
        assert response.status_code == status, response.text
    assert admin.delete(f"{url}/lock").status_code == 200

    response = admin.delete(f"{host}/api/v2/annotation", json={"ids": [annotation_id]}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["api_response"]["results"] == [{"annotation_id": annotation_id, "success": True}]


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
    annotation_id = None
    try:
        resp = admin.post(
            f"{host}/api/v2/annotation",
            json=_whole_hit_note(hit_id, link=f"$hit:{hit_id}:message"),
            params={"refresh": "wait_for"},
        )
        assert resp.status_code == 201, resp.text
        annotation_id = resp.json()["api_response"]["annotation_id"]

        delete_resp = admin.delete(f"{host}{delete_path}", json=[hit_id], params={"refresh": "wait_for"})
        assert delete_resp.status_code == 204
        assert admin.get(f"{host}/api/v2/annotation/{annotation_id}").status_code == 404
        search = admin.get(f"{host}/api/v2/search/annotation", params={"query": f"annotation_id:{annotation_id}"})
        assert search.json()["api_response"]["total"] == 0
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.hit.delete(hit_id)


@pytest.mark.parametrize(
    ("target_type", "delete_path"),
    [("hit", "/api/v1/hit"), ("hit", "/api/v2/ingest/hit"), ("event", "/api/v2/ingest/event")],
)
def test_record_deletion_removes_only_its_linked_annotations(
    datastore_connection, login_session, target_type, delete_path
):
    admin, host = login_session
    model = Hit if target_type == "hit" else Event
    target_ids = [get_random_id(), get_random_id()]
    try:
        annotation_urls = []
        for target_id in target_ids:
            record = model({"howler": {"id": target_id, "analytic": "Test analytic", "hash": "a"}})
            datastore_connection[target_type].save(target_id, record, refresh="wait_for")
            note = _whole_hit_note(target_id, link=f"${target_type}:{target_id}")
            annotation_urls.append(f"{host}/api/v2/annotation/{_post_annotation(admin, host, note)['annotation_id']}")

        deleted = admin.delete(f"{host}{delete_path}", json=target_ids[:1], params={"refresh": "wait_for"})
        assert deleted.status_code == 204
        assert [admin.get(url).status_code for url in annotation_urls] == [404, 200]
    finally:
        for target_id in target_ids:
            datastore_connection.annotation.delete_by_query(f"link.id:{target_id}")
            datastore_connection[target_type].delete(target_id)


@pytest.mark.parametrize("delete_path", ["/api/v2/annotation", "/api/v1/hit"])
def test_deleted_annotation_socket_events_respect_custom_access_control(
    datastore_connection, login_session, annotation_target, make_user, delete_path
):
    admin, host = login_session
    annotations = [_post_annotation(admin, host, note) for note in _two_notes(annotation_target)]
    visible_id, hidden_id = annotation_ids = [annotation["annotation_id"] for annotation in annotations]
    reader = make_user()
    reader.access_control = f'annotation_id:"{visible_id}"'
    datastore_connection.user.save(reader.uname, reader, refresh="wait_for")

    with (
        closing(_connect(host, "admin")) as admin_ws,
        closing(_connect(host, reader.uname)) as reader_ws,
        closing(_connect(host, "huey")) as default_reader_ws,
    ):
        body = {"ids": annotation_ids} if delete_path == "/api/v2/annotation" else [annotation_target]
        deleted = admin.delete(f"{host}{delete_path}", json=body, params={"refresh": "wait_for"})
        assert deleted.ok, deleted.text

        events = {}
        for event in (_next_annotation(admin_ws, annotation_target), _next_annotation(admin_ws, annotation_target)):
            assert event["action"] == "deleted"
            assert "_authorized_filters" not in event
            assert event["version"]
            events[event["annotation"]["annotation_id"]] = event["annotation"]
        assert events == {
            annotation["annotation_id"]: {key: annotation[key] for key in ("annotation_id", "link", "classification")}
            for annotation in annotations
        }

        visible_event = _next_annotation(reader_ws, annotation_target)
        assert (visible_event["action"], visible_event["annotation"]) == ("deleted", events[visible_id])
        _assert_annotation_skipped(admin_ws, reader_ws, hidden_id)
        default_event = _next_annotation(default_reader_ws, annotation_target)
        assert default_event["action"] == "deleted"
        assert default_event["annotation"]["annotation_id"] in annotation_ids


def test_reconciliation_picks_up_a_bulk_target_update(
    datastore_connection, annotation_target, annotate, monkeypatch, emit
):
    from howler.cronjobs import annotation_reconciliation

    monkeypatch.setattr(annotation_queue_service.config.system.annotation_queue, "enabled", False)
    monkeypatch.setattr(annotation_queue_service, "datastore", lambda: datastore_connection)
    monkeypatch.setattr(annotation_reconciliation, "datastore", lambda: datastore_connection)
    annotation_id = annotate(link=f"$hit:{annotation_target}:message")
    updated_count = datastore_connection.hit.update_by_query(
        f'howler.id:"{annotation_target}"', [(ESCollection.UPDATE_SET, "message", "after")], refresh="wait_for"
    )
    assert updated_count == 1

    annotation_reconciliation.execute()

    assert datastore_connection.annotation.get(annotation_id).stale is True
