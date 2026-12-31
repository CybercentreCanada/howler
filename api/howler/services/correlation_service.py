"""Match records to case rules, for both live ingestion and explicit backfills.

Ingestion producers add record IDs to a persistent Redis queue. The worker groups
queued IDs into bounded batches and asks ``process_batch`` to evaluate them. Normal
ingestion checks all enabled, non-expired rules; backfill queue entries include a
rule ID so only the selected rule is evaluated. Backfills first search for historical
matches (respecting the requesting user's access), then enqueue IDs for the same
worker to handle. All case and backing-record updates therefore use one correlation
path, regardless of how an ID entered the queue.
"""

import time
from datetime import datetime, timedelta
from typing import Any, Literal, cast

import chevron
from opentelemetry import trace

from howler.common import loader
from howler.common.exceptions import HowlerRuntimeError, InvalidDataException, NotFoundException
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import CLASSIFICATION, CORRELATION_QUEUE_NAME
from howler.config_models import config
from howler.datastore.bulk import ElasticBulkPlan
from howler.datastore.write_context import WriteContext
from howler.models.action import VALID_TRIGGERS
from howler.models.case import Case, CaseItem, CaseRule, RuleIndexTypes
from howler.models.classification import ClassificationValue
from howler.models.event import Event
from howler.models.hit import Hit
from howler.models.user import User
from howler.remote.datatypes.queues.named import NamedQueue
from howler.services import case_service, comms_service, post_write_service, search_service
from howler.utils.compat import NotRequired, TypedDict
from howler.utils.isotime import format_datetime, now_as_datetime, parse_datetime
from howler.utils.str_utils import sanitize_lucene_query

logger = get_logger(__file__)
tracer = trace.get_tracer(__name__)

BATCH_SIZE: int = config.system.correlation.batch_size
BATCH_TIMEOUT: int = config.system.correlation.batch_timeout
CORRELATION_CONFLICT_RETRIES = case_service.BACKREFERENCE_CONFLICT_RETRIES
APPEND_RELATED_SCRIPT = case_service.APPEND_RELATED_SCRIPT


def get_backfill_rule(case_id: str, rule_id: str, user: User, since_value: object) -> tuple[CaseRule, datetime]:
    """Validate case access, rule selection, and the backfill timestamp.

    Args:
        case_id: Case containing the rule.
        rule_id: Enabled rule to backfill.
        user: Requesting user.
        since_value: ISO timestamp marking the start of the backfill.
    """
    # Use the service's access-aware case getter so rule details aren't exposed for
    # cases the caller cannot read; only enabled rules can be explicitly backfilled.
    case = case_service.get_case(case_id, as_odm=True, version=False, user=user)
    if not case:
        raise NotFoundException(f"Case {case_id} not found")

    rule = next((candidate for candidate in case.rules if candidate.rule_id == rule_id), None)
    if rule is None:
        raise NotFoundException(f"Rule {rule_id} not found in case {case_id}")
    if not rule.enabled:
        raise InvalidDataException("Only enabled rules can be backfilled")

    if not isinstance(since_value, str) or not since_value.strip():
        raise InvalidDataException("A valid 'since' datetime is required")

    try:
        return rule, parse_datetime(since_value)
    except ValueError as error:
        raise InvalidDataException("A valid 'since' datetime is required") from error


# The shared persistent queue lets web/API ingestion producers hand work to the
# background correlation worker without doing Elasticsearch and case writes inline.
class CorrelationJob(TypedDict):
    """One queued record, optionally restricted to a single correlation rule."""

    id: str
    rule_id: str | None
    trigger: str
    search_visible: NotRequired[bool]


_ingestion_queue: NamedQueue[CorrelationJob | str] | None = None


