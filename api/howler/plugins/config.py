import importlib
import logging
import re
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Generic, TypeVar, cast

from pydantic import BaseModel, Field, GetCoreSchemaHandler, model_validator
from pydantic_core import core_schema
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, YamlConfigSettingsSource

from howler.common.exceptions import HowlerImportError
from howler.common.logging import HWL_DATE_FORMAT, HWL_LOG_FORMAT

T = TypeVar("T")
_UNRESOLVED = object()

logger = logging.getLogger("howler.plugins.config")
logger.setLevel(logging.INFO)
console = logging.StreamHandler()
console.setLevel(logging.INFO)
console.setFormatter(logging.Formatter(HWL_LOG_FORMAT, HWL_DATE_FORMAT))
logger.addHandler(console)

_IDENTIFIER_PATH = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_REFERENCE_PATTERN = re.compile(rf"{_IDENTIFIER_PATH}(?::{_IDENTIFIER_PATH})?")


def _lookup(module: Any, attribute: str, path: str) -> Any:
    """Look up a dotted attribute, reporting a missing one as an import failure."""
    value = module
    for part in attribute.split("."):
        try:
            value = getattr(value, part)
        except AttributeError as error:
            raise ImportError(f"{path!r} has no attribute {part!r}") from error
    return value


def _import_path(path: str) -> Any:
    """Import ``module:attr.path`` or ``module.path[.attr]``, matching Pydantic's ImportString semantics.

    Only a missing module or attribute is an ``ImportError``; errors raised while a module executes propagate.
    """
    if ":" in path:
        module_name, attribute = path.split(":", 1)
        return _lookup(importlib.import_module(module_name), attribute, path)

    try:
        return importlib.import_module(path)
    except ModuleNotFoundError as error:
        # Only fall back to an attribute lookup when the full path itself was the missing module.
        if "." not in path or error.name != path:
            raise
    module_name, attribute = path.rsplit(".", 1)
    return _lookup(importlib.import_module(module_name), attribute, path)


