import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import time
from typing import Any

from apscheduler.schedulers.base import BaseScheduler
from apscheduler.triggers.cron import CronTrigger
from pytz import timezone

from howler.common.logging import get_logger
from howler.config import DEBUG, config, redis
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.operations import OdmHelper
from howler.odm.models.case import CaseItemTypes
from howler.odm.models.hit import Hit
from howler.remote.datatypes import retry_call
from howler.services import case_service
from howler.utils.chunk import chunk
from howler.utils.str_utils import sanitize_lucene_query
from howler.utils.uid import get_random_id

logger = get_logger(__file__)
hit_helper = OdmHelper(Hit)

QUERY_CHUNK_SIZE = 500
UPDATE_CHUNK_SIZE = 200
RETENTION_LOCK_KEY = "howler:cronjobs:retention:lock"
RETENTION_LOCK_TTL = 600
RETENTION_TICK_KEY = "howler:cronjobs:retention:tick"
RETENTION_TICK_TTL = 600
MISFIRE_GRACE = 30

_EXTEND_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)


@dataclass
class _Outcome:
    deleted: int = 0
    failed_pages: int = 0
    failed_cases: int = 0
    aborted: bool = False

    @property
    def status(self) -> str:
        if self.aborted:
            return "aborted"
        return "error" if (self.failed_pages or self.failed_cases) else "ok"


def execute():
    """Delete any hits older than the configured time"""
    from howler.common.loader import datastore

    token = get_random_id()
    if not retry_call(redis.set, RETENTION_LOCK_KEY, token, nx=True, ex=RETENTION_LOCK_TTL):
        logger.info("Retention job already running on another worker; skipping")
        return

    def holds_lock() -> bool:
        try:
            if retry_call(redis.eval, _EXTEND_LOCK_SCRIPT, 1, RETENTION_LOCK_KEY, token, RETENTION_LOCK_TTL):
                return True
        except Exception:
            logger.warning("Failed to extend retention leader lock; stopping", exc_info=True)
            return False
        logger.warning("Lost retention leader lock; stopping")
        return False

    try:
        delta_kwargs = {str(config.system.retention.limit_unit): config.system.retention.limit_amount}

        cutoff = (datetime.now() - timedelta(**delta_kwargs)).strftime("%Y-%m-%d")

        logger.debug("Removing hits older than %s", cutoff)

        ds = datastore()

        outcome = _delete_matching_hits(
            ds, f"event.created:{{* TO {cutoff}}} OR howler.expiry:{{* TO now}}", holds_lock=holds_lock
        )
        logger.info(
            "Global retention result: status=%s deleted=%d failed_pages=%d",
            outcome.status,
            outcome.deleted,
            outcome.failed_pages,
        )
        if outcome.aborted:
            return

        _execute_rules(ds, holds_lock=holds_lock)

        if not holds_lock():
            return

        logger.debug("Cleaning analytics with no matching hits")
        _remove_analytics_without_hits(ds)
    finally:
        try:
            retry_call(redis.eval, _RELEASE_LOCK_SCRIPT, 1, RETENTION_LOCK_KEY, token)
        except Exception:
            logger.warning("Failed to release retention leader lock", exc_info=True)


def _execute_rules(ds: HowlerDatastore, holds_lock: Callable[[], bool] | None = None) -> None:
    """Execute dynamic retention rules from config.

    Iterates each enabled rule, computes its cutoff date, and deletes
    hits that match the rule's query and are older than the cutoff.
    Errors for individual rules are logged and skipped so that
    remaining rules still execute. Emits a structured result log
    for each rule execution.

    Note: Rules are independent. If multiple rules match the same hit,
    the hit is deleted by whichever rule runs first; subsequent matching
    rules will no-op against the already-deleted document.

    Args:
        ds: Active HowlerDatastore instance.
        holds_lock: Optional check run before each page; returning ``False`` stops remaining rules.
    """
    rules = config.system.retention.rules
    if not rules:
        return

    logger.info("Processing dynamic retention rules:")

    for rule in rules:
        result: dict[str, str | int]

        if not rule.enabled:
            logger.debug("Skipping disabled retention rule '%s'", rule.name)
            result = {"rule": rule.name, "status": "skipped", "reason": "disabled"}
            logger.info("Rule result: '%s'", result)
            continue

        delta_kwargs = {str(rule.limit_unit): rule.limit_amount}
        cutoff_dt = datetime.now(tz=timezone("UTC")) - timedelta(**delta_kwargs)
        cutoff = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        combined_query = f"({rule.query}) AND event.created:{{* TO {cutoff}}}"

        logger.debug(
            "Executing retention rule '%s': query=%s cutoff=%s",
            rule.name,
            rule.query,
            cutoff,
        )

        try:
            outcome = _delete_matching_hits(ds, combined_query, holds_lock=holds_lock)
            result = {
                "rule": rule.name,
                "status": outcome.status,
                "deleted": outcome.deleted,
                "failed_pages": outcome.failed_pages,
                "cutoff": cutoff,
            }
        except Exception:
            logger.error(
                "Retention rule '%s' failed — skipping. query=%s",
                rule.name,
                combined_query,
                exc_info=True,
            )
            result = {"rule": rule.name, "status": "error", "query": combined_query}

        logger.info("Rule result: '%s'", result)
        if result["status"] == "aborted":
            return


