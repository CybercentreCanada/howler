from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import Annotated

import pytest

from howler.common.exceptions import HowlerImportError, HowlerValueError
from howler.models import (
    HowlerEmbeddedModel,
    HowlerESModel,
    Keyword,
    ModelExtensionRegistry,
    declare_model_extensions,
    metadata,
    model_extensions,
    model_registry,
    register_model,
)
from howler.models.clue import declare_hit_extension
from howler.models.hit import BaseHit
from howler.models.user import BaseUser
from howler.plugins.config import BasePluginConfig

OptionalKeyword = Annotated[Keyword | None, metadata(default=None)]


@register_model(index=True, store=True, id_field="target_id")
class Target(HowlerESModel):
    target_id: Keyword
    name: Keyword


@register_model(index=True, store=True, id_field="target_id")
class BaseNamed(Target):
    """A base document model."""


def test_composition_is_ordered_cached_and_preserves_id():
    registry = ModelExtensionRegistry()
    plain = ModelExtensionRegistry().finalize(Target)
    assert plain is not Target and issubclass(plain, Target) and plain.model_fields.keys() == Target.model_fields.keys()
    registry.declare(Target, "zeta", OptionalKeyword, plugin="z")
    registry.declare(Target, "alpha", OptionalKeyword, plugin="a")
    assert "alpha" not in model_registry.mapping(Target)["properties"]
    model = registry.finalize(Target)
    assert list(model.model_fields)[-2:] == ["alpha", "zeta"]
    assert model_registry.mapping(model)["properties"]["alpha"]["type"] == "keyword"
    assert registry.finalize(Target) is model
    with pytest.raises(HowlerValueError, match="already been finalized"):
        registry.declare(Target, "late", OptionalKeyword, plugin="late")
    registry.declare(BaseUser, "plugin_data", OptionalKeyword, plugin="plugin")
    assert model_registry.metadata(registry.finalize(BaseUser)).id_field == "user_id"


def test_finalize_names_derived_class_after_export():
    registry = ModelExtensionRegistry()
    exported = registry.finalize(BaseNamed)
    assert (exported.__name__, exported.__qualname__, exported.__module__) == ("Named", "Named", __name__)
    assert exported.__doc__ == BaseNamed.__doc__
    assert model_registry.metadata(exported).id_field == "target_id"

    custom = ModelExtensionRegistry().finalize(BaseNamed, name="Custom", module="example.module")
    assert (custom.__name__, custom.__qualname__, custom.__module__) == ("Custom", "Custom", "example.module")


def test_required_and_embedded_extensions_are_rejected():
    class Embedded(HowlerEmbeddedModel):
        value: Keyword | None = None

    registry = ModelExtensionRegistry()
    for annotation in (Keyword, Keyword | None):
        with pytest.raises(HowlerValueError, match="must declare a default"):
            registry.declare(Target, "required", annotation, plugin="one")
    with pytest.raises(HowlerValueError, match="embedded model"):
        registry.declare(Embedded, "extra", OptionalKeyword, plugin="one")
    assert not registry.pending(Target)


def test_duplicate_serialized_names_and_illegal_fields():
    @register_model(index=True, store=True, id_field="target_id")
    class Aliased(Target):
        internal_name: Annotated[Keyword, metadata(alias="public_name")]

    class Duplicate(Target):
        different_name: Annotated[Keyword, metadata(alias="name")]

    registry = ModelExtensionRegistry()
    with pytest.raises(HowlerValueError, match="Duplicate serialized field name"):
        model_registry.register_derived(Duplicate, Target)
    with pytest.raises(HowlerValueError, match="conflicts"):
        registry.declare(
            Aliased, "plugin_name", Annotated[Keyword, metadata(alias="public_name", default="")], plugin="one"
        )
    registry.declare(Aliased, "first", Annotated[Keyword, metadata(alias="shared", default="")], plugin="one")
    with pytest.raises(HowlerValueError, match="Duplicate serialized field name"):
        registry.declare(Aliased, "second", Annotated[Keyword, metadata(alias="shared", default="")], plugin="two")
    with pytest.raises(HowlerValueError, match="already declared"):
        registry.declare(Aliased, "first", OptionalKeyword, plugin="two")
    for name in ("Bad-Name!", "__access_lvl__", "id"):
        with pytest.raises(HowlerValueError, match="Illegal extension field name"):
            registry.declare(Target, name, OptionalKeyword, plugin="one")
    with pytest.raises(HowlerValueError, match="Illegal extension field name"):
        registry.declare(Target, "looks_valid", Annotated[Keyword, metadata(alias="id", default="")], plugin="two")


