from collections.abc import Callable, Sequence
from typing import Any, Literal, TypeVar

from howler.common.exceptions import ResourceExists
from howler.common.loader import datastore
from howler.datastore.collection import ESCollection
from howler.datastore.write_context import WriteContext
from howler.odm.base import Model
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.services import post_write_service
from howler.services.post_write_service import RecordType

RecordT = TypeVar("RecordT", Hit, Event)


def bulk_create_records(
    record_type: RecordType,
    records: list[RecordT],
    *,
    collection: ESCollection[RecordT],
    user: User | None = None,
    overwrite: bool = False,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    on_prepare: Callable[[RecordT], None] | None = None,
) -> list[RecordT]:
    """Bulk create records, raising if any already exists when overwrite is disabled.

    Args:
        record_type: The type of record being created ("hit" or "event").
        records: Records to persist.
        collection: Datastore collection to write to.
        user: Optional acting user for post-write processing.
        overwrite: Whether existing records may be replaced.
        refresh: Optional datastore refresh strategy ("true", "false", "wait_for").
        on_prepare: Optional callback invoked for each record after the existence check.

    Returns:
        The records that were actually written, in the order they were supplied.

    Raises:
        ResourceExists: If a record already exists and ``overwrite`` is False.
    """
    bulk_plan = collection.get_bulk_plan()

    for record in records:
        if not overwrite and collection.exists(record.howler.id):
            raise ResourceExists(f"{record_type.capitalize()} {record.howler.id} already exists in datastore")

        if on_prepare is not None:
            on_prepare(record)

        if overwrite:
            bulk_plan.add_index_operation(record.howler.id, record)
        else:
            bulk_plan.add_insert_operation(record.howler.id, record)

    write_context = WriteContext(cause="create", user=user, records=tuple(records), refresh=refresh)
    result = post_write_service.bulk_write(record_type, collection, bulk_plan, write_context)

    written_ids = set(result.written_ids)
    return [record for record in records if record.howler.id in written_ids]


def collect_unwritten_warnings(
    requested: Sequence[Hit | Event],
    written: Sequence[Hit | Event],
    *,
    label: str = "Record",
) -> tuple[set[str], set[str], list[str]]:
    """Compute written and skipped IDs along with skip warnings for unwritten records.

    Args:
        requested: Records that were submitted for creation.
        written: Records that were actually written to the datastore.
        label: Prefix used in warning messages (for example, "Hit" or "Record").

    Returns:
        A tuple of ``(written_ids, skipped_ids, warnings)``.
    """
    written_ids = {odm.howler.id for odm in written}
    skipped_ids = {odm.howler.id for odm in requested} - written_ids
    warnings = [
        f"{label} {odm.howler.id} could not be written and was skipped."
        for odm in requested
        if odm.howler.id in skipped_ids
    ]
    return written_ids, skipped_ids, warnings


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
