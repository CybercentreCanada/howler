import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cryptography.exceptions import InvalidTag
from flask import Flask

from howler.actions.models import DISPATCHER_ARGUMENTS
from howler.cronjobs import action_queue_worker
from howler.models.action import Action, Operation
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj
from howler.security.system_user import SYSTEM_USER
from howler.services import action_service, auth_service


class TestEnqueueActionExecution:
    """Tests for enqueue_action_execution."""

    def test_request_auth_token_requires_scheme_separator(self):
        """Authorization headers without a scheme separator do not yield a token."""
        app = Flask(__name__)

        with app.test_request_context(headers={"Authorization": "malformed-token"}):
            assert auth_service.get_token() is None
        with app.test_request_context(headers={"Authorization": "Basic dXNlcjpwYXNz"}):
            assert auth_service.get_token() is None

    @patch.object(action_service, "get_action_queue")
    @patch("howler.services.action_service.config")
    def test_enqueue_pushes_correct_item(self, mock_config, mock_get_queue):
        """Verify queue receives hit IDs and the initiating username."""
        mock_config.system.action_queue.enabled = True
        mock_queue = MagicMock()
        mock_get_queue.return_value = mock_queue

        user = MagicMock()
        user.uname = "testuser"

        action_service.enqueue_action_execution(["id1", "id2"], trigger="create", user=user)

        mock_get_queue.assert_called_once_with("create")
        mock_queue.push.assert_called_once()
        pushed = mock_queue.push.call_args[0][0]
        assert pushed["hit_ids"] == ["id1", "id2"]
        assert "trigger" not in pushed
        assert pushed["uname"] == "testuser"

    @pytest.mark.parametrize("refresh", [None, "false", "true", "wait_for"])
    @patch.object(action_service, "get_action_queue")
    @patch("howler.services.action_service.config")
    def test_enqueue_records_search_visibility(self, mock_config, mock_get_queue, refresh):
        mock_config.system.action_queue.enabled = True

        action_service.enqueue_action_execution(["id1"], user=MagicMock(), refresh=refresh)

        pushed = mock_get_queue.return_value.push.call_args.args[0]
        assert pushed["search_visible"] is (refresh in ("true", "wait_for"))

    @patch.object(action_service, "get_action_queue")
    @patch("howler.security.utils.config")
    @patch("howler.services.action_service.config")
    def test_enqueue_encrypts_request_auth_token(self, mock_action_config, mock_jwt_config, mock_get_queue):
        """Queued authorization tokens are ciphertext rather than Redis plaintext."""
        mock_action_config.system.action_queue.enabled = True
        mock_jwt_config.system.encryption_key = "0123456789abcdef0123456789abcdef"
        mock_queue = MagicMock()
        mock_get_queue.return_value = mock_queue
        user = MagicMock()
        user.uname = "testuser"

        app = Flask(__name__)
        with app.test_request_context(headers={"Authorization": "Bearer oauth-access-token"}):
            action_service.enqueue_action_execution(["id1"], trigger="create", user=user)

        pushed = mock_queue.push.call_args.args[0]
        assert pushed["auth_token"] != "oauth-access-token"
        assert "oauth-access-token" not in pushed["auth_token"]
        assert auth_service.decrypt_token(pushed["auth_token"]) == "oauth-access-token"

    @patch.object(action_service, "get_action_queue")
    @patch("howler.services.auth_service.config")
    def test_enqueue_routes_to_trigger_queue(self, mock_config, mock_get_queue):
        """Each trigger should route to its own named queue."""
        mock_config.system.action_queue.enabled = True
        mock_queue = MagicMock()
        mock_get_queue.return_value = mock_queue

        user = MagicMock()
        user.uname = "u"

        action_service.enqueue_action_execution(["id1"], trigger="promote", user=user)
        mock_get_queue.assert_called_with("promote")

        action_service.enqueue_action_execution(["id2"], trigger="demote", user=user)
        mock_get_queue.assert_called_with("demote")

    @patch("howler.services.action_service.datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    @patch("howler.services.action_service.config")
    def test_enqueue_fallback_when_disabled(self, mock_config, mock_bulk, mock_datastore):
        """With action_queue.enabled=False, refresh unrefreshed hits then call bulk_execute_on_query directly."""
        mock_config.system.action_queue.enabled = False
        events: list[str] = []
        mock_datastore.return_value.hit.refresh_all.side_effect = lambda: events.append("refresh")
        mock_bulk.side_effect = lambda *args, **kwargs: events.append("bulk")

        user = MagicMock()
        user.uname = "testuser"

        action_service.enqueue_action_execution(["id1"], trigger="promote", user=user)

        assert events == ["refresh", "bulk"]
        mock_datastore.return_value.hit.refresh_all.assert_called_once_with()
        mock_bulk.assert_called_once()
        call_kwargs = mock_bulk.call_args
        assert "howler.id:" in call_kwargs[0][0]
        assert call_kwargs[1]["trigger"] == "promote"
        assert call_kwargs[1]["user"] is user

    @patch("howler.services.action_service.datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    @patch("howler.services.action_service.config")
    @pytest.mark.parametrize("refresh", ["true", "wait_for"])
    def test_enqueue_direct_skips_refresh_when_already_refreshed(self, mock_config, mock_bulk, mock_datastore, refresh):
        """Direct execution skips a redundant refresh when the write is already visible."""
        mock_config.system.action_queue.enabled = False
        user = MagicMock()

        action_service.enqueue_action_execution(["id1"], trigger="create", user=user, refresh=refresh)

        mock_datastore.return_value.hit.refresh_all.assert_not_called()
        mock_bulk.assert_called_once()

    @patch.object(action_service, "get_action_queue")
    @patch("howler.services.action_service.config")
    def test_enqueue_empty_ids_is_noop(self, mock_config, mock_get_queue):
        """Calling with empty hit_ids should not push anything."""
        mock_config.system.action_queue.enabled = True

        action_service.enqueue_action_execution([], trigger="create", user=None)

        mock_get_queue.assert_not_called()

    @patch("howler.services.action_service.datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    @patch.object(action_service, "get_action_queue")
    @patch("howler.services.action_service.config")
    def test_enqueue_fallback_on_push_error(self, mock_config, mock_get_queue, mock_bulk, mock_datastore):
        """If queue push fails, refresh unrefreshed hits and fall back to direct execution."""
        mock_config.system.action_queue.enabled = True
        mock_queue = MagicMock()
        mock_queue.push.side_effect = ConnectionError("Redis down")
        mock_get_queue.return_value = mock_queue
        events: list[str] = []
        mock_datastore.return_value.hit.refresh_all.side_effect = lambda: events.append("refresh")
        mock_bulk.side_effect = lambda *args, **kwargs: events.append("bulk")

        user = MagicMock()
        user.uname = "testuser"

        action_service.enqueue_action_execution(["id1"], trigger="create", user=user)

        assert events == ["refresh", "bulk"]
        mock_datastore.return_value.hit.refresh_all.assert_called_once_with()
        mock_bulk.assert_called_once()

    @patch.object(action_service, "get_action_queue")
    @patch("howler.services.action_service.config")
    def test_enqueue_none_user(self, mock_config, mock_get_queue):
        """When user is None, the queued username should be None."""
        mock_config.system.action_queue.enabled = True
        mock_queue = MagicMock()
        mock_get_queue.return_value = mock_queue

        action_service.enqueue_action_execution(["id1"], trigger="create", user=None)

        pushed = mock_queue.push.call_args[0][0]
        assert pushed["uname"] is None

    @patch.object(action_service, "bulk_execute_on_query")
    @patch("howler.services.action_service.config")
    def test_enqueue_invalid_trigger_falls_back(self, mock_config, mock_bulk):
        """An invalid trigger should skip the queue and call bulk_execute_on_query directly."""
        mock_config.system.action_queue.enabled = True

        user = MagicMock()
        user.uname = "testuser"

        with pytest.raises(ValueError, match="Invalid trigger"):
            action_service.enqueue_action_execution(["id1"], trigger="not_a_real_trigger", user=user)


class TestGetActionQueue:
    """Tests for get_action_queue."""

    def test_invalid_trigger_raises_value_error(self):
        """get_action_queue should raise ValueError for an unknown trigger."""
        with pytest.raises(ValueError, match="Invalid trigger"):
            action_service.get_action_queue("bogus_trigger")


class TestActionQueueWorker:
    """Tests for action queue worker batching behavior."""

    @patch("howler.cronjobs.action_queue_worker.process_action_batch")
    @patch("howler.cronjobs.action_queue_worker.get_action_queue")
    @patch.object(action_queue_worker, "BATCH_SIZE", 1)
    def test_logs_finalized_batch_size(self, mock_get_queue, mock_process_action_batch, caplog):
        """A flushed batch logs its size after the working batch is cleared."""
        queue = MagicMock()
        queue.pop.side_effect = [{"hit_ids": ["id1"], "uname": "admin"}, KeyboardInterrupt]
        mock_get_queue.return_value = queue

        with pytest.raises(KeyboardInterrupt):
            action_queue_worker.run_worker("promote")

        mock_process_action_batch.assert_called_once_with("promote", [{"hit_ids": ["id1"], "uname": "admin"}])
        assert "Action batch complete: 1 item(s) processed for trigger=promote" in caplog.text


class TestProcessActionBatch:
    """Tests for process_action_batch."""

    @pytest.mark.parametrize(
        "items,expected_refreshes",
        [
            ([{"hit_ids": ["id1"], "uname": "admin", "search_visible": True}], 0),
            ([{"hit_ids": ["id1"], "uname": "admin"}], 1),
            (
                [
                    {"hit_ids": ["id1"], "uname": "admin", "search_visible": False},
                    {"hit_ids": ["id2"], "uname": "other", "search_visible": True},
                ],
                1,
            ),
        ],
    )
    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_refreshes_unverified_hits_once_before_search(
        self, mock_bulk, mock_datastore, items, expected_refreshes
    ):
        events = []
        mock_datastore.return_value.hit.refresh_all.side_effect = lambda: events.append("refresh")
        mock_bulk.side_effect = lambda *args, **kwargs: events.append("search")

        action_service.process_action_batch("create", items)

        assert events.count("refresh") == expected_refreshes
        if expected_refreshes:
            assert events[0] == "refresh"
        assert events.count("search") == len(items)

    @patch.object(action_service, "get_action_queue")
    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_requeues_every_item_if_the_refresh_fails(self, mock_bulk, mock_datastore, mock_get_queue):
        items = [
            {"hit_ids": ["id1"], "uname": "admin", "search_visible": True},
            {"hit_ids": ["id2"], "uname": "other"},
        ]
        mock_datastore.return_value.hit.refresh_all.side_effect = RuntimeError("refresh failed")

        with pytest.raises(RuntimeError, match="refresh failed"):
            action_service.process_action_batch("create", items)

        mock_get_queue.assert_called_once_with("create")
        mock_get_queue.return_value.push.assert_called_once_with(*items)
        mock_bulk.assert_not_called()

    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_fetches_user_model(self, mock_bulk, mock_datastore):
        """The batch processor fetches the queued user's record before execution."""
        user = MagicMock()
        mock_datastore.return_value.user.get.return_value = user

        action_service.process_action_batch("create", [{"hit_ids": ["id1"], "uname": "admin"}])

        mock_datastore.return_value.user.get.assert_called_once_with("admin")
        mock_bulk.assert_called_once()
        assert mock_bulk.call_args.kwargs["user"] is user

    @pytest.mark.parametrize(
        ("uname", "is_system", "has_stored", "expected"),
        [
            (SYSTEM_USER.uname, True, False, "system"),
            (SYSTEM_USER.uname, False, False, None),
            (SYSTEM_USER.uname, False, True, "stored"),
            ("missing-user", False, False, None),
        ],
    )
    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_resolves_user(self, mock_bulk, mock_datastore, uname, is_system, has_stored, expected):
        stored = MagicMock(uname=uname) if has_stored else None
        mock_datastore.return_value.user.get.return_value = stored

        action_service.process_action_batch("create", [{"hit_ids": ["id1"], "uname": uname, "is_system": is_system}])

        if is_system:
            mock_datastore.return_value.user.get.assert_not_called()
        else:
            mock_datastore.return_value.user.get.assert_called_once_with(uname)
        expected_user = {"system": SYSTEM_USER, "stored": stored, None: None}[expected]
        assert mock_bulk.call_args.kwargs["user"] is expected_user

    @patch("howler.security.utils.config")
    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_decrypts_auth_token(self, mock_bulk, mock_datastore, mock_config):
        """The worker restores the encrypted token only for action execution."""
        mock_config.system.encryption_key = "0123456789abcdef0123456789abcdef"
        encrypted_auth_token = auth_service.encrypt_token("oauth-access-token")

        action_service.process_action_batch(
            "create",
            [{"hit_ids": ["id1"], "uname": "admin", "auth_token": encrypted_auth_token}],
        )

        assert mock_bulk.call_args.kwargs["auth_token"] == "oauth-access-token"

    @patch.object(action_service.auth_service, "decrypt_token", return_value="oauth-access-token")
    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_groups_by_encrypted_auth_token(self, mock_bulk, mock_datastore, mock_decrypt):
        """The worker decrypts one shared ciphertext once after grouping the batch."""
        items = [
            {"hit_ids": ["id1"], "uname": "admin", "auth_token": "same-ciphertext"},
            {"hit_ids": ["id2"], "uname": "admin", "auth_token": "same-ciphertext"},
        ]

        action_service.process_action_batch("create", items)

        mock_decrypt.assert_called_once_with("same-ciphertext")
        mock_bulk.assert_called_once()
        assert mock_bulk.call_args.kwargs["auth_token"] == "oauth-access-token"

    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_empty(self, mock_bulk):
        """Empty batch should be a no-op."""
        action_service.process_action_batch("create", [])

        mock_bulk.assert_not_called()

    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_coalesces_same_user(self, mock_bulk, mock_datastore):
        """Two items with same user should produce one bulk call."""
        items = [
            {"hit_ids": ["id1", "id2"], "uname": "admin"},
            {"hit_ids": ["id3"], "uname": "admin"},
        ]

        action_service.process_action_batch("create", items)

        # Should be called once with all 3 IDs combined
        assert mock_bulk.call_count == 1
        query_arg = mock_bulk.call_args[0][0]
        assert "id1" in query_arg
        assert "id2" in query_arg
        assert "id3" in query_arg
        assert mock_bulk.call_args[1]["trigger"] == "create"

    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_groups_by_user(self, mock_bulk, mock_datastore):
        """Different users -> separate bulk calls."""
        items = [
            {"hit_ids": ["id1"], "uname": "user1"},
            {"hit_ids": ["id2"], "uname": "user2"},
        ]

        action_service.process_action_batch("create", items)

        assert mock_bulk.call_count == 2

    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_none_user(self, mock_bulk, mock_datastore):
        """When user is None, the batch group should still be processed."""
        mock_datastore.return_value.user.get.return_value = None
        items = [
            {"hit_ids": ["id1"], "uname": None},
        ]

        action_service.process_action_batch("create", items)

        assert mock_bulk.call_count == 1
        assert mock_bulk.call_args[1]["user"] is None

    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_deduplicates_ids(self, mock_bulk, mock_datastore):
        """Duplicate IDs within a batch group should be deduplicated."""
        items = [
            {"hit_ids": ["id1", "id2"], "uname": "admin"},
            {"hit_ids": ["id2", "id3"], "uname": "admin"},
        ]

        action_service.process_action_batch("create", items)

        query_arg = mock_bulk.call_args[0][0]
        # id2 should appear only once
        assert query_arg.count("id2") == 1
        assert "id1" in query_arg
        assert "id3" in query_arg

    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_passes_trigger(self, mock_bulk, mock_datastore):
        """The trigger argument should be forwarded to bulk_execute_on_query."""
        items = [{"hit_ids": ["id1"], "uname": "admin"}]

        action_service.process_action_batch("promote", items)

        assert mock_bulk.call_args[1]["trigger"] == "promote"

    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_bulk_error_does_not_crash(self, mock_bulk, mock_datastore):
        """If bulk_execute_on_query raises, the error is logged but not propagated."""
        mock_bulk.side_effect = Exception("ES is down")

        items = [
            {"hit_ids": ["id1"], "uname": "admin"},
        ]

        # Should not raise
        action_service.process_action_batch("create", items)

    @patch.object(action_service.auth_service, "decrypt_token", side_effect=ValueError("invalid ciphertext"))
    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_uses_no_token_when_decryption_fails(self, mock_bulk, mock_datastore, mock_decrypt):
        """A malformed queued token should not prevent the batch from being processed."""
        action_service.process_action_batch(
            "create",
            [{"hit_ids": ["id1"], "uname": "admin", "auth_token": "invalid"}],
        )

        mock_decrypt.assert_called_once_with("invalid")
        assert mock_bulk.call_args.kwargs["auth_token"] is None

    @patch.object(action_service.auth_service, "decrypt_token", side_effect=InvalidTag)
    @patch.object(action_service, "datastore")
    @patch.object(action_service, "bulk_execute_on_query")
    def test_process_batch_logs_cross_instance_encryption_key_mismatch(
        self, mock_bulk, mock_datastore, mock_decrypt, caplog
    ):
        """Tokens encrypted by another instance produce an actionable log message."""
        action_service.process_action_batch(
            "create",
            [{"hit_ids": ["id1"], "uname": "admin", "auth_token": "invalid"}],
        )

        mock_decrypt.assert_called_once_with("invalid")
        assert mock_bulk.call_args.kwargs["auth_token"] is None
        assert "all Howler instances sharing persistent Redis use the same system.encryption_key" in caplog.text


class TestBulkExecuteOnQuery:
    """Tests for action-operation authorization token forwarding."""

    @patch.object(action_service, "audit")
    @patch.object(action_service.actions, "execute", return_value=[])
    @patch.object(action_service, "datastore")
    def test_bulk_trigger_marks_operations_as_automated(self, mock_datastore, mock_execute, _mock_audit):
        transition_operation = SimpleNamespace(operation_id="transition", data_json="{}")
        other_operation = SimpleNamespace(operation_id="add_label", data_json="{}")
        action = SimpleNamespace(
            action_id="action-id",
            query="howler.id:*",
            operations=[transition_operation, other_operation],
        )
        mock_datastore.return_value.action.search.return_value = {"items": [action]}
        mock_datastore.return_value.hit.search.return_value = {"total": 1}
        user = MagicMock()
        user.__getitem__.return_value = "admin"

        action_service.bulk_execute_on_query("howler.id:(id1)", trigger="create", user=user)

        transition_call, other_call = mock_execute.call_args_list
        assert transition_call.kwargs["automated"] is True
        assert other_call.kwargs["automated"] is True

    @patch.object(action_service, "audit")
    @patch.object(action_service.actions, "execute", return_value=[])
    def test_manual_operations_keep_user_and_reject_automated_data_json(self, mock_execute, _mock_audit):
        user = MagicMock(uname="analyst")
        action_service.execute_operations(
            "howler.id:*",
            None,
            [
                {
                    "operation_id": "transition",
                    "data_json": json.dumps({"status": "open", "transition": "release", "automated": True}),
                },
                {"operation_id": "transition", "data_json": json.dumps({"status": "open", "transition": "release"})},
            ],
            user,
            audit_fn=MagicMock(),
        )

        mock_execute.assert_called_once()
        assert mock_execute.call_args.kwargs["user"] is user
        assert mock_execute.call_args.kwargs.get("automated") is None

    @patch.object(action_service, "audit")
    @patch.object(action_service.actions, "execute", return_value=[])
    @patch.object(action_service, "datastore")
    def test_all_operations_receive_dispatcher_auth_token(self, mock_datastore, mock_execute, mock_audit):
        """Built-in and plugin actions use the same dispatcher token parameter."""
        built_in_operation = Operation.model_validate({"operation_id": "add_label"})
        plugin_operation = Operation.model_validate({"operation_id": "plugin_action", "data_json": "{}"})
        action = random_model_obj(Action)
        action.query = "howler.id:*"
        action.operations = [built_in_operation, plugin_operation]
        storage = mock_datastore.return_value
        storage.action.search.return_value = {"items": [action]}
        storage.hit.search.return_value = {"total": 1}
        user = MagicMock()
        user.uname = "admin"

        action_service.bulk_execute_on_query(
            "howler.id:(id1)",
            trigger="create",
            user=user,
            auth_token="oauth-access-token",
        )

        assert built_in_operation.data_json is None
        built_in_call, plugin_call = mock_execute.call_args_list
        assert built_in_call.kwargs["auth_token"] == "oauth-access-token"
        assert plugin_call.kwargs["auth_token"] == "oauth-access-token"
        assert "bearer_token" not in built_in_call.kwargs
        assert "bearer_token" not in plugin_call.kwargs

    @pytest.mark.parametrize(
        "data_json",
        [
            "{",
            "[]",
            42,
            *[
                json.dumps({"category": "generic", "label": "stored", key: "spoofed"})
                for key in sorted(DISPATCHER_ARGUMENTS)
            ],
        ],
    )
    @patch.object(action_service, "audit")
    @patch.object(action_service.actions, "execute", return_value=[])
    @patch.object(action_service, "datastore")
    def test_bulk_execution_skips_invalid_or_reserved_data_json_and_continues(
        self, mock_datastore, mock_execute, mock_audit, caplog, data_json
    ):
        invalid_operation = SimpleNamespace(operation_id="add_label", data_json=data_json)
        valid_operation = SimpleNamespace(operation_id="remove_label", data_json="{}")
        action = SimpleNamespace(
            action_id="action-id",
            query="howler.id:*",
            operations=[invalid_operation, valid_operation],
        )
        storage = mock_datastore.return_value
        storage.action.search.return_value = {"items": [action]}
        storage.hit.search.return_value = {"total": 1}
        user = MagicMock()
        user.uname = "admin"

        action_service.bulk_execute_on_query("howler.id:(id1)", trigger="create", user=user)

        assert "Invalid Arguments" in caplog.text
        mock_execute.assert_called_once_with(
            operation_id="remove_label",
            query="(howler.id:(id1)) AND (howler.id:*)",
            user=user,
            auth_token=None,
            automated=True,
        )
        first_audit = mock_audit.call_args_list[0].args[1]
        assert first_audit == {
            "user": user,
            "query": "(howler.id:(id1)) AND (howler.id:*)",
            "operation_id": "add_label",
        }
        assert mock_audit.call_args_list[0].args[4] is action_service.bulk_execute_on_query

    @patch.object(action_service, "audit")
    @patch.object(action_service.actions, "execute", return_value=[])
    @patch.object(action_service, "datastore")
    def test_execution_decodes_operation_arguments(self, mock_datastore, mock_execute, _mock_audit):
        action = Action.model_validate(
            {
                "action_id": "action-1",
                "owner": "user-1",
                "name": "Label hits",
                "query": "howler.status:open",
                "triggers": ["create"],
                "operations": [{"operation_id": "add_label", "data_json": '{"label": "triage"}'}],
            }
        )
        user = User.model_validate({"uname": "user-1", "name": "User", "password": "hash"})
        storage = mock_datastore.return_value
        storage.action.search.return_value = {"items": [action]}
        storage.hit.search.return_value = {"total": 1}

        action_service.bulk_execute_on_query("howler.id:hit-1", user=user)

        mock_execute.assert_called_once_with(
            operation_id="add_label",
            query="(howler.id:hit-1) AND (howler.status:open)",
            user=user,
            auth_token=None,
            automated=True,
            label="triage",
        )
