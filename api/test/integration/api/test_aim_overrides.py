import json
from typing import Any, cast
from uuid import uuid4

import pytest
import requests
from websocket import create_connection

from howler.config import CLASSIFICATION
from howler.datastore.howler_store import HowlerDatastore
from howler.odm import Model
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services.auth_service import create_token


def _create_hit(datastore: HowlerDatastore) -> Hit:
    hit = random_model_obj(cast(Model, Hit))
    hit.classification = CLASSIFICATION.UNRESTRICTED
    hit.howler.aim = None
    datastore.hit.save(hit.howler.id, hit, refresh="wait_for")
    return hit


def _create_event(datastore: HowlerDatastore) -> Event:
    event = random_model_obj(cast(Model, Event))
    event.classification = CLASSIFICATION.UNRESTRICTED
    event.howler.aim = None
    datastore.event.save(event.howler.id, event, refresh="wait_for")
    return event


def _connect_socket(host: str):
    websocket = create_connection(f"{host.replace('http', 'ws', 1)}/socket/v1/connect", timeout=5)
    websocket.send(f"admin:{create_token('admin', ['R'])}")
    assert json.loads(websocket.recv())["username"] == "admin"
    marker = str(uuid4())
    websocket.send(json.dumps({"id": marker, "action": "test", "broadcast": True}))
    while True:
        event = json.loads(websocket.recv())
        if event["type"] == "broadcast" and event["event"]["id"] == marker:
            return websocket


def _record_events_before_broadcast(websocket, marker: str, record_type: str, record_id: str):
    websocket.send(json.dumps({"id": marker, "action": "test", "broadcast": True}))
    record_events = []
    while True:
        socket_event = json.loads(websocket.recv())
        if socket_event["type"] == "broadcast" and socket_event["event"]["id"] == marker:
            return record_events
        if socket_event["type"] == f"{record_type}s" and socket_event[record_type]["howler"]["id"] == record_id:
            record_events.append(socket_event)


def test_hit_update_rejects_tier_override_without_a_reason(
    datastore_connection: HowlerDatastore, login_session: tuple[requests.Session, str]
):
    session, host = login_session
    hit = _create_hit(datastore_connection)

    try:
        response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/update",
            json=[["SET", "howler.aim.tier_override", 6]],
        )

        assert response.status_code == 400
        stored = datastore_connection.hit.get(hit.howler.id, as_obj=False)
        assert stored["howler"].get("aim") is None
    finally:
        datastore_connection.hit.delete(hit.howler.id, refresh="wait_for")


@pytest.mark.parametrize("reason", ["", "   "])
def test_hit_update_rejects_empty_tier_override_reason(
    datastore_connection: HowlerDatastore,
    login_session: tuple[requests.Session, str],
    reason: str,
):
    session, host = login_session
    hit = _create_hit(datastore_connection)

    try:
        response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/update",
            json=[
                ["SET", "howler.aim.tier_override", 6],
                ["SET", "howler.aim.tier_override_reason", reason],
            ],
        )

        assert response.status_code == 400, response.text
        stored = datastore_connection.hit.get(hit.howler.id, as_obj=False)
        assert stored["howler"].get("aim") is None
    finally:
        datastore_connection.hit.delete(hit.howler.id, refresh="wait_for")


def test_hit_update_sets_and_clears_an_override_only_aim_block(
    datastore_connection: HowlerDatastore, login_session: tuple[requests.Session, str]
):
    session, host = login_session
    hit = _create_hit(datastore_connection)

    try:
        response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/update",
            json=[
                ["SET", "howler.aim.tier_override", 6],
                ["SET", "howler.aim.tier_override_reason", "urgent investigation"],
            ],
        )

        assert response.status_code == 200, response.text
        stored = datastore_connection.hit.get(hit.howler.id, as_obj=False)
        assert stored["howler"]["aim"] == {
            "tier_override": 6,
            "tier_override_reason": "urgent investigation",
            "tier": 6,
        }
        assert "tier_override" in stored["howler"]["log"][-1]["explanation"]

        readback_response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/overwrite",
            json=stored,
        )
        assert readback_response.status_code == 200, readback_response.text

        override_overwrite_response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/overwrite",
            json={"howler": {"aim": {"tier_override": 5, "tier_override_reason": "unauthorized path"}}},
        )
        assert override_overwrite_response.status_code == 400

        clear_response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/update",
            json=[["DELETE", "howler.aim", "tier_override"]],
        )

        assert clear_response.status_code == 200, clear_response.text
        cleared = datastore_connection.hit.get(hit.howler.id, as_obj=False)
        assert cleared["howler"].get("aim") is None
        assert "tier_override" in cleared["howler"]["log"][-1]["explanation"]
    finally:
        datastore_connection.hit.delete(hit.howler.id, refresh="wait_for")


@pytest.mark.parametrize("value", [True, 6.0, "6", -1, 7])
def test_hit_update_rejects_non_integer_or_out_of_range_tier_override(
    datastore_connection: HowlerDatastore,
    login_session: tuple[requests.Session, str],
    value: object,
):
    session, host = login_session
    hit = _create_hit(datastore_connection)

    try:
        response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/update",
            json=[
                ["SET", "howler.aim.tier_override", value],
                ["SET", "howler.aim.tier_override_reason", "invalid tier value"],
            ],
        )

        assert response.status_code == 400, response.text
        stored = datastore_connection.hit.get(hit.howler.id, as_obj=False)
        assert stored["howler"].get("aim") is None
    finally:
        datastore_connection.hit.delete(hit.howler.id, refresh="wait_for")


