import os
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from apscheduler.schedulers.base import BaseScheduler
from apscheduler.triggers.cron import CronTrigger
from pytz import timezone

from howler.common.logging import get_logger
from howler.config import DEBUG, config, redis
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.operations import OdmHelper
from howler.odm.models.case import Case, CaseItemTypes
from howler.odm.models.hit import Hit
from howler.remote.datatypes import retry_call
from howler.services import case_service
from howler.utils.chunk import chunk
from howler.utils.uid import get_random_id

logger = get_logger(__file__)
hit_helper = OdmHelper(Hit)

RETENTION_PAGE_SIZE = 2000
RETENTION_QUERY_CHUNK_SIZE = 500
RETENTION_UPDATE_CHUNK_SIZE = 200
RETENTION_LOCK_KEY = "howler:cronjobs:retention:lock"
RETENTION_LOCK_TTL = 600
RETENTION_TICK_KEY = "howler:cronjobs:retention:tick"
RETENTION_TICK_TTL = 30

_EXTEND_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)


def execute():
    """Delete any hits older than the configured time"""
    from howler.common.loader import datastore

    token = get_random_id()
    acquired = retry_call(redis.set, RETENTION_LOCK_KEY, token, nx=True, ex=RETENTION_LOCK_TTL)
    if not acquired:
        logger.info("Retention job already running on another worker; skipping")
        return

    lock_state = {"active": True}

    def _refresh_lock() -> bool:
        if not lock_state["active"]:
            return False

        refreshed = retry_call(
            redis.eval,
            _EXTEND_LOCK_SCRIPT,
            1,
            RETENTION_LOCK_KEY,
            token,
            RETENTION_LOCK_TTL,
        )
        if not refreshed:
            logger.warning("Lost retention leader lock; stopping sweep")
            lock_state["active"] = False
            return False

        return True

    try:
        delta_kwargs = {str(config.system.retention.limit_unit): config.system.retention.limit_amount}

        cutoff = (datetime.now() - timedelta(**delta_kwargs)).strftime("%Y-%m-%d")

        logger.debug("Removing hits older than %s", cutoff)

        ds = datastore()

        _delete_matching_hits(
            ds,
            f"event.created:{{* TO {cutoff}}} OR howler.expiry:{{* TO now}}",
            on_page=_refresh_lock,
        )

        if not lock_state["active"]:
            return

        logger.debug("Deletion complete")

        _execute_rules(ds, on_page=_refresh_lock)

        if not lock_state["active"]:
            return

        logger.debug("Cleaning analytics with no matching hits")
        _remove_analytics_without_hits(ds)
    finally:
        try:
            retry_call(redis.eval, _RELEASE_LOCK_SCRIPT, 1, RETENTION_LOCK_KEY, token)
        except Exception:
            logger.warning("Failed to release retention leader lock", exc_info=True)