def _get_ingestion_queue() -> NamedQueue[CorrelationJob | str]:
    """Return the shared ingestion queue, creating it on first use."""
    global _ingestion_queue

    if _ingestion_queue is None:
        # Keep one queue object per process; Redis itself is shared by API workers
        # and the correlation worker through the configured persistent connection.
        _ingestion_queue = NamedQueue(
            CORRELATION_QUEUE_NAME,
            host=config.core.redis.persistent.host,
            port=config.core.redis.persistent.port,
            private=False,
        )

    return _ingestion_queue


def _validate_correlation_job(item: object) -> CorrelationJob | None:
    """Normalize legacy string entries and reject malformed queue messages."""
    if isinstance(item, str):
        # Queue contents can outlive a deploy. Upgrade IDs written by older
        # producers into the current job shape and preserve global rule matching.
        return {"id": item, "rule_id": None, "trigger": "create"} if item else None

    if not isinstance(item, dict):
        logger.warning("Skipping invalid correlation queue item: %r", item)
        return None

    raw_item = cast("dict[str, Any]", item)
    record_id = raw_item.get("id")
    rule_id = raw_item.get("rule_id")
    trigger = "create" if raw_item.get("trigger") is None else raw_item["trigger"]

    if (
        not isinstance(record_id, str)
        or not record_id
        or (rule_id is not None and not isinstance(rule_id, str))
        or not isinstance(trigger, str)
        or trigger not in VALID_TRIGGERS
    ):
        logger.warning("Skipping invalid correlation queue item: %r", item)
        return None

    job: CorrelationJob = {"id": record_id, "rule_id": rule_id, "trigger": trigger}
    if raw_item.get("search_visible") is True:
        job["search_visible"] = True
    return job


def _resolve_backing_object(
    item_type: Literal["hit", "event"],
    record_id: str,
    backing_cache: dict[tuple[Literal["hit", "event"], str], tuple[Hit | Event | None, str]],
) -> tuple[Hit | Event, str]:
    """Fetch (and cache) the hit/event backing a correlation match, across the whole batch.

    Raises:
        NotFoundException: If the backing hit/event does not exist.
    """
    # A record ID is only unique within its index, so cache hit and event objects
    # separately. The cache is shared for the whole batch to avoid repeat reads.
    key = (item_type, record_id)
    if key not in backing_cache:
        ds = datastore()
        if item_type == RuleIndexTypes.EVENT:
            backing_cache[key] = ds.event.get(key=record_id, as_obj=True, version=True)
        elif item_type == RuleIndexTypes.HIT:
            backing_cache[key] = ds.hit.get(record_id, as_obj=True, version=True)
        else:
            raise InvalidDataException(f"Invalid index type {item_type} provided. Must be one of hit,event")

    backing_obj, backing_obj_version = backing_cache[key]
    if not backing_obj or backing_obj_version == "create":
        raise NotFoundException(f"{item_type.capitalize()} {record_id} not found, cannot be added to case")

    return backing_obj, backing_obj_version


def _render_destination(rule: CaseRule, record: dict[str, Any]) -> tuple[str | None, str]:
    """Render a rule's Mustache destination template into (folder_path, item_name)."""
    rendered_path = chevron.render(rule.destination, record)
    try:
        path, name = rendered_path.rsplit("/", maxsplit=1)
    except ValueError:
        path = None
        name = rendered_path
    return path, name


def _record_classification(case: Case, record: dict[str, Any], backing_obj: Hit | Event) -> str | None:
    """Return the stricter of the rendered snapshot and backing classifications, or None if above the case."""
    # Names are rendered from the snapshot while the item inherits the backing record, so the
    # item must be hidden from anyone who can't read either view.
    snapshot: Any = record.get("classification")
    backing = backing_obj.classification
    classification = CLASSIFICATION.max_classification(
        str(snapshot) if snapshot else None, str(backing) if backing else None
    )
    return classification if CLASSIFICATION.is_accessible(case.classification, classification) else None


