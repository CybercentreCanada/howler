import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from tempfile import SpooledTemporaryFile
from threading import Event, Thread
from time import time
from typing import Any

from apscheduler.schedulers.base import BaseScheduler
from apscheduler.triggers.cron import CronTrigger
from pytz import timezone

from howler.common.logging import get_logger
from howler.config import DEBUG, config, redis, redis_persistent
from howler.datastore.exceptions import VersionConflictException
from howler.datastore.howler_store import HowlerDatastore
from howler.datastore.operations import OdmHelper
from howler.odm.models.case import CaseItemTypes
from howler.odm.models.hit import Hit
from howler.remote.datatypes import RETRY_DEADLINE, get_client, retry_call
from howler.services import case_service
from howler.utils.chunk import chunk
from howler.utils.str_utils import sanitize_lucene_query
from howler.utils.uid import get_random_id

logger = get_logger(__file__)
hit_helper = OdmHelper(Hit)

RETENTION_LOCK_KEY = "howler:cronjobs:retention:lock"
RETENTION_TICK_KEY = "howler:cronjobs:retention:tick"
PENDING_CASES = "howler:cronjobs:retention:pending_cases"
MISFIRE_GRACE = 30
LEASE_REDIS_SOCKET_TIMEOUT = 5.0
LEASE_HEARTBEAT_JOIN_TIMEOUT = 10.0

_ACQUIRE_LOCK_SCRIPT = (
    "local cur = redis.call('get', KEYS[1]) "
    "if not cur then redis.call('set', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2])) return 1 "
    "elseif cur == ARGV[1] then return 1 "
    "else return 0 end"
)
_EXTEND_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)

_DEFAULT_REDIS = redis
_LEASE_REDIS: Any | None = None


def _lease_redis() -> Any:
    """Return a bounded-timeout Redis client for retention locks and tick claims."""
    global _LEASE_REDIS
    if redis is not _DEFAULT_REDIS:
        return redis
    if _LEASE_REDIS is None:
        _LEASE_REDIS = get_client(
            config.core.redis.nonpersistent.host,
            config.core.redis.nonpersistent.port,
            False,
            socket_timeout=LEASE_REDIS_SOCKET_TIMEOUT,
        )
    return _LEASE_REDIS


class _Lease:
    """Renew independently of slow datastore calls and verify ownership before writes."""

    def __init__(self, token: str, ttl: int):
        self.token = token
        self.ttl = ttl
        self.stopped = Event()

    def check(self) -> None:
        """Fail closed on both token mismatch and Redis errors."""
        if self.stopped.is_set():
            raise RuntimeError("Retention lease inactive")
        try:
            refreshed = _lease_redis().eval(_EXTEND_LOCK_SCRIPT, 1, RETENTION_LOCK_KEY, self.token, self.ttl)
        except Exception:
            self.stopped.set()
            raise
        if not refreshed or self.stopped.is_set():
            self.stopped.set()
            raise RuntimeError("Lost retention leader lock")

    def renew(self) -> None:
        """Maintain ownership even while waiting for Elasticsearch tasks."""
        while not self.stopped.wait(self.ttl / 3):
            try:
                self.check()
            except Exception:
                logger.exception("Retention lease renewal failed")
                return


@dataclass
class _Outcome:
    deleted: int = 0
    failed_pages: int = 0
    aborted: bool = False

    @property
    def status(self) -> str:
        if self.aborted:
            return "aborted"
        return "error" if self.failed_pages else "ok"


def _flush_metadata(lease: _Lease) -> None:
    """Drain the Redis work set, leaving failed or interrupted rebuilds for the next leader."""
    for key in redis_persistent.sscan_iter(PENDING_CASES):
        lease.check()
        case_id = key.decode() if isinstance(key, bytes) else key
        try:
            case_service.refresh_case_metadata(case_id, lease.check)
            lease.check()
            redis_persistent.srem(PENDING_CASES, key)
        except Exception:
            logger.exception("Failed to rebuild retention metadata for case %s", case_id)
            if lease.stopped.is_set():
                raise


