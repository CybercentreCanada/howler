from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from howler.common.exceptions import NotFoundException
from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import VersionConflictException
from howler.datastore.operations import OdmUpdateOperation
from howler.models.hit import Hit
from howler.models.howler_data import HitStatusTransition
from howler.sample_data.randomizer import random_model_obj
from howler.services import hit_service
from test.utils.fake_datastore import FakeDatastore


def test_filter_accessible_hits_empty_skips_datastore():
    user = MagicMock()
    with patch.object(hit_service, "datastore") as mock_datastore:
        assert hit_service.filter_accessible_hits(user, []) == []

    mock_datastore.assert_not_called()


def _is_unrestricted(_user: object, classification: str) -> bool:
    return classification == "UNRESTRICTED"


def test_filter_accessible_hits_batches_multiget_and_preserves_order():
    user = MagicMock()
    mock_ds = MagicMock()
    mock_ds.hit.multiget.return_value = {
        "hit-3": SimpleNamespace(classification="UNRESTRICTED"),
        "hit-1": SimpleNamespace(classification="UNRESTRICTED"),
        "hit-2": SimpleNamespace(classification="RESTRICTED"),
    }

    with (
        patch.object(hit_service, "datastore", return_value=mock_ds),
        patch.object(hit_service, "get_hit") as mock_get_hit,
        patch.object(
            hit_service,
            "is_classification_accessible",
            side_effect=_is_unrestricted,
        ),
    ):
        result = hit_service.filter_accessible_hits(user, ["hit-1", "hit-missing", "hit-2", "hit-3", "hit-1"])

    assert result == ["hit-1", "hit-3", "hit-1"]
    mock_ds.hit.multiget.assert_called_once_with(
        ["hit-1", "hit-missing", "hit-2", "hit-3"], as_dictionary=True, as_obj=True, error_on_missing=False
    )
    mock_ds.hit.get.assert_not_called()
    mock_get_hit.assert_not_called()


def _hit_with_assignment(assignment: str | None, analytic: str | None = "Suspicious Login") -> Hit:
    hit: Hit = random_model_obj(Hit)
    hit.howler.id = "hit-123"
    hit.howler.assignment = assignment
    if analytic is None:
        # Bypass assignment validation, which rejects empty strings
        vars(hit.howler)["analytic"] = ""
    else:
        hit.howler.analytic = analytic
    return hit


def _run_hit_update(
    operations: list[OdmUpdateOperation],
    *,
    previous_assignment: str | None = "previous-user",
    analytic: str | None = "Suspicious Login",
    user: MagicMock | None = None,
    update_result: tuple[bool, str] = (True, "v2"),
):
    original_hit = _hit_with_assignment(previous_assignment, analytic)
    mock_ds = MagicMock()
    mock_ds.hit.get.side_effect = [(original_hit, "v1"), (original_hit, "v2")]
    mock_ds.hit.update.return_value = update_result

    with (
        patch.object(hit_service, "datastore", return_value=mock_ds),
        patch.object(hit_service.post_write_service, "is_deferred", return_value=False),
        patch.object(hit_service.post_write_service, "record_written"),
        patch.object(hit_service.comms_service, "emit"),
        patch("howler.services.notification_service.create_notification") as mock_create_notification,
    ):
        result = hit_service.update_hit("hit-123", operations, user=user)

    return result, mock_ds, mock_create_notification


@pytest.mark.parametrize(
    ("assignee", "analytic", "expected_name", "sender", "expected_message"),
    [
        (
            "new-user",
            "Suspicious Login",
            "Suspicious Login",
            "analyst",
            "analyst assigned hit Suspicious Login to you.",
        ),
        ("new-user", None, "hit-123", None, "hit-123 has been assigned to you."),
    ],
)
def test_update_hit_notifies_new_assignee(assignee, analytic, expected_name, sender, expected_message):
    user = MagicMock(uname=sender) if sender else None

    _, mock_ds, mock_create_notification = _run_hit_update(
        [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", assignee)],
        analytic=analytic,
        user=user,
    )

    mock_ds.hit.update.assert_called_once()
    mock_create_notification.assert_called_once()
    notification = mock_create_notification.call_args.args[0]
    assert notification.recipient == assignee
    assert notification.resource_type == "hit"
    assert notification.resource_id == "hit-123"
    assert notification.resource_name == expected_name
    assert notification.url_path == "/hits/hit-123"
    assert notification.sender == sender
    assert notification.message == expected_message


def test_update_hit_uses_last_assignment_operation_against_original_value():
    _, _, mock_create_notification = _run_hit_update(
        [
            OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "interim-user"),
            OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "final-user"),
        ],
        previous_assignment="previous-user",
        user=MagicMock(uname="analyst"),
    )

    notification = mock_create_notification.call_args.args[0]
    assert notification.recipient == "final-user"
    assert notification.message == "analyst assigned hit Suspicious Login to you."