def _move_record_in_case(
    case: Case,
    existing: CaseItem,
    record: dict[str, Any],
    rule: CaseRule,
    backing_cache: dict[tuple[Literal["hit", "event"], str], tuple[Hit | Event | None, str]],
) -> bool:
    """Move an existing case item to the rule's rendered destination in memory.

    Returns:
        True if the item's parent or name changed, False if it was already at the destination,
        is now above the case classification, or could not be moved due to a name conflict.
    """
    # Rendered names and folders can expose record fields, so a record reclassified
    # above its case must not be moved (or renamed) by correlation. Search results can
    # lag a reclassification, so check the current backing record as the add path does.
    item_type = cast("Literal['hit', 'event']", record.get("__index", "hit"))
    try:
        backing_obj = _resolve_backing_object(item_type, existing.value, backing_cache)[0]
        classification = _record_classification(case, record, backing_obj)
    except Exception:
        # Skip just this record so other matches in the batch are still flushed.
        logger.exception(
            "Could not load record %s or resolve classification for case %s, skipping move",
            existing.value,
            case.case_id,
        )
        return False
    if not classification:
        logger.info("Record %s is above the classification of case %s, skipping move", existing.value, case.case_id)
        return False

    path, name = _render_destination(rule, record)
    # The ODM stores an empty name as None, so treat both like the add path does.
    target_name = name or existing.value
    parent = case_service.get_parent_from_path(case, path, create_if_missing=True)
    target_parent_id = parent.id if parent else None
    resolved_name = next(
        (
            candidate
            for candidate in (target_name, f"{target_name} ({existing.value})")
            if not any(
                ci.id != existing.id and ci.parent == target_parent_id and ci.name == candidate for ci in case.items
            )
        ),
        None,
    )

    if resolved_name is None or (existing.parent == target_parent_id and existing.name == resolved_name):
        return False

    existing.parent = target_parent_id
    existing.name = resolved_name
    existing.classification = ClassificationValue(loader.get_classification(), classification)
    return True


def _add_record_to_case(
    case: Case,
    record: dict[str, Any],
    rule: CaseRule,
    backing_cache: dict[tuple[Literal["hit", "event"], str], tuple[Hit | Event | None, str]],
) -> tuple[Literal["hit", "event"], str] | None:
    """Append a single matching record to a case, in memory only (no datastore writes).

    Mirrors the validation/dispatch behaviour of ``case_service.append_case_item`` for hit
    and event items, but mutates ``case.items`` directly instead of saving the case (and its
    backing hit/event) on every call.

    Returns:
        The dirty backing-record key if a backreference was added, otherwise None.
    """
    # Search results identify their logical index as well as the Howler ID; both are
    # needed to create a case item and retrieve its backing record.
    record_id: str = record["howler"]["id"]
    item_type = cast("Literal['hit', 'event']", record.get("__index", "hit"))

    # Rule destinations are Mustache templates, allowing matched fields to group
    # records into folders. The final path segment becomes the item's display name.
    path, name = _render_destination(rule, record)

    try:
        backing_obj, _ = _resolve_backing_object(item_type, record_id, backing_cache)

        # Mirror append_case_item: folders and names are rendered from record fields,
        # so check the classification before creating anything in the case.
        if not (classification := _record_classification(case, record, backing_obj)):
            logger.info("Record %s is above the classification of case %s, skipping", record_id, case.case_id)
            return None

        parent = case_service.get_parent_from_path(case, path, create_if_missing=True)

        item_data = {
            "type": item_type,
            "value": record_id,
            "parent": parent.id if parent else None,
            "name": name,
        }
        item = CaseItem.model_validate(item_data)
        if item.name is None:
            item.name = item.value

        # Preserve useful names where possible, but fall back to an ID-suffixed name
        # if another item already occupies the destination/name combination.
        if case_service.check_conflicts(case, item):
            item.name = f"{item.name} ({item.value})" if item.name else item.value

            if case_service.check_conflicts(case, item):
                return None

        # Case items take the stricter record classification and the reverse
        # relation is maintained on that record for navigation from either side.
        item.classification = ClassificationValue(loader.get_classification(), classification)
        case.items.append(item)

        if case_service.add_backreference(backing_obj, case.case_id):
            return (item_type, record_id)

        return None
    except InvalidDataException:
        logger.info("Record %s already exists in case %s or is invalid, skipping", record_id, case.case_id)
    except NotFoundException:
        logger.warning("Case %s or record %s not found during correlation", case.case_id, record_id)
    except Exception:  # pragma: no cover
        logger.exception("Failed to add record %s to case %s", record_id, case.case_id)

    return None


