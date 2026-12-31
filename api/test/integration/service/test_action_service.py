import json
import logging

import pytest

from howler.common import loader
from howler.datastore.howler_store import HowlerDatastore
from howler.helper.hit import Status
from howler.models.action import Action
from howler.sample_data.helper import generate_useful_hit
from howler.sample_data.random_data import create_users, wipe_users
from howler.services import action_service


def test_process_action_batch_create_trigger(datastore_connection: HowlerDatastore, caplog):
    """process_action_batch should execute matching actions on a batch of hits."""
    lookups = loader.get_lookups()
    wipe_users(datastore_connection)
    create_users(datastore_connection)
    users = datastore_connection.user.search("*:*")["items"]
    user = next(u for u in users if "automation_basic" in u.type)

    test_hit = generate_useful_hit(lookups, users, False)
    test_hit.howler.assessment = None
    test_hit.howler.escalation = "alert"
    test_hit.howler.status = Status.OPEN
    test_hit.howler.analytic = "test_batch_create"
    datastore_connection.hit.save(test_hit.howler.id, test_hit)

    datastore_connection.action.wipe()

    action = Action.model_validate(
        {
            "triggers": ["create"],
            "name": "Test batch create action",
            "owner": "admin",
            "query": "howler.id:*",
            "operations": [
                {
                    "operation_id": "add_label",
                    "data_json": json.dumps({"category": "generic", "label": "batch_created"}),
                }
            ],
        }
    )
    datastore_connection.action.save(action.action_id, action)
    datastore_connection.action.commit()
    datastore_connection.hit.commit()

    batch = [
        {"hit_ids": [test_hit.howler.id], "uname": user.uname},
    ]

    with caplog.at_level(logging.INFO):
        action_service.process_action_batch("create", batch)

    assert f"Running action {action.action_id} on bulk query" in caplog.text

    datastore_connection.hit.commit()
    updated_hit = datastore_connection.hit.get(test_hit.howler.id)
    assert "batch_created" in updated_hit.howler.labels.generic

    datastore_connection.hit.delete(test_hit.howler.id)
    datastore_connection.action.delete(action.action_id)


def test_process_action_batch_refreshes_unsearchable_hits(datastore_connection: HowlerDatastore):
    """Legacy unrefreshed queue items must be searchable before actions run."""
    ds = datastore_connection
    users = ds.user.search("*:*")["items"]
    user = next(u for u in users if "automation_basic" in u.type)
    hit = generate_useful_hit(loader.get_lookups(), users, False)
    hit.howler.analytic = "test_batch_refresh"
    action = Action.model_validate(
        {
            "triggers": ["create"],
            "name": "Test unrefreshed queued hit",
            "owner": "admin",
            "query": f"howler.id:{hit.howler.id}",
            "operations": [
                {
                    "operation_id": "add_label",
                    "data_json": json.dumps({"category": "generic", "label": "batch_refreshed"}),
                }
            ],
        }
    )
    ds.action.save(action.action_id, action, refresh="wait_for")
    ds.hit.commit()
    indices = ds.hit.datastore.client.indices
    index = ds.hit.index_name
    original_interval = indices.get_settings(index=index)[index]["settings"]["index"].get("refresh_interval")
    indices.put_settings(index=index, settings={"index.refresh_interval": "-1"})
    try:
        ds.hit.save(hit.howler.id, hit, refresh="false")
        assert ds.hit.search(f"howler.id:{hit.howler.id}")["total"] == 0

        action_service.process_action_batch("create", [{"hit_ids": [hit.howler.id], "uname": user.uname}])

        updated = ds.hit.get(hit.howler.id)
        assert "batch_refreshed" in updated.howler.labels.generic
    finally:
        indices.put_settings(index=index, settings={"index.refresh_interval": original_interval})
        ds.hit.delete(hit.howler.id)
        ds.action.delete(action.action_id)


