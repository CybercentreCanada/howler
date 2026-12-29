import json
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from howler.api.socket import connect
from howler.config import CLASSIFICATION
from howler.helper.ws import ConnectionClosed
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj
from howler.security.socket import _close_unauthorized, send_ws_event, websocket_auth
from howler.services import user_service
from howler.utils.socket_utils import check_action


def _make_ws(messages: list[str | None] | None = None):
    ws = MagicMock()
    ws.connected = True
    queue = list(messages or [])

    def receive(_timeout=None):
        if not queue:
            ws.connected = False
            return None
        return queue.pop(0)

    def close(*_args, **_kwargs):
        ws.connected = False

    ws.receive.side_effect = receive
    ws.close.side_effect = close
    return ws


def _capture_listeners(ws, current_reader):
    registered = {}

    with (
        patch("howler.api.socket.comms_service.on", side_effect=registered.__setitem__),
        patch("howler.api.socket.comms_service.off"),
    ):
        cast(Any, connect).__wrapped__.__wrapped__(
            ws, ws_id="ws-1", current_reader=current_reader, required_type=["admin", "user"]
        )
    return registered


def _make_reader(uname="alice", classification=CLASSIFICATION.UNRESTRICTED, user_type=None):
    return User(
        {
            "uname": uname,
            "name": uname,
            "type": user_type if user_type is not None else ["user"],
            "classification": classification,
            "password": "unused",
        }
    )


@patch("howler.services.hit_service.update_hit")
@patch("howler.services.hit_service.exists")
@patch("howler.utils.socket_utils.viewer_service")
@patch("howler.services.comms_service.emit")
def test_socket(emit, mock_viewer_service, exists, update_hit):
    _id = "test_id"

    exists.return_value = True
    kwargs = {"user": random_model_obj(User)}

    actions = [
        ("typing", True),
        ("stop_typing", True),
        ("viewing", False),
        ("stop_viewing", False),
    ]

    for action, broadcast in actions:
        emit.reset_mock()
        exists.reset_mock()
        update_hit.reset_mock()

        outstanding_actions = []

        new_outstanding_actions = check_action(
            _id, action, broadcast, outstanding_actions=outstanding_actions, **kwargs
        )

        if broadcast:
            emit.assert_called_once()
        else:
            emit.assert_not_called()

        if action == "viewing":
            mock_viewer_service.add_viewer.assert_called_once_with(_id, kwargs["user"]["uname"])
        elif action == "stop_viewing":
            mock_viewer_service.remove_viewer.assert_called_once_with(_id, kwargs["user"]["uname"])

        if action in ["typing", "viewing"]:
            assert len(new_outstanding_actions) == 1


LISTENER_EVENTS = [
    ("hits", {"hit": {"howler": {"id": "hit-1"}, "classification": CLASSIFICATION.UNRESTRICTED}}),
    (
        "events",
        {"event": {"howler": {"id": "event-1"}, "classification": CLASSIFICATION.UNRESTRICTED}, "version": "1---1"},
    ),
    ("broadcast", {"id": "hit-1", "action": "typing", "username": "bob"}),
    ("action", {"id": "action-1", "status": "done"}),
    ("notification", {"recipient": "alice", "message": "hi"}),
    ("cases", {"case": {"case_id": "case-1", "classification": CLASSIFICATION.UNRESTRICTED}}),
    ("annotations", {"annotation": {"annotation_id": "ann-1", "classification": CLASSIFICATION.UNRESTRICTED}}),
    ("viewers_update", {"id": "hit-1", "viewers": ["alice"]}),
]


