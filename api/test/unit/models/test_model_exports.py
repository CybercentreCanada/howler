import importlib
import itertools
import json
import os
import pickle
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import Annotated
from unittest.mock import Mock

import pytest

from howler.common.exceptions import HowlerAttributeError, HowlerValueError
from howler.datastore.collection import ESCollection
from howler.datastore.howler_store import INDEXES, HowlerDatastore
from howler.datastore.store import ESStore
from howler.models import Keyword, declare_model_extensions, metadata, model_extensions, model_registry
from howler.models.hit import BaseHit
from howler.models.overview import BaseOverview
from howler.plugins.config import BasePluginConfig

DOCUMENT_INDEXES = [index for index, model in INDEXES.items() if model is not None]
API_DIR = Path(__file__).resolve().parents[3]
DOCUMENT_ID = "c09c3f16-53ef-47c2-8f22-6f6584713bd4"
TIMESTAMP = "2026-01-01T00:00:00.000000Z"
OptionalKeyword = Annotated[Keyword | None, metadata(default=None)]

# Valid, fixed documents exercise pickle and serialization without random sample-data generation.
DOCUMENT_DATA = {
    "hit": {
        "timestamp": TIMESTAMP,
        "howler": {"id": DOCUMENT_ID, "analytic": "export test", "hash": "a"},
    },
    "event": {"timestamp": TIMESTAMP, "howler": {"id": DOCUMENT_ID, "hash": "b"}},
    "case": {"case_id": DOCUMENT_ID, "title": "export test", "summary": "summary", "created": TIMESTAMP},
    "template": {"template_id": DOCUMENT_ID, "analytic": "export test", "type": "global"},
    "overview": {"overview_id": DOCUMENT_ID, "analytic": "export test", "content": "# Overview"},
    "analytic": {"analytic_id": DOCUMENT_ID, "name": "export test"},
    "action": {"action_id": DOCUMENT_ID, "name": "export test", "query": "*", "owner": "analyst"},
    "migration": {"migration_id": "export-test", "status": "running", "started_at": TIMESTAMP},
    "notification": {
        "notification_id": DOCUMENT_ID,
        "resource_type": "analytic",
        "recipient": "analyst",
        "resource_id": DOCUMENT_ID,
        "sender": "analyst",
        "created": TIMESTAMP,
        "resource_name": "export test",
        "message": "Export notification",
    },
    "user": {"uname": "analyst", "name": "Export Analyst", "password": "unused-test-hash"},
    "view": {"view_id": DOCUMENT_ID, "title": "export test", "query": "*", "type": "global", "owner": "analyst"},
    "annotation": {
        "annotation_id": DOCUMENT_ID,
        "owner": "analyst",
        "modified_by": "analyst",
        "classification": "UNRESTRICTED",
        "rationale": "export test",
        "link": {"type": "hit", "id": DOCUMENT_ID, "ref": f"hit:{DOCUMENT_ID}"},
        "target": {"timestamp": TIMESTAMP},
        "source": {"method": "analyst", "name": "analyst"},
        "snapshot": {},
    },
    "dossier": {"dossier_id": DOCUMENT_ID, "title": "export test", "type": "global", "owner": "analyst"},
}


def _base_model(index):
    name = "MigrationRecord" if index == "migration" else index.capitalize()
    return getattr(importlib.import_module(f"howler.models.{index}"), f"Base{name}")


@pytest.mark.parametrize("index", DOCUMENT_INDEXES)
def test_exported_model_identity_and_pickle_round_trip(index):
    name = "MigrationRecord" if index == "migration" else index.capitalize()
    module_name = f"howler.models.{index}"
    exported = getattr(importlib.import_module(module_name), name)
    base = _base_model(index)

    assert exported.__name__ == exported.__qualname__ == name
    assert exported.__module__ == module_name
    assert exported is not base and issubclass(exported, base)
    assert exported.__doc__ == base.__doc__
    assert base.__name__ == base.__qualname__ == f"Base{name}"
    assert INDEXES[index] is exported

    instance = exported.model_validate(DOCUMENT_DATA[index])
    restored = pickle.loads(pickle.dumps(instance))
    assert type(restored) is exported
    assert restored == instance
    assert restored.as_primitives() == instance.as_primitives()


@pytest.mark.parametrize("index", DOCUMENT_INDEXES)
def test_exported_model_preserves_identifier_and_index_metadata(index):
    exported = INDEXES[index]
    expected_id = "howler.id" if index in {"hit", "event"} else f"{index}_id"
    assert model_registry.metadata(exported).id_field == expected_id
    assert model_registry.metadata(_base_model(index)).id_field == expected_id

    instance = exported.model_validate(DOCUMENT_DATA[index])
    assert "__index" not in instance.model_dump()
    for document in (instance.as_primitives(), instance.model_dump(context={"include_index": True})):
        if index in {"hit", "event", "case"}:
            assert document["__index"] == index
        else:
            assert "__index" not in document


