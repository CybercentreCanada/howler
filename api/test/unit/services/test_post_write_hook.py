"""Hit and event write paths reach the cause-aware hook once per batch."""

from unittest.mock import ANY, MagicMock, call, patch

import pytest

from howler.common.exceptions import HowlerRuntimeError
from howler.config import CLASSIFICATION
from howler.datastore.write_context import WriteContext
from howler.odm.models.case import CaseRule
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services.post_write_service import deferred, record_written, records_written

HOOK = "howler.services.post_write_service.records_written"


@pytest.fixture
def side_effects():
    from howler.services import action_service, analytic_service, annotation_queue_service, correlation_service

    with (
        patch.object(annotation_queue_service, "enqueue_targets"),
        patch.object(correlation_service, "enqueue_for_correlation") as enqueue_correlation,
        patch.object(action_service, "enqueue_action_execution") as enqueue_action,
        patch.object(analytic_service, "save_from_hits") as save_analytics,
    ):
        yield enqueue_correlation, enqueue_action, save_analytics


@pytest.mark.parametrize(
    ("record_type", "cause", "trigger", "correlates", "analyzes"),
    [
        ("hit", "create", "create", True, True),
        ("hit", "add_label", "add_label", True, False),
        ("hit", "remove_label", "remove_label", True, False),
        ("hit", "promote", "promote", True, False),
        ("hit", "demote", "demote", True, False),
        ("hit", "update", None, False, False),
        ("hit", "link", None, False, False),
        ("event", "create", None, True, False),
        ("event", "update", None, False, False),
        ("event", "link", None, False, False),
    ],
)
def test_records_written_side_effect_matrix(side_effects, record_type, cause, trigger, correlates, analyzes):
    enqueue_correlation, enqueue_action, save_analytics = side_effects
    record = _hit("hit-1") if record_type == "hit" else _event("event-1")
    ids = [record.howler.id]
    user = MagicMock(uname="analyst")

    assert (
        records_written(record_type, ids, WriteContext(cause=cause, user=user, records=[record], refresh="wait_for"))
        == []
    )
    assert enqueue_correlation.call_args_list == ([call(ids, trigger=cause, search_visible=True)] if correlates else [])
    assert enqueue_action.call_args_list == (
        [call(ids, trigger=trigger, user=user, refresh="wait_for")] if trigger else []
    )
    assert save_analytics.call_args_list == ([call([record], user, refresh="wait_for")] if analyzes else [])


@pytest.mark.parametrize(
    ("ids", "with_user", "with_records", "correlates", "enqueues_action"),
    [
        (["hit-1"], False, True, True, False),
        (["hit-1"], True, False, True, True),
        ([], True, True, False, False),
    ],
)
def test_records_written_skips_inapplicable_side_effects(
    side_effects, ids, with_user, with_records, correlates, enqueues_action
):
    enqueue_correlation, enqueue_action, save_analytics = side_effects
    user = MagicMock(uname="analyst") if with_user else None
    records = [_hit("hit-1")] if with_records else ()

    assert records_written("hit", ids, WriteContext(cause="create", user=user, records=records)) == []

    assert enqueue_correlation.called is correlates
    assert enqueue_action.called is enqueues_action
    save_analytics.assert_not_called()


def test_records_written_batches_each_side_effect_once_and_filters_unwritten_records(side_effects):
    enqueue_correlation, enqueue_action, save_analytics = side_effects
    written_hit, unwritten_hit = _hit("hit-1"), _hit("hit-2")
    user = MagicMock(uname="analyst")

    records_written("hit", ["hit-1"], WriteContext(cause="create", user=user, records=[written_hit, unwritten_hit]))

    enqueue_correlation.assert_called_once_with(["hit-1"], trigger="create", search_visible=False)
    enqueue_action.assert_called_once_with(["hit-1"], trigger="create", user=user, refresh=None)
    save_analytics.assert_called_once_with([written_hit], user, refresh=None)


def test_records_written_returns_warning_if_correlation_enqueue_fails():
    from howler.services import annotation_queue_service, correlation_service

    with (
        patch.object(annotation_queue_service, "enqueue_targets"),
        patch.object(correlation_service, "enqueue_for_correlation", side_effect=HowlerRuntimeError("redis down")),
    ):
        warnings = records_written("event", ["event-1"], WriteContext(cause="create"))

    assert warnings == ["Correlation processing could not be scheduled."]