@pytest.mark.parametrize(
    ("reader", "status"), [(None, 401), (_make_reader(uname="service", user_type=["automation_basic"]), 403)]
)
@pytest.mark.parametrize(("event", "payload"), LISTENER_EVENTS)
def test_socket_listeners_close_when_reader_is_unauthorized(event, payload, reader, status):
    ws = _make_ws()
    listeners = _capture_listeners(ws, current_reader=lambda: reader)
    ws.connected = True

    with patch("howler.api.socket.is_classification_accessible", return_value=True):
        listeners[event](payload)

    ws.send.assert_not_called()
    ws.close.assert_called_once()
    code, raw_message = ws.close.call_args.args
    assert code == 1008
    body = json.loads(raw_message)
    assert body["status"] == status
    assert body["error"] is True


def test_socket_listeners_enforce_live_reader_filters():
    reader_box = {"reader": _make_reader(uname="alice", classification=CLASSIFICATION.UNRESTRICTED)}
    ws = _make_ws()
    listeners = _capture_listeners(ws, current_reader=lambda: reader_box["reader"])
    ws.connected = True

    with patch("howler.api.socket.is_classification_accessible", return_value=False):
        listeners["hits"]({"hit": {"howler": {"id": "hit-1"}, "classification": CLASSIFICATION.RESTRICTED}})
        listeners["events"](
            {
                "event": {"howler": {"id": "event-1"}, "classification": CLASSIFICATION.RESTRICTED},
                "version": "1---1",
            }
        )
        listeners["cases"]({"case": {"case_id": "case-1", "classification": CLASSIFICATION.RESTRICTED}})
        listeners["annotations"](
            {"annotation": {"annotation_id": "ann-1", "classification": CLASSIFICATION.RESTRICTED}}
        )

    listeners["notification"]({"recipient": "bob", "message": "nope"})
    ws.send.assert_not_called()

    listeners["notification"]({"recipient": "alice", "message": "hi"})
    assert json.loads(ws.send.call_args.args[0])["type"] == "notification"

    ws.send.reset_mock()
    reader_box["reader"] = _make_reader(
        uname="svc", classification=CLASSIFICATION.UNRESTRICTED, user_type=["automation_basic"]
    )
    with patch("howler.api.socket.is_classification_accessible", return_value=True):
        listeners["annotations"](
            {"annotation": {"annotation_id": "ann-1", "classification": CLASSIFICATION.UNRESTRICTED}}
        )
    ws.send.assert_not_called()


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("hits", {"hit": {"howler": {"id": "hit-1"}}}),
        ("events", {"event": {"howler": {"id": "event-1"}}}),
        ("cases", {"case": {"case_id": "case-1"}}),
        ("annotations", {"annotation": {"annotation_id": "ann-1", "classification": CLASSIFICATION.UNRESTRICTED}}),
    ],
)
def test_socket_listeners_reject_unversioned_events_under_custom_access_control(event, payload):
    reader = _make_reader(uname="alice", classification=CLASSIFICATION.UNRESTRICTED)
    reader.access_control = "howler.analytic:allowed"
    ws = _make_ws()
    listeners = _capture_listeners(ws, current_reader=lambda: reader)
    ws.connected = True

    with (
        patch("howler.api.socket.datastore"),
        patch("howler.api.socket.is_classification_accessible", return_value=True),
    ):
        listeners[event](payload)

    ws.send.assert_not_called()