def execute():
    """Delete any hits older than the configured time"""
    from howler.common.loader import datastore

    retention_cfg = config.system.retention
    client = _lease_redis()
    token = get_random_id()
    acquired = retry_call(client.eval, _ACQUIRE_LOCK_SCRIPT, 1, RETENTION_LOCK_KEY, token, retention_cfg.lock_ttl)
    if not acquired:
        logger.info("Retention job already running on another worker; skipping")
        return

    lease = _Lease(token, retention_cfg.lock_ttl)
    heartbeat = Thread(target=lease.renew, name="retention-lease", daemon=True)
    heartbeat.start()
    try:
        delta_kwargs = {str(retention_cfg.limit_unit): retention_cfg.limit_amount}

        cutoff = (datetime.now() - timedelta(**delta_kwargs)).strftime("%Y-%m-%d")

        logger.debug("Removing hits older than %s", cutoff)

        ds = datastore()

        outcome = _delete_matching_hits(
            ds,
            f"event.created:{{* TO {cutoff}}} OR howler.expiry:{{* TO now}}",
            lease=lease,
        )

        logger.info(
            "Global retention result: status=%s deleted=%d failed_pages=%d",
            outcome.status,
            outcome.deleted,
            outcome.failed_pages,
        )
        if outcome.aborted:
            return

        _execute_rules(ds, lease=lease)

        if lease.stopped.is_set():
            return

        _flush_metadata(lease)
        logger.debug("Cleaning analytics with no matching hits")
        _remove_analytics_without_hits(ds, lease)
    except Exception:
        if not lease.stopped.is_set():
            raise
        logger.exception("Retention stopped after lease loss")
    finally:
        lease.stopped.set()
        heartbeat.join(timeout=LEASE_HEARTBEAT_JOIN_TIMEOUT)
        if heartbeat.is_alive():
            logger.warning("Retention lease heartbeat did not stop within %.1fs", LEASE_HEARTBEAT_JOIN_TIMEOUT)
        try:
            retry_call(client.eval, _RELEASE_LOCK_SCRIPT, 1, RETENTION_LOCK_KEY, token)
        except Exception:
            logger.warning("Failed to release retention leader lock", exc_info=True)


def _execute_rules(ds: HowlerDatastore, lease: _Lease | None = None) -> None:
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
        lease: Scheduled worker's leadership guard.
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
            outcome = _delete_matching_hits(ds, combined_query, lease=lease)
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
        if result["status"] == "aborted" or (lease and lease.stopped.is_set()):
            return


def _id_query(field: str, ids: Sequence[str]) -> str:
    literals = " OR ".join(f'"{sanitize_lucene_query(value)}"' for value in ids)
    return f"{field}:({literals})"


def _eligible_query(predicate: dict, ids: Sequence[str]) -> dict:
    return {"bool": {"filter": [predicate, {"terms": {"howler.id": ids}}]}}


def _has_searchable_tokens(value: str) -> bool:
    """Return True when the ID contains at least one alphanumeric token for text search."""
    return any(ch.isalnum() for ch in value)


def _hit_version(ds: HowlerDatastore, doc: dict[str, Any]) -> str | None:
    """Build an optimistic-concurrency version token from an Elasticsearch search hit."""
    if "_seq_no" not in doc or "_primary_term" not in doc:
        return None
    if ds.hit.ilm_config and "_index" in doc:
        return f"{doc['_index']}---{doc['_seq_no']}---{doc['_primary_term']}"
    return f"{doc['_seq_no']}---{doc['_primary_term']}"


def _find_candidate_cases(ds: HowlerDatastore, page_ids: list[str], candidates: Any) -> None:
    """Write referencing case IDs to the spool, falling back when IDs have no text tokens."""
    if any(not _has_searchable_tokens(hit_id) for hit_id in page_ids):
        for candidate in ds.case.stream_search(f"items.type:{CaseItemTypes.HIT}", fl="case_id"):
            candidates.write(json.dumps(candidate.case_id) + "\n")
        return

    for id_chunk in chunk(page_ids, config.system.retention.query_chunk_size):
        for candidate in ds.case.stream_search(_id_query("items.value", id_chunk), fl="case_id"):
            candidates.write(json.dumps(candidate.case_id) + "\n")


