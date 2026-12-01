import re
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any
from urllib.parse import SplitResult, urlsplit

from pydantic import BaseModel

from howler.common.exceptions import HowlerValueError
from howler.models.base import HowlerModelMixin

NOTEBOOK_PATH = re.compile(r"/notebooks/(?P<id>[0-9]+)(?:-[A-Za-z0-9_-]*)?")
HOST_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?")

_raw = object.__getattribute__


class _SafeTemplateScope:
    """Expose safe mapping/sequence protocols, but no Python attributes to templates."""

    __slots__ = ("_value",)  # pyright: ignore[reportUninitializedInstanceVariable, reportUnannotatedClassAttribute]

    def __init__(self, value: Any) -> None:
        object.__setattr__(self, "_value", value)

    def __getattribute__(self, name: str) -> Any:
        # Chevron's Callable ABC check reads __class__; dunder names are rejected before rendering.
        if name == "__class__":
            return _raw(self, name)
        raise AttributeError(name)

    def __str__(self) -> str:
        return str(_raw(self, "_value"))

    def __repr__(self) -> str:
        return repr(_raw(self, "_value"))


class _SafeTemplateMapping(_SafeTemplateScope, Mapping[str, Any]):
    __slots__ = ()

    def __getitem__(self, key: str) -> Any:
        return _raw(self, "_value")[key]

    def __iter__(self):
        return iter(_raw(self, "_value"))

    def __len__(self) -> int:
        return len(_raw(self, "_value"))


class _SafeTemplateSequence(_SafeTemplateScope, Sequence[Any]):
    __slots__ = ()

    def __getitem__(self, index: int | slice) -> Any:
        if not isinstance(index, (int, slice)):
            raise TypeError(index)
        return _raw(self, "_value")[index]

    def __len__(self) -> int:
        return len(_raw(self, "_value"))


class _SafeTemplateScalar(_SafeTemplateScope):
    __slots__ = ()

    def __getitem__(self, key: Any) -> Any:
        raise IndexError(key) if isinstance(key, int) else TypeError(key)

    def __bool__(self) -> bool:
        return bool(_raw(self, "_value"))

    def __eq__(self, other: object) -> bool:
        return _raw(self, "_value") == other


def safe_template_value(value: Any) -> Any:
    """Convert data to mapping-only scopes that cannot expose callables or attributes."""
    if isinstance(value, HowlerModelMixin):
        value = value.as_primitives()
    elif isinstance(value, BaseModel):
        value = value.model_dump(mode="python")
    if isinstance(value, Mapping):
        return _SafeTemplateMapping(
            {key: safe_template_value(item) for key, item in value.items() if isinstance(key, str)}
        )
    if isinstance(value, (list, tuple)):
        return _SafeTemplateSequence([safe_template_value(item) for item in value])
    if isinstance(value, Enum):
        return safe_template_value(value.value)
    return _SafeTemplateScalar(value if value is None or type(value) in {str, bool, int, float} else str(value))


def validate_template_vocabulary(template: str) -> None:
    """Reject templates that could escape the safe data-only lookup boundary.

    Args:
        template: The chevron template source to validate.
    """
    position = 0
    while (start := template.find("{{", position)) != -1:
        triple = template.startswith("{{{", start)
        open_length = 3 if triple else 2
        closing = template.find("}}}" if triple else "}}", start + open_length)
        if closing == -1:
            if triple and template.find("}}", start + open_length) != -1:
                raise HowlerValueError("Unclosed triple-brace tag in notebook template")
            break

        position = closing + open_length
        raw_tag = template[start + open_length : closing]
        if triple and "}}" in raw_tag:
            raise HowlerValueError("Nested closing delimiters are not supported in triple-brace tags")
        tag = raw_tag.strip()
        if tag.startswith("="):
            raise HowlerValueError("Custom notebook template delimiters are not supported")

        # chevron classifies tags from the unstripped text, so only a literal "{{!" comment is safe to skip
        if not triple and raw_tag.startswith("!"):
            continue

        if tag and tag[0] in "#^/>&":
            tag = tag[1:].strip()
        if any("__" in part for part in tag.split(".")):
            raise HowlerValueError("Python dunder attributes are not supported in notebook templates")


def get_template_source(source: str | list[str]) -> str:
    """Normalize the two nbformat source shapes supported for code cells.

    Args:
        source: The cell source, either a string or a list of string lines.
    """
    if isinstance(source, str):
        return source

    if not isinstance(source, list) or not all(isinstance(line, str) for line in source):
        raise HowlerValueError("Notebook code cell source must be a string or list of strings")

    return "".join(source)


def get_notebook_id(link: str) -> str:
    """Return the ID from a canonical NBGallery notebook link.

    Args:
        link: The notebook link, either an absolute http(s) URL on an nbgallery host or an absolute path.
    """
    if not isinstance(link, str) or not link:
        raise HowlerValueError("Invalid notebook source")
    if "?" in link or "#" in link or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in link):
        raise HowlerValueError("Invalid notebook source")

    try:
        parsed = urlsplit(link)
        parsed.port
    except ValueError as error:
        raise HowlerValueError("Invalid notebook source") from error

    if parsed.scheme or parsed.netloc:
        _validate_nbgallery_url(parsed)
    elif not link.startswith("/") or link.startswith("//") or parsed.path != link:
        raise HowlerValueError("Invalid notebook source")

    match = NOTEBOOK_PATH.fullmatch(parsed.path)
    if not match:
        raise HowlerValueError("Invalid notebook source")
    return match.group("id")


def _validate_nbgallery_url(parsed: SplitResult) -> None:
    """Raise unless the parsed URL is a plain http(s) URL on an nbgallery host without credentials."""
    hostname = parsed.hostname
    if parsed.scheme.lower() not in {"http", "https"}:
        raise HowlerValueError("Invalid notebook source")
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise HowlerValueError("Invalid notebook source")
    if not hostname or hostname.endswith("."):
        raise HowlerValueError("Invalid notebook source")
    if hostname.lower().split(".", 1)[0] != "nbgallery":
        raise HowlerValueError("Invalid notebook source")
    if any(not HOST_LABEL.fullmatch(label) for label in hostname.split(".")):
        raise HowlerValueError("Invalid notebook source")
