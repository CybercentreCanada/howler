"""Describe datastore writes for post-write processing."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from howler.odm.models.event import Event
    from howler.odm.models.hit import Hit
    from howler.odm.models.user import User

WriteCause = Literal["create", "update", "add_label", "remove_label", "promote", "demote", "link"]


@dataclass(frozen=True)
class WriteContext:
    """Describe a write and retain its in-memory records for post-write processing.

    Args:
        cause: The reason for the write.
        user: The user responsible for the write, when applicable.
        records: In-memory records available to post-write processing.
        refresh: The datastore refresh policy used for the write.
        correlation_only_ids: Create IDs that should be correlated but should not
            repeat create analytics or actions.
        search_visible: Whether every index the write touched has already been refreshed, so actions
            can search for the records without refreshing again. Unlike ``refresh``, this does not
            describe the write's own refresh policy.
    """

    cause: WriteCause
    user: "User | None" = None
    records: Sequence["Hit | Event"] = ()
    refresh: Literal["true", "false", "wait_for"] | None = None
    correlation_only_ids: frozenset[str] = frozenset()
    search_visible: bool = False
