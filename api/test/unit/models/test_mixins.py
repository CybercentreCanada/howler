"""Unit tests for howler.models.mixins.DatastoreMixin."""

from unittest.mock import MagicMock, patch

from howler.models import HowlerBaseModel, HowlerESModel, Keyword, register_model
from howler.models.case import Case
from howler.models.mixins import DatastoreMixin

# ---------------------------------------------------------------------------
# Helpers – minimal registered models that use the mixin
# ---------------------------------------------------------------------------


class _SubModel(HowlerBaseModel):
    id: Keyword


@register_model(index=True, store=True, id_field="fake_id")
class _FakeModel(HowlerESModel, DatastoreMixin["_FakeModel"]):
    """Minimal concrete model used to exercise DatastoreMixin behaviour."""

    fake_id: Keyword = "id-001"


@register_model(index=True, store=True, id_field="dotted.id")
class _DottedIDModel(HowlerESModel, DatastoreMixin["_DottedIDModel"]):
    """Model with a dotted ID field to verify that save() resolves nested ID fields."""

    dotted: _SubModel


# ---------------------------------------------------------------------------
# DatastoreMixin.save
# ---------------------------------------------------------------------------


class TestSaveMethod:
    """Tests for the instance-level ``save`` method."""

    @patch("howler.models.mixins.datastore")
    def test_save_calls_collection_save_with_correct_id_and_instance(self, mock_datastore):
        """save delegates the ID, instance, and default refresh to ds[index].save."""
        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        collection = mock_ds.__getitem__.return_value

        instance = _FakeModel(fake_id="my-id")
        instance.save()

        mock_ds.__getitem__.assert_called_once_with("_fakemodel")
        collection.get.assert_not_called()
        collection.save.assert_called_once_with("my-id", instance, version=None, refresh="wait_for")

    @patch("howler.models.mixins.datastore")
    def test_save_uses_the_supplied_version(self, mock_datastore):
        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds
        instance = _FakeModel(fake_id="my-id")

        instance.save(version="howler-case-000001---5---2")

        collection = mock_ds.__getitem__.return_value
        collection.get.assert_not_called()
        collection.save.assert_called_once_with(
            "my-id",
            instance,
            version="howler-case-000001---5---2",
            refresh="wait_for",
        )

    @patch("howler.models.mixins.datastore")
    def test_save_returns_the_version_token(self, mock_datastore):
        """save returns the version token from the underlying collection.save."""
        mock_ds = MagicMock()
        mock_ds.__getitem__.return_value.save.return_value = "5---2"
        mock_datastore.return_value = mock_ds

        instance = _FakeModel()
        result = instance.save(version="v1")

        assert result == "5---2"

    @patch("howler.models.mixins.datastore")
    def test_save_uses_dotted_id_field_value_from_instance(self, mock_datastore):
        """save reads the document ID from a nested registered ID field."""
        mock_ds = MagicMock()
        mock_datastore.return_value = mock_ds

        instance = _DottedIDModel(dotted={"id": "specific-id-456"})
        instance.save(version="v1")

        saved_id = mock_ds.__getitem__.return_value.save.call_args[0][0]
        assert saved_id == "specific-id-456"

    @patch("howler.models.mixins.datastore")
    def test_case_save_uses_case_id(self, mock_datastore):
        case = Case.model_construct(case_id="case-1")
        case.save(version="v1", refresh="true")

        mock_datastore.return_value.__getitem__.assert_called_once_with("case")
        mock_datastore.return_value.__getitem__.return_value.save.assert_called_once_with(
            "case-1", case, version="v1", refresh="true"
        )