@pytest.mark.parametrize("name,storage", [("public_name", "other_storage"), ("other_name", "internal_name")])
def test_python_and_storage_names_cannot_cross_between_fields(name, storage):
    @register_model(index=True, store=True, id_field="target_id")
    class BaseTarget(Target):
        internal_name: Annotated[Keyword, metadata(alias="public_name")]

    registry = ModelExtensionRegistry()
    with pytest.raises(HowlerValueError, match="conflicts"):
        registry.declare(BaseTarget, name, Annotated[Keyword, metadata(alias=storage, default="")], plugin="second")
    registry.declare(
        Target, "internal_name", Annotated[Keyword, metadata(alias="public_name", default="")], plugin="first"
    )
    with pytest.raises(HowlerValueError, match="conflicts"):
        registry.declare(Target, name, Annotated[Keyword, metadata(alias=storage, default="")], plugin="second")


def test_imported_hook_restores_nested_scopes_on_error():
    previous = model_extensions.pending(BaseHit), model_extensions.is_finalized(BaseHit)
    with model_extensions.isolated():
        model_extensions.declare(BaseHit, "outer_only", OptionalKeyword, plugin="outer")
        outer = model_extensions.finalize(BaseHit)
        with pytest.raises(HowlerValueError, match="already been finalized"), model_extensions.isolated():
            declare_hit_extension()
            assert "clue" in model_extensions.finalize(BaseHit).model_fields
            declare_hit_extension()
        assert model_extensions.finalize(BaseHit) is outer
    assert (model_extensions.pending(BaseHit), model_extensions.is_finalized(BaseHit)) == previous


def test_concurrent_scopes_preserve_unscoped_startup_changes():
    registry = ModelExtensionRegistry()
    registry.declare(Target, "startup", OptionalKeyword, plugin="startup")
    original = registry.finalize(Target)

    def worker():
        with registry.isolated():
            registry.declare(Target, "worker", OptionalKeyword, plugin="worker")
            assert "worker" in registry.finalize(Target).model_fields
        assert registry.finalize(Target) is original
        registry.clear()
        registry.declare(Target, "replacement", OptionalKeyword, plugin="startup")
        return registry.finalize(Target)

    with ThreadPoolExecutor(max_workers=1) as pool, registry.isolated():
        registry.declare(Target, "local", OptionalKeyword, plugin="local")
        local = registry.finalize(Target)
        assert Context().run(registry.finalize, Target) is original
        replacement = pool.submit(worker).result(timeout=10)
        assert registry.finalize(Target) is local
    assert registry.finalize(Target) is replacement


_LOADING_MODULE = "test_partial_widget_module"


@register_model(index=True, store=True, id_field="target_id")
class BaseWidget(Target):
    """A document model whose defining module is still being imported."""


def _plugin(hook):
    return BasePluginConfig.model_validate(
        {"name": "hook-plugin", "modules": {"models": {"declare_extensions": {"widget": hook}}}}
    )


@pytest.fixture
def loading_module(monkeypatch):
    module = ModuleType(_LOADING_MODULE)
    module.__spec__ = ModuleSpec(_LOADING_MODULE, None)
    module.__spec__._initializing = True  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, _LOADING_MODULE, module)
    monkeypatch.setattr(BaseWidget, "__module__", _LOADING_MODULE)
    return module


def _raise(error):
    def hook():
        raise error

    return hook


def test_hook_importing_export_from_loading_module_explains_base_import(loading_module):
    error = ImportError(f"cannot import name 'Widget' from partially initialized module {_LOADING_MODULE!r}")
    error.name = _LOADING_MODULE

    with model_extensions.isolated(), pytest.raises(HowlerValueError) as raised:
        declare_model_extensions(BaseWidget, index="widget", plugins=[_plugin(_raise(error))])

    message = str(raised.value)
    assert "hook-plugin" in message and f"must import BaseWidget from {_LOADING_MODULE}, not Widget" in message
    assert raised.value.__cause__ is error


@pytest.mark.parametrize("initializing", [True, False])
def test_unrelated_hook_import_errors_pass_through(loading_module, initializing):
    loading_module.__spec__._initializing = initializing  # type: ignore[union-attr]
    unrelated = ImportError("No module named 'missing_dependency'", name="missing_dependency")
    matching_but_loaded = ImportError("cannot import name 'Widget'", name=_LOADING_MODULE)

    with model_extensions.isolated():
        with pytest.raises(ImportError) as raised:
            declare_model_extensions(BaseWidget, index="widget", plugins=[_plugin(_raise(unrelated))])
        assert raised.value is unrelated

        # A hook module that cannot be imported keeps the plugin and dotted path in its error.
        broken = _plugin("test.utils.plugins.missing_hook:declare_widget_extension")
        with pytest.raises(
            HowlerImportError, match="Plugin hook-plugin could not import 'test.utils.plugins.missing_hook"
        ):
            declare_model_extensions(BaseWidget, index="widget", plugins=[broken])

        if not initializing:
            with pytest.raises(ImportError) as raised:
                declare_model_extensions(BaseWidget, index="widget", plugins=[_plugin(_raise(matching_but_loaded))])
            assert raised.value is matching_but_loaded
