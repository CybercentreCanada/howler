from types import SimpleNamespace
from typing import Annotated
from unittest.mock import MagicMock

import pytest

from howler.actions import change_field
from howler.models import metadata, model_extensions
from howler.models.fields import Keyword
from howler.models.hit import BaseHit


@pytest.mark.parametrize(("field", "outcome"), [("plugin_extension", "success"), ("missing_extension", "error")])
def test_change_field_validates_exported_hit_extension(monkeypatch, field, outcome):
    with model_extensions.isolated():
        model_extensions.declare(
            BaseHit, "plugin_extension", Annotated[Keyword | None, metadata(default=None)], plugin="test-plugin"
        )
        monkeypatch.setattr(change_field, "Hit", model_extensions.finalize(BaseHit))

    hit_collection = SimpleNamespace(update_by_query=MagicMock())
    datastore = MagicMock(return_value=SimpleNamespace(hit=hit_collection))
    monkeypatch.setattr(change_field, "datastore", datastore)

    assert (field in change_field.specification().steps[0].options["field"]) == (outcome == "success")
    datastore.assert_not_called()

    result = change_field.execute("*:*", field, "updated")

    assert result[0]["outcome"] == outcome
    if outcome == "success":
        hit_collection.update_by_query.assert_called_once()
        update = hit_collection.update_by_query.call_args.args[1][0]
        assert update.key == field
        assert update.value == "updated"
    else:
        hit_collection.update_by_query.assert_not_called()