def _clean_cases(
    ds: HowlerDatastore, page_ids: list[str], predicate: dict, lease: _Lease | None
) -> tuple[list[str], dict[str, str]]:
    """Validate the entire scan before writing, spilling only candidate IDs to disk."""
    with SpooledTemporaryFile(max_size=256 * 1024, mode="w+t", encoding="utf-8") as candidates:
        _find_candidate_cases(ds, page_ids, candidates)

        # A long scan may outlive a hit's eligibility. Check again before unlinking
        # and track versions across retention's own reference updates.
        eligible_versions: dict[str, str] = {}
        eligible: set[str] = set()
        for ids in chunk(page_ids, config.system.retention.query_chunk_size):
            hits = _search_page(
                ds,
                {
                    "index": ds.hit.name,
                    "query": _eligible_query(predicate, ids),
                    "size": len(ids),
                    "_source": False,
                    "seq_no_primary_term": True,
                },
            )
            for hit in hits:
                hit_id = hit["_id"]
                eligible.add(hit_id)
                version = _hit_version(ds, hit)
                if version is not None:
                    eligible_versions[hit_id] = version

        updated_hit_versions: dict[str, str] = {}
        candidates.seek(0)
        for line in candidates:
            case, version = ds.case.get(json.loads(line), as_obj=True, version=True)
            if not case:
                continue
            item_ids = [item.id for item in case.items if item.type == CaseItemTypes.HIT and item.value in eligible]
            if not item_ids:
                continue
            if lease:
                lease.check()
                redis_persistent.sadd(PENDING_CASES, case.case_id)
            case_service.remove_case_items(
                case,
                item_ids,
                version=version,
                defer_metadata=lease is not None,
                before_write=lease.check if lease else None,
                expected_hit_versions=eligible_versions or None,
                updated_hit_versions=updated_hit_versions,
            )
    return [hit_id for hit_id in page_ids if hit_id in eligible], updated_hit_versions


def _delete_unlinked_hit(ds: HowlerDatastore, hit_id: str, version: str, predicate: dict) -> int:
    """Delete a hit whose retention back-reference update made it miss the predicate."""
    try:
        return 1 if ds.hit.delete(hit_id, version=version) else 0
    except VersionConflictException as err:
        if "but no document was found" in str(err):
            return 0
        ds.hit.refresh_all()
        hits = _search_page(
            ds,
            {
                "index": ds.hit.name,
                "query": _eligible_query(predicate, [hit_id]),
                "size": 1,
                "_source": False,
                "seq_no_primary_term": True,
            },
        )
        if not hits:
            return 0
        fresh_version = _hit_version(ds, hits[0])
        return 1 if ds.hit.delete(hit_id, version=fresh_version) else 0


def _delete_unlinked_hits(
    ds: HowlerDatastore,
    id_chunk: Sequence[str],
    updated_hit_versions: dict[str, str],
    predicate: dict,
    lease: _Lease | None,
) -> int:
    """Delete unlinked hits in the chunk that missed the predicate due to retention's own write."""
    deleted = 0
    for hit_id in id_chunk:
        version = updated_hit_versions.get(hit_id)
        if version is None:
            continue
        if lease:
            lease.check()
        deleted += _delete_unlinked_hit(ds, hit_id, version, predicate)
    return deleted


def _delete_hit_page(
    ds: HowlerDatastore, page_ids: list[str], predicate: dict, outcome: _Outcome, lease: _Lease | None
) -> None:
    """Clean case and related hit references for one page of hit IDs, then delete them."""
    retention_cfg = config.system.retention
    if lease:
        lease.check()
    page_ids, updated_hit_versions = _clean_cases(ds, page_ids, predicate, lease)

    for id_chunk in chunk(page_ids, retention_cfg.update_chunk_size):
        if lease:
            lease.check()
        updated = ds.hit.update_by_query(
            _id_query("howler.related", id_chunk),
            [hit_helper.list_remove("howler.related", hit_id, silent=True) for hit_id in id_chunk],
            refresh="true",
        )
        if updated is False:
            raise RuntimeError("Failed to remove howler.related references for retention page")

    for id_chunk in chunk(page_ids, retention_cfg.query_chunk_size):
        if lease:
            lease.check()
        deleted = ds.hit.delete_by_search_object(_eligible_query(predicate, id_chunk), return_count=True)
        outcome.deleted += deleted
        if deleted < len(id_chunk) and updated_hit_versions:
            outcome.deleted += _delete_unlinked_hits(ds, id_chunk, updated_hit_versions, predicate, lease)

    ds.hit.refresh_all()


def _search_page(ds: HowlerDatastore, search_args: dict[str, Any]) -> list[dict]:
    response = ds.hit.with_retries(ds.hit.datastore.client.search, **search_args)
    if response.get("timed_out") or response.get("_shards", {}).get("failed"):
        raise RuntimeError("Incomplete Elasticsearch retention page")
    return response["hits"]["hits"]


