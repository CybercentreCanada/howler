"""Hit and event write paths reach the cause-aware hook once per batch."""

from unittest.mock import MagicMock, call, patch

import pytest

from howler.common.exceptions import HowlerRuntimeError
from howler.config import CLASSIFICATION
from howler.odm.models.case import CaseRule
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services.post_write_service import WriteContext, record_written, records_written

HOOK = "howler.services.post_write_service.records_written"


@pytest.fixture
def side_effects():
    from howler.services import action_service, analytic_service, correlation_service

    with (
        patch.object(correlation_service, "enqueue_for_correlation") as enqueue_correlation,
        patch.object(action_service, "enqueue_action_execution") as enqueue_action,
        patch.object(analytic_service, "save_from_hits") as save_analytics,
    ):
        yield enqueue_correlation, enqueue_action, save_analytics


@pytest.mark.parametrize(
    ("record_type", "cause", "trigger", "correlates", "analyzes"),
    [
        ("hit", "create", "create", True, True),
        ("hit", "add_label", "add_label", False, False),
        ("hit", "remove_label", "remove_label", False, False),
        ("hit", "promote", "promote", False, False),
        ("hit", "demote", "demote", False, False),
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
    assert enqueue_correlation.call_args_list == ([call(ids)] if correlates else [])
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

    enqueue_correlation.assert_called_once_with(["hit-1"])
    enqueue_action.assert_called_once_with(["hit-1"], trigger="create", user=user, refresh=None)
    save_analytics.assert_called_once_with([written_hit], user, refresh=None)


def test_records_written_returns_warning_if_correlation_enqueue_fails():
    from howler.services import correlation_service

    with patch.object(correlation_service, "enqueue_for_correlation", side_effect=HowlerRuntimeError("redis down")):
        warnings = records_written("event", ["event-1"], WriteContext(cause="create"))

    assert warnings == ["Correlation processing could not be scheduled."]


def test_record_written_delegates_once_to_batch_hook():
    context = WriteContext(cause="update")
    with patch(HOOK, return_value=["warning"]) as batch_hook:
        warnings = record_written({"type": "hit", "id": "hit-1"}, context)

    assert warnings == ["warning"]
    batch_hook.assert_called_once_with("hit", ["hit-1"], context)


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

    def run_bulk(bulk_plan, **kwargs):
        with patch.object(bulk_plan, "get_plan_batches", return_value=iter(chunks)):
            return ESCollection.bulk(collection, bulk_plan, **kwargs)

    collection_mock.bulk.side_effect = run_bulk
    return collection_mock


class TestHitService:
    @patch("howler.services.hit_service.datastore")
    def test_create_hit(self, mock_ds, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        context = WriteContext(cause="create", records=(_hit("hit-1"),))

        hit_service.create_hit("hit-1", context.records[0], context)

        hook.assert_called_once_with("hit", ["hit-1"], context)

    @pytest.mark.parametrize(
        ("overwrite", "context_refresh", "call_refresh"),
        [(False, None, None), (True, None, None), (False, "wait_for", "true")],
    )
    @patch("howler.services.hit_service.datastore")
    def test_create_hits(self, mock_ds, hook, overwrite, context_refresh, call_refresh):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "created"), ("hit-2", "created")], model=Hit)

        hits = [_hit("hit-1"), _hit("hit-2")]
        context = WriteContext(cause="create", records=hits, refresh=context_refresh)
        hit_service.create_hits(hits, context, overwrite=overwrite, refresh=call_refresh)

        hook.assert_called_once_with("hit", ["hit-1", "hit-2"], context)

    @pytest.mark.parametrize("defer_post_write", [False, True])
    @patch("howler.services.hit_service.datastore")
    def test_create_hits_failed_records_do_not_reach_hook(self, mock_ds, hook, defer_post_write):
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "error"), ("hit-2", "created")], model=Hit)

        hits, written_ids = [_hit("hit-1"), _hit("hit-2")], []
        context = WriteContext(cause="create", records=hits)
        result = hit_service.create_hits(
            hits, context, defer_post_write=defer_post_write, written_ids=written_ids if defer_post_write else None
        )
        assert result == (False, [])
        if defer_post_write:
            assert written_ids == ["hit-2"]
            hook.assert_not_called()
        else:
            hook.assert_called_once_with("hit", ["hit-2"], context)

    @patch("howler.services.hit_service.datastore")
    def test_create_hits_earlier_chunks_reach_hook_when_a_later_chunk_raises(self, mock_ds, hook):
        from howler.common.exceptions import HowlerRuntimeError
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.return_value = False
        _real_bulk(mock_ds.return_value.hit, [("hit-1", "created")], HowlerRuntimeError("connection lost"), model=Hit)

        with pytest.raises(HowlerRuntimeError):
            hit_service.create_hits(
                [_hit("hit-1"), _hit("hit-2")], WriteContext(cause="create", records=(_hit("hit-1"), _hit("hit-2")))
            )

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("hit", ["hit-1"])

    @patch("howler.services.hit_service.datastore")
    def test_create_hits_rejected_batch_does_not_reach_hook(self, mock_ds, hook):
        from howler.common.exceptions import ResourceExists
        from howler.services import hit_service

        mock_ds.return_value.hit.exists.side_effect = [False, True]

        with pytest.raises(ResourceExists):
            hit_service.create_hits([_hit("hit-1"), _hit("hit-2")], WriteContext(cause="create"))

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
            hit_service.overwrite_hits([_hit("hit-1"), _hit("hit-2"), _hit("hit-3")], WriteContext(cause="update"))

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("hit", ["hit-1"])

    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.datastore")
    def test_save_hit(self, mock_ds, mock_comms, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.get.return_value = ({}, "v2")

        hit_service.save_hit(_hit("hit-1"), WriteContext(cause="update"), version="v1")

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("hit", ["hit-1"])

    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.datastore")
    def test_update_hit(self, mock_ds, mock_comms, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.get.return_value = (_hit("hit-1"), "v1")
        mock_ds.return_value.hit.update.return_value = (True, "v2")

        hit_service.update_hit(
            "hit-1",
            [
                hit_service.odm_helper.update("howler.assignment", "user"),
                hit_service.odm_helper.update("howler.rationale", "x"),
            ],
            WriteContext(cause="update", user=MagicMock(uname="user")),
        )

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("hit", ["hit-1"])

    @patch("howler.services.hit_service.comms_service")
    @patch("howler.services.hit_service.datastore")
    def test_failed_update_does_not_reach_hook(self, mock_ds, mock_comms, hook):
        from howler.services import hit_service

        mock_ds.return_value.hit.get.return_value = (_hit("hit-1"), "v1")
        mock_ds.return_value.hit.update.return_value = False

        hit_service.update_hit(
            "hit-1",
            [hit_service.odm_helper.update("howler.assignment", "user")],
            WriteContext(cause="update", user=MagicMock(uname="user")),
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
    def test_transition_commits_before_action_and_emits_post_action_state(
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
        mock_ds.return_value.hit.commit.side_effect = lambda: events.append("commit")
        mock_workflow.return_value.transition.return_value = []

        updated_hit, version = hit_service.transition_hit(
            "hit-1", transition, MagicMock(uname="analyst"), hit=hit.as_primitives()
        )

        assert (updated_hit, version, events) == (hit, "v3", ["commit", "read-v2", "action", "read-v3"])
        comms.emit.assert_called_once_with("hits", {"hit": hit.as_primitives(), "version": "v3"})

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

    @patch("howler.services.hit_service.get_hit_workflow")
    @patch("howler.services.hit_service.datastore")
    def test_non_action_transition_does_not_enqueue_actions(self, mock_ds, mock_workflow, side_effects):
        from howler.services import hit_service

        _, enqueue_action, _ = side_effects
        hit = _hit("hit-1")
        mock_ds.return_value.hit.get.return_value = (hit, "v1")
        mock_ds.return_value.hit.update.return_value = (True, "v2")
        mock_workflow.return_value.transition.return_value = [
            hit_service.odm_helper.update("howler.assignment", "analyst")
        ]

        hit_service.transition_hit("hit-1", "release", MagicMock(uname="analyst"), hit=hit.as_primitives())
        enqueue_action.assert_not_called()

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

        event_service.create_event("event-1", _event("event-1"), WriteContext(cause="create"))

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("event", ["event-1"])

    @pytest.mark.parametrize("overwrite", [False, True])
    @patch("howler.services.event_service.datastore")
    def test_create_events(self, mock_ds, hook, overwrite):
        from howler.services import event_service

        mock_ds.return_value.event.exists.return_value = False
        _real_bulk(mock_ds.return_value.event, [("event-1", "created"), ("event-2", "created")], model=Event)

        events = [_event("event-1"), _event("event-2")]
        context = WriteContext(cause="create", records=events)
        event_service.create_events(events, context, overwrite=overwrite)

        hook.assert_called_once_with("event", ["event-1", "event-2"], context)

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
            event_service.create_events(
                [_event("event-1"), _event("event-2"), _event("event-3")], WriteContext(cause="create")
            )

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("event", ["event-2"])


class TestIngestOverwrite:
    @pytest.mark.parametrize("index", ["hit", "event"])
    @patch("howler.services.ingest_service.datastore")
    def test_overwrite_record(self, mock_ds, hook, index):
        from howler.services import ingest_service

        ingest_service.overwrite_record(
            index,
            "record-1",
            {"howler.id": "record-1"},
            version="v1",
            context=WriteContext(cause="update"),
        )

        mock_ds.return_value[index].save.assert_called_once_with(
            "record-1", {"howler.id": "record-1"}, version="v1", refresh=None
        )
        hook.assert_called_once()
        assert hook.call_args.args[:2] == (index, ["record-1"])

    @patch("howler.services.ingest_service.datastore")
    def test_overwrite_other_index_does_not_reach_hook(self, mock_ds, hook):
        from howler.services import ingest_service

        ingest_service.overwrite_record(
            "case", "case-1", {"case_id": "case-1"}, version="v1", context=WriteContext(cause="update")
        )

        hook.assert_not_called()

    @patch("howler.services.ingest_service.datastore")
    def test_failed_overwrite_does_not_reach_hook(self, mock_ds, hook):
        from howler.datastore.exceptions import VersionConflictException
        from howler.services import ingest_service

        mock_ds.return_value["hit"].save.side_effect = VersionConflictException("conflict")

        with pytest.raises(VersionConflictException):
            ingest_service.overwrite_record(
                "hit", "hit-1", {"howler.id": "hit-1"}, version="v1", context=WriteContext(cause="update")
            )

        hook.assert_not_called()


class TestMixinSave:
    @patch("howler.odm.mixins.datastore")
    def test_hit_and_event_saves_require_context(self, mock_ds, hook):
        for record in (_hit("hit-1"), _event("event-1")):
            with pytest.raises(TypeError, match="write context is required"):
                record.save()
        mock_ds.return_value.hit.save.assert_not_called()
        mock_ds.return_value.event.save.assert_not_called()
        hook.assert_not_called()

    @patch("howler.odm.mixins.datastore")
    def test_hit_save(self, mock_ds, hook):
        hit = _hit("hit-1")
        hit.save(version="v1", context=WriteContext(cause="link", records=(hit,)))

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("hit", ["hit-1"])

    @patch("howler.odm.mixins.datastore")
    def test_event_save(self, mock_ds, hook):
        event = _event("event-1")
        event.save(version="v1", context=WriteContext(cause="link", records=(event,)))

        hook.assert_called_once()
        assert hook.call_args.args[:2] == ("event", ["event-1"])

    @patch("howler.odm.mixins.datastore")
    def test_case_save_does_not_reach_hook(self, mock_ds, hook):
        from howler.odm.models.case import Case

        case = Case({"case_id": "case-1", "title": "Case", "summary": "Summary"})
        case.save()

        hook.assert_not_called()


class TestToolBundleBatching:
    def test_tool_bundle_ingest_dispatches_children_and_root_in_one_batch(self, hook):
        import inspect

        from flask import Flask

        from howler.api.v1 import tool as tool_module
        from howler.services import bundle_compat_service, hit_service

        app = Flask(__name__)
        app.secret_key = "test-secret"
        user, child_hit, bundle_hit, created_root = (
            MagicMock(uname="analyst"),
            _hit("child-1"),
            _hit("bundle-1"),
            _hit("bundle-root-1"),
        )
        storage = MagicMock()
        storage.hit.facet.return_value, storage.hit.exists.return_value = {}, False
        _real_bulk(storage.hit, [("child-1", "created")], model=Hit)
        payload = {
            "map": {"name": ["howler.detection"], "is_bundle": ["howler.is_bundle"]},
            "hits": [{"name": "bundle", "is_bundle": True}, {"name": "child"}],
        }

        with (
            app.test_request_context("/api/v1/tools/test-tool/hits", method="POST", json=payload),
            patch.object(tool_module, "datastore", return_value=storage),
            patch.object(hit_service, "datastore", return_value=storage),
            patch.object(
                hit_service, "convert_hit", side_effect=[(bundle_hit, []), (child_hit, []), (created_root, [])]
            ),
            patch.object(bundle_compat_service.hit_service, "get_hit", return_value=child_hit),
            patch.object(bundle_compat_service, "find_case_for_bundle", return_value=None),
            patch.object(
                bundle_compat_service.case_service, "create_case", return_value=MagicMock(case_id="case-1", items=[])
            ),
            patch.object(bundle_compat_service.case_service, "append_case_item"),
            patch.object(bundle_compat_service.case_service, "get_parent_from_path", return_value=None),
            patch.object(bundle_compat_service.comms_service, "emit"),
        ):
            response = inspect.unwrap(tool_module.create_one_or_many_hits)("test-tool", user=user, refresh=None)

        assert response.status_code == 201
        hook.assert_called_once()
        record_type, record_ids, context = hook.call_args.args
        assert (record_type, record_ids, context.cause, context.user) == (
            "hit",
            ["child-1", "bundle-root-1"],
            "create",
            user,
        )
        assert [record.howler.id for record in context.records] == ["child-1", "bundle-root-1"]


class TestCorrelation:
    @patch("howler.services.correlation_service.comms_service")
    @patch("howler.services.correlation_service.search_service")
    @patch("howler.services.correlation_service.get_active_rules")
    @patch("howler.services.correlation_service.datastore")
    @pytest.mark.parametrize("hit_bulk_succeeds", [True, False])
    def test_process_batch_backreferences(
        self, mock_ds_fn, mock_get_rules, mock_search_svc, mock_comms, hook, hit_bulk_succeeds
    ):
        from howler.common.exceptions import HowlerRuntimeError
        from howler.services import correlation_service

        case = MagicMock(case_id="case-1", items=[])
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
            getattr(mock_ds, kind).get_bulk_plan.return_value.add_update_operation = MagicMock()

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