def test_process_action_batch_no_matching_action(
    datastore_connection: HowlerDatastore, caplog: pytest.LogCaptureFixture
):
    """Ignore nonmatching triggers and queries without applying an action."""
    lookups = loader.get_lookups()
    wipe_users(datastore_connection)
    create_users(datastore_connection)
    users = datastore_connection.user.search("*:*")["items"]
    user = next(u for u in users if "automation_basic" in u.type)

    test_hit = generate_useful_hit(lookups, users, False)
    test_hit.howler.analytic = "test_batch_no_match"
    datastore_connection.hit.save(test_hit.howler.id, test_hit)

    datastore_connection.action.wipe()

    action = Action.model_validate(
        {
            "triggers": ["promote"],
            "name": "Test batch no match",
            "owner": "admin",
            "query": "howler.id:nonexistent_id_12345",
            "operations": [
                {
                    "operation_id": "add_label",
                    "data_json": json.dumps({"category": "generic", "label": "should_not_appear"}),
                }
            ],
        }
    )
    datastore_connection.action.save(action.action_id, action)
    datastore_connection.action.commit()
    datastore_connection.hit.commit()

    batch = [
        {"hit_ids": [test_hit.howler.id], "uname": user.uname},
    ]

    with caplog.at_level(logging.DEBUG):
        action_service.process_action_batch("create", batch)

    # A promote action should not fire on a create trigger batch.
    assert f"Running action {action.action_id}" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        action_service.process_action_batch("promote", batch)

    # A matching trigger still skips an action whose query matches no hits.
    assert f"Running action {action.action_id}" not in caplog.text

    datastore_connection.hit.commit()
    updated_hit = datastore_connection.hit.get(test_hit.howler.id)
    assert "should_not_appear" not in (updated_hit.howler.labels.generic or [])

    datastore_connection.hit.delete(test_hit.howler.id)
    datastore_connection.action.delete(action.action_id)


def test_process_action_batch_coalesces_duplicates(datastore_connection: HowlerDatastore, caplog):
    """Two queue items for same trigger/user should be coalesced into one bulk call."""
    lookups = loader.get_lookups()
    wipe_users(datastore_connection)
    create_users(datastore_connection)
    users = datastore_connection.user.search("*:*")["items"]
    user = next(u for u in users if "automation_basic" in u.type)

    hit1 = generate_useful_hit(lookups, users, False)
    hit1.howler.assessment = None
    hit1.howler.escalation = "alert"
    hit1.howler.status = Status.OPEN
    hit1.howler.analytic = "test_coalesce_1"
    datastore_connection.hit.save(hit1.howler.id, hit1)

    hit2 = generate_useful_hit(lookups, users, False)
    hit2.howler.assessment = None
    hit2.howler.escalation = "alert"
    hit2.howler.status = Status.OPEN
    hit2.howler.analytic = "test_coalesce_2"
    datastore_connection.hit.save(hit2.howler.id, hit2)

    datastore_connection.action.wipe()

    action = Action.model_validate(
        {
            "triggers": ["create"],
            "name": "Test coalesce action",
            "owner": "admin",
            "query": "howler.id:*",
            "operations": [
                {
                    "operation_id": "add_label",
                    "data_json": json.dumps({"category": "generic", "label": "coalesced"}),
                }
            ],
        }
    )
    datastore_connection.action.save(action.action_id, action)
    datastore_connection.action.commit()
    datastore_connection.hit.commit()

    # Simulate two separate queue items that get coalesced into one batch
    batch = [
        {"hit_ids": [hit1.howler.id], "uname": user.uname},
        {"hit_ids": [hit2.howler.id], "uname": user.uname},
    ]

    with caplog.at_level(logging.INFO):
        action_service.process_action_batch("create", batch)

    # Only one "Running action" log line should appear (coalesced)
    running_lines = [r for r in caplog.records if "Running action" in r.message]
    assert len(running_lines) == 1

    datastore_connection.hit.commit()
    assert "coalesced" in datastore_connection.hit.get(hit1.howler.id).howler.labels.generic
    assert "coalesced" in datastore_connection.hit.get(hit2.howler.id).howler.labels.generic

    datastore_connection.hit.delete(hit1.howler.id)
    datastore_connection.hit.delete(hit2.howler.id)
    datastore_connection.action.delete(action.action_id)
