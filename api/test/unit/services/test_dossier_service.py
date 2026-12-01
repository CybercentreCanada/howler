from typing import Annotated
from unittest.mock import MagicMock

import pytest

from howler.common.exceptions import InvalidDataException
from howler.models import Keyword, metadata, model_extensions
from howler.models.dossier import BaseDossier
from howler.models.user import User
from howler.services import dossier_service


def test_dossier_extension_survives_permitted_update(monkeypatch):
    with model_extensions.isolated():
        model_extensions.declare(
            BaseDossier, "plugin", Annotated[Keyword | None, metadata(default=None)], plugin="test-plugin"
        )
        extended_dossier = model_extensions.finalize(BaseDossier)
    monkeypatch.setattr(dossier_service, "Dossier", extended_dossier)

    ds = MagicMock()
    monkeypatch.setattr(dossier_service, "datastore", lambda: ds)
    owner = User.model_validate({"uname": "analyst", "name": "Analyst", "password": "hash"})
    created = dossier_service.create_dossier(
        {"title": "Investigation", "query": "howler.id:*", "type": "personal", "plugin": "keep"}, owner.uname
    )
    assert isinstance(created, extended_dossier)
    ds.dossier.save.assert_called_once_with(created.dossier_id, created, refresh=None)
    ds.dossier.exists.return_value = True
    ds.dossier.get_if_exists.return_value = created, "v1"

    with pytest.raises(InvalidDataException, match="can be updated"):
        dossier_service.update_dossier(created.dossier_id, {"plugin": "change"}, owner)
    updated = dossier_service.update_dossier(created.dossier_id, {"title": "Renamed"}, owner)
    assert updated.title == "Renamed"
    assert updated.as_primitives()["plugin"] == "keep"
    ds.dossier.save.assert_called_with(created.dossier_id, updated, version="v1", refresh=None)
