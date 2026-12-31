from types import SimpleNamespace

import pytest

from howler.common.exceptions import NotFoundException
from howler.models.dossier import Dossier
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj
from howler.services import dossier_service
from test.utils.fake_datastore import FakeCollection


def test_update_dossier_deleted_during_update_is_not_found(monkeypatch: pytest.MonkeyPatch):
    """A dossier that is gone by the time it is read is reported as missing and is not written back."""
    dossiers = FakeCollection(Dossier)
    dossiers.exists = lambda _id: True  # type: ignore[attr-defined]
    monkeypatch.setattr(dossier_service, "datastore", lambda: SimpleNamespace(dossier=dossiers))

    with pytest.raises(NotFoundException, match="dossier-1"):
        dossier_service.update_dossier("dossier-1", {"title": "New title"}, random_model_obj(User))

    assert dossiers.writes == []
