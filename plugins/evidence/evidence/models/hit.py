"""Typed extension declaration wiring the Evidence model onto the Hit document.

This declaration is applied when ``howler.models.hit`` exports ``Hit`` from ``BaseHit``.
"""

from __future__ import annotations

from typing import Annotated

from howler.models import metadata, model_extensions

from evidence.models.evidence import Evidence

PLUGIN_NAME = "evidence"


def declare_hit_extension() -> None:
    """Declare the ``evidence`` field once, before ``BaseHit`` is finalized into ``Hit``."""
    # Imported here so this module can be imported before or while howler.models.hit is.
    from howler.models.hit import BaseHit

    model_extensions.declare(
        BaseHit,
        "evidence",
        Annotated[list[Evidence], metadata(default=[], description="A list of additional ECS objects.")],
        plugin=PLUGIN_NAME,
    )