def test_records_written_actions_skip_refresh_when_search_visible_but_analytics_keep_write_policy(side_effects):
    _, enqueue_action, save_analytics = side_effects
    user, record = MagicMock(uname="analyst"), _hit("hit-1")

    records_written(
        "hit",
        ["hit-1"],
        WriteContext(cause="create", user=user, records=[record], refresh="false", search_visible=True),
    )

    enqueue_action.assert_called_once_with(["hit-1"], trigger="create", user=user, refresh="true")
    save_analytics.assert_called_once_with([record], user, refresh="false")


@pytest.mark.parametrize(
    ("record_type", "cause"),
    [
        ("hit", "create"),
        ("hit", "update"),
        ("hit", "add_label"),
        ("hit", "remove_label"),
        ("hit", "promote"),
        ("hit", "demote"),
        ("hit", "link"),
        ("event", "create"),
        ("event", "update"),
        ("event", "link"),
    ],
)
def test_records_written_enqueues_each_known_target_for_every_write_cause(record_type, cause):
    from howler.services import action_service, analytic_service, annotation_queue_service, correlation_service

    with (
        patch.object(annotation_queue_service, "enqueue_targets") as enqueue_targets,
        patch.object(correlation_service, "enqueue_for_correlation"),
        patch.object(action_service, "enqueue_action_execution"),
        patch.object(analytic_service, "save_from_hits"),
    ):
        records_written(record_type, ["one", "two"], WriteContext(cause=cause))

    enqueue_targets.assert_called_once_with([{"type": record_type, "id": "one"}, {"type": record_type, "id": "two"}])


def test_annotation_queue_failure_does_not_skip_other_post_write_side_effects():
    from howler.services import action_service, analytic_service, annotation_queue_service, correlation_service

    record = _hit("hit-1")
    user = MagicMock(uname="analyst")
    with (
        patch.object(annotation_queue_service, "enqueue_targets", side_effect=RuntimeError("annotation worker down")),
        patch.object(correlation_service, "enqueue_for_correlation") as enqueue_correlation,
        patch.object(action_service, "enqueue_action_execution") as enqueue_action,
        patch.object(analytic_service, "save_from_hits") as save_analytics,
    ):
        warnings = records_written("hit", ["hit-1"], WriteContext(cause="create", user=user, records=(record,)))

    assert warnings == []
    enqueue_correlation.assert_called_once()
    enqueue_action.assert_called_once()
    save_analytics.assert_called_once()


def test_record_written_delegates_once_to_batch_hook():
    context = WriteContext(cause="update")
    with patch(HOOK, return_value=["warning"]) as batch_hook:
        warnings = record_written({"type": "hit", "id": "hit-1"}, context)

    assert warnings == ["warning"]
    batch_hook.assert_called_once_with("hit", ["hit-1"], context)


def _boom():
    raise ValueError("boom")


