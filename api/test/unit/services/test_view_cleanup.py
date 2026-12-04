from unittest.mock import MagicMock, patch

from howler.cronjobs import view_cleanup
from howler.models import construct_partial
from howler.models.user import User


def test_view_cleanup_keeps_valid_views_and_other_dashboard_entries_across_pages():
    def full_user(name, entries, password):
        return User.model_validate(
            {
                "uname": name,
                "name": name,
                "password": password,
                "dashboard": [{"entry_id": entry, "type": kind, "config": "{}"} for entry, kind in entries],
            }
        )

    first = full_user("user-1", [("missing", "view"), ("analytic-1", "analytic")], "hash-1")
    second = full_user("user-2", [("missing-2", "view"), ("valid", "view")], "hash-2")
    pages = [first, second]

    def user_search(_query, rows=250, offset=0, fl=None, **_kwargs):
        record = pages[offset]
        item = record if fl == "*" else construct_partial(User, {"uname": record.uname})
        return {"total": len(pages), "items": [item]}

    storage = MagicMock()
    storage.user.search.side_effect = user_search
    storage.view.search.side_effect = [{"total": 2, "items": [MagicMock(view_id=v)]} for v in ("other", "valid")]

    with patch("howler.common.loader.datastore", return_value=storage):
        view_cleanup.execute()

    assert [entry.entry_id for entry in first.dashboard] == ["analytic-1"]
    assert [entry.entry_id for entry in second.dashboard] == ["valid"]
    assert first.password == "hash-1"
    assert second.password == "hash-2"
    assert storage.user.save.call_args_list == [((u.uname, u),) for u in (first, second)]
    assert [call.kwargs.get("fl") for call in storage.user.search.call_args_list] == ["*", "*"]
    assert storage.view.search.call_args_list[-1].kwargs["offset"] == 1
    assert storage.user.search.call_args_list[-1].kwargs["offset"] == 1
