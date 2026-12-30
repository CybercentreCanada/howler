import json
from typing import Any
from uuid import uuid4

import pytest
from websocket import create_connection

from howler.config import CLASSIFICATION
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services.auth_service import create_token

OVERRIDE = {"tier_override": 6, "tier_override_reason": "urgent investigation"}


@pytest.fixture
def make_record(datastore_connection):
    """Save records without AIM values, deleting them after the test."""
    saved = []

    def create(record_type: str) -> str:
        record: Any = random_model_obj(Hit if record_type == "hit" else Event)
        record.classification = CLASSIFICATION.UNRESTRICTED
        record.howler.aim = None
        datastore_connection[record_type].save(record.howler.id, record, refresh="wait_for")
        saved.append((record_type, record.howler.id))
        return record.howler.id

    yield create
    for record_type, record_id in saved:
        datastore_connection[record_type].delete(record_id, refresh="wait_for")


def _events_before_broadcast(websocket, record_type: str, record_id: str) -> list[dict[str, Any]]:
    marker = str(uuid4())
    websocket.send(json.dumps({"id": marker, "action": "test", "broadcast": True}))
    records = []
    while True:
        event = json.loads(websocket.recv())
        if event["type"] == "broadcast" and event["event"]["id"] == marker:
            return records
        if event["type"] == f"{record_type}s" and event[record_type]["howler"]["id"] == record_id:
            records.append(event[record_type])


@pytest.fixture
def websocket(host):
    websocket = create_connection(f"{host.replace('http', 'ws', 1)}/socket/v1/connect", timeout=5)
    try:
        websocket.send(f"admin:{create_token('admin', ['R'])}")
        assert json.loads(websocket.recv())["username"] == "admin"
        # A broadcast round trip confirms the server registered the connection's listeners.
        _events_before_broadcast(websocket, "hit", "")
        yield websocket
    finally:
        websocket.close()


@pytest.mark.parametrize(
    "operations",
    [
        [["SET", "howler.aim.tier_override", 6]],
        *(
            [["SET", "howler.aim.tier_override", 6], ["SET", "howler.aim.tier_override_reason", reason]]
            for reason in ("", "   ")
        ),
        *(
            [["SET", "howler.aim.tier_override", value], ["SET", "howler.aim.tier_override_reason", "invalid value"]]
            for value in (True, 6.0, "6", -1, 7)
        ),
        [["SET", "howler.aim.score", 99]],
        [["SET", "howler.aim", {"score": 99}]],
        [["SET", "howler", {"aim": {"score": 99}}]],
    ],
)
def test_hit_update_rejects_invalid_overrides_and_computed_fields(
    datastore_connection, login_session, make_record, operations
):
    session, host = login_session
    hit_id = make_record("hit")

    response = session.put(f"{host}/api/v1/hit/{hit_id}/update", json=operations)

    assert response.status_code == 400, response.text
    assert datastore_connection.hit.get(hit_id, as_obj=False)["howler"].get("aim") is None


def test_hit_update_sets_and_clears_an_override_only_aim_block(datastore_connection, login_session, make_record):
    session, host = login_session
    hit_id = make_record("hit")
    url = f"{host}/api/v1/hit/{hit_id}"

    response = session.put(f"{url}/update", json=[["SET", f"howler.aim.{key}", OVERRIDE[key]] for key in OVERRIDE])
    assert response.status_code == 200, response.text
    stored = datastore_connection.hit.get(hit_id, as_obj=False)
    assert stored["howler"]["aim"] == {**OVERRIDE, "tier": 6}
    assert "tier_override" in stored["howler"]["log"][-1]["explanation"]

    readback = session.put(f"{url}/overwrite", json=stored)
    assert readback.status_code == 200, readback.text
    changed = {"howler": {"aim": {"tier_override": 5, "tier_override_reason": "unauthorized path"}}}
    assert session.put(f"{url}/overwrite", json=changed).status_code == 400

    response = session.put(f"{url}/update", json=[["DELETE", "howler.aim", "tier_override"]])
    assert response.status_code == 200, response.text
    cleared = datastore_connection.hit.get(hit_id, as_obj=False)
    assert cleared["howler"].get("aim") is None
    assert "tier_override" in cleared["howler"]["log"][-1]["explanation"]


@pytest.mark.parametrize("record_type", ["hit", "event"])
def test_v2_ingest_overwrite_sets_and_clears_tier_override(
    datastore_connection, login_session, make_record, websocket, record_type
):
    session, host = login_session
    record_id = make_record(record_type)
    reason = "reviewed by automation"

    for payload, expected_aim, explanation in (
        ({"howler": {"aim": OVERRIDE}}, {**OVERRIDE, "tier": 6}, OVERRIDE["tier_override_reason"]),
        (
            {"howler.aim.tier_override_reason": reason},
            {"tier_override": 6, "tier_override_reason": reason, "tier": 6},
            reason,
        ),
        ({"howler.aim.tier_override": None}, None, "cleared"),
    ):
        response = session.patch(f"{host}/api/v2/ingest/{record_type}/{record_id}/overwrite", json=payload)

        assert response.status_code == 200, response.text
        stored = datastore_connection[record_type].get(record_id, as_obj=False)
        assert stored["howler"].get("aim") == expected_aim
        assert explanation in stored["howler"]["log"][-1]["explanation"]
        (event,) = _events_before_broadcast(websocket, record_type, record_id)
        assert event["howler"].get("aim") == expected_aim


@pytest.mark.parametrize("path", ["v1/hit/", "v2/ingest/hit", "v2/ingest/event"])
@pytest.mark.parametrize(
    "aim_input",
    [
        {"howler.aim.score": 5},
        {"howler.aim": {"score": 5}},
        {"howler": {"analytic": "Test analytic", "aim": {"score": 5}}},
    ],
)
def test_record_creation_rejects_client_aim(login_session, path, aim_input):
    session, host = login_session
    payload = {"howler": {"analytic": "Test analytic", "hash": "a" * 64}, **aim_input}

    response = session.post(f"{host}/api/{path}", json=[payload])

    assert response.status_code == 400, response.text


def test_tool_ingest_rejects_client_aim(login_session):
    session, host = login_session
    response = session.post(
        f"{host}/api/v1/tools/test-tool/hits",
        json={"map": {"score": ["howler.aim.score"]}, "hits": [{"score": 5}]},
    )

    assert response.status_code == 400, response.text