class TestDeferredScope:
    def test_collects_writes_and_runs_hook_once_per_context(self):
        context = WriteContext(cause="create", refresh="true")
        with patch(HOOK, side_effect=[["w1"], ["w2"]]) as batch_hook:
            with deferred() as pending:
                assert record_written({"type": "hit", "id": "a"}, context) == []
                record_written({"type": "hit", "id": "b"}, context)
                record_written({"type": "hit", "id": "a"}, context)
                record_written({"type": "event", "id": "e"}, context)
                batch_hook.assert_not_called()

        assert batch_hook.call_args_list == [
            call("hit", ["a", "b"], context),
            call("event", ["e"], context),
        ]
        assert pending.warnings == ["w1", "w2"]

    def test_keeps_different_causes_separate_and_merges_records(self):
        first, second = _hit("a"), _hit("b")
        with patch(HOOK, return_value=[]) as batch_hook:
            with deferred():
                record_written({"type": "hit", "id": "a"}, WriteContext(cause="create", records=(first,)))
                record_written({"type": "hit", "id": "b"}, WriteContext(cause="create", records=(second,)))
                record_written({"type": "hit", "id": "a"}, WriteContext(cause="link"))

        assert batch_hook.call_args_list == [
            call("hit", ["a", "b"], WriteContext(cause="create", records=(first, second))),
            call("hit", ["a"], WriteContext(cause="link")),
        ]

    def test_mark_search_visible_applies_only_to_writes_collected_so_far(self):
        with patch(HOOK, return_value=[]) as batch_hook:
            with deferred() as pending:
                record_written({"type": "hit", "id": "a"}, WriteContext(cause="promote"))
                pending.mark_search_visible()
                record_written({"type": "hit", "id": "b"}, WriteContext(cause="promote"))

        assert batch_hook.call_args_list == [
            call("hit", ["a"], WriteContext(cause="promote", search_visible=True)),
            call("hit", ["b"], WriteContext(cause="promote")),
        ]

    def test_refresh_override_applies_to_everything_processed(self):
        with patch(HOOK, return_value=[]) as batch_hook:
            with deferred(refresh="true"):
                record_written({"type": "hit", "id": "a"}, WriteContext(cause="promote", refresh="wait_for"))

        assert batch_hook.call_args.args[2].refresh == "true"

    def test_runs_hook_and_reraises_when_the_block_raises(self):
        with patch(HOOK, return_value=[]) as batch_hook:
            with pytest.raises(ValueError, match="boom"):
                with deferred():
                    record_written({"type": "hit", "id": "a"}, WriteContext(cause="create"))
                    _boom()

        batch_hook.assert_called_once_with("hit", ["a"], WriteContext(cause="create"))

    def test_discards_collected_writes_when_flush_on_error_is_false(self):
        with patch(HOOK, return_value=[]) as batch_hook:
            with pytest.raises(ValueError, match="boom"):
                with deferred(flush_on_error=False):
                    record_written({"type": "hit", "id": "a"}, WriteContext(cause="promote"))
                    _boom()

        batch_hook.assert_not_called()

    def test_one_failing_group_does_not_drop_the_others(self):
        def hook(record_type, *_args):
            if record_type == "hit":
                raise RuntimeError("hit hook failed")
            return ["event warning"]

        with patch(HOOK, side_effect=hook) as batch_hook:
            with pytest.raises(RuntimeError, match="hit hook failed"):
                with deferred():
                    record_written({"type": "hit", "id": "a"}, WriteContext(cause="create"))
                    record_written({"type": "event", "id": "e"}, WriteContext(cause="create"))

        assert batch_hook.call_count == 2

    def test_hook_failure_does_not_mask_the_original_error(self):
        with patch(HOOK, side_effect=RuntimeError("hook failed")):
            with pytest.raises(ValueError, match="boom"):
                with deferred():
                    record_written({"type": "hit", "id": "a"}, WriteContext(cause="create"))
                    _boom()

    def test_nested_scopes_hand_their_writes_to_the_outermost(self):
        with patch(HOOK, return_value=[]) as batch_hook:
            with deferred():
                with deferred() as inner:
                    record_written({"type": "hit", "id": "a"}, WriteContext(cause="create"))
                batch_hook.assert_not_called()
                assert inner.warnings == []

        batch_hook.assert_called_once_with("hit", ["a"], WriteContext(cause="create"))

    def test_nested_refresh_override_merges_with_the_inner_scopes_own_writes(self):
        with patch(HOOK, return_value=[]) as batch_hook:
            with deferred():
                with deferred(refresh="true"):
                    record_written({"type": "hit", "id": "a"}, WriteContext(cause="promote"))
                    record_written({"type": "hit", "id": "a"}, WriteContext(cause="promote", refresh="true"))

        batch_hook.assert_called_once_with("hit", ["a"], WriteContext(cause="promote", refresh="true"))

    def test_nested_scope_that_discards_on_error_keeps_the_outer_scopes_writes(self):
        with patch(HOOK, return_value=[]) as batch_hook:
            with deferred():
                record_written({"type": "hit", "id": "outer"}, WriteContext(cause="create"))
                with pytest.raises(ValueError, match="boom"):
                    with deferred(flush_on_error=False):
                        record_written({"type": "hit", "id": "inner"}, WriteContext(cause="promote"))
                        _boom()

        batch_hook.assert_called_once_with("hit", ["outer"], WriteContext(cause="create"))

    def test_writes_made_while_flushing_are_not_collected_again(self):
        calls = []

        def hook_that_writes(record_type, record_ids, _context):
            calls.append(record_ids)
            if record_ids == ["a"]:
                assert record_written({"type": "hit", "id": "from-hook"}, WriteContext(cause="link")) == []
            return []

        with patch(HOOK, side_effect=hook_that_writes):
            with deferred():
                record_written({"type": "hit", "id": "a"}, WriteContext(cause="create"))

        assert calls == [["a"], ["from-hook"]]

    def test_without_a_scope_the_hook_runs_immediately(self):
        with patch(HOOK, return_value=["warning"]) as batch_hook:
            assert record_written({"type": "hit", "id": "a"}, WriteContext(cause="create")) == ["warning"]

        batch_hook.assert_called_once()


@pytest.fixture
def hook():
    with patch(HOOK) as mock_hook:
        mock_hook.return_value = []
        yield mock_hook