@pytest.mark.parametrize(
    ("event", "collection_name", "doc_id", "payload"),
    [
        (
            "hits",
            "hit",
            "hit-1",
            {"hit": {"howler": {"id": "hit-1"}, "classification": CLASSIFICATION.UNRESTRICTED}, "version": "1---1"},
        ),
        (
            "events",
            "event",
            "event-1",
            {
                "event": {"howler": {"id": "event-1"}, "classification": CLASSIFICATION.UNRESTRICTED},
                "version": "1---1",
            },
        ),
        ("cases", "case", "case-1", {"case": {"case_id": "case-1", "classification": CLASSIFICATION.UNRESTRICTED}}),
        (
            "annotations",
            "annotation",
            "ann-1",
            {
                "annotation": {"annotation_id": "ann-1", "classification": CLASSIFICATION.UNRESTRICTED},
                "version": "2---1",
            },
        ),
    ],
)
def test_socket_listeners_enforce_custom_access_control(event, collection_name, doc_id, payload):
    from howler.utils.dispatch_context import dispatch_cache_scope

    custom_acl = "howler.analytic:allowed"
    reader = _make_reader(uname="alice", classification=CLASSIFICATION.UNRESTRICTED)
    reader.access_control = custom_acl
    effective_acl = user_service.resolve_user_access_control(reader)
    payload = {**payload, "version": "v1"}
    ws = _make_ws()
    listeners = _capture_listeners(ws, current_reader=lambda: reader)
    ws.connected = True

    collection = MagicMock()
    collection.name = collection_name
    ds = MagicMock()
    setattr(ds, collection_name, collection)

    with (
        dispatch_cache_scope(),
        patch("howler.api.socket.datastore", return_value=ds),
        patch("howler.api.socket.is_classification_accessible", return_value=True),
    ):
        collection.exists.return_value = False
        listeners[event](payload)
        ws.send.assert_not_called()
        collection.exists.assert_called_once_with(doc_id, access_control=effective_acl, version="v1")

        # Cached inside the dispatch scope, so a second listener call reuses the lookup.
        listeners[event](payload)
        collection.exists.assert_called_once_with(doc_id, access_control=effective_acl, version="v1")

    with (
        dispatch_cache_scope(),
        patch("howler.api.socket.datastore", return_value=ds),
        patch("howler.api.socket.is_classification_accessible", return_value=True),
    ):
        collection.exists.reset_mock()
        collection.exists.return_value = True
        listeners[event](payload)
        ws.send.assert_called_once()
        collection.exists.assert_called_once_with(doc_id, access_control=effective_acl, version="v1")


def test_event_socket_listener_is_registered_and_removed():
    registered = {}
    removed = []

    def register(event, listener):
        registered[event] = listener

    def remove(event, listener):
        removed.append((event, listener))

    with (
        patch("howler.api.socket.comms_service.on", side_effect=register),
        patch("howler.api.socket.comms_service.off", side_effect=remove),
    ):
        cast(Any, connect).__wrapped__.__wrapped__(
            _make_ws(), ws_id="ws-1", current_reader=lambda: _make_reader(), required_type=["admin", "user"]
        )

    assert "events" in registered
    assert ("events", registered["events"]) in removed


def test_socket_incoming_message_rechecks_reader_and_cleans_up_with_actor():
    reader = _make_reader(uname="alice")
    responses = iter([reader, None])
    ws = _make_ws(
        [
            json.dumps({"id": "hit-1", "action": "typing", "broadcast": True}),
            json.dumps({"id": "hit-1", "action": "viewing", "broadcast": False}),
        ]
    )

    with (
        patch("howler.api.socket.comms_service.on"),
        patch("howler.api.socket.comms_service.off"),
        patch("howler.api.socket.check_action") as mock_check_action,
    ):
        mock_check_action.side_effect = [
            [("hit-1", "stop_typing", True)],
            [],
        ]
        cast(Any, connect).__wrapped__.__wrapped__(
            ws, ws_id="ws-1", current_reader=lambda: next(responses), required_type=["admin", "user"]
        )

    assert mock_check_action.call_count == 2
    first_call, cleanup_call = mock_check_action.call_args_list
    assert first_call.args == ("hit-1", "typing", True)
    assert first_call.kwargs["user"] == reader
    assert cleanup_call.args == ("hit-1", "stop_typing", True)
    assert cleanup_call.kwargs["user"] == reader
    ws.close.assert_called_once()
    code, raw_message = ws.close.call_args.args
    assert code == 1008
    assert json.loads(raw_message)["status"] == 401


