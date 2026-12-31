from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from howler.common.exceptions import InvalidDataException
from howler.datastore.write_context import WriteContext
from howler.models import construct_partial
from howler.models.case import Case, CaseItemTypes
from howler.models.hit import Hit
from howler.services import bundle_compat_service


def test_synthesize_bundle_response_filters_children_for_user():
    case = MagicMock()
    case.case_id = "case-001"
    child = MagicMock(type=CaseItemTypes.HIT, value="restricted-hit")
    case.items = [child, MagicMock(type=CaseItemTypes.HIT, value="root-hit"), MagicMock(type=CaseItemTypes.FOLDER)]

    root_hit = MagicMock()
    root_hit.howler.id = "root-hit"
    root_hit.as_primitives.side_effect = lambda: {"howler": {}}
    user = MagicMock()

    with patch.object(
        bundle_compat_service.hit_service,
        "filter_accessible_hits",
        return_value=[],
    ) as filter_hits:
        result = bundle_compat_service.synthesize_bundle_response(case, root_hit, user=user, warnings=["warning"])

    filter_hits.assert_called_once_with(user, ["restricted-hit"])
    assert result["howler"]["hits"] == []
    assert result["howler"]["bundle_size"] == 0
    assert result["_warnings"] == ["warning"]
    unfiltered = bundle_compat_service.synthesize_bundle_response(case, root_hit)
    assert unfiltered["howler"]["hits"] == ["restricted-hit"]
    assert "_warnings" not in unfiltered


def test_find_bundle_case_uses_the_root_hit_backreference():
    hit = construct_partial(Hit, {"howler": {"related": ["case-1"]}})
    case = construct_partial(Case, {"case_id": "case-1", "items": [{"type": "hit", "value": "root-hit"}]})
    datastore = MagicMock()
    datastore.case.multiget.return_value = {"case-1": case}

    with (
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=hit),
        patch.object(bundle_compat_service, "datastore", return_value=datastore),
    ):
        assert bundle_compat_service.find_case_for_bundle("root-hit") is case


def _mock_hit(hit_id: str, related: list[str] | None = None) -> MagicMock:
    odm = MagicMock(classification="UNRESTRICTED")
    odm.howler = MagicMock(id=hit_id, analytic="analytic", detection="detection", related=related or [])
    odm.as_primitives.return_value = {"howler": {"id": hit_id}}
    return odm


def _record_root_write(user, root_odm, calls=None):
    def create_hit(*_args, **_kwargs):
        if calls is not None:
            calls.append("create_hit")
        bundle_compat_service.post_write_service.record_written(
            {"type": "hit", "id": "root-hit"},
            WriteContext(cause="create", user=user, records=(root_odm,), refresh="wait_for"),
        )
        return True, []

    return create_hit


@pytest.mark.parametrize("outer_scope", [False, True])
def test_create_bundle_post_write_and_warnings(outer_scope):
    warning, user = "Correlation processing could not be scheduled.", MagicMock(uname="analyst")
    root_odm = _mock_hit("root-hit")
    case, mock_ds, calls = MagicMock(case_id="case-001", items=[]), MagicMock(), []
    case.save.side_effect = lambda **_kwargs: calls.append("case_save")
    mock_ds.hit.commit.side_effect = lambda: calls.append("hit_commit")
    expected_context = WriteContext(cause="create", user=user, records=(root_odm,), refresh="wait_for")

    with (
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=None),
        patch.object(bundle_compat_service.hit_service, "convert_hit", return_value=(root_odm, [])),
        patch.object(
            bundle_compat_service.hit_service, "create_hit", side_effect=_record_root_write(user, root_odm, calls)
        ),
        patch.object(bundle_compat_service.post_write_service, "records_written") as written,
        patch.object(bundle_compat_service.case_service, "create_case", return_value=case),
        patch.object(bundle_compat_service.case_service, "append_case_item"),
        patch.object(bundle_compat_service.case_service, "get_parent_from_path", return_value=None),
        patch.object(bundle_compat_service.comms_service, "emit"),
    ):
        written.side_effect = lambda *_a: calls.append("records_written") or [warning]
        if outer_scope:
            with bundle_compat_service.post_write_service.deferred() as pending:
                result = bundle_compat_service.create_bundle({}, [], user)
                assert "records_written" not in calls
            assert pending.warnings == [warning]
            assert "_warnings" not in result
        else:
            result = bundle_compat_service.create_bundle({}, [], user)
            assert warning in result["_warnings"]

    written.assert_called_once_with("hit", ["root-hit"], expected_context)
    assert calls == ["create_hit", "case_save", "hit_commit", "records_written"]