def _hit(hit_id: str) -> Hit:
    hit: Hit = random_model_obj(Hit)
    hit.howler.id = hit_id
    return hit


def _event(event_id: str) -> Event:
    event: Event = random_model_obj(Event)
    event.howler.id = event_id
    return event


def _real_bulk(collection_mock: MagicMock, *responses, model: type | None = None) -> MagicMock:
    """Run the real ``ESCollection.bulk`` for ``collection_mock`` against a client that returns ``responses``.

    Each response is a list of ``(id, result)`` pairs, where ``result`` is an Elasticsearch item result
    such as ``"created"`` or ``"error"``, or an exception to raise for that request. The plan is split so
    each response answers one request.
    """
    from howler.datastore.bulk import ElasticBulkPlan
    from howler.datastore.collection import ESCollection

    collection = object.__new__(ESCollection)
    collection.max_attempts = 1
    collection.datastore = MagicMock()
    collection.datastore.client.bulk.side_effect = [
        response
        if isinstance(response, Exception)
        else {
            "errors": any(result == "error" for _, result in response),
            "items": [
                {"index": {"_id": doc_id, "status": 400, "error": {"type": "x"}}}
                if result == "error"
                else {"index": {"_id": doc_id, "status": 201, "result": result}}
                for doc_id, result in response
            ],
        }
        for response in responses
    ]

    plan = ElasticBulkPlan(indexes=["test_index"], model=model)
    # One request per response, however many operations the plan holds.
    chunks = [f"chunk-{index}" for index in range(len(responses))]
    collection_mock.get_bulk_plan.return_value = plan
    collection_mock.get_overwrite_targets.return_value = {}

    def run_bulk(bulk_plan, **kwargs):
        with patch.object(bulk_plan, "get_plan_batches", return_value=iter(chunks)):
            return ESCollection.bulk(collection, bulk_plan, **kwargs)

    collection_mock.bulk.side_effect = run_bulk
    return collection_mock