def _id_query(field: str, ids: Sequence[str]) -> str:
    literals = " OR ".join(f'"{sanitize_lucene_query(value)}"' for value in ids)
    return f"{field}:({literals})"


def _search_page(ds: HowlerDatastore, **search_args: Any) -> list[dict]:
    """Search hits, rejecting partial responses that would silently skip documents."""
    response = ds.hit.with_retries(ds.hit.datastore.client.search, index=ds.hit.name, _source=False, **search_args)
    if response.get("timed_out") or response.get("_shards", {}).get("failed"):
        raise RuntimeError("Incomplete Elasticsearch retention search")
    return response["hits"]["hits"]


def _delete_hit_page(ds: HowlerDatastore, page_ids: list[str], predicate: dict, deleted: list[str]) -> None:
    """Delete page hits that still match the predicate, appending confirmed deleted IDs per chunk."""
    for ids in chunk(page_ids, QUERY_CHUNK_SIZE):
        # Exact document IDs plus the original predicate, so hits edited since selection survive.
        ds.hit.delete_by_search_object({"bool": {"filter": [predicate, {"ids": {"values": ids}}]}}, refresh="true")
        survivors = ds.hit.existing_ids(ids)
        deleted.extend(hit_id for hit_id in ids if hit_id not in survivors)


def _clean_case_items(ds: HowlerDatastore, deleted_ids: list[str], affected_cases: set[str]) -> None:
    """Remove case items that point at deleted hits."""
    deleted = set(deleted_ids)
    case_ids: set[str] = set()
    for ids in chunk(deleted_ids, QUERY_CHUNK_SIZE):
        case_ids.update(case.case_id for case in ds.case.stream_search(_id_query("items.value", ids), fl="case_id"))

    for case_id in sorted(case_ids):
        case, version = ds.case.get(case_id, as_obj=True, version=True)
        if not case:
            continue
        item_ids = [item.id for item in case.items if item.type == CaseItemTypes.HIT and item.value in deleted]
        if item_ids:
            case_service.remove_case_items(
                case, item_ids, version=version, defer_metadata=True, remove_backreferences=False
            )
            affected_cases.add(case_id)


def _clean_related_hits(ds: HowlerDatastore, deleted_ids: list[str]) -> None:
    """Remove howler.related entries that point at deleted hits."""
    for ids in chunk(deleted_ids, UPDATE_CHUNK_SIZE):
        updated = ds.hit.update_by_query(
            _id_query("howler.related", ids),
            [hit_helper.list_remove("howler.related", hit_id, silent=True) for hit_id in ids],
            refresh="true",
        )
        if updated is False:
            raise RuntimeError("Failed to remove howler.related references for retention page")


def _clean_annotations(ds: HowlerDatastore, deleted_ids: list[str]) -> None:
    """Remove annotations that point at deleted hits."""
    from howler.services import annotation_service

    annotation_service.delete_target_annotations("hit", deleted_ids, refresh="true", ds=ds)


def _process_hit_page(
    ds: HowlerDatastore,
    page_num: int,
    page_ids: list[str],
    predicate: dict,
    query: str,
    affected_cases: set[str],
    outcome: _Outcome,
) -> None:
    """Delete one page of hits and independently clean references for confirmed deletions."""
    logger.info("Processing retention page %d (%d hit(s))", page_num, len(page_ids))
    deleted_ids: list[str] = []
    page_failed = False
    try:
        _delete_hit_page(ds, page_ids, predicate, deleted_ids)
    except Exception:
        page_failed = True
        logger.error(
            "Retention page %d failed (%d hit(s)) — continuing. query=%s",
            page_num,
            len(page_ids),
            query,
            exc_info=True,
        )

    if deleted_ids:
        outcome.deleted += len(deleted_ids)
        cleanup_steps = (
            ("case-item", lambda: _clean_case_items(ds, deleted_ids, affected_cases)),
            ("related-hit", lambda: _clean_related_hits(ds, deleted_ids)),
            ("annotation", lambda: _clean_annotations(ds, deleted_ids)),
        )
        for step_name, cleanup in cleanup_steps:
            try:
                cleanup()
            except Exception:
                page_failed = True
                logger.error(
                    "Retention %s cleanup failed for page %d (%d hit(s)) — continuing. query=%s",
                    step_name,
                    page_num,
                    len(deleted_ids),
                    query,
                    exc_info=True,
                )

    if page_failed:
        outcome.failed_pages += 1
    else:
        logger.info("Completed retention page %d (%d hit(s))", page_num, len(page_ids))