@pytest.mark.parametrize(
    ("is_child_bundle", "expected_ids"),
    [
        (True, []),
        (False, ["root-hit"]),
    ],
)
def test_create_bundle_flushes_written_records_on_failure(is_child_bundle, expected_ids):
    user = MagicMock(uname="analyst")
    root_odm = _mock_hit("root-hit")
    child_odm = _mock_hit("child-hit", related=["case-existing"] if is_child_bundle else [])
    mock_ds = MagicMock()
    mock_ds.hit.multiget.return_value = {"child-hit": (child_odm, "child-version")}
    existing_bundle = MagicMock(
        case_id="case-existing",
        items=[SimpleNamespace(value="child-hit", parent=None)],
    )
    mock_ds.case.multiget.return_value = {"case-existing": existing_bundle} if is_child_bundle else {}

    with (
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
        patch.object(bundle_compat_service.hit_service, "convert_hit", return_value=(root_odm, [])),
        patch.object(bundle_compat_service.hit_service, "create_hit", side_effect=_record_root_write(user, root_odm)),
        patch.object(bundle_compat_service.case_service, "create_case", side_effect=InvalidDataException("boom")),
        patch.object(bundle_compat_service.post_write_service, "records_written", return_value=[]) as written,
        pytest.raises(InvalidDataException),
    ):
        bundle_compat_service.create_bundle({}, ["child-hit"], user, refresh="wait_for")

    if expected_ids:
        written.assert_called_once_with(
            "hit", expected_ids, WriteContext(cause="create", user=user, records=(root_odm,), refresh="wait_for")
        )
    else:
        written.assert_not_called()


def test_find_case_for_bundle_batches_related_cases_with_multiget():
    bundle_hit = _mock_hit("bundle-hit", related=["case-missing", "case-child", "case-root", "case-child"])
    child_case = MagicMock(case_id="case-child", items=[SimpleNamespace(value="bundle-hit", parent="folder-1")])
    root_case = MagicMock(case_id="case-root", items=[SimpleNamespace(value="bundle-hit", parent=None)])
    mock_ds = MagicMock()
    mock_ds.case.multiget.return_value = {"case-child": child_case, "case-root": root_case}

    with (
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=bundle_hit),
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
    ):
        found = bundle_compat_service.find_case_for_bundle("bundle-hit")

    assert found is root_case
    mock_ds.case.multiget.assert_called_once_with(
        ["case-missing", "case-child", "case-root"], as_dictionary=True, as_obj=True, error_on_missing=False
    )
    mock_ds.case.get.assert_not_called()


