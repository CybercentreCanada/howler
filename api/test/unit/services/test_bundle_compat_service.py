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
    datastore.case.get.return_value = case

    with (
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=hit),
        patch.object(bundle_compat_service, "datastore", return_value=datastore),
    ):
        assert bundle_compat_service.find_case_for_bundle("root-hit") is case


def _mock_hit(hit_id: str) -> MagicMock:
    odm = MagicMock(classification="UNRESTRICTED")
    odm.howler = MagicMock(id=hit_id, analytic="analytic", detection="detection")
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
    case.save.side_effect = lambda: calls.append("case_save")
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
    ("existing_bundle", "expected_ids"),
    [
        (MagicMock(), []),
        (None, ["root-hit"]),
    ],
)
def test_create_bundle_flushes_written_records_on_failure(existing_bundle, expected_ids):
    user, root_odm, child_odm = MagicMock(uname="analyst"), _mock_hit("root-hit"), _mock_hit("child-hit")
    with (
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=child_odm),
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=existing_bundle),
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