def enqueue_for_correlation(
    ids: list[str], rule_id: str | None = None, trigger: str = "create", search_visible: bool = False
) -> None:
    """Enqueue record IDs for correlation processing.

    Args:
        ids: List of record IDs to enqueue for correlation.
        rule_id: Optional rule ID to restrict correlation to.
        trigger: Event trigger name that caused correlation (defaults to ``"create"``).
        search_visible: Whether the records' latest writes are already searchable, so the
            worker can skip its refresh before evaluating rule queries.

    Raises:
        InvalidDataException: If *trigger* is not a valid trigger name.
        HowlerRuntimeError: If enqueueing fails.
    """
    if trigger not in VALID_TRIGGERS:
        raise InvalidDataException(f"Invalid trigger {trigger!r}. Must be one of {', '.join(VALID_TRIGGERS)}")

    try:
        # Every queue entry has the same shape. A null rule_id means the worker
        # should evaluate the record against all currently active rules for the trigger.
        jobs: list[CorrelationJob] = [{"id": record_id, "rule_id": rule_id, "trigger": trigger} for record_id in ids]
        for job in jobs if search_visible else []:
            job["search_visible"] = True
        _get_ingestion_queue().push(*jobs)
    except Exception as e:
        logger.exception("Error on queuing for correlation")
        raise HowlerRuntimeError("Failed to enqueue record IDs for correlation.", e) from e


def count_backfill_matches(case_id: str, rule_id: str, since_value: object, user: User) -> int:
    """Count accessible records matching a case rule since the requested timestamp."""
    rule, since = get_backfill_rule(case_id, rule_id, user, since_value)
    # SearchService applies classification access control for this user. Tracking
    # the full total ensures the confirmation count is exact even above 10,000.
    indexes = [str(index) for index in rule.indexes] if rule.indexes else [RuleIndexTypes.HIT.value]
    result = search_service.search(
        indexes=indexes,
        query=rule.query,
        filters=[f'timestamp:["{format_datetime(since)}" TO *]'],
        rows=0,
        track_total_hits=True,
        user=user,
    )
    return result["total"]


def enqueue_backfill(case_id: str, rule_id: str, since_value: object, user: User) -> int:
    """Stream matching accessible records into the rule-scoped correlation queue."""
    rule, since = get_backfill_rule(case_id, rule_id, user, since_value)
    indexes = [str(index) for index in rule.indexes] if rule.indexes else [RuleIndexTypes.HIT.value]
    query = rule.query
    count = 0
    # Deep paging keeps memory bounded for large historical ranges. Only fetch the
    # IDs needed by the worker rather than loading complete alert documents here.
    page = search_service.search(
        indexes=indexes,
        query=query,
        filters=[f'timestamp:["{format_datetime(since)}" TO *]'],
        rows=500,
        fl="howler.id",
        deep_paging_id="*",
        user=user,
    )

    while True:
        ids = [item.get("howler", {}).get("id") for item in page["items"]]
        ids = [record_id for record_id in ids if isinstance(record_id, str)]
        if ids:
            # Enqueue each page as it arrives; this lets the worker begin processing
            # immediately and prevents the API request from accumulating all matches.
            enqueue_for_correlation(ids, rule_id=rule_id, search_visible=True)
            count += len(ids)

        next_page = page.get("next_deep_paging_id")
        if not next_page:
            break

        page = search_service.search(
            indexes=indexes,
            query=query,
            filters=[f'timestamp:["{format_datetime(since)}" TO *]'],
            rows=500,
            fl="howler.id",
            deep_paging_id=next_page,
            user=user,
        )

    return count