@pytest.mark.parametrize(
    "operation",
    [
        ["SET", "howler.aim.score", 99],
        ["SET", "howler.aim", {"score": 99}],
        ["SET", "howler", {"aim": {"score": 99}}],
    ],
)
def test_hit_update_rejects_computed_aim_in_dotted_nested_and_parent_forms(
    datastore_connection: HowlerDatastore,
    login_session: tuple[requests.Session, str],
    operation: list[Any],
):
    session, host = login_session
    hit = _create_hit(datastore_connection)

    try:
        response = session.put(
            f"{host}/api/v1/hit/{hit.howler.id}/update",
            json=[operation],
        )

        assert response.status_code == 400, response.text
        stored = datastore_connection.hit.get(hit.howler.id, as_obj=False)
        assert stored["howler"].get("aim") is None
    finally:
        datastore_connection.hit.delete(hit.howler.id, refresh="wait_for")


@pytest.mark.parametrize("record_type", ["hit", "event"])
def test_v2_ingest_overwrite_sets_and_clears_tier_override(
    datastore_connection: HowlerDatastore,
    login_session: tuple[requests.Session, str],
    record_type: str,
):
    session, host = login_session
    record = _create_hit(datastore_connection) if record_type == "hit" else _create_event(datastore_connection)
    collection = datastore_connection.hit if record_type == "hit" else datastore_connection.event
    websocket = _connect_socket(host)

    try:
        response = session.patch(
            f"{host}/api/v2/ingest/{record_type}/{record.howler.id}/overwrite",
            json={"howler": {"aim": {"tier_override": 6, "tier_override_reason": "urgent investigation"}}},
        )

        assert response.status_code == 200, response.text
        stored = collection.get(record.howler.id, as_obj=False)
        assert stored["howler"]["aim"] == {
            "tier_override": 6,
            "tier_override_reason": "urgent investigation",
            "tier": 6,
        }
        assert "urgent investigation" in stored["howler"]["log"][-1]["explanation"]

        record_events = _record_events_before_broadcast(websocket, str(uuid4()), record_type, record.howler.id)
        assert len(record_events) == 1
        assert record_events[0][record_type]["howler"]["aim"]["tier_override"] == 6

        reason_response = session.patch(
            f"{host}/api/v2/ingest/{record_type}/{record.howler.id}/overwrite",
            json={"howler.aim.tier_override_reason": "reviewed by automation"},
        )
        assert reason_response.status_code == 200, reason_response.text
        updated = collection.get(record.howler.id, as_obj=False)
        assert updated["howler"]["aim"]["tier_override"] == 6
        assert updated["howler"]["aim"]["tier_override_reason"] == "reviewed by automation"
        reason_events = _record_events_before_broadcast(websocket, str(uuid4()), record_type, record.howler.id)
        assert len(reason_events) == 1
        assert reason_events[0][record_type]["howler"]["aim"]["tier_override_reason"] == "reviewed by automation"

        clear_response = session.patch(
            f"{host}/api/v2/ingest/{record_type}/{record.howler.id}/overwrite",
            json={"howler.aim.tier_override": None},
        )

        assert clear_response.status_code == 200, clear_response.text
        cleared = collection.get(record.howler.id, as_obj=False)
        assert cleared["howler"].get("aim") is None
        assert "cleared" in cleared["howler"]["log"][-1]["explanation"].lower()
        clear_events = _record_events_before_broadcast(websocket, str(uuid4()), record_type, record.howler.id)
        assert len(clear_events) == 1
        assert "aim" not in clear_events[0][record_type]["howler"]
    finally:
        websocket.close()
        collection.delete(record.howler.id, refresh="wait_for")


@pytest.mark.parametrize("route", ["v1-hit", "v2-hit", "v2-event"])
@pytest.mark.parametrize(
    "aim_input",
    [
        {"howler.aim.score": 5},
        {"howler.aim": {"score": 5}},
        {"howler": {"analytic": "Test analytic", "aim": {"score": 5}}},
    ],
)
def test_record_creation_rejects_client_aim(
    datastore_connection: HowlerDatastore,
    login_session: tuple[requests.Session, str],
    route: str,
    aim_input: dict[str, Any],
):
    del datastore_connection
    session, host = login_session
    payload = {"howler": {"analytic": "Test analytic", "hash": "a" * 64}, **aim_input}
    if route == "v1-hit":
        response = session.post(f"{host}/api/v1/hit/", json=[payload])
    else:
        index = "hit" if route == "v2-hit" else "event"
        response = session.post(f"{host}/api/v2/ingest/{index}", json=[payload])

    assert response.status_code == 400, response.text


def test_tool_ingest_rejects_client_aim(
    datastore_connection: HowlerDatastore, login_session: tuple[requests.Session, str]
):
    del datastore_connection
    session, host = login_session
    response = session.post(
        f"{host}/api/v1/tools/test-tool/hits",
        json={"map": {"score": ["howler.aim.score"]}, "hits": [{"score": 5}]},
    )

    assert response.status_code == 400, response.text