def _delete_matching_hits(
    ds: HowlerDatastore,
    query: str,
    page_size: int | None = None,
    lease: _Lease | None = None,
) -> _Outcome:
    """Remove matching hits in bounded search_after pages after cleaning references."""
    if page_size is None:
        page_size = config.system.retention.page_size

    if page_size <= 0:
        raise ValueError("page_size must be a positive integer")

    search_after: list[Any] | None = None
    page_num = 0
    outcome = _Outcome()
    predicate = {"query_string": {"query": query, "default_field": ds.hit.DEFAULT_SEARCH_FIELD}}

    while not (lease and lease.stopped.is_set()):
        search_args: dict[str, Any] = {
            "index": ds.hit.name,
            "query": predicate,
            "sort": [{"id": "asc"}],
            "size": page_size,
            "_source": False,
            "track_total_hits": False,
        }
        if search_after is not None:
            search_args["search_after"] = search_after

        try:
            hits = _search_page(ds, search_args)
        except Exception:
            logger.exception("Retention search failed for page %d; stopping query=%s", page_num + 1, query)
            outcome.failed_pages += 1
            break
        if not hits:
            break

        page_num += 1
        page_ids = [hit["_id"] for hit in hits]
        search_after = hits[-1]["sort"]

        logger.info("Processing retention page %d (%d hit(s))", page_num, len(page_ids))
        try:
            _delete_hit_page(ds, page_ids, predicate, outcome, lease)
            logger.info("Completed retention page %d (%d hit(s))", page_num, len(page_ids))
        except Exception:
            if lease and lease.stopped.is_set():
                logger.exception("Retention aborted after lease loss")
                break
            outcome.failed_pages += 1
            logger.error(
                "Retention page %d failed (%d hit(s)) — continuing. query=%s",
                page_num,
                len(page_ids),
                query,
                exc_info=True,
            )

        if len(hits) < page_size:
            break
    outcome.aborted = lease is not None and lease.stopped.is_set()
    return outcome


def _remove_analytics_without_hits(ds: HowlerDatastore, lease: _Lease | None = None):
    matched_analytics = _find_analytics_with_hits(ds)

    if matched_analytics is not None:
        if lease:
            lease.check()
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
        raw = ds.hit._search(
            [
                ("query", "howler.id:*"),
                ("start", 0),
                ("rows", 0),
                ("sort", ds.hit.DEFAULT_SORT),
                ("df", ds.hit.DEFAULT_SEARCH_FIELD),
                (
                    "aggregations",
                    [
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
                ),
            ]
        )
        if raw.get("timed_out") or raw.get("_shards", {}).get("failed"):
            logger.warning("Hit aggregation timed out or had failed shards; skipping analytics cleanup")
            return None

        agg_key = f"{ds.hit.CUSTOM_AGG_PREFIX}matched_analytics"
        aggs = raw.get("aggregations", {})
        if agg_key in aggs:
            matched_analytic_names = [bucket["key"] for bucket in aggs[agg_key]["buckets"]]
        else:
            return None

    else:
        matched_analytic_names = []

    return matched_analytic_names


def _execute_scheduled() -> None:
    """Run scheduled retention once per schedule tick across workers."""
    # Five-field cron fires on minute boundaries. Grace is shorter than a minute,
    # so capture that scheduled instant before Redis retries can cross a boundary.
    scheduled = int(time() // 60) * 60
    ttl = max(config.system.retention.tick_ttl, MISFIRE_GRACE + RETRY_DEADLINE + 1)
    deadline = scheduled + ttl
    if time() >= deadline:
        logger.warning("Retention schedule tick %d deadline already passed before claim; skipping", scheduled)
        return

    tick_key = f"{RETENTION_TICK_KEY}:{scheduled}"
    tick_token = get_random_id()
    client = _lease_redis()
    if not retry_call(client.eval, _ACQUIRE_LOCK_SCRIPT, 1, tick_key, tick_token, ttl):
        logger.info("Retention schedule tick already claimed by another worker; skipping")
        return

    if time() >= deadline:
        logger.warning("Retention schedule tick %d claim exceeded deadline; skipping", scheduled)
        try:
            client.eval(_RELEASE_LOCK_SCRIPT, 1, tick_key, tick_token)
        except Exception:
            logger.debug("Failed to release expired retention tick claim %s", tick_key, exc_info=True)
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
