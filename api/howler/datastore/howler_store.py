from typing import TYPE_CHECKING, cast

from howler.common.exceptions import HowlerAttributeError
from howler.config import config
from howler.datastore.collection import ESCollection, logger
from howler.odm.base import Compound
from howler.odm.models.action import Action
from howler.odm.models.analytic import Analytic
from howler.odm.models.annotation import Annotation
from howler.odm.models.case import Case
from howler.odm.models.clue import Clue
from howler.odm.models.config import ILMIndexConfig
from howler.odm.models.dossier import Dossier
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.migration import MigrationRecord
from howler.odm.models.notification import Notification
from howler.odm.models.overview import Overview
from howler.odm.models.template import Template
from howler.odm.models.user import User
from howler.odm.models.view import View
from howler.plugins import get_plugins

if TYPE_CHECKING:
    from howler.datastore.store import ESStore

INDEXES = {
    "hit": Hit,
    "event": Event,
    "case": Case,
    "annotation": Annotation,
    "template": Template,
    "overview": Overview,
    "analytic": Analytic,
    "action": Action,
    "migration": MigrationRecord,
    "notification": Notification,
    "user": User,
    "view": View,
    "dossier": Dossier,
    "user_avatar": None,
}

ILM_ENABLED_INDEXES = {"hit", "event", "case"}


class HowlerDatastore:
    def __init__(self, datastore_object: "ESStore"):
        self.ds: ESStore = datastore_object

        for plugin in get_plugins():
            for _index, _odm in INDEXES.items():
                if _odm is None:
                    continue

                if modify_odm := plugin.modules.odm.modify_odm.get(_index):
                    logger.info("Modifying %s odm with function from plugin %s", _index, plugin.name)
                    modify_odm(_odm)

        if config.core.clue.enabled:
            Hit.add_namespace(
                "clue",
                Compound(Clue, description="Clue-specific overrides for this alert", default=None, optional=True),
            )

        for _index, _odm in INDEXES.items():
            ilm_index_config = config.datastore.ilm.indices.get(_index)
            if ilm_index_config is None:
                ilm_index_config = ILMIndexConfig(enabled=_index in ILM_ENABLED_INDEXES)
            if not (config.datastore.ilm.enabled and ilm_index_config.enabled):
                ilm_index_config = None

            self.ds.register(_index, _odm, ilm_config=ilm_index_config)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.ds.close()

    def __getitem__(self, key: str):
        return self.ds[key]

    def stop_model_validation(self):
        self.ds.validate = False

    def start_model_validation(self):
        self.ds.validate = True

    def enable_archive_access(self):
        self.ds.archive_access = True

    def disable_archive_access(self):
        self.ds.archive_access = False

    @property
    def hit(self) -> ESCollection[Hit]:
        return self.ds.hit

    @property
    def event(self) -> ESCollection[Event]:
        return self.ds.event

    @property
    def case(self) -> ESCollection[Case]:
        return self.ds.case

    @property
    def annotation(self) -> ESCollection[Annotation]:
        return cast(ESCollection[Annotation], self.ds.annotation)

    @property
    def template(self) -> ESCollection[Template]:
        return self.ds.template

    @property
    def overview(self) -> ESCollection[Overview]:
        return self.ds.overview

    @property
    def view(self) -> ESCollection[View]:
        return self.ds.view

    @property
    def analytic(self) -> ESCollection[Analytic]:
        return self.ds.analytic

    @property
    def action(self) -> ESCollection[Action]:
        return self.ds.action

    @property
    def migration(self) -> ESCollection[MigrationRecord]:
        return self.ds.migration

    @property
    def notification(self) -> ESCollection[Notification]:
        return self.ds.notification

    @property
    def user(self) -> ESCollection[User]:
        return self.ds.user

    @property
    def dossier(self) -> ESCollection[Dossier]:
        return self.ds.dossier

    @property
    def user_avatar(self) -> ESCollection:
        return self.ds.user_avatar

    def get_collection(self, collection_name: str) -> ESCollection:
        if collection_name in self.ds.get_models():
            return getattr(self, collection_name)
        else:
            raise HowlerAttributeError(f"Collection {collection_name} does not exist.")
