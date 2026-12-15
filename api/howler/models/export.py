"""Import-time export of finalized Howler document models.

Each document model module defines ``Base<X>`` and exports ``<X> = export_model(Base<X>, index=...)``.
Exporting runs the enabled extension hooks for that index and returns the finalized subclass, so the
imported name is the runtime schema. Plugin and configuration imports happen lazily, inside the call,
to keep ``howler.models`` free of import cycles.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable
from typing import TYPE_CHECKING, TypeVar, cast

from pydantic import BaseModel

from howler.common.exceptions import HowlerAttributeError, HowlerValueError
from howler.models.extensions import model_extensions

if TYPE_CHECKING:
    from howler.plugins.config import BasePluginConfig

logger = logging.getLogger("howler.models.export")

ModelT = TypeVar("ModelT", bound=BaseModel)


def _reject_legacy_extensions(plugins: Iterable[BasePluginConfig], index: str) -> None:
    for plugin in plugins:
        if index in plugin.modules.odm.modify_odm and index not in plugin.modules.models.declare_extensions:
            raise HowlerAttributeError(
                f"Plugin {plugin.name} defines legacy ODM extensions for {index} without matching typed "
                "model extensions. Add modules.models.declare_extensions entries before using this plugin "
                "with Pydantic-backed collections."
            )


def _is_initializing(module_name: str) -> bool:
    module = sys.modules.get(module_name)
    return module is not None and bool(getattr(getattr(module, "__spec__", None), "_initializing", False))


def _imports_partial_module(error: BaseException, module_name: str) -> bool:
    """Whether an import error, or one of its causes, failed to import from ``module_name``."""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ImportError) and current.name == module_name:
            return True
        current = current.__cause__ or current.__context__
    return False


def declare_model_extensions(
    base: type[BaseModel], *, index: str, plugins: Iterable[BasePluginConfig], clue_enabled: bool = False
) -> None:
    """Declare every extension for ``base`` from Clue (when enabled) and the given plugins' hooks.

    Each plugin's ``modules.models.declare_extensions[index]`` hook is imported and called exactly once.
    Unlike other plugin references, hook failures are never skipped: a missing extension would silently
    change the exported model and its Elasticsearch mappings.
    """
    plugins = list(plugins)
    _reject_legacy_extensions(plugins, index)

    if index == "hit" and clue_enabled:
        from howler.models.clue import declare_hit_extension

        declare_hit_extension()

    exported_name = base.__name__.removeprefix("Base")
    for plugin in plugins:
        hook = plugin.modules.models.declare_extensions.get(index)
        if hook is None:
            continue

        logger.info("Declaring %s model extension with function from plugin %s", index, plugin.name)
        try:
            hook.resolve()()
        except ImportError as error:
            if _is_initializing(base.__module__) and _imports_partial_module(error, base.__module__):
                raise HowlerValueError(
                    f"Plugin {plugin.name} model extension hook {hook.path!r} for {index} failed while "
                    f"{base.__module__} was still being imported. Extension hooks must import {base.__name__} "
                    f"from {base.__module__}, not {exported_name}.",
                    cause=error,
                ) from error
            raise


def export_model(base: type[ModelT], *, index: str) -> type[ModelT]:
    """Declare the configured extensions for ``base`` and return its finalized, exported subclass."""
    from howler.config import config
    from howler.plugins import get_plugins

    declare_model_extensions(base, index=index, plugins=get_plugins(), clue_enabled=config.core.clue.enabled)
    return cast(type[ModelT], model_extensions.finalize(base))