@pytest.mark.parametrize("index", DOCUMENT_INDEXES)
def test_datastore_registers_the_exported_model(index, monkeypatch):
    monkeypatch.setattr(ESCollection, "IGNORE_ENSURE_COLLECTION", True)
    name = "MigrationRecord" if index == "migration" else index.capitalize()
    exported = getattr(importlib.import_module(f"howler.models.{index}"), name)
    assert HowlerDatastore(ESStore())[index].model_class is exported


def test_same_plugin_cannot_replace_its_own_declaration():
    # Required, embedded, late, and cross-plugin conflicts are covered in test_extensions.py.
    with model_extensions.isolated():
        model_extensions.declare(BaseOverview, "team", OptionalKeyword, plugin="teams")
        with pytest.raises(HowlerValueError, match="already declared by plugin 'teams'"):
            model_extensions.declare(
                BaseOverview, "team", Annotated[Keyword, metadata(default="replacement")], plugin="teams"
            )

        extended = model_extensions.finalize(BaseOverview)
        assert extended.model_validate(DOCUMENT_DATA["overview"]).team is None
        assert "team" not in BaseOverview.model_fields


@pytest.mark.parametrize("index", DOCUMENT_INDEXES)
def test_declaration_runner_calls_each_matching_plugin_hook_once(index):
    hooks_by_plugin = {
        name: {target: Mock(name=f"{name}.{target}") for target in DOCUMENT_INDEXES} for name in ("first", "second")
    }
    plugins = [
        BasePluginConfig.model_validate({"name": name, "modules": {"models": {"declare_extensions": hooks}}})
        for name, hooks in hooks_by_plugin.items()
    ]

    with model_extensions.isolated():
        declare_model_extensions(_base_model(index), index=index, plugins=iter(plugins))

    for hooks in hooks_by_plugin.values():
        for target, hook in hooks.items():
            if target == index:
                hook.assert_called_once_with()
            else:
                hook.assert_not_called()


@pytest.mark.parametrize("index", DOCUMENT_INDEXES)
@pytest.mark.parametrize("clue_enabled", [False, True])
def test_clue_is_declared_only_for_an_enabled_hit(index, clue_enabled):
    expected = index == "hit" and clue_enabled
    with model_extensions.isolated():
        base = _base_model(index)
        declare_model_extensions(base, index=index, plugins=[], clue_enabled=clue_enabled)
        extended = model_extensions.finalize(base)

        assert ("clue" in extended.model_fields) is expected
        assert set(model_extensions.pending(BaseHit)) == ({"clue"} if expected else set())
        assert "clue" not in base.model_fields


def test_declaration_runner_rejects_legacy_only_extensions():
    hook = Mock()
    typed = BasePluginConfig.model_validate(
        {"name": "typed", "modules": {"models": {"declare_extensions": {"overview": hook}}}}
    )
    legacy = BasePluginConfig.model_validate({"name": "legacy", "modules": {"odm": {"modify_odm": {"overview": True}}}})

    with model_extensions.isolated():
        with pytest.raises(HowlerAttributeError, match="Plugin legacy defines legacy ODM extensions for overview"):
            declare_model_extensions(BaseOverview, index="overview", plugins=[typed, legacy])
        hook.assert_not_called()
        assert not model_extensions.pending(BaseOverview)


def test_finalization_is_deterministic_across_plugin_orders():
    def plugin(name, fields):
        def declare():
            for field in fields:
                model_extensions.declare(BaseOverview, field, OptionalKeyword, plugin=name)

        return BasePluginConfig.model_validate(
            {"name": name, "modules": {"models": {"declare_extensions": {"overview": declare}}}}
        )

    plugins = [plugin("first", ["zeta", "alpha"]), plugin("second", ["beta"]), plugin("third", ["gamma"])]
    snapshots = []
    for order in itertools.permutations(plugins):
        with model_extensions.isolated():
            declare_model_extensions(BaseOverview, index="overview", plugins=order)
            extended = model_extensions.finalize(BaseOverview)
            assert list(extended.model_fields) == [*BaseOverview.model_fields, "alpha", "zeta", "beta", "gamma"]
            snapshots.append(
                (
                    extended.model_json_schema(),
                    model_registry.mapping(extended),
                    extended.model_validate(DOCUMENT_DATA["overview"]).model_dump(),
                )
            )

    assert all(snapshot == snapshots[0] for snapshot in snapshots[1:])