@pytest.mark.parametrize(
    ("assignee", "previous_assignment", "sender"),
    [
        ("unassigned", "previous-user", "analyst"),
        ("", "previous-user", "analyst"),
        (None, "previous-user", "analyst"),
        ("previous-user", "previous-user", "analyst"),
        ("analyst", "previous-user", "analyst"),
    ],
)
def test_update_hit_skips_unassigned_unchanged_or_self_assignment(assignee, previous_assignment, sender):
    _, _, mock_create_notification = _run_hit_update(
        [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", assignee)],
        previous_assignment=previous_assignment,
        user=MagicMock(uname=sender),
    )

    mock_create_notification.assert_not_called()


def test_update_hit_does_not_notify_previous_assignee_on_reassignment():
    _, _, mock_create_notification = _run_hit_update(
        [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "new-user")],
        previous_assignment="previous-user",
        user=MagicMock(uname="analyst"),
    )

    notification = mock_create_notification.call_args.args[0]
    assert notification.recipient == "new-user"


def test_update_hit_does_not_notify_when_update_returns_failure():
    _, mock_ds, mock_create_notification = _run_hit_update(
        [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "new-user")],
        update_result=(False, "v1"),
        user=MagicMock(uname="analyst"),
    )

    mock_ds.hit.update.assert_called_once()
    mock_create_notification.assert_not_called()


def test_update_hit_does_not_notify_when_update_raises_version_conflict():
    original_hit = _hit_with_assignment("previous-user")
    mock_ds = MagicMock()
    mock_ds.hit.get.return_value = (original_hit, "v1")
    mock_ds.hit.update.side_effect = VersionConflictException("conflict")

    with (
        patch.object(hit_service, "datastore", return_value=mock_ds),
        patch.object(hit_service.post_write_service, "is_deferred", return_value=False),
        patch("howler.services.notification_service.create_notification") as mock_create_notification,
        pytest.raises(VersionConflictException),
    ):
        hit_service.update_hit(
            "hit-123",
            [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "new-user")],
            user=MagicMock(uname="analyst"),
        )

    mock_create_notification.assert_not_called()


def test_update_hit_swallows_notification_errors():
    operations = [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "new-user")]
    original_hit = _hit_with_assignment("previous-user")
    mock_ds = MagicMock()
    mock_ds.hit.get.side_effect = [(original_hit, "v1"), (original_hit, "v2")]
    mock_ds.hit.update.return_value = (True, "v2")

    with (
        patch.object(hit_service, "datastore", return_value=mock_ds),
        patch.object(hit_service.post_write_service, "is_deferred", return_value=False),
        patch.object(hit_service.post_write_service, "record_written"),
        patch.object(hit_service.comms_service, "emit"),
        patch("howler.services.notification_service.create_notification") as mock_create_notification,
        patch.object(hit_service.logger, "exception") as mock_log,
    ):
        mock_create_notification.side_effect = RuntimeError("notification failed")
        result = hit_service._update_hit("hit-123", operations, user=MagicMock(uname="analyst"))

    assert result == (original_hit, "v2")
    mock_ds.hit.update.assert_called_once()
    mock_log.assert_called_once()


def test_transition_hit_passes_automated_flag_and_still_notifies_matching_user():
    original_hit = _hit_with_assignment("previous-user")
    mock_ds = MagicMock()
    mock_ds.hit.get.side_effect = [(original_hit, "v1"), (original_hit, "v2")]
    mock_ds.hit.update.return_value = (True, "v2")
    workflow = MagicMock()
    workflow.transition.return_value = [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "analyst")]
    user = MagicMock(uname="analyst")

    with (
        patch.object(hit_service, "datastore", return_value=mock_ds),
        patch.object(hit_service, "get_hit_workflow", return_value=workflow),
        patch.object(hit_service.post_write_service, "deferred", return_value=nullcontext(None)),
        patch.object(hit_service.post_write_service, "is_deferred", return_value=False),
        patch.object(hit_service.post_write_service, "record_written"),
        patch.object(hit_service.comms_service, "emit"),
        patch("howler.services.notification_service.create_notification") as mock_create_notification,
    ):
        hit_service.transition_hit(
            "hit-123",
            HitStatusTransition.ASSIGN_TO_OTHER,
            user,
            hit=original_hit.as_primitives(),
            automated=True,
        )

    notification = mock_create_notification.call_args.args[0]
    assert notification.recipient == "analyst"
    assert notification.sender is None
    assert notification.message == "Suspicious Login has been assigned to you."


@pytest.mark.parametrize("version", [None, "0---1"])
def test_update_missing_hit_raises_not_found(version: str | None):
    """Updating a missing hit reports it as missing, whether or not the caller holds a version."""
    operation = OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.score", 42)

    with (
        patch.object(hit_service, "datastore", return_value=FakeDatastore()),
        pytest.raises(NotFoundException, match="hit-123"),
    ):
        hit_service.update_hit("hit-123", [operation], version=version)
