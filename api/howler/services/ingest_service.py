from collections.abc import Callable, Iterable, Sequence
from typing import Any, Literal, TypeVar, cast

from howler.common.exceptions import HowlerValueError, ResourceExists
from howler.common.loader import datastore
from howler.datastore.collection import ESCollection
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.write_context import WriteContext
from howler.odm.base import Model
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.services import annotation_service, post_write_service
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


def delete_records(
    index: Literal["hit", "event"],
    record_ids: Iterable[str],
    *,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    ds: HowlerDatastore | None = None,
) -> list[str]:
    """Delete records and their linked annotations, cleaning up confirmed deletions even if a later one fails.

    Args:
        index: Index containing the records.
        record_ids: IDs of the records to delete.
        refresh: Refresh policy for the record and annotation deletes.
        ds: Optional datastore override.

    Returns:
        list[str]: IDs of the records that were deleted.
    """
    store = ds if ds is not None else datastore()
    with annotation_service.cleanup_deleted_targets(index, refresh=refresh, ds=store) as deleted:
        for record_id in record_ids:
            if cast("Any", store[index].delete)(record_id, refresh=refresh):
                deleted.append(record_id)
    return deleted


def overwrite_record(
    index: str,
    id: str,
    record: Model | dict[str, Any],
    version: str | None,
    user: User | None = None,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> str:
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
        str: The version token of the saved record.

    Raises:
        HowlerValueError: If the record's embedded ``howler.id`` does not match ``id``.
    """
    if isinstance(record, (Hit, Event)):
        embedded_ids: list[Any] = [record.howler.id]
    else:
        record_dict = cast(dict[str, Any], record)
        if any(key.startswith("howler.id.") for key in record_dict):
            raise HowlerValueError("Cannot change howler.id during overwrite.")
        howler_data = record_dict.get("howler")
        embedded_ids = [record_dict["howler.id"]] if "howler.id" in record_dict else []
        if isinstance(howler_data, dict) and "id" in howler_data:
            embedded_ids.append(howler_data["id"])

    if any(embedded_id != id for embedded_id in embedded_ids):
        raise HowlerValueError("Cannot change howler.id during overwrite.")

    result = datastore()[index].save(id, record, version=version, refresh=refresh)
    records = (record,) if isinstance(record, (Hit, Event)) else ()
    write_context = WriteContext(cause="update", user=user, records=records, refresh=refresh)
    post_write_service.record_saved(index, id, write_context)

    return result