def _execute_rules(ds: HowlerDatastore, on_page: Callable[[], bool] | None = None) -> None:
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
        on_page: Optional callback invoked before processing each page; returning
            ``False`` aborts remaining pages.
    """
    rules = config.system.retention.rules
    if not rules:
        return

    logger.info("Processing dynamic retention rules:")

    for rule in rules:
        result = {}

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
            count = ds.hit.count(combined_query, filters=None).get("count", -1)
            _delete_matching_hits(ds, combined_query, on_page=on_page)
            logger.debug("Retention rule '%s' complete", rule.name)
            result = {"rule": rule.name, "status": "ok", "deleted": count, "cutoff": cutoff}
        except Exception:
            logger.error(
                "Retention rule '%s' failed — skipping. query=%s",
                rule.name,
                combined_query,
                exc_info=True,
            )
            result = {"rule": rule.name, "status": "error", "query": combined_query}

        logger.info("Rule result: '%s'", result)


def _delete_hit_page(ds: HowlerDatastore, page_ids: list[str]) -> None:
    """Clean case and related hit references for one page of hit IDs, then delete them."""
    page_id_set = set(page_ids)

    cases_by_id: dict[str, Case] = {}
    for id_chunk in chunk(page_ids, RETENTION_QUERY_CHUNK_SIZE):
        chunk_query = " OR ".join(id_chunk)
        for case in ds.case.stream_search(f"items.value:({chunk_query})"):
            cases_by_id.setdefault(case.case_id, case)

    for case in cases_by_id.values():
        item_ids = [item.id for item in case.items if item.type == CaseItemTypes.HIT and item.value in page_id_set]
        if item_ids:
            case_service.remove_case_items(case, item_ids)

    for id_chunk in chunk(page_ids, RETENTION_UPDATE_CHUNK_SIZE):
        chunk_query = " OR ".join(id_chunk)
        updated = ds.hit.update_by_query(
            f"howler.related:({chunk_query})",
            [hit_helper.list_remove("howler.related", hit_id, silent=True) for hit_id in id_chunk],
        )
        if updated is False:
            raise RuntimeError("Failed to remove howler.related references for retention page")

    for id_chunk in chunk(page_ids, RETENTION_QUERY_CHUNK_SIZE):
        chunk_query = " OR ".join(id_chunk)
        ds.hit.delete_by_query(f"howler.id:({chunk_query})")

    ds.hit.commit()


def _delete_matching_hits(
    ds: HowlerDatastore,
    query: str,
    page_size: int | None = None,
    on_page: Callable[[], bool] | None = None,
) -> None:
    """Remove matching hits in bounded search_after pages after cleaning references."""
    if page_size is None:
        page_size = RETENTION_PAGE_SIZE

    if page_size <= 0:
        raise ValueError("page_size must be a positive integer")

    search_after: list[Any] | None = None
    page_num = 0

    while True:
        search_args: dict[str, Any] = {
            "index": ds.hit.name,
            "query": {
                "bool": {
                    "must": {
                        "query_string": {
                            "query": query,
                            "default_field": ds.hit.DEFAULT_SEARCH_FIELD,
                        }
                    },
                    "filter": [],
                }
            },
            "sort": [{"id": "asc"}],
            "size": page_size,
            "_source": False,
            "track_total_hits": False,
        }
        if search_after is not None:
            search_args["search_after"] = search_after

        response = ds.hit.with_retries(ds.hit.datastore.client.search, **search_args)
        hits = response["hits"]["hits"]
        if not hits:
            break

        if on_page is not None and not on_page():
            break

        page_num += 1
        page_ids = [hit["_id"] for hit in hits]
        search_after = hits[-1]["sort"]

        logger.info("Processing retention page %d (%d hit(s))", page_num, len(page_ids))
        try:
            _delete_hit_page(ds, page_ids)
            logger.info("Completed retention page %d (%d hit(s))", page_num, len(page_ids))
        except Exception:
            logger.error(
                "Retention page %d failed (%d hit(s)) — continuing. query=%s",
                page_num,
                len(page_ids),
                query,
                exc_info=True,
            )

        if len(hits) < page_size:
            break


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
        matched_analytics = ds.hit.search(
            "howler.id:*",
            aggregations=[
                (
                    "matched_analytics",
                    {
                        "terms": {
                            "field": "howler.analytic",
                            "size": total_analytics,
                        }
                    },
                )
            ],
            rows=0,
        )

        if "matched_analytics" in matched_analytics["aggregations"]:
            matched_analytic_names = [
                bucket["key"] for bucket in matched_analytics["aggregations"]["matched_analytics"]["buckets"]
            ]
        else:
            return None

    else:
        matched_analytic_names = []

    return matched_analytic_names


def _execute_scheduled() -> None:
    """Run scheduled retention once per schedule tick across workers."""
    if not retry_call(redis.set, RETENTION_TICK_KEY, get_random_id(), nx=True, ex=RETENTION_TICK_TTL):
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
        trigger=CronTrigger.from_crontab(
            config.system.retention.crontab, timezone=timezone(os.getenv("SCHEDULER_TZ", "America/Toronto"))
        ),
        **_kwargs,
    )
    logger.debug("Initialization complete")


if __name__ == "__main__":
    execute()
