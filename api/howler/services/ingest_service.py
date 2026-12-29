from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Literal, TypeVar, cast

from mergedeep import Strategy, merge  # type: ignore[reportMissingTypeStubs]

from howler.common.exceptions import HowlerValueError, ResourceExists
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.datastore.collection import ESCollection
from howler.datastore.howler_store import INDEXES, HowlerDatastore
from howler.datastore.write_context import WriteContext
from howler.helper.search import has_access_control
from howler.odm.base import Model
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.log import LogOperationType
from howler.odm.models.user import User
from howler.security.utils import is_classification_accessible
from howler.services import aim_validation_service, annotation_deletion_service, comms_service, post_write_service
from howler.services.post_write_service import RecordType
from howler.utils.dict_utils import flatten  # type: ignore[reportUnknownVariableType]

RecordT = TypeVar("RecordT", Hit, Event)
logger = get_logger(__file__)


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


def overwrite_ingested_record(
    index: Literal["hit", "event"],
    record_id: str,
    current_record: dict[str, Any],
    fields: dict[str, Any],
    version: str,
    user: User,
    *,
    replace: bool = False,
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> tuple[dict[str, Any], str]:
    """Apply a v2 ingest overwrite, audit tier overrides, and publish confirmed changes.

    Args:
        index: Hit or event collection being overwritten.
        record_id: Existing record ID.
        current_record: Current raw record and the version that was checked by the route.
        fields: Partial request body.
        version: Version token for the existing record.
        user: Authenticated writer.
        replace: Whether the overwrite replaces rather than merges fields.
        refresh: Datastore refresh policy.

    Returns:
        The stored raw record and confirmed version token.

    Raises:
        HowlerValueError: If the overwrite changes the record ID, AIM fields or access marking.
    """
    odm = INDEXES[index]
    flattened_fields = cast(dict[str, Any], cast(Any, flatten)(fields, odm=odm))
    validate_howler_id_unchanged(flattened_fields, record_id)
    new_record = cast(
        dict[str, Any],
        cast(
            Any,
            merge,
        )(
            flatten(current_record, odm=odm),
            flattened_fields,
            strategy=Strategy.REPLACE if replace else Strategy.ADDITIVE,
        ),
    )
    new_record, override_changed = aim_validation_service.prepare_aim_overwrite(
        current_record, fields, new_record, allow_tier_override=True
    )
    if override_changed:
        current_howler = cast(dict[str, Any], current_record.get("howler") or {})
        current_aim = cast(dict[str, Any], current_howler.get("aim") or {})
        current_override = cast(int | None, current_aim.get("tier_override"))
        new_override = cast(int | None, new_record.get("howler.aim.tier_override"))
        reason = cast(str | None, new_record.get("howler.aim.tier_override_reason"))
        explanation = (
            f"Tier override cleared from {current_override}."
            if new_override is None
            else f"Tier override set to {new_override}: {reason}"
        )
        new_record.setdefault("howler.log", []).append(
            {
                "timestamp": "NOW",
                "previous_version": version,
                "key": "howler.aim.tier_override",
                "explanation": explanation,
                "new_value": str(new_override) if new_override is not None else "None",
                "previous_value": str(current_override) if current_override is not None else "None",
                "type": LogOperationType.SET if new_override is not None else LogOperationType.REMOVED,
                "user": user.uname,
            }
        )

    if has_access_control(index) and not is_classification_accessible(user, new_record.get("classification")):
        raise HowlerValueError(f"Cannot set classification to {new_record.get('classification')}")

    overwrite_record(
        index, record_id, odm(new_record) if odm else new_record, version=version, user=user, refresh=refresh
    )
    stored_record, new_version = datastore()[index].get(record_id, as_obj=False, version=True)
    if stored_record is None:
        raise RuntimeError(f"Record {record_id} was not available after the confirmed overwrite")

    if override_changed:
        event_type = "hits" if index == "hit" else "events"
        record_key = "hit" if index == "hit" else "event"
        try:
            comms_service.emit(event_type, {record_key: stored_record, "version": new_version})
        except Exception:
            logger.exception("Failed to emit %s update after tier override on %s", index, record_id)

    return stored_record, new_version
