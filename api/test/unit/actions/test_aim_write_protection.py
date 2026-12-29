from unittest.mock import MagicMock

from howler.actions import change_field
from howler.datastore.collection import ESCollection
from howler.odm.models.hit import Hit


def test_change_field_action_rejects_calculated_aim_updates(monkeypatch):
    class HitCollection(ESCollection[Hit]):
        pass

    collection = object.__new__(HitCollection)
    collection.model_class = Hit
    datastore = MagicMock(hit=collection)
    monkeypatch.setattr(change_field, "datastore", lambda: datastore)

    report = change_field.execute(query="howler.id:*", field="howler.aim.score", value="5")

    assert report[0]["outcome"] == "error"
    assert "howler.aim" in report[0]["message"]
