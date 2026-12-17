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
from howler.datastore.exceptions import VersionConflictException
from howler.odm.models.config import ILMIndexConfig
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.odm.random_data import create_annotations
from howler.security.socket import _reader_lookup, reader_lookup_scope
from howler.services import annotation_service, auth_service, comms_service, config_service
from howler.services.auth_service import create_token
from howler.utils.uid import get_random_id


@pytest.fixture
def annotation_target(datastore_connection):
    hit_id = get_random_id()
    collection = datastore_connection.hit
    collection.save(
        hit_id,
        Hit({"howler": {"id": hit_id, "analytic": "Test analytic", "hash": "a"}, "message": "a😀bc"}),
        refresh="wait_for",
    )
    try:
        yield hit_id
    finally:
        collection.delete(hit_id)


@pytest.fixture
def annotation_reader(datastore_connection):
    username = f"annotation-reader-{get_random_id()}"
    user = User({"uname": username, "name": "Annotation reader", "type": ["user"], "password": "unused"})
    datastore_connection.user.save(username, user)
    try:
        token = create_token(username, ["R", "W"])
        with requests.Session() as session:
            session.headers["Authorization"] = f"Bearer {username}:{token}"
            yield session
    finally:
        datastore_connection.user.delete(username)


def _whole_hit_note(hit_id, **fields):
    return {"link": f"$hit:{hit_id}", "rationale": "A note", "source": {"method": "analyst"}, **fields}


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
        assert (
            item["snapshot"]["original_version"]
            == datastore_connection.hit.get_if_exists(annotation_target, version=True)[1]
        )

        for session, count in ((admin, 2), (reader, 1)):
            response = session.get(f"{host}/api/v2/search/count/annotation", params={"query": query})
            assert response.status_code == 200, response.text
            assert response.json()["api_response"] == {"count": count}
            response = session.get(f"{host}/api/v2/search/facet/annotation", params={"query": query, "fields": "owner"})
            assert response.status_code == 200, response.text
            assert response.json()["api_response"] == {"owner": {"admin": count}}

        # The admin's stored filter applies to hits even in a mixed-index request.
        admin_user = datastore_connection.user.get("admin")
        original_filter = admin_user.access_control
        admin_user.access_control = f"howler.id:{get_random_id()}"
        datastore_connection.user.save("admin", admin_user)
        mixed_params = {"query": f"howler.id:{annotation_target} OR {query}", "sort": "timestamp desc"}
        mixed_url = f"{host}/api/v2/search/hit,annotation"
        try:
            response = admin.get(mixed_url, params=mixed_params)
            assert response.status_code == 200, response.text
            assert {entry["annotation_id"] for entry in response.json()["api_response"]["items"]} == set(annotation_ids)
            response = admin.get(
                f"{host}/api/v2/search/facet/hit,annotation",
                params={"query": mixed_params["query"], "fields": "classification"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["api_response"]["classification"] == {
                CLASSIFICATION.UNRESTRICTED: 1,
                CLASSIFICATION.RESTRICTED: 1,
            }
            scroll = admin.get(mixed_url, params={**mixed_params, "deep_paging_id": "*", "rows": 1})
            assert scroll.status_code == 200, scroll.text
            token = scroll.json()["api_response"]["next_deep_paging_id"]
            admin_user.access_control = "howler.id:*"
            datastore_connection.user.save("admin", admin_user)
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


def test_create_conflict_does_not_emit_annotation(datastore_connection, annotation_target, monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-annotation-key"
    app.register_blueprint(annotation_api)
    user = datastore_connection.user.get("admin")
    monkeypatch.setattr(auth_service, "basic_auth", Mock(return_value=(user, ["R", "W"])))
    monkeypatch.setattr(annotation_service, "datastore", lambda: datastore_connection)
    monkeypatch.setattr(datastore_connection.annotation, "save", Mock(side_effect=VersionConflictException()))
    emit = Mock()
    monkeypatch.setattr(comms_service, "emit", emit)

    response = app.test_client().post(
        "/api/v2/annotation",
        json=_whole_hit_note(annotation_target),
        headers={"Authorization": "Basic mocked"},
    )
    assert response.status_code == 409, response.text
    emit.assert_not_called()


def test_create_does_not_disclose_unreadable_targets(datastore_connection, login_session, annotation_reader):
    admin, host = login_session
    reader = annotation_reader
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


def test_create_reserves_analyst_source_and_requires_target_read_and_write_privileges(
    datastore_connection, login_session, annotation_target
):
    admin, host = login_session
    url = f"{host}/api/v2/annotation"
    automation = User(
        {"uname": "annotation-bot", "name": "Annotation bot", "type": ["automation_basic"], "password": "unused"}
    )
    datastore_connection.user.save(automation.uname, automation)
    annotation_id = None
    try:
        analyst = _whole_hit_note(annotation_target)
        for privilege in ("R", "W"):
            token = create_token("admin", [privilege])
            response = admin.post(url, json=analyst, headers={"Authorization": f"Bearer admin:{token}"})
            assert response.status_code == 403, response.text

        automation_token = create_token(automation.uname, ["R", "W"])
        headers = {"Authorization": f"Bearer {automation.uname}:{automation_token}"}
        response = admin.post(url, json=analyst, headers=headers)
        assert response.status_code == 400, response.text
        assert "source.method" in response.json()["api_error_message"]

        response = admin.post(
            url,
            json=_whole_hit_note(annotation_target, source={"method": "routine", "name": "Feed"}),
            headers=headers,
            params={"refresh": "wait_for"},
        )
        assert response.status_code == 201, response.text
        annotation = response.json()["api_response"]
        annotation_id = annotation["annotation_id"]
        assert annotation["owner"] == automation.uname
        assert annotation["source"]["name"] == "Feed"
        query = {"query": f"annotation_id:{annotation_id}"}
        response = admin.get(f"{host}/api/v2/search/annotation", headers=headers, params=query)
        assert response.status_code == 200, response.text
        assert response.json()["api_response"]["total"] == 1
        assert admin.get(f"{host}/api/v2/search/hit", headers=headers, params=query).status_code == 403
    finally:
        if annotation_id:
            datastore_connection.annotation.delete(annotation_id)
        datastore_connection.user.delete(automation.uname)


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
    reader_user.classification = CLASSIFICATION.RESTRICTED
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
        datastore_connection.user.save("huey", reader_user)
        for annotation_id in annotation_ids:
            datastore_connection.annotation.delete(annotation_id)


def test_random_data_can_seed_annotations(datastore_connection, login_session, annotation_target):
    session, host = login_session
    try:
        create_annotations(datastore_connection, hit_query=f"howler.id:{annotation_target}")
        response = session.get(f"{host}/api/v2/search/annotation", params={"query": f"link.id:{annotation_target}"})
        assert response.status_code == 200, response.text
        (item,) = response.json()["api_response"]["items"]
        assert item["source"]["method"] == "routine"
        assert item["link"]["type"] == "hit"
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
    app = Flask(__name__)
    app.secret_key = "test-annotation-lookups"
    app.register_blueprint(annotation_api)
    user = datastore_connection.user.get("admin")
    monkeypatch.setattr(auth_service, "basic_auth", Mock(return_value=(user, ["R", "W"])))
    monkeypatch.setattr(annotation_service, "datastore", lambda: datastore_connection)
    monkeypatch.setattr(
        config_service,
        "lookups",
        {"tactics": {"TA0001": {"key": "TA0001", "name": "Initial Access"}}, "techniques": {}},
    )
    monkeypatch.setattr(loader, "get_lookups", Mock(side_effect=AssertionError("should reuse config_service.lookups")))

    annotation_id = None
    try:
        response = app.test_client().post(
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


def test_ilm_annotation_create_uses_realtime_target_get_and_wait_for_refresh(
    datastore_connection, annotation_target, monkeypatch
):
    admin_user = datastore_connection.user.get("admin")
    hit_col = datastore_connection.hit
    ann_col = datastore_connection.annotation

    monkeypatch.setattr(hit_col, "ilm_config", ILMIndexConfig(enabled=True))
    monkeypatch.setattr(hit_col, "_get_ilm_index_names", lambda: [hit_col.index_name])
    monkeypatch.setattr(
        hit_col,
        "get_if_exists",
        Mock(side_effect=AssertionError("ILM target lookup should read physical rollover index directly")),
    )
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


def test_reader_lookup_scope_deduplicates_identical_credentials_per_event(datastore_connection, monkeypatch):
    app = Flask(__name__)
    token = create_token("admin", ["R"])
    credential = f"admin:{token}"
    user_get_spy = Mock(wraps=datastore_connection.user.get_if_exists)
    monkeypatch.setattr(datastore_connection.user, "get_if_exists", user_get_spy)
    monkeypatch.setattr("howler.security.socket.datastore", lambda: datastore_connection)

    lookup_a = _reader_lookup(app, "admin", credential)
    lookup_b = _reader_lookup(app, "admin", credential)

    with reader_lookup_scope():
        assert lookup_a() is not None
        assert lookup_b() is not None
    assert user_get_spy.call_count == 1

    with reader_lookup_scope():
        assert lookup_a() is not None
    assert user_get_spy.call_count == 2