class TestHitService:
    @pytest.fixture(autouse=True)
    def notifications(self):
        with patch("howler.services.hit_service.notification_service") as mock_notifications:
            yield mock_notifications

    @pytest.mark.parametrize(
        ("has_user", "defer_post_write", "expected"),
        [(False, False, None), (True, False, "wait_for"), (True, True, None)],
    )
    @patch("howler.services.hit_service.datastore")
    def test_create_hit_waits_only_for_immediate_action_dispatch(
        self, mock_ds, hook, has_user, defer_post_write, expected
    ):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        hit, user = _hit("hit-1"), MagicMock(uname="analyst") if has_user else None
        hit_service.create_hit("hit-1", hit, user=user, defer_post_write=defer_post_write)

        assert mock_ds.return_value.hit.save.call_args.kwargs["refresh"] == expected
        if defer_post_write:
            hook.assert_not_called()
        else:
            hook.assert_called_once_with(
                "hit", ["hit-1"], WriteContext(cause="create", user=user, records=(hit,), refresh=expected)
            )

    @pytest.mark.parametrize("refresh", ["false", "true", "wait_for"])
    @patch("howler.services.hit_service.datastore")
    def test_create_hits_preserves_explicit_refresh(self, mock_ds, side_effects, refresh):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "created")], model=Hit)
        user = MagicMock(uname="analyst")
        hit_service.create_hits([_hit("hit-1")], user=user, refresh=refresh)

        assert mock_ds.return_value.hit.bulk.call_args.kwargs["refresh"] == refresh
        assert side_effects[1].call_args.kwargs["refresh"] == refresh

    @patch("howler.services.hit_service.datastore")
    def test_create_hits_defaults_action_visibility_to_wait_for(self, mock_ds, side_effects):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "created")], model=Hit)
        user = MagicMock(uname="analyst")
        hit = _hit("hit-1")

        hit_service.create_hits([hit], user=user)

        assert mock_ds.return_value.hit.bulk.call_args.kwargs["refresh"] == "wait_for"
        _, enqueue_action, save_analytics = side_effects
        enqueue_action.assert_called_once_with(["hit-1"], trigger="create", user=user, refresh="wait_for")
        save_analytics.assert_called_once_with([hit], user, refresh="wait_for")

    @pytest.mark.parametrize(("overwrite", "refresh"), [(False, None), (True, None), (False, "true")])
    @patch("howler.services.hit_service.datastore")
    def test_create_hits(self, mock_ds, hook, overwrite, refresh):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "created"), ("hit-2", "created")], model=Hit)

        hits = [_hit("hit-1"), _hit("hit-2")]
        hit_service.create_hits(hits, overwrite=overwrite, refresh=refresh)

        hook.assert_called_once_with(
            "hit", ["hit-1", "hit-2"], WriteContext(cause="create", records=tuple(hits), refresh=refresh)
        )

    @patch("howler.services.hit_service.datastore")
    def test_create_hits_returns_only_written_hits(self, mock_ds, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "error"), ("hit-2", "created")], model=Hit)

        hits = [_hit("hit-1"), _hit("hit-2")]
        assert hit_service.create_hits(hits) == [hits[1]]
        hook.assert_called_once_with("hit", ["hit-2"], WriteContext(cause="create", records=tuple(hits)))

    @patch("howler.services.hit_service.datastore")
    def test_create_hits_inside_scope_defers_hook_but_keeps_wait_for_default(self, mock_ds, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "created")], model=Hit)
        hits = [_hit("hit-1")]

        with deferred():
            hit_service.create_hits(hits, user=MagicMock(uname="analyst"))
            hook.assert_not_called()

        assert mock_ds.return_value.hit.bulk.call_args.kwargs["refresh"] == "wait_for"
        hook.assert_called_once_with("hit", ["hit-1"], ANY)

    @patch("howler.services.hit_service.datastore")
    def test_create_hits_earlier_chunks_reach_hook_when_a_later_chunk_raises(self, mock_ds, hook):
        from howler.common.exceptions import HowlerRuntimeError
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "created")], HowlerRuntimeError("connection lost"), model=Hit)

        with pytest.raises(HowlerRuntimeError):
            hit_service.create_hits([_hit("hit-1"), _hit("hit-2")])

        hook.assert_called_once_with("hit", ["hit-1"], ANY)

    @patch("howler.services.hit_service.datastore")
    def test_create_hits_rejected_batch_does_not_reach_hook(self, mock_ds, hook):
        from howler.common.exceptions import ResourceExists
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.side_effect = [False, True]

        with pytest.raises(ResourceExists):
            hit_service.create_hits([_hit("hit-1"), _hit("hit-2")])

        hook.assert_not_called()

    @patch("howler.services.hit_service.datastore")
    def test_overwrite_hits(self, mock_ds, hook):
        from howler.common.exceptions import HowlerRuntimeError
        from howler.services import hit_service

        _real_bulk(
            mock_ds.return_value.hit,
            [("hit-1", "updated"), ("hit-2", "error")],
            HowlerRuntimeError("connection lost"),
            model=Hit,
        )

        with pytest.raises(HowlerRuntimeError):
            hit_service.overwrite_hits([_hit("hit-1"), _hit("hit-2"), _hit("hit-3")])

        hook.assert_called_once_with("hit", ["hit-1"], ANY)

    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.datastore")
    def test_save_hit(self, mock_ds, mock_comms, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.get.return_value = ({}, "v2")

        hit_service.save_hit(_hit("hit-1"), version="v1")

        hook.assert_called_once_with("hit", ["hit-1"], ANY)

    @pytest.mark.parametrize(
        "refresh,expected", [(None, "wait_for"), ("false", "false"), ("true", "true"), ("wait_for", "wait_for")]
    )
    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.datastore")
    def test_label_action_uses_wait_for_by_default(self, mock_ds, mock_comms, hook, refresh, expected):
        from howler.services import hit_service

        mock_ds.return_value.hit.get.return_value = (_hit("hit-1"), "v1")
        mock_ds.return_value.hit.update.return_value = (True, "v2")

        hit_service.update_hit(
            "hit-1",
            [hit_service.odm_helper.update("howler.assignment", "user")],
            user=MagicMock(uname="user"),
            refresh=refresh,
            cause="add_label",
        )

        assert mock_ds.return_value.hit.update.call_args.kwargs["refresh"] == expected
        hook.assert_called_once_with("hit", ["hit-1"], ANY)
        assert hook.call_args.args[2].cause == "add_label"
        assert hook.call_args.args[2].refresh == expected

    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.datastore")
    def test_failed_update_does_not_reach_hook(self, mock_ds, mock_comms, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.get.return_value = (_hit("hit-1"), "v1")
        mock_ds.return_value.hit.update.return_value = False

        hit_service.update_hit(
            "hit-1",
            [hit_service.odm_helper.update("howler.assignment", "user")],
            user=MagicMock(uname="user"),
        )

        hook.assert_not_called()

    @pytest.mark.parametrize(
        ("transition", "transition_kwargs", "expected_cause"),
        [
            ("release", {}, "update"),
            ("promote", {}, "promote"),
            ("assess", {"assessment": "attempt"}, "promote"),
            ("assess", {"assessment": "security"}, "demote"),
            ("re_evaluate", {}, "promote"),
        ],
    )
    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.get_hit_workflow")
    @patch("howler.services.hit_service.datastore")
    def test_transition_hit(
        self, mock_ds, mock_workflow, mock_comms, hook, transition, transition_kwargs, expected_cause
    ):
        from howler.services import hit_service

        hit = _hit("hit-1")
        user = MagicMock(uname="user")
        mock_ds.return_value.hit.get.return_value = (hit, "v2")
        mock_ds.return_value.hit.update.return_value = (True, "v2")
        mock_workflow.return_value.transition.return_value = [hit_service.odm_helper.update("howler.assignment", "u")]

        hit_service.transition_hit("hit-1", transition, user, hit=hit.as_primitives(), **transition_kwargs)

        hook.assert_called_once()
        record_type, ids, context = hook.call_args.args
        assert (record_type, ids, context.cause) == ("hit", ["hit-1"], expected_cause)
        assert context.user is user

    @pytest.mark.parametrize("transition", ["promote", "demote"])
    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.get_hit_workflow")
    @patch("howler.services.hit_service.datastore")
    def test_transition_refreshes_before_action_and_emits_post_action_state(
        self, mock_ds, mock_workflow, comms, side_effects, transition
    ):
        from howler.services import hit_service

        _, enqueue_action, _ = side_effects
        hit, stored, events = _hit("hit-1"), {"version": "v2"}, []

        def read_hit(*_a, **_kw):
            events.append(f"read-{stored['version']}")
            return hit, stored["version"]

        def run_action(_hit_ids, *, trigger, user, refresh=None):
            assert (trigger, user.uname, refresh) == (transition, "analyst", "true")
            events.append("action")
            stored["version"] = "v3"

        enqueue_action.side_effect = run_action
        mock_ds.return_value.hit.get.side_effect = read_hit
        mock_ds.return_value.hit.refresh_all.side_effect = lambda: events.append("refresh")
        mock_workflow.return_value.transition.return_value = []

        updated_hit, version = hit_service.transition_hit(
            "hit-1", transition, MagicMock(uname="analyst"), hit=hit.as_primitives()
        )

        assert (updated_hit, version, events) == (hit, "v3", ["refresh", "action", "read-v3"])
        comms.emit.assert_called_once_with("hits", {"hit": hit.as_primitives(), "version": "v3"})

    @pytest.mark.parametrize("with_updates", [False, True])
    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.get_hit_workflow")
    @patch("howler.services.hit_service.datastore")
    def test_transition_does_not_reach_hook_if_refresh_fails(
        self, mock_ds, mock_workflow, mock_comms, hook, with_updates
    ):
        from howler.services import hit_service

        hit = _hit("hit-1")
        mock_ds.return_value.hit.get.return_value = (hit, "v2")
        mock_ds.return_value.hit.update.return_value = (True, "v2")
        mock_ds.return_value.hit.refresh_all.side_effect = RuntimeError("refresh failed")
        mock_workflow.return_value.transition.return_value = (
            [hit_service.odm_helper.update("howler.assignment", "u")] if with_updates else []
        )

        with pytest.raises(RuntimeError, match="refresh failed"):
            hit_service.transition_hit("hit-1", "promote", MagicMock(uname="user"), hit=hit.as_primitives())

        hook.assert_not_called()

    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.get_hit_workflow")
    @patch("howler.services.hit_service.datastore")
    def test_transition_inside_an_outer_scope_reaches_hook_once(self, mock_ds, mock_workflow, mock_comms, hook):
        from howler.services import hit_service

        hit = _hit("hit-1")
        mock_ds.return_value.hit.get.return_value = (hit, "v2")
        mock_ds.return_value.hit.update.return_value = (True, "v2")
        mock_workflow.return_value.transition.return_value = [hit_service.odm_helper.update("howler.assignment", "u")]

        with deferred():
            hit_service.transition_hit("hit-1", "promote", MagicMock(uname="user"), hit=hit.as_primitives())

        hook.assert_called_once_with("hit", ["hit-1"], ANY)
        assert hook.call_args.args[2].refresh is None
        assert hook.call_args.args[2].search_visible is True

    @pytest.mark.parametrize("refresh", ["false", "wait_for"])
    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.get_hit_workflow")
    @patch("howler.services.hit_service.datastore")
    def test_transition_keeps_the_requests_refresh_and_reaches_hook_once(
        self, mock_ds, mock_workflow, mock_comms, hook, refresh
    ):
        from howler.services import hit_service

        hit = _hit("hit-1")
        mock_ds.return_value.hit.get.return_value = (hit, "v2")
        mock_ds.return_value.hit.update.return_value = (True, "v2")
        mock_workflow.return_value.transition.return_value = [hit_service.odm_helper.update("howler.assignment", "u")]

        hit_service.transition_hit(
            "hit-1", "promote", MagicMock(uname="user"), hit=hit.as_primitives(), refresh=refresh
        )

        hook.assert_called_once_with(
            "hit", ["hit-1"], WriteContext(cause="promote", user=ANY, refresh=refresh, search_visible=True)
        )
        mock_ds.return_value.hit.refresh_all.assert_called_once()

    def test_invalid_assessment_keeps_domain_exception(self):
        from howler.common.exceptions import InvalidDataException
        from howler.odm.models.howler_data import HitStatusTransition, Status
        from howler.services import hit_service

        hit = _hit("hit-1")
        hit.howler.status = Status.OPEN
        with pytest.raises(InvalidDataException, match="Must set assessment"):
            hit_service.transition_hit(
                "hit-1",
                HitStatusTransition.ASSESS,
                MagicMock(uname="analyst"),
                hit=hit.as_primitives(),
                assessment="not-a-valid-assessment",
            )

    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.get_hit_workflow")
    @patch("howler.services.hit_service.datastore")
    def test_transition_without_changes_does_not_reach_hook(self, mock_ds, mock_workflow, mock_comms, hook):
        from howler.services import hit_service

        hit = _hit("hit-1")
        mock_workflow.return_value.transition.return_value = []

        hit_service.transition_hit("hit-1", "start", MagicMock(uname="user"), hit=hit.as_primitives())

        hook.assert_not_called()

    @patch("howler.services.hit_service.datastore")
    def test_delete_hits_does_not_reach_hook(self, mock_ds, hook):
        from howler.services import hit_service

        hit_service.delete_hits({"hit-1"})

        hook.assert_not_called()


class TestEventService:
    @patch("howler.services.event_service.datastore")
    def test_create_event(self, mock_ds, hook):
        from howler.services import event_service

        mock_ds.return_value.event.exists.return_value = False

        event_service.create_event("event-1", _event("event-1"))

        hook.assert_called_once_with("event", ["event-1"], ANY)

    @pytest.mark.parametrize("overwrite", [False, True])
    @patch("howler.services.event_service.datastore")
    def test_create_events(self, mock_ds, hook, overwrite):
        from howler.services import event_service

        mock_ds.return_value.event.exists.return_value = False
        _real_bulk(mock_ds.return_value.event, [("event-1", "created"), ("event-2", "created")], model=Event)

        events = [_event("event-1"), _event("event-2")]
        event_service.create_events(events, overwrite=overwrite)

        hook.assert_called_once_with(
            "event", ["event-1", "event-2"], WriteContext(cause="create", records=tuple(events))
        )

    @patch("howler.services.event_service.datastore")
    def test_create_events_only_written_records_reach_hook(self, mock_ds, hook):
        from howler.common.exceptions import HowlerRuntimeError
        from howler.services import event_service

        mock_ds.return_value.event.exists.return_value = False
        _real_bulk(
            mock_ds.return_value.event,
            [("event-1", "error"), ("event-2", "created")],
            HowlerRuntimeError("connection lost"),
            model=Event,
        )

        with pytest.raises(HowlerRuntimeError):
            event_service.create_events([_event("event-1"), _event("event-2"), _event("event-3")])

        hook.assert_called_once_with("event", ["event-2"], ANY)


class TestIngestOverwrite:
    @pytest.mark.parametrize("index", ["hit", "event"])
    @patch("howler.services.ingest_service.datastore")
    def test_overwrite_record(self, mock_ds, hook, index):
        from howler.services import ingest_service

        ingest_service.overwrite_record(index, "record-1", {"howler.id": "record-1"}, version="v1")

        hook.assert_called_once_with(index, ["record-1"], ANY)

    @patch("howler.services.ingest_service.datastore")
    def test_overwrite_other_index_does_not_reach_hook(self, mock_ds, hook):
        from howler.services import ingest_service

        ingest_service.overwrite_record("case", "case-1", {"case_id": "case-1"}, version="v1")

        hook.assert_not_called()

    @patch("howler.services.ingest_service.datastore")
    def test_failed_overwrite_does_not_reach_hook(self, mock_ds, hook):
        from howler.datastore.exceptions import VersionConflictException
        from howler.services import ingest_service

        mock_ds.return_value["hit"].save.side_effect = VersionConflictException("conflict")

        with pytest.raises(VersionConflictException):
            ingest_service.overwrite_record("hit", "hit-1", {"howler.id": "hit-1"}, version="v1")

        hook.assert_not_called()


class TestMixinSave:
    @patch("howler.odm.mixins.datastore")
    def test_hit_and_event_saves_require_cause(self, mock_ds, hook):
        for record in (_hit("hit-1"), _event("event-1")):
            with pytest.raises(TypeError, match="write cause is required"):
                record.save()
        mock_ds.return_value.hit.save.assert_not_called()
        mock_ds.return_value.event.save.assert_not_called()
        hook.assert_not_called()

    @pytest.mark.parametrize(("record_type", "factory"), [("hit", _hit), ("event", _event)])
    @patch("howler.odm.mixins.datastore")
    def test_record_save(self, mock_ds, hook, record_type, factory):
        record = factory(f"{record_type}-1")
        record.save(version="v1", cause="link")

        hook.assert_called_once_with(record_type, [f"{record_type}-1"], ANY)

    @patch("howler.odm.mixins.datastore")
    def test_case_save_does_not_reach_hook(self, mock_ds, hook):
        from howler.odm.models.case import Case

        case = Case({"case_id": "case-1", "title": "Case", "summary": "Summary"})
        case.save()

        hook.assert_not_called()


class TestCorrelation:
    @patch("howler.services.case_service.recompute_case_metadata")
    @patch("howler.services.correlation_service.comms_service")
    @patch("howler.services.correlation_service.search_service")
    @patch("howler.services.correlation_service.get_active_rules")
    @patch("howler.services.correlation_service.datastore")
    @pytest.mark.parametrize("hit_bulk_succeeds", [True, False])
    def test_process_batch_backreferences(
        self,
        mock_ds_fn: MagicMock,
        mock_get_rules: MagicMock,
        mock_search_svc: MagicMock,
        mock_comms: MagicMock,
        _mock_recompute: MagicMock,
        hook: MagicMock,
        hit_bulk_succeeds: bool,
    ):
        from howler.common.exceptions import HowlerRuntimeError
        from howler.services import correlation_service

        case = MagicMock(case_id="case-1", items=[], classification=CLASSIFICATION.UNRESTRICTED)
        backing = {}
        for kind in ("hit", "event"):
            backing[kind] = MagicMock(classification=CLASSIFICATION.UNRESTRICTED, related=None)
            backing[kind].howler.related = []
            backing[kind].howler.outline = None

        mock_ds = mock_ds_fn.return_value
        mock_ds.__getitem__.side_effect = lambda item_type: getattr(mock_ds, item_type)
        mock_ds.case.get.return_value = (case, "1---1")
        mock_ds.hit.get.return_value = (backing["hit"], "1---1")
        mock_ds.event.get.return_value = (backing["event"], "1---1")
        for kind in ("hit", "event"):
            getattr(mock_ds, kind).get_version_write_target.return_value = (f"howler-{kind}", 1, 1)
        _real_bulk(mock_ds.hit, [("hit-1", "updated" if hit_bulk_succeeds else "error")])
        _real_bulk(mock_ds.event, [("event-1", "updated")])
        for kind in ("hit", "event"):
            getattr(mock_ds, kind).get_bulk_plan.return_value.add_script_update_operation = MagicMock()

        rule = CaseRule(
            {
                "query": "*:*",
                "destination": "alerts",
                "author": "test_user",
                "enabled": True,
                "indexes": ["hit", "event"],
            }
        )
        mock_get_rules.return_value = [("case-1", rule)]
        mock_search_svc.search.return_value = {
            "items": [
                {"howler": {"id": "hit-1"}, "__index": "hit"},
                {"howler": {"id": "event-1"}, "__index": "event"},
            ]
        }

        if hit_bulk_succeeds:
            correlation_service.process_batch(["hit-1", "event-1"])
        else:
            with pytest.raises(HowlerRuntimeError):
                correlation_service.process_batch(["hit-1", "event-1"])

        # The hit and event plans are flushed in an arbitrary order, and a failed flush raises before the next.
        written = [(c.args[0], record_id) for c in hook.call_args_list for record_id in c.args[1]]
        event_flushed = mock_ds.event.bulk.called
        expected = ([("hit", "hit-1")] if hit_bulk_succeeds else []) + ([("event", "event-1")] if event_flushed else [])
        assert sorted(written) == sorted(expected)
        if hit_bulk_succeeds:
            assert event_flushed