class PluginReference:
    """A validated reference to plugin code that is imported on first use and then cached.

    Plugin configuration is loaded while Howler's models are still being imported, so it must
    never import plugin code itself. Callers use :meth:`resolve` to obtain the referenced object.
    Both outcomes are cached: a reference that cannot be imported is attempted only once.
    """

    __slots__ = ("_error", "_resolved", "_value", "path", "plugin")

    def __init__(self, path: str, *, plugin: str | None = None) -> None:
        self.path = path
        self.plugin = plugin
        self._value: Any = None
        self._resolved = False
        self._error: HowlerImportError | None = None

    @classmethod
    def of(cls, value: Any, *, plugin: str | None = None) -> "PluginReference":
        """Wrap an already-imported object."""
        module = getattr(value, "__module__", None)
        name = getattr(value, "__qualname__", None) or getattr(value, "__name__", None)
        reference = cls(f"{module}:{name}" if module and name else repr(value), plugin=plugin)
        reference._value = value
        reference._resolved = True
        return reference

    @property
    def resolved(self) -> bool:
        """Whether the referenced object has already been imported."""
        return self._resolved

    @property
    def failed(self) -> bool:
        """Whether importing the referenced object has already failed."""
        return self._error is not None

    def resolve(self) -> Any:
        """Import (once) and return the referenced object.

        Raises the same cached ``HowlerImportError`` on every call after the first failed import.
        """
        if self._error is not None:
            raise self._error.with_traceback(None)
        if not self._resolved:
            try:
                value = _import_path(self.path)
            except ImportError as error:
                self._error = HowlerImportError(
                    f"Plugin {self.plugin or '<unknown>'} could not import {self.path!r}: {error}", cause=error
                )
                raise self._error from error
            self._value = value
            self._resolved = True
        return self._value

    def __repr__(self) -> str:
        return f"PluginReference({self.path!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, PluginReference):
            return self.path == other.path
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.path)

    @classmethod
    def validate(cls, value: Any) -> "PluginReference":
        """Coerce a value to a plugin reference, rejecting malformed ones."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            if not _REFERENCE_PATTERN.fullmatch(value):
                raise ValueError(f"Invalid plugin reference {value!r}; expected 'module.path' or 'module.path:attr'")
            return cls(value)
        return cls.of(value)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            cls.validate,
            serialization=core_schema.plain_serializer_function_ser_schema(lambda reference: reference.path),
        )


def _try_resolve(reference: PluginReference, log: logging.Logger = logger) -> Any:
    """Resolve a reference, logging once per process and returning ``_UNRESOLVED`` on ``HowlerImportError``."""
    already_failed = reference.failed
    try:
        return reference.resolve()
    except HowlerImportError:
        if not already_failed:
            log.exception(
                "Skipping %s from plugin %s: it could not be imported",
                reference.path,
                reference.plugin or "<unknown>",
            )
        return _UNRESOLVED


class _LazyReferences(Generic[T]):
    """Shared storage and plugin-binding logic for lazy plugin reference containers."""

    __slots__ = ("_plugin", "references")
    references: Any

    def __init__(self, *, plugin: str | None = None) -> None:
        self._plugin = plugin

    def _coerce(self, value: Any) -> PluginReference:
        reference = PluginReference.validate(value)
        if reference.plugin is None and self._plugin is not None:
            reference.plugin = self._plugin
        return reference

    def bind_plugin(self, plugin: str) -> None:
        """Record the owning plugin on this container and any unattributed references."""
        self._plugin = plugin
        references = cast("dict[str, PluginReference] | list[PluginReference]", self.references)
        refs: Iterable[PluginReference] = references.values() if isinstance(references, dict) else references
        for reference in refs:
            if reference.plugin is None:
                reference.plugin = plugin

    def __len__(self) -> int:
        return len(self.references)

    def __eq__(self, other: object) -> bool:
        return self.references == other.references if isinstance(other, type(self)) else NotImplemented

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.references!r})"


class LazyReferenceList(_LazyReferences[T]):
    """A list of ``PluginReference`` entries that resolves lazily on iteration or indexing."""

    references: list[PluginReference]

    def __init__(self, references: Iterable[Any] = (), *, plugin: str | None = None) -> None:
        super().__init__(plugin=plugin)
        self.references = [self._coerce(item) for item in references]

    def __iter__(self) -> Iterator[T]:
        for reference in self.references:
            if (value := _try_resolve(reference)) is not _UNRESOLVED:
                yield value

    def __getitem__(self, index: int) -> T:
        return self.references[index].resolve()

    def append(self, value: Any) -> None:
        """Append a plugin reference or object."""
        self.references.append(self._coerce(value))

    def extend(self, values: Iterable[Any]) -> None:
        """Extend with plugin references or objects."""
        self.references.extend(self._coerce(value) for value in values)

    @classmethod
    def _validate(cls, value: Any) -> "LazyReferenceList[Any]":
        if isinstance(value, cls):
            return value
        if isinstance(value, list):
            return cls(cast("list[Any]", value))
        raise ValueError(f"Expected a list of plugin references, got {type(value).__name__}")

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            cls._validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda container: [ref.path for ref in container.references]
            ),
        )


class LazyReferenceMap(_LazyReferences[T]):
    """A mapping of ``PluginReference`` entries that resolves lazily on lookup."""

    references: dict[str, PluginReference]

    def __init__(self, references: dict[str, Any] | None = None, *, plugin: str | None = None) -> None:
        super().__init__(plugin=plugin)
        self.references = {key: self._coerce(value) for key, value in references.items()} if references else {}

    def get(self, key: str, default: T | None = None) -> T | None:
        """Return the resolved object for ``key``, or ``default`` if missing or unimportable."""
        if (reference := self.references.get(key)) is None:
            return default
        value = _try_resolve(reference)
        return default if value is _UNRESOLVED else value

    def __getitem__(self, key: str) -> T:
        return self.references[key].resolve()

    def __setitem__(self, key: str, value: Any) -> None:
        self.references[key] = self._coerce(value)

    def __contains__(self, key: object) -> bool:
        return key in self.references

    @classmethod
    def _validate(cls, value: Any) -> "LazyReferenceMap[Any]":
        if isinstance(value, cls):
            return value
        if isinstance(value, dict) and all(isinstance(key, str) for key in cast("dict[Any, Any]", value)):
            return cls(cast("dict[str, Any]", value))
        raise ValueError(
            f"Expected a string-keyed mapping of plugin references, got {type(cast('object', value)).__name__}"
        )

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            cls._validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda container: {key: ref.path for key, ref in container.references.items()}
            ),
        )


def _expand_module_map(values: dict[str, Any], namespace: str, function: str) -> dict[str, str]:
    return {
        name: f"{namespace}.{name}:{function.format(name=name)}" if value is True else value
        for name, value in values.items()
        if value is not False
    }


class ODMModules(BaseModel):
    "A set of fields for adding additional fields to Howler's ODM."

    modify_odm: dict[str, str | bool] = {}
    generation: LazyReferenceMap[Callable[..., Any]] = Field(default_factory=LazyReferenceMap)


class ModelModules(BaseModel):
    """A set of fields for declaring new Pydantic/DSL model extensions for this plugin.

    This is the typed declaration hook for the new ``howler.models.extensions`` startup
    registry, replacing the removed post-definition ``add_namespace``/``remove_namespace``
    mutation pattern. Each entry names a target model (e.g. ``hit``) whose declaration hook
    (conventionally ``declare_{target}_extension``) is called once when the target's
    ``Base<X>`` model is exported, before it is finalized.
    """

    declare_extensions: dict[str, PluginReference] = {}


class Modules(BaseModel):
    "A list of components exposed for use in Howler by this plugin."

    routes: LazyReferenceList[Any] = Field(default_factory=LazyReferenceList)
    operations: LazyReferenceList[Any] = Field(default_factory=LazyReferenceList)
    token_functions: LazyReferenceMap[Callable[[str], str]] = Field(default_factory=LazyReferenceMap)

    odm: ODMModules = ODMModules()
    models: ModelModules = ModelModules()


class BasePluginConfig(BaseSettings):
    "Configuration File for Plugin"

    name: str
    features: dict[str, bool] = {}

    modules: Modules = Modules()

    @model_validator(mode="before")
    @classmethod
    def initialize_plugin_configuration(cls, data: Any) -> Any:  # noqa: C901
        "Convert a raw yaml config into an object ready for validation by pydantic"
        if not isinstance(data, dict):
            return data

        data = cast("dict[str, Any]", data)

        # Default mutation requires plugin name
        if "name" not in data:
            logger.warning("Name is missing from configuration")
            return data

        plugin_name = data["name"]
        logger.debug("Beginning configuration parsing for plugin %s", plugin_name)

        if "modules" not in data:
            return data

        if "routes" in data["modules"] and isinstance(data["modules"]["routes"], list):
            new_routes: list[str] = []
            for route in data["modules"]["routes"]:
                new_routes.append(f"{plugin_name}.routes.{route}" if "." not in route else route)

            data["modules"]["routes"] = new_routes

        if "operations" in data["modules"] and isinstance(data["modules"]["operations"], list):
            new_operations: list[str] = []
            for operation in data["modules"]["operations"]:
                new_operations.append(f"{plugin_name}.actions.{operation}" if "." not in operation else operation)

            data["modules"]["operations"] = new_operations

        if "token_functions" in data["modules"] and isinstance(data["modules"]["token_functions"], dict):
            data["modules"]["token_functions"] = _expand_module_map(
                cast("dict[str, Any]", data["modules"]["token_functions"]), f"{plugin_name}.token", "get_token"
            )

        if "odm" in data["modules"] and isinstance(data["modules"]["odm"], dict):
            if "modify_odm" in data["modules"]["odm"] and isinstance(data["modules"]["odm"]["modify_odm"], dict):
                data["modules"]["odm"]["modify_odm"] = {
                    name: value
                    for name, value in cast("dict[str, Any]", data["modules"]["odm"]["modify_odm"]).items()
                    if value is not False
                }

            if "generation" in data["modules"]["odm"] and isinstance(data["modules"]["odm"]["generation"], dict):
                data["modules"]["odm"]["generation"] = _expand_module_map(
                    cast("dict[str, Any]", data["modules"]["odm"]["generation"]), f"{plugin_name}.odm", "generate"
                )

        if "models" in data["modules"] and isinstance(data["modules"]["models"], dict):
            models_data = cast("dict[str, Any]", data["modules"]["models"])
            if "declare_extensions" in models_data and isinstance(models_data["declare_extensions"], dict):
                models_data["declare_extensions"] = _expand_module_map(
                    cast("dict[str, Any]", models_data["declare_extensions"]),
                    f"{plugin_name}.models",
                    "declare_{name}_extension",
                )

        return data

    @model_validator(mode="after")
    def attribute_plugin_references(self) -> "BasePluginConfig":
        "Record the owning plugin on each code reference so import errors name it."
        modules = self.modules
        modules.routes.bind_plugin(self.name)
        modules.operations.bind_plugin(self.name)
        modules.token_functions.bind_plugin(self.name)
        modules.odm.generation.bind_plugin(self.name)
        for reference in modules.models.declare_extensions.values():
            if reference.plugin is None:
                reference.plugin = self.name
        return self

    @classmethod
    def settings_customise_sources(
        cls,  # noqa: ANN102
        *args,  # noqa: ANN002
        **kwargs,  # noqa: ANN002, ANN102
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        "Adds a YamlConfigSettingsSource object at the end of the settings_customize_sources response."
        return (*super().settings_customise_sources(*args, **kwargs), YamlConfigSettingsSource(cls))
