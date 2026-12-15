"""Typed extension declaration wiring the Sentinel model onto the Hit document.

This declaration is applied when ``howler.models.hit`` exports ``Hit`` from ``BaseHit``.
"""

from __future__ import annotations

from typing import Annotated

from howler.models import metadata, model_extensions

from sentinel.models.sentinel import Sentinel

PLUGIN_NAME = "sentinel"


def declare_hit_extension() -> None:
    """Declare the ``sentinel`` field once, before ``BaseHit`` is finalized into ``Hit``."""
    # Imported here so this module can be imported before or while howler.models.hit is.
    from howler.models.hit import BaseHit

    model_extensions.declare(
        BaseHit,
        "sentinel",
        Annotated[Sentinel | None, metadata(default=None, description="Sentinel metadata associated with this alert")],
        plugin=PLUGIN_NAME,
    )
