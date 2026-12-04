from typing import Any, Literal

from howler.common.loader import datastore
from howler.datastore.write_context import WriteContext
from howler.odm.base import Model
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.services import post_write_service


def overwrite_record(
    index: str,
    id: str,
    record: Model | dict[str, Any],
    version: str | None,
    user: User | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> bool:
    """Replace a record in an index, guarded by its version.

    Hits and events reach the post-write hook once the save succeeds.

    Args:
        index: The index containing the record.
        id: The ID of the record to replace.
        record: The full replacement record.
        version: The version the record must still be at for the save to succeed.
        user: Optional acting user for post-write processing.
        refresh: Optional datastore refresh strategy ("true", "false", "wait_for").

    Returns:
        bool: True if the record was saved.
    """
    result = datastore()[index].save(id, record, version=version, refresh=refresh)
    records = (record,) if isinstance(record, (Hit, Event)) else ()
    write_context = WriteContext(cause="update", user=user, records=records, refresh=refresh)
    post_write_service.record_saved(index, id, write_context)

    return result
