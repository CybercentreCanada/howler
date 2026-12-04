from unittest.mock import MagicMock, patch

import pytest

from howler.common.exceptions import InvalidDataException
from howler.odm.models.case import CaseItemTypes
from howler.services import bundle_compat_service
from howler.services.post_write_service import WriteContext


def test_synthesize_bundle_response_filters_children_for_user():
    case = MagicMock()
    case.case_id = "case-001"
    child = MagicMock(type=CaseItemTypes.HIT, value="restricted-hit")
    case.items = [child]

    root_hit = MagicMock()
    root_hit.howler.id = "root-hit"
    root_hit.as_primitives.return_value = {"howler": {}}
    user = MagicMock()

    with patch.object(
        bundle_compat_service.hit_service,
        "filter_accessible_hits",
        return_value=[],
    ) as filter_hits:
        result = bundle_compat_service.synthesize_bundle_response(case, root_hit, user=user)

    filter_hits.assert_called_once_with(user, ["restricted-hit"])
    assert result["howler"]["hits"] == []
    assert result["howler"]["bundle_size"] == 0


def _mock_hit(hit_id: str) -> MagicMock:
    odm = MagicMock(classification="UNRESTRICTED")
    odm.howler = MagicMock(id=hit_id, analytic="analytic", detection="detection")
    odm.as_primitives.return_value = {"howler": {"id": hit_id}}
    return odm


@pytest.mark.parametrize("defer_post_write", [False, True])
def test_create_bundle_post_write_and_warnings(defer_post_write):
    warning, user = "Correlation processing could not be scheduled.", MagicMock(uname="analyst")
    root_odm = _mock_hit("root-hit")
    case, mock_ds, manager = MagicMock(case_id="case-001", items=[]), MagicMock(), MagicMock()
    manager.attach_mock(case.save, "case_save")
    manager.attach_mock(mock_ds.hit.commit, "hit_commit")
    written_records = []

    with (
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=None),
        patch.object(bundle_compat_service.hit_service, "convert_hit", return_value=(root_odm, [])),
        patch.object(bundle_compat_service.hit_service, "create_hit", return_value=(True, [])) as create_hit,
        patch.object(bundle_compat_service.post_write_service, "records_written", return_value=[warning]) as written,
        patch.object(bundle_compat_service.case_service, "create_case", return_value=case),
        patch.object(bundle_compat_service.case_service, "append_case_item"),
        patch.object(bundle_compat_service.case_service, "get_parent_from_path", return_value=None),
        patch.object(bundle_compat_service.comms_service, "emit"),
    ):
        manager.attach_mock(create_hit, "create_hit")
        manager.attach_mock(written, "records_written")
        result = bundle_compat_service.create_bundle(
            {},
            [],
            user,
            defer_post_write=defer_post_write,
            written_records=written_records,
        )

    create_hit.assert_called_once_with("root-hit", root_odm, user=user, refresh="wait_for", defer_post_write=True)
    assert written_records == [root_odm]
    if defer_post_write:
        written.assert_not_called()
        assert [name for name, _, _ in manager.mock_calls] == ["create_hit", "case_save", "hit_commit"]
        assert "_warnings" not in result
    else:
        written.assert_called_once_with(
            "hit", ["root-hit"], WriteContext(cause="create", user=user, records=(root_odm,), refresh="wait_for")
        )
        assert [name for name, _, _ in manager.mock_calls] == [
            "create_hit",
            "case_save",
            "hit_commit",
            "records_written",
        ]
        assert warning in result["_warnings"]


@pytest.mark.parametrize(
    ("existing_bundle", "defer_post_write", "expect_flush", "expected_records"),
    [
        (MagicMock(), False, False, []),
        (None, False, True, ["root-hit"]),
        (None, True, False, ["root-hit"]),
    ],
)
def test_create_bundle_flushes_written_records_on_failure(
    existing_bundle, defer_post_write, expect_flush, expected_records
):
    user, root_odm, child_odm = MagicMock(uname="analyst"), _mock_hit("root-hit"), _mock_hit("child-hit")
    written_records = []
    with (
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=child_odm),
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=existing_bundle),
        patch.object(bundle_compat_service.hit_service, "convert_hit", return_value=(root_odm, [])),
        patch.object(bundle_compat_service.hit_service, "create_hit", return_value=(True, [])),
        patch.object(bundle_compat_service.case_service, "create_case", side_effect=InvalidDataException("boom")),
        patch.object(bundle_compat_service.post_write_service, "records_written") as records_written,
        pytest.raises(InvalidDataException),
    ):
        bundle_compat_service.create_bundle(
            {},
            ["child-hit"],
            user,
            refresh="wait_for",
            defer_post_write=defer_post_write,
            written_records=written_records,
        )

    assert [record.howler.id for record in written_records] == expected_records
    if expect_flush:
        records_written.assert_called_once_with(
            "hit", ["root-hit"], WriteContext(cause="create", user=user, records=(root_odm,), refresh="wait_for")
        )
    else:
        records_written.assert_not_called()
