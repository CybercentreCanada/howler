"""Run cause-aware side effects after hit and event writes.

Every known-ID write calls this hook after persistence, with a :class:`WriteContext`
that identifies the cause and acting user. ``create`` writes enqueue correlation;
hits additionally enqueue ``create`` actions and update analytics when the context
contains a user and the just-written records. Label changes and promote/demote
transitions enqueue their matching hit action only. ``update`` and ``link`` writes
have no correlation, action, or analytic side effects. Events only participate in
correlation.

Annotation processing (#854) should be added at this seam for every cause; it is
intentionally not implemented here. Bulk writes call the hook once per batch,
filtering the supplied records to IDs the datastore actually wrote.

Writes not covered:

- Query-driven bulk writes (``update_by_query``) don't call the hook, because
  the changed record IDs aren't known. A reconciliation job is expected to
  cover these.
- Deletes don't call the hook.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from howler.common.exceptions import HowlerRuntimeError

if TYPE_CHECKING:
    from howler.datastore.bulk import ElasticBulkPlan
    from howler.datastore.collection import ESCollection
    from howler.odm.models.event import Event
    from howler.odm.models.hit import Hit
    from howler.odm.models.user import User

RecordType = Literal["hit", "event"]
WriteCause = Literal["create", "update", "add_label", "remove_label", "promote", "demote", "link"]

RECORD_TYPES: tuple[RecordType, ...] = ("hit", "event")
CORRELATION_WARNING = "Correlation processing could not be scheduled."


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
    """

    cause: WriteCause
    user: "User | None" = None
    records: Sequence["Hit | Event"] = ()
    refresh: Literal["true", "false", "wait_for"] | None = None
    correlation_only_ids: frozenset[str] = frozenset()


class WrittenRecord(TypedDict):
    """A reference to a hit or event that was just written."""

    type: RecordType
    id: str


def record_written(record: WrittenRecord, context: WriteContext) -> list[str]:
    """Handle one written record using the batch-level post-write seam."""
    return records_written(cast(RecordType, record["type"]), [record["id"]], context)


def records_written(record_type: RecordType, record_ids: list[str], context: WriteContext) -> list[str]:
    """Run the applicable post-write side effects once for a batch of written IDs.

    Any records supplied in ``context`` are restricted to IDs reported as written,
    which matters when an Elasticsearch bulk request partially fails.
    """
    if not record_ids:
        return []

    # Annotation processing belongs here and should run for every cause.
    from howler.services import action_service, analytic_service, correlation_service

    written_ids = set(record_ids)
    create_effect_ids = written_ids - context.correlation_only_ids if context.cause == "create" else written_ids
    records = [record for record in context.records if record.howler.id in create_effect_ids]
    action_ids = [record_id for record_id in record_ids if record_id in create_effect_ids]
    warnings: list[str] = []

    if record_type == "hit" and context.user is not None:
        if context.cause == "create" and records:
            analytic_service.save_from_hits(cast("list[Hit]", records), context.user, refresh=context.refresh)
        if action_ids and context.cause in ("create", "add_label", "remove_label", "promote", "demote"):
            action_service.enqueue_action_execution(
                action_ids, trigger=context.cause, user=context.user, refresh=context.refresh
            )

    if context.cause == "create":
        try:
            correlation_service.enqueue_for_correlation(record_ids)
        except HowlerRuntimeError:
            warnings.append(CORRELATION_WARNING)

    return warnings


def record_saved(index: str, record_id: str, context: WriteContext) -> list[str]:
    """Call the batch hook when the saved index is a hit or event."""
    if index in RECORD_TYPES:
        return record_written({"type": cast(RecordType, index), "id": record_id}, context)
    return []


def bulk_write(
    record_type: RecordType,
    collection: "ESCollection",
    plan: "ElasticBulkPlan",
    context: WriteContext,
    refresh: Literal["true", "false", "wait_for"] | None = None,
    defer_post_write: bool = False,
    written_ids: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """Run a bulk plan and process all IDs written by the batch exactly once.

    The hook fires even if the bulk call raises partway through, for the records
    written before the failure, and the exception is then re-raised.

    Returns:
        The bulk success flag and any warnings from post-write processing.
    """
    if refresh is not None and context.refresh is None:
        context = replace(context, refresh=refresh)

    warnings: list[str] = []
    failed = False
    try:
        result = collection.bulk(plan) if refresh is None else collection.bulk(plan, refresh=refresh)
    except BaseException:
        failed = True
        raise
    finally:
        if written_ids is not None:
            written_ids.extend(plan.written_ids)
        if failed or not defer_post_write:
            warnings = records_written(record_type, plan.written_ids, context)

    return result, warnings