def test_create_bundle_batches_child_hits_without_duplicate_fetches():
    user = MagicMock(uname="analyst")
    root_odm = _mock_hit("root-hit")
    child_1 = _mock_hit("child-1", related=["case-a"])
    child_2 = _mock_hit("child-2", related=["case-b", "case-a"])
    case_a = MagicMock(case_id="case-a", items=[SimpleNamespace(value="child-1", parent="folder-1")])
    case_b = MagicMock(case_id="case-b", items=[SimpleNamespace(value="other", parent=None)])
    created_case = MagicMock(case_id="case-new", items=[])
    folder = MagicMock(id="hits-folder")
    mock_ds = MagicMock()
    mock_ds.hit.multiget.return_value = {
        "child-1": (child_1, "child-1-version"),
        "child-2": (child_2, "child-2-version"),
    }
    mock_ds.case.multiget.return_value = {"case-a": case_a, "case-b": case_b}

    with (
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
        patch.object(bundle_compat_service.hit_service, "get_hit") as mock_get_hit,
        patch.object(bundle_compat_service.hit_service, "convert_hit", return_value=(root_odm, [])),
        patch.object(bundle_compat_service.hit_service, "create_hit", return_value=(True, [])),
        patch.object(bundle_compat_service.case_service, "create_case", return_value=created_case),
        patch.object(bundle_compat_service.case_service, "append_case_item") as mock_append,
        patch.object(bundle_compat_service.case_service, "append_hits") as mock_append_hits,
        patch.object(bundle_compat_service.case_service, "get_parent_from_path", return_value=folder),
        patch.object(bundle_compat_service.comms_service, "emit"),
    ):
        bundle_compat_service.create_bundle({}, ["child-1", "child-missing", "child-2"], user)

    mock_ds.hit.multiget.assert_called_once_with(
        ["child-1", "child-missing", "child-2"], error_on_missing=False, version=True
    )
    mock_ds.case.multiget.assert_called_once_with(
        ["case-a", "case-b"], as_dictionary=True, as_obj=True, error_on_missing=False
    )
    mock_get_hit.assert_not_called()
    mock_ds.hit.get.assert_not_called()
    mock_ds.case.get.assert_not_called()
    mock_append.assert_called_once()
    assert mock_append.call_args.kwargs["item_value"] == "root-hit"
    mock_append_hits.assert_called_once()
    batched_items = mock_append_hits.call_args.args[1]
    assert [item.value for item in batched_items] == ["child-1", "child-2"]
    assert all(item.parent == "hits-folder" for item in batched_items)
    assert mock_append_hits.call_args.kwargs["refresh"] is False
    assert mock_append_hits.call_args.kwargs["user"] is user
    assert mock_append_hits.call_args.kwargs["preloaded_hits"] == {
        "child-1": (child_1, "child-1-version"),
        "child-2": (child_2, "child-2-version"),
    }


def test_add_to_bundle_batches_child_hits_and_cases():
    user = MagicMock(uname="analyst")
    root_odm = _mock_hit("root-hit", related=["case-root"])
    child_1 = _mock_hit("child-1", related=["case-other"])
    child_2 = _mock_hit("child-2", related=[])
    root_case = MagicMock(case_id="case-root", items=[SimpleNamespace(value="root-hit", parent=None)])
    other_case = MagicMock(case_id="case-other", items=[SimpleNamespace(value="child-1", parent="folder-1")])
    mock_ds = MagicMock()
    mock_ds.hit.multiget.return_value = {
        "child-1": (child_1, "child-1-version"),
        "child-2": (child_2, "child-2-version"),
    }
    mock_ds.case.multiget.return_value = {"case-other": other_case}

    with (
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=root_odm) as mock_get_hit,
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=root_case),
        patch.object(bundle_compat_service.case_service, "append_case_item") as mock_append,
        patch.object(bundle_compat_service.case_service, "append_hits") as mock_append_hits,
        patch.object(bundle_compat_service.comms_service, "emit"),
        patch.object(bundle_compat_service, "synthesize_bundle_response", return_value={"howler": {"id": "root-hit"}}),
    ):
        bundle_compat_service.add_to_bundle("root-hit", ["child-1", "child-missing", "child-2"], user=user)

    mock_get_hit.assert_called_once_with("root-hit", as_odm=True)
    mock_ds.hit.multiget.assert_called_once_with(
        ["child-1", "child-missing", "child-2"], error_on_missing=False, version=True
    )
    mock_ds.case.multiget.assert_called_once_with(
        ["case-other"], as_dictionary=True, as_obj=True, error_on_missing=False
    )
    mock_ds.hit.get.assert_not_called()
    mock_ds.case.get.assert_not_called()
    mock_append.assert_not_called()
    mock_append_hits.assert_called_once()
    batched_items = mock_append_hits.call_args.args[1]
    assert [item.value for item in batched_items] == ["child-1", "child-2"]
    assert mock_append_hits.call_args.kwargs["refresh"] is True


def test_add_to_bundle_checks_conflicts_before_multiget():
    root_odm = _mock_hit("root-hit", related=["case-root"])
    root_case = MagicMock(
        case_id="case-root",
        items=[SimpleNamespace(value="root-hit", parent=None), SimpleNamespace(value="child-1", parent="folder-1")],
    )
    mock_ds = MagicMock()

    with (
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=root_odm),
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=root_case),
        pytest.raises(bundle_compat_service.BundleConflictException),
    ):
        bundle_compat_service.add_to_bundle("root-hit", ["child-1"])

    mock_ds.hit.multiget.assert_not_called()
    mock_ds.case.multiget.assert_not_called()