@pytest.fixture
def plugin_interpreter(tmp_path):
    plugins = {"export_team_plugin": "team", "export_region_plugin": "region"}
    for name, field in plugins.items():
        package = tmp_path / name
        package.mkdir()
        (package / "__init__.py").write_text("")
        manifest = {
            "name": name,
            "modules": {
                "routes": [f"{name}.routes"],
                "operations": [f"{name}.actions"],
                "token_functions": {"auth": f"{name}.tokens:get_token"},
                "odm": {"generation": {"overview": f"{name}.generation:generate"}},
                "models": {"declare_extensions": {"overview": f"{name}.extension:declare_overview_extension"}},
            },
        }
        (package / "config.py").write_text(
            "from howler.plugins.config import BasePluginConfig\n"
            f"config = BasePluginConfig.model_validate({manifest!r})\n"
        )
        for module in ("routes", "actions", "tokens", "generation"):
            (package / f"{module}.py").write_text("raise AssertionError('plugin code imported during discovery')\n")
        (package / "extension.py").write_text(
            dedent(f"""\
                from typing import Annotated
                from howler.models import Keyword, metadata, model_extensions
                from howler.models.overview import BaseOverview

                calls = 0

                def declare_overview_extension():
                    global calls
                    calls += 1
                    model_extensions.declare(
                        BaseOverview, {field!r}, Annotated[Keyword | None, metadata(default=None)], plugin={name!r}
                    )
                """)
        )

    # Pin config and imports before Python starts; the parent pytest process already loaded its models.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(("HWL_", "COVERAGE_"))}
    env.update(
        {
            "APP_NAME": "howler-model-export-test",
            "HWL_CONF_FOLDER": str(tmp_path),
            "HWL_CLASSIFICATION_PATH": str(API_DIR / "howler/common/classification.yml"),
            "HWL_CORE__PLUGINS": json.dumps(list(plugins)),
            "HWL_CORE__CLUE__ENABLED": "false",
            "HWL_LOGGING__LOG_DIRECTORY": str(tmp_path / "logs"),
            "PYTHONPATH": os.pathsep.join([str(tmp_path), str(API_DIR)]),
            "PYTHONOPTIMIZE": "0",
            "TESTING": "true",
        }
    )

    def run(script):
        result = subprocess.run(
            [sys.executable, "-B", "-c", dedent(script)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

    return run


def test_get_plugins_imports_only_plugin_configs(plugin_interpreter):
    plugin_interpreter("""\
        import sys
        from howler.plugins import get_plugins

        plugins = get_plugins()
        assert {plugin.name for plugin in plugins} == {"export_team_plugin", "export_region_plugin"}
        for plugin in plugins:
            loaded = {name for name in sys.modules if name == plugin.name or name.startswith(plugin.name + ".")}
            assert loaded == {plugin.name, plugin.name + ".config"}, loaded
            modules = plugin.modules
            references = [
                *modules.routes.references,
                *modules.operations.references,
                *modules.token_functions.references.values(),
                *modules.odm.generation.references.values(),
                *modules.models.declare_extensions.values(),
            ]
            assert len(references) == 5
            assert all(not reference.resolved for reference in references)
        assert "howler.models.overview" not in sys.modules
        assert all(first is second for first, second in zip(plugins, get_plugins()))
        """)


@pytest.mark.parametrize("plugins_first", [False, True], ids=["model-first", "plugins-first"])
def test_overview_export_includes_plugin_fields_in_either_import_order(plugin_interpreter, plugins_first):
    plugin_interpreter(f"""\
        import importlib
        import pickle
        import sys

        assert "howler.models.overview" not in sys.modules
        if {plugins_first!r}:
            from howler.plugins import get_plugins
            assert len(get_plugins()) == 2
            assert "howler.models.overview" not in sys.modules

        from howler.models.overview import BaseOverview, Overview
        from howler.plugins import get_plugins

        assert {{"team", "region"}} <= Overview.model_fields.keys()
        assert {{"team", "region"}}.isdisjoint(BaseOverview.model_fields)
        instance = Overview.model_validate({{
            "analytic": "export test", "content": "# Overview", "team": "blue", "region": "east"
        }})
        assert instance.team == "blue" and instance.region == "east"
        restored = pickle.loads(pickle.dumps(instance))
        assert type(restored) is Overview and restored == instance

        assert importlib.import_module("howler.models.overview").Overview is Overview
        plugins = get_plugins()
        assert {{plugin.name for plugin in plugins}} == {{"export_team_plugin", "export_region_plugin"}}
        for plugin in plugins:
            assert sys.modules[plugin.name + ".extension"].calls == 1
        """)
