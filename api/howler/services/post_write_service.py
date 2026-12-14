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

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from howler.common.exceptions import HowlerRuntimeError
from howler.common.logging import get_logger
from howler.datastore.write_context import WriteContext

if TYPE_CHECKING:
    from howler.datastore.bulk import ElasticBulkPlan
    from howler.datastore.collection import ESCollection
    from howler.odm.models.event import Event
    from howler.odm.models.hit import Hit

logger = get_logger(__file__)

RecordType = Literal["hit", "event"]

RECORD_TYPES: tuple[RecordType, ...] = ("hit", "event")
CORRELATION_WARNING = "Correlation processing could not be scheduled."


class WrittenRecord(TypedDict):
    """A reference to a hit or event that was just written."""

    type: RecordType
    id: str


@dataclass(frozen=True)
class BulkWriteResult:
    """The outcome of a bulk write.

    Args:
        success: Whether the datastore reported no item errors.
        written_ids: IDs of the records the datastore actually wrote.
        warnings: Post-write warnings. Empty when processing was deferred to a scope.
    """

    success: bool
    written_ids: list[str]
    warnings: list[str]


class PendingWrites:
    """Writes collected by :func:`deferred`, processed once when the scope exits.

    Attributes:
        warnings: Post-write warnings, populated when the scope exits.
    """

    def __init__(self, refresh: Literal["true", "false", "wait_for"] | None = None):
        self.warnings: list[str] = []
        self._refresh = refresh
        self._entries: list[tuple[RecordType, list[str], WriteContext]] = []

    def add(self, record_type: RecordType, record_ids: list[str], context: WriteContext) -> None:
        """Collect written IDs along with the context they were written in."""
        self._entries.append((record_type, list(record_ids), context))

    def mark_search_visible(self) -> None:
        """Record that everything collected so far is searchable, so actions can skip their own refresh."""
        self._entries = [
            (record_type, ids, replace(context, search_visible=True)) for record_type, ids, context in self._entries
        ]

    def _take_entries(self) -> list[tuple[RecordType, list[str], WriteContext]]:
        """Remove and return the collected entries, with this scope's refresh override applied."""
        entries, self._entries = self._entries, []
        if self._refresh is None:
            return entries

        return [(record_type, ids, replace(context, refresh=self._refresh)) for record_type, ids, context in entries]

    def merge_into(self, outer: "PendingWrites") -> None:
        """Hand everything collected so far to an enclosing scope, which decides when to process it."""
        for record_type, record_ids, context in self._take_entries():
            outer.add(record_type, record_ids, context)

    def flush(self) -> None:
        """Run the post-write hook once per distinct record type and write context."""
        groups: dict[tuple, tuple[RecordType, dict[str, None], dict[str, Hit | Event], WriteContext]] = {}
        for record_type, record_ids, context in self._take_entries():
            key = (
                record_type,
                context.cause,
                id(context.user),
                context.refresh,
                context.correlation_only_ids,
                context.search_visible,
            )
            _, ids, records, _ = groups.setdefault(key, (record_type, {}, {}, context))
            ids.update(dict.fromkeys(record_ids))
            records.update({record.howler.id: record for record in context.records})

        failures: list[Exception] = []
        for record_type, ids, records, context in groups.values():
            try:
                self.warnings.extend(
                    records_written(record_type, list(ids), replace(context, records=tuple(records.values())))
                )
            except Exception as exc:
                failures.append(exc)

        for failure in failures[1:]:
            logger.error("Post-write processing failed", exc_info=failure)
        if failures:
            raise failures[0]

    def discard(self) -> None:
        """Drop everything collected so far without running the hook."""
        self._entries.clear()


_active_scope: ContextVar[PendingWrites | None] = ContextVar("post_write_pending_writes", default=None)


def is_deferred() -> bool:
    """Whether post-write processing is currently being collected by a :func:`deferred` scope."""
    return _active_scope.get() is not None


def _settle(pending: PendingWrites, outer: PendingWrites | None) -> None:
    """Hand a finished scope's writes to the enclosing scope, or process them if it is the outermost."""
    if outer is None:
        pending.flush()
        return

    pending.merge_into(outer)


@contextmanager
def deferred(
    refresh: Literal["true", "false", "wait_for"] | None = None, flush_on_error: bool = True
) -> Iterator[PendingWrites]:
    """Collect post-write processing for every write inside the block and run it once on exit.

    A nested scope hands what it collected to the enclosing scope when it exits, so only the outermost scope runs
    the hook; a nested scope's ``warnings`` stay empty.

    Args:
        refresh: Optional refresh policy applied to everything this scope collected, overriding each write's own.
        flush_on_error: Whether the collected writes are still processed, for the records written before the
            failure, if the block raises. Pass False when the hook must only run after a step in the block (such
            as a visibility commit) succeeds; the writes collected by this scope are then dropped.

    Yields:
        The pending writes; ``warnings`` is populated once the block exits.
    """
    outer = _active_scope.get()
    pending = PendingWrites(refresh)
    token = _active_scope.set(pending)
    try:
        yield pending
    except BaseException:
        _active_scope.reset(token)
        if not flush_on_error:
            pending.discard()
            raise

        try:
            _settle(pending, outer)
        except Exception:
            logger.exception("Post-write processing failed while handling another error")
        raise
    else:
        _active_scope.reset(token)
        _settle(pending, outer)


def _submit(record_type: RecordType, record_ids: list[str], context: WriteContext) -> list[str]:
    """Hand written IDs to the active scope, or process them immediately when there is none."""
    if (pending := _active_scope.get()) is None:
        return records_written(record_type, record_ids, context)

    pending.add(record_type, record_ids, context)
    return []


def record_written(record: WrittenRecord, context: WriteContext) -> list[str]:
    """Handle one written record using the batch-level post-write seam."""
    return _submit(cast(RecordType, record["type"]), [record["id"]], context)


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
                action_ids,
                trigger=context.cause,
                user=context.user,
                refresh="true" if context.search_visible else context.refresh,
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
) -> BulkWriteResult:
    """Run a bulk plan and process all IDs written by the batch exactly once.

    The hook fires even if the bulk call raises partway through, for the records
    written before the failure, and the exception is then re-raised. Inside a
    :func:`deferred` scope, processing is left to the scope.

    Args:
        record_type: The type of record being written.
        collection: The collection to run the plan against.
        plan: The bulk plan to execute.
        context: The write context shared by the whole batch.
        refresh: Optional datastore refresh policy for the bulk call.

    Returns:
        The bulk success flag, the IDs that were written, and any warnings from immediate post-write processing.
    """
    if refresh is not None and context.refresh is None:
        context = replace(context, refresh=refresh)

    try:
        success = collection.bulk(plan) if refresh is None else collection.bulk(plan, refresh=refresh)
    finally:
        warnings = _submit(record_type, plan.written_ids, context)

    return BulkWriteResult(success, list(plan.written_ids), warnings)
