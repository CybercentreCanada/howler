from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from howler.services import hit_service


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