def get_active_rules(rule_id: str | None = None, trigger: str = "create") -> list[tuple[str, CaseRule]]:  # noqa: C901
    """Return all active (enabled, non-expired) rules across every case for a trigger.

    A rule's ``timeframe`` is an optional integer representing how many days
    the rule stays active. When ``expire_after_resolved`` is False (default),
    the countdown starts from ``rule.created_at``. When True, it starts from
    the case's most recent resolution time (if the case has never been resolved
    the timer has not started and the rule remains active).

    If ``timeframe`` is None the rule never expires.

    Args:
        rule_id: Optional rule ID to restrict selection to (used by backfill, which
            bypasses trigger and timeframe checks).
        trigger: Event trigger name used to filter rules when *rule_id* is None.

    Returns:
        A list of ``(case_id, rule)`` tuples for rules that should be evaluated.
    """
    # Backfill passes rule_id to bypass the normal “currently active” timeframe
    # and trigger checks, while regular events only see live rules matching trigger.
    ds = datastore()
    now = now_as_datetime()
    active: list[tuple[str, CaseRule]] = []

    # Only fetch cases that actually have rules. Rules without stored triggers fall back
    # to "create", so only non-create triggers can be narrowed in the query itself.
    case_query = "_exists_:rules.rule_id"
    if rule_id is None and trigger != "create":
        case_query += f" AND rules.triggers:{sanitize_lucene_query(trigger)}"

    for _case in ds.case.stream_search(case_query):
        # Lazily compute last resolved time only if needed by at least one rule.
        _last_resolved: datetime | None = None
        _last_resolved_computed = False

        for rule in _case.rules:
            if rule_id is not None and rule.rule_id != rule_id:
                continue

            if not rule.enabled:
                continue

            # Explicit backfills intentionally run the selected rule even if its
            # normal creation/resolution timeframe has elapsed or trigger differs.
            if rule_id is not None:
                active.append((_case.case_id, rule))
                continue

            if trigger not in (rule.triggers or ["create"]):
                continue

            if rule.timeframe is None:
                # No expiry configured — rule is always active.
                active.append((_case.case_id, rule))
                continue

            # Skip rules whose timeframe is not a valid positive integer.
            if isinstance(rule.timeframe, bool) or not isinstance(rule.timeframe, int) or rule.timeframe <= 0:
                logger.warning("Skipping rule %s with invalid timeframe: %r", rule.rule_id, rule.timeframe)
                continue

            start: datetime
            if not rule.expire_after_resolved:
                if rule.created_at is None:
                    logger.warning("Skipping rule %s without a creation timestamp", rule.rule_id)
                    continue
                start = parse_datetime(rule.created_at)
            else:
                # For these rules, expiry is paused until the case has a resolution
                # timestamp; look it up only once for cases with this rule type.
                if not _last_resolved_computed:
                    _last_resolved = case_service.get_last_resolved_time(_case)
                    _last_resolved_computed = True

                if _last_resolved is None:
                    # Case not yet resolved — timer hasn't started.
                    active.append((_case.case_id, rule))
                    continue

                start = parse_datetime(_last_resolved)

            expiry = start + timedelta(days=rule.timeframe)
            if expiry > now:
                active.append((_case.case_id, rule))

    return active


