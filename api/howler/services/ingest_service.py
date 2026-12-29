from collections.abc import Callable, Iterable, Mapping, Sequence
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
from howler.services import annotation_deletion_service, post_write_service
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
    targets = collection.get_overwrite_targets([record.howler.id for record in records]) if overwrite else {}

    for record in records:
        if not overwrite and collection.exists(record.howler.id):
            raise ResourceExists(f"{record_type.capitalize()} {record.howler.id} already exists in datastore")

        if on_prepare is not None:
            on_prepare(record)

        if overwrite:
            bulk_plan.add_index_operation(record.howler.id, record, index=targets.get(record.howler.id))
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
    with annotation_deletion_service.cleanup_deleted_targets(index, refresh=refresh, ds=store) as deleted:
        for record_id in record_ids:
            if cast("Any", store[index].delete)(record_id, refresh=refresh):
                deleted.append(record_id)
    return deleted


def validate_howler_id_unchanged(fields: Mapping[str, Any], id: str) -> None:
    """Reject overwrite fields that would change the record's ``howler.id``.

    Accepts flattened keys (``howler.id``, ``howler.id.*``) as well as a nested ``howler`` mapping.

    Args:
        fields: The flattened or nested fields that will be applied to the record.
        id: The ID of the record being overwritten.

    Raises:
        HowlerValueError: If a ``howler.id.*`` child key is present, or an embedded ``howler.id`` differs from ``id``.
    """
    if any(key.startswith("howler.id.") for key in fields):
        raise HowlerValueError("Cannot change howler.id during overwrite.")

    embedded_ids: list[Any] = [fields["howler.id"]] if "howler.id" in fields else []
    howler_data = fields.get("howler")
    if isinstance(howler_data, Mapping) and "id" in howler_data:
        embedded_ids.append(howler_data["id"])

    if any(embedded_id != id for embedded_id in embedded_ids):
        raise HowlerValueError("Cannot change howler.id during overwrite.")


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
        validate_howler_id_unchanged({"howler.id": record.howler.id}, id)
    else:
        validate_howler_id_unchanged(cast(dict[str, Any], record), id)

    result = datastore()[index].save(id, record, version=version, refresh=refresh)
    records = (record,) if isinstance(record, (Hit, Event)) else ()
    write_context = WriteContext(cause="update", user=user, records=records, refresh=refresh)
    post_write_service.record_saved(index, id, write_context)

    return result