def test_socket_incoming_message_rejects_reader_with_disallowed_type():
    reader = _make_reader(uname="service", user_type=["automation_basic"])
    ws = _make_ws([json.dumps({"id": "hit-1", "action": "typing", "broadcast": True})])

    with (
        patch("howler.api.socket.comms_service.on"),
        patch("howler.api.socket.comms_service.off"),
        patch("howler.api.socket.check_action") as mock_check_action,
    ):
        cast(Any, connect).__wrapped__.__wrapped__(
            ws,
            ws_id="ws-1",
            current_reader=lambda: reader,
            required_type=["admin", "user"],
        )

    mock_check_action.assert_not_called()
    code, raw_message = ws.close.call_args.args
    assert code == 1008
    assert json.loads(raw_message)["status"] == 403


def _run_websocket_auth(user, handler):
    app = Flask(__name__)
    app.secret_key = "test-secret"
    ws = MagicMock()
    ws.connected = True
    ws.receive.return_value = f"{user.uname}:token"

    with (
        app.test_request_context("/socket/v1/connect"),
        patch("howler.security.socket.Server", return_value=ws),
        patch("howler.security.socket.auth_service.bearer_auth", return_value=(user, ["R"])),
    ):
        websocket_auth(required_priv=["R"])(handler)()
    return ws


@pytest.mark.parametrize("user_type", ["user", "admin"])
def test_websocket_auth_passes_current_reader_without_user(user_type):
    captured_kwargs = {}
    _run_websocket_auth(
        _make_reader(uname="alice", user_type=[user_type]), lambda _ws, **kwargs: captured_kwargs.update(kwargs)
    )

    assert "user" not in captured_kwargs
    assert callable(captured_kwargs["current_reader"])


def test_websocket_auth_rejects_user_with_disallowed_type():
    def handler(_ws, **_kwargs):
        pytest.fail("handler should not run for a disallowed user type")

    ws = _run_websocket_auth(_make_reader(uname="service", user_type=["automation_basic"]), handler)

    code, raw_message = ws.close.call_args_list[0].args
    assert code == 1008
    assert json.loads(raw_message)["status"] == 403


@pytest.mark.parametrize("error", [ConnectionClosed(), OSError("socket closed"), BrokenPipeError("pipe closed")])
def test_socket_writes_ignore_expected_socket_errors(error):
    ws = _make_ws()
    ws.send.side_effect = ws.close.side_effect = error

    send_ws_event(ws, "broadcast", {"event": "update"})
    _close_unauthorized(ws)


def test_send_case_does_not_mutate_shared_payload_between_clearances():
    low_clearance_ws = _make_ws()
    high_clearance_ws = _make_ws()
    low_clearance = _make_reader(uname="low", classification=CLASSIFICATION.UNRESTRICTED)
    high_clearance = _make_reader(uname="high", classification=CLASSIFICATION.RESTRICTED)
    low_listener = _capture_listeners(low_clearance_ws, current_reader=lambda: low_clearance)["cases"]
    high_listener = _capture_listeners(high_clearance_ws, current_reader=lambda: high_clearance)["cases"]
    low_clearance_ws.connected = True
    high_clearance_ws.connected = True
    payload = {
        "case": {
            "case_id": "case-1",
            "classification": CLASSIFICATION.UNRESTRICTED,
            "items": [
                {"value": "public", "classification": CLASSIFICATION.UNRESTRICTED},
                {"value": "restricted", "classification": CLASSIFICATION.RESTRICTED},
            ],
        }
    }

    with patch("howler.api.socket.is_classification_accessible", return_value=True):
        low_listener(payload)
        high_listener(payload)

    low_event = json.loads(low_clearance_ws.send.call_args.args[0])
    high_event = json.loads(high_clearance_ws.send.call_args.args[0])
    assert [item["value"] for item in low_event["case"]["items"]] == ["public"]
    assert [item["value"] for item in high_event["case"]["items"]] == ["public", "restricted"]