@tracer.start_as_current_span(f"{__name__}.process_batch")
def process_batch(  # noqa: C901
    record_ids: list[str],
    rule_id: str | None = None,
    trigger: str = "create",
    rules: list[tuple[str, CaseRule]] | None = None,
) -> int:
    """Evaluate all active case rules against a batch of record IDs.

    For each rule, a single Elasticsearch query is run against the indexes
    specified by the rule (hit, event, or both) to find which of the
    given records match. Matching records are added or moved in memory against
    their owning case (at the rule's Mustache-rendered destination path), and
    every touched case is written to the datastore once, in a single bulk
    transaction, rather than saving on every match.

    Args:
        record_ids: List of record IDs (hit or event) to evaluate.
        rule_id: Optional rule ID to restrict correlation to.
        trigger: Event trigger name used to select rules when *rule_id* is None.
        rules: Pre-selected ``(case_id, rule)`` pairs; when omitted they are looked up
            with ``get_active_rules``.

    Returns:
        The number of records added or moved in cases.
    """
    if not record_ids:
        return 0

    ds = datastore()

    # Selecting rules here keeps queue messages small and means an ingestion batch
    # automatically sees rules created after the record was queued.
    if rules is None:
        rules = get_active_rules(rule_id, trigger=trigger)
    if not rules:
        return 0

    # The ID filter restricts each rule's query to this batch, so rules can be
    # evaluated with one search each rather than one search per record.
    id_filter = f"howler.id:({' OR '.join(sanitize_lucene_query(h) for h in record_ids)})"
    changed = 0

    # Cases and their backing hit/event objects are fetched once per batch and mutated in
    # memory; they're only written to the datastore after every rule has been evaluated.
    case_cache: dict[str, tuple[Case | None, str]] = {}
    modified_case_ids: set[str] = set()
    membership_changed_case_ids: set[str] = set()
    matched_in_case: set[tuple[str, str, str]] = set()
    backing_cache: dict[tuple[Literal["hit", "event"], str], tuple[Hit | Event | None, str]] = {}
    dirty_backing_case_ids: dict[tuple[Literal["hit", "event"], str], list[str]] = {}

    for case_id, rule in rules:
        indexes: list[str] = list(rule.indexes) if rule.indexes else [RuleIndexTypes.HIT]

        if case_id not in case_cache:
            case, case_version = ds.case.get(case_id, as_obj=True, version=True)
            case_cache[case_id] = case, case_version

        case = case_cache[case_id][0]
        if case is None:
            logger.warning("Case %s not found during correlation", case_id)
            continue

        try:
            # Destination templates may reference fields that are not schema-stored.
            results = search_service.search(
                indexes=indexes,
                query=rule.query,
                filters=[id_filter],
                rows=len(record_ids),
                include_unstored_fields=True,
            )
        except Exception:
            logger.exception("ES query failed for rule %s (case %s): %s", rule.rule_id, case_id, rule.query)
            continue

        for record in results["items"]:
            record_id = record["howler"]["id"]
            item_type = record.get("__index", "hit")
            match_key = (case_id, item_type, record_id)
            if match_key in matched_in_case:
                continue
            matched_in_case.add(match_key)

            existing = next((ci for ci in case.items if ci.type == item_type and ci.value == record_id), None)
            if existing is None:
                original_len = len(case.items)
                if backing_key := _add_record_to_case(case, record, rule, backing_cache):
                    related_ids = dirty_backing_case_ids.setdefault(backing_key, [])
                    if case_id not in related_ids:
                        related_ids.append(case_id)
                if len(case.items) == original_len:
                    continue
                membership_changed_case_ids.add(case_id)
            elif not _move_record_in_case(case, existing, record, rule, backing_cache):
                continue

            modified_case_ids.add(case_id)
            changed += 1

    # Update reverse links separately from case documents, batching writes per
    # collection so the number of datastore operations doesn't grow per match.
    backing_bulk_plans: dict[Literal["hit", "event"], ElasticBulkPlan] = {
        item_type: ds[item_type].get_bulk_plan() for item_type, _ in dirty_backing_case_ids
    }

    for (item_type, record_id), related_ids in dirty_backing_case_ids.items():
        backing_obj, backing_version = backing_cache[(item_type, record_id)]
        if backing_obj:
            # The read token determines only which concrete index (or legacy
            # alias) receives this scripted update. Appending only missing case
            # IDs inside Painless ensures conflict retries never drop links
            # written by concurrent correlation batches.
            target_index = ds[item_type].get_version_write_target(backing_version)[0]
            backing_bulk_plans[item_type].add_script_update_operation(
                record_id,
                {
                    "lang": "painless",
                    "source": APPEND_RELATED_SCRIPT,
                    "params": {
                        "related_ids": related_ids,
                        "log_user": None,
                        "log_timestamp": None,
                    },
                },
                index=target_index,
                retry_on_conflict=CORRELATION_CONFLICT_RETRIES,
            )

    for item_type, bulk_plan in backing_bulk_plans.items():
        backing_records = [
            backing_obj
            for dirty_type, record_id in dirty_backing_case_ids
            if dirty_type == item_type and (backing_obj := backing_cache[(item_type, record_id)][0])
        ]
        # Wait for visibility: with ILM, the next group's search-based get() must see these
        # backreferences, or its partial howler.related update would drop this case's link.
        collection = ds.hit if item_type == "hit" else ds.event
        bulk_result = post_write_service.bulk_write(
            item_type,
            collection,
            bulk_plan,
            WriteContext(cause="link", records=backing_records, refresh="wait_for"),
        )
        if not bulk_result.success:
            raise HowlerRuntimeError("Bulk backing record update reported errors while flushing correlation batch")

    # Cases are only considered modified when an item was actually added or moved.
    modified_cases = [
        (case, _version) for cid, (case, _version) in case_cache.items() if case and cid in modified_case_ids
    ]
    bulk_plan = ds.case.get_bulk_plan()

    logger.info("Modified cases: %s", len(modified_cases))
    if modified_cases:
        for case, case_version in modified_cases:
            # Moves only change item names and parents, which can't affect derived metadata.
            if case.case_id in membership_changed_case_ids:
                case_service.recompute_case_metadata(case)
            # Partial update: only touch fields derived from items, so concurrent user edits
            # to the case (title, summary, rules, ...) aren't clobbered by a stale in-memory copy.
            # As above, the version is used for routing only; correlation does not
            # add optimistic-concurrency conditions to its bulk operation.
            target_index = ds.case.get_version_write_target(case_version)[0]
            bulk_plan.add_update_operation(
                case.case_id,
                case,
                index=target_index,
                fields=["items", "targets", "threats", "indicators"],
            )

    if bulk_plan.empty:
        logger.info(
            "Bulk plan for batch %s is empty.", f"({', '.join(record_ids[:5])}{', ...' if len(record_ids) > 5 else ''})"
        )
    else:
        logger.info("Exexcuting bulk plan (%s operations)", len(bulk_plan.operations))

        if not ds.case.bulk(bulk_plan, refresh="wait_for"):
            raise HowlerRuntimeError("Bulk case update reported errors while flushing correlation batch")

    # Notify connected clients after persistence so case views can refresh promptly.
    # Bulk writes don't return revisions, so reload to send content that matches its revision.
    if modified_cases:
        saved_cases = ds.case.multiget(
            [case.case_id for case, _ in modified_cases], as_obj=True, error_on_missing=False, version=True
        )
        for saved_case, new_version in saved_cases.values():
            comms_service.emit_case(saved_case, new_version)

    return changed


