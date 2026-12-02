from unittest.mock import MagicMock, patch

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


def test_create_bundle_post_write_batching_and_warnings():
    warning = "Correlation processing could not be scheduled."
    user = MagicMock(uname="analyst")
    root_odm, child_odm = _mock_hit("root-hit"), _mock_hit("child-hit")
    case = MagicMock(case_id="case-001", items=[])
    mock_ds = MagicMock()
    manager = MagicMock()
    manager.attach_mock(case.save, "case_save")
    manager.attach_mock(mock_ds.hit.commit, "hit_commit")

    with (
        patch.object(bundle_compat_service, "datastore", return_value=mock_ds),
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=child_odm),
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

        result = bundle_compat_service.create_bundle({}, [], user)
        create_hit.assert_called_once_with(
            "root-hit",
            root_odm,
            WriteContext(cause="create", user=user, records=(root_odm,)),
            refresh="wait_for",
            defer_post_write=True,
        )
        written.assert_called_once_with(
            "hit",
            ["root-hit"],
            WriteContext(cause="create", user=user, records=(root_odm,), refresh="wait_for"),
        )
        assert [name for name, _, _ in manager.mock_calls] == [
            "create_hit",
            "case_save",
            "hit_commit",
            "records_written",
        ]
        assert warning in result["_warnings"]

        manager.reset_mock()
        result = bundle_compat_service.create_bundle(
            {}, ["child-hit"], user, refresh="wait_for", additional_records=[child_odm], additional_refresh=None
        )
        create_hit.assert_called_once_with(
            "root-hit",
            root_odm,
            WriteContext(cause="create", user=user, records=(root_odm,)),
            refresh="wait_for",
            defer_post_write=True,
        )
        written.assert_called_once_with(
            "hit",
            ["child-hit", "root-hit"],
            WriteContext(cause="create", user=user, records=(child_odm, root_odm), refresh=None),
        )
        assert [name for name, _, _ in manager.mock_calls] == [
            "create_hit",
            "case_save",
            "hit_commit",
            "records_written",
        ]
        assert warning in result["_warnings"]


def test_create_bundle_flushes_additional_records_if_validation_fails():
    import pytest

    from howler.common.exceptions import InvalidDataException

    user, child_odm = MagicMock(uname="analyst"), _mock_hit("child-hit")
    with (
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=child_odm),
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=MagicMock()),
        patch.object(bundle_compat_service.post_write_service, "records_written") as records_written,
        pytest.raises(InvalidDataException),
    ):
        bundle_compat_service.create_bundle(
            {}, ["child-hit"], user, refresh="wait_for", additional_records=[child_odm], additional_refresh="false"
        )

    records_written.assert_called_once_with(
        "hit", ["child-hit"], WriteContext(cause="create", user=user, records=(child_odm,), refresh="false")
    )


def test_create_bundle_flushes_written_hits_if_case_creation_fails():
    import pytest

    from howler.common.exceptions import InvalidDataException

    user = MagicMock(uname="analyst")
    root_odm, child_odm = _mock_hit("root-hit"), _mock_hit("child-hit")
    with (
        patch.object(bundle_compat_service.hit_service, "get_hit", return_value=child_odm),
        patch.object(bundle_compat_service, "find_case_for_bundle", return_value=None),
        patch.object(bundle_compat_service.hit_service, "convert_hit", return_value=(root_odm, [])),
        patch.object(bundle_compat_service.hit_service, "create_hit", return_value=(True, [])),
        patch.object(bundle_compat_service.case_service, "create_case", side_effect=InvalidDataException("boom")),
        patch.object(bundle_compat_service.post_write_service, "records_written") as records_written,
        pytest.raises(InvalidDataException),
    ):
        bundle_compat_service.create_bundle(
            {}, ["child-hit"], user, refresh="wait_for", additional_records=[child_odm], additional_refresh="true"
        )

    records_written.assert_called_once_with(
        "hit",
        ["child-hit", "root-hit"],
        WriteContext(cause="create", user=user, records=(child_odm, root_odm), refresh="wait_for"),
    )
