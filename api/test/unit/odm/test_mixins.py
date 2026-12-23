"""Unit tests for howler.odm.mixins.DatastoreMixin and _ObjectsDescriptor."""

from unittest.mock import MagicMock, patch

from howler.odm.mixins import DatastoreMixin

# ---------------------------------------------------------------------------
# Helpers – minimal concrete classes that use the mixin
# ---------------------------------------------------------------------------


class _FakeModel(DatastoreMixin["_FakeModel"]):
    """Minimal concrete subclass used to exercise DatastoreMixin behaviour.
    The mixin only needs ``__class__.__name__`` and the name-mangled
    ``_Model__id_field`` attribute that the real ODM Model sets.
    """

    _Model__id_field = "fake_id"

    def __init__(self, fake_id: str = "id-001"):
        self.fake_id = fake_id


# ---------------------------------------------------------------------------
# DatastoreMixin.save
# ---------------------------------------------------------------------------


class TestSaveMethod:
    """Tests for the instance-level ``save`` method."""

    @patch("howler.odm.mixins.datastore")
    def test_save_calls_collection_save_with_correct_id_and_instance(self, mock_datastore):
        """save delegates the ID, instance, and default refresh to ds[index].save."""
        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        collection = mock_ds.__getitem__.return_value

        instance = _FakeModel(fake_id="my-id")
        instance.save()

        mock_ds.__getitem__.assert_called_once_with("_fakemodel")
        collection.get_if_exists.assert_not_called()
        collection.save.assert_called_once_with("my-id", instance, version=None, refresh="wait_for")

    @patch("howler.odm.mixins.datastore")
    def test_save_uses_the_supplied_version(self, mock_datastore):
        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        instance = _FakeModel(fake_id="my-id")

        instance.save(version="howler-case-000001---5---2")

        collection = mock_ds.__getitem__.return_value
        collection.get_if_exists.assert_not_called()
        collection.save.assert_called_once_with(
            "my-id",
            instance,
            version="howler-case-000001---5---2",
            refresh="wait_for",
        )

    @patch("howler.odm.mixins.datastore")
    def test_save_returns_the_version_token(self, mock_datastore):
        """save returns the version token from the underlying collection.save."""
        mock_ds = MagicMock()
        mock_ds.__getitem__.return_value.save.return_value = "5---2"
        mock_datastore.return_value = mock_ds

        instance = _FakeModel()
        result = instance.save(version="v1")

        assert result == "5---2"