def _group_correlation_jobs(batch: list[CorrelationJob]) -> list[tuple[str | None, str, list[str]]]:
    """Group jobs by rule and trigger while preserving the queue order of each record.

    Jobs are merged into the current segment's groups until a record reappears under a
    different rule/trigger key, which starts a new segment so later events stay later.
    """
    groups: list[tuple[str | None, str, list[str]]] = []
    segment: dict[tuple[str | None, str], list[str]] = {}
    seen: dict[str, tuple[str | None, str]] = {}

    for job in batch:
        key = (job["rule_id"], job["trigger"])
        if seen.get(job["id"], key) != key:
            groups.extend((rule_id, trigger, ids) for (rule_id, trigger), ids in segment.items())
            segment = {}
            seen = {}

        seen[job["id"]] = key
        segment.setdefault(key, []).append(job["id"])

    groups.extend((rule_id, trigger, ids) for (rule_id, trigger), ids in segment.items())
    return groups


def _process_correlation_groups(batch: list[CorrelationJob]) -> None:
    """Process each rule-scoped and trigger-scoped group independently after it leaves the queue."""
    groups = _group_correlation_jobs(batch)

    # Select rules once per rule/trigger key up front, so only indexes that some
    # applicable rule actually queries need a visibility refresh.
    try:
        keys = dict.fromkeys((queued_rule_id, queued_trigger) for queued_rule_id, queued_trigger, _ in groups)
        rules_by_key = {key: get_active_rules(key[0], trigger=key[1]) for key in keys}

        # Writes made without a refresh (and older queue entries) may not be searchable yet;
        # refresh each queried index once so rule queries don't see stale records.
        if not all(job.get("search_visible") for job in batch):
            indexes = {
                index
                for rules in rules_by_key.values()
                for _, rule in rules
                for index in (rule.indexes or [RuleIndexTypes.HIT])
            }
            ds = datastore()
            if RuleIndexTypes.HIT in indexes:
                ds.hit.refresh_all()
            if RuleIndexTypes.EVENT in indexes:
                ds.event.refresh_all()
    except Exception:
        # These jobs have already left the queue; put them back at the head in their
        # original order so newer events for the same record still apply after them.
        _get_ingestion_queue().unpop(*batch)
        raise

    for queued_rule_id, queued_trigger, record_ids in groups:
        if not (rules := rules_by_key[(queued_rule_id, queued_trigger)]):
            continue

        try:
            changed = process_batch(record_ids, rule_id=queued_rule_id, trigger=queued_trigger, rules=rules)
            logger.info(
                "Correlation batch complete: %d case item(s) updated for %d record(s) (trigger=%s)",
                changed,
                len(record_ids),
                queued_trigger,
            )
        except Exception:
            # Each group has already been removed from Redis. Continue processing
            # unrelated rules if one batch fails.
            logger.exception(
                "Error processing correlation group for rule %s (trigger=%s): %s",
                queued_rule_id,
                queued_trigger,
                record_ids,
            )