def _refresh_affected_cases(
    affected_cases: set[str],
    outcome: _Outcome,
    holds_lock: Callable[[], bool] | None,
) -> None:
    """Rebuild deferred metadata for cases touched by the sweep while still holding the leader lock."""
    # Rebuilt once per sweep rather than once per page, since each rebuild fetches every remaining hit.
    for case_id in sorted(affected_cases):
        if holds_lock and not holds_lock():
            outcome.aborted = True
            return
        try:
            case_service.refresh_case_metadata(case_id)
        except Exception:
            outcome.failed_cases += 1
            logger.exception("Failed to rebuild retention metadata for case %s", case_id)


def _delete_matching_hits(
    ds: HowlerDatastore,
    query: str,
    page_size: int | None = None,
    holds_lock: Callable[[], bool] | None = None,
) -> _Outcome:
    """Remove matching hits in bounded search_after pages, cleaning case and related references per page."""
    page_size = page_size or config.system.retention.page_size
    predicate = {"query_string": {"query": query, "default_field": ds.hit.DEFAULT_SEARCH_FIELD}}
    outcome = _Outcome()
    affected_cases: set[str] = set()
    search_after: list[Any] | None = None
    page_num = 0

    while True:
        if holds_lock and not holds_lock():
            outcome.aborted = True
            break

        search_args: dict[str, Any] = {"query": predicate, "sort": [{"id": "asc"}], "size": page_size}
        if search_after is not None:
            search_args["search_after"] = search_after
        try:
            hits = _search_page(ds, track_total_hits=False, **search_args)
        except Exception:
            logger.exception("Retention search failed for page %d; stopping query=%s", page_num + 1, query)
            outcome.failed_pages += 1
            break
        if not hits:
            break

        page_num += 1
        page_ids = [hit["_id"] for hit in hits]
        search_after = hits[-1]["sort"]
        _process_hit_page(ds, page_num, page_ids, predicate, query, affected_cases, outcome)

        if len(hits) < page_size:
            break

    if not outcome.aborted:
        _refresh_affected_cases(affected_cases, outcome, holds_lock)

    return outcome


def _remove_analytics_without_hits(ds: HowlerDatastore):
    matched_analytics = _find_analytics_with_hits(ds)

    if matched_analytics is not None:
        ds.analytic.delete_by_search_object(
            {
                "bool": {
                    "filter": [
                        {
                            "bool": {
                                "must_not": [
                                    {"exists": {"field": "rule"}},
                                    {"exists": {"field": "rule_type"}},
                                ]
                            }
                        }
                    ],
                    "must_not": [{"terms": {"name": matched_analytics}}],
                }
            }
        )
        ds.analytic.commit()
    else:
        logger.warning(
            "Aggregation search for matched analytics did not run or returned no results. "
            "There is likely an issue with the query. Skipping cleanup."
        )


def _find_analytics_with_hits(ds: HowlerDatastore) -> list[str] | None:
    total_analytics = ds.analytic.count("id:*", filters=None)["count"]

    if total_analytics:
        response = ds.hit._search(
            [
                ("query", "howler.id:*"),
                ("rows", 0),
                ("df", ds.hit.DEFAULT_SEARCH_FIELD),
                (
                    "aggregations",
                    [("matched_analytics", {"terms": {"field": "howler.analytic", "size": total_analytics}})],
                ),
            ]
        )
        # A partial aggregation would make analytics with live hits look orphaned.
        if response.get("timed_out") or response.get("_shards", {}).get("failed"):
            return None

        agg_key = f"{ds.hit.CUSTOM_AGG_PREFIX}matched_analytics"
        if agg_key not in response.get("aggregations", {}):
            return None
        matched_analytic_names = [bucket["key"] for bucket in response["aggregations"][agg_key]["buckets"]]

    else:
        matched_analytic_names = []

    return matched_analytic_names


def _execute_scheduled() -> None:
    """Run scheduled retention once per schedule tick across workers."""
    # Capture the scheduled minute before Redis retries can cross a minute boundary.
    tick_key = f"{RETENTION_TICK_KEY}:{int(time() // 60) * 60}"
    if not retry_call(redis.set, tick_key, get_random_id(), nx=True, ex=RETENTION_TICK_TTL):
        logger.info("Retention schedule tick already claimed by another worker; skipping")
        return

    execute()


def setup_job(sched: BaseScheduler):
    """Initialize the retention job.

    Args:
        sched: Scheduler instance used to register the periodic retention job.
    """
    if not config.system.retention.enabled:
        if not DEBUG or config.system.type == "production":
            logger.warning("Retention cronjob disabled! This is not recommended for a production settings.")

        return

    logger.debug("Initializing retention cronjob with cron %s", config.system.retention.crontab)

    if DEBUG:
        _kwargs: dict[str, Any] = {"next_run_time": datetime.now()}
    else:
        _kwargs = {}

    if sched.get_job("retention"):
        logger.debug("Retention job already running!")
        return

    sched.add_job(
        id="retention",
        func=_execute_scheduled,
        misfire_grace_time=MISFIRE_GRACE,
        trigger=CronTrigger.from_crontab(
            config.system.retention.crontab, timezone=timezone(os.getenv("SCHEDULER_TZ", "America/Toronto"))
        ),
        **_kwargs,
    )
    logger.debug("Initialization complete")


if __name__ == "__main__":
    execute()