def run_worker() -> None:  # pragma: no cover – long-running loop, tested via process_batch
    """Block on the ingestion queue and process batches of record IDs.

    Accumulates up to ``BATCH_SIZE`` IDs or flushes after ``BATCH_TIMEOUT``
    seconds, whichever comes first.
    """
    # This loop is deliberately long-lived: producers write to Redis, and this
    # consumer batches work to amortize rule searches and datastore updates.
    queue = _get_ingestion_queue()
    logger.info("Correlation worker started (batch_size=%d, timeout=%ds)", BATCH_SIZE, BATCH_TIMEOUT)

    batch: list[CorrelationJob] = []
    batch_started = 0.0

    while True:
        try:
            item: CorrelationJob | str | None = queue.pop(timeout=BATCH_TIMEOUT)

            if item is not None:
                if job := _validate_correlation_job(item):
                    if not batch:
                        batch_started = time.monotonic()
                    batch.append(job)

            if len(batch) > 0 and (len(batch) % 10 == 0 or len(batch) >= BATCH_SIZE):
                logger.info("Batch size: %s", len(batch))

            # Process when the configured batch fills, or flush a partial batch once it has
            # waited BATCH_TIMEOUT, so steady low-volume traffic doesn't delay it indefinitely.
            if batch and (
                len(batch) >= BATCH_SIZE or item is None or time.monotonic() - batch_started >= BATCH_TIMEOUT
            ):
                finalized_batch = [*batch]
                batch = []

                logger.debug("Processing correlation batch of %d hit(s)", len(finalized_batch))
                try:
                    # A batch can contain regular ingestion and backfill jobs.
                    # Separate them so each group gets the correct rule selection.
                    _process_correlation_groups(finalized_batch)
                except Exception:
                    logger.exception("Error processing correlation batch %s", finalized_batch)
                    # A failed batch is requeued at the head; avoid spinning on it while the datastore is down.
                    time.sleep(BATCH_TIMEOUT)
        except Exception:
            logger.exception("Unexpected error in correlation worker loop")
