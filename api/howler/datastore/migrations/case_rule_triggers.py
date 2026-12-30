from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, cast

import redis

from howler.config import CORRELATION_QUEUE_NAME
from howler.datastore.exceptions import DataStoreException
from howler.datastore.migrations.base import Migration
from howler.odm.models.config import config
from howler.remote.datatypes import get_client

if TYPE_CHECKING:
    from howler.datastore.howler_store import HowlerDatastore

logger = logging.getLogger("howler.datastore.migrations")
MAX_QUEUE_MIGRATION_ATTEMPTS = 5
QUEUE_REBUILD_CHUNK_SIZE = 1000


def _migrate_queued_correlation_jobs() -> int:
    """Add ``trigger: "create"`` to correlation jobs already queued in Redis."""
    client = get_client(
        host=config.core.redis.persistent.host,
        port=config.core.redis.persistent.port,
        private=False,
    )

    for _ in range(MAX_QUEUE_MIGRATION_ATTEMPTS):
        # RedisCluster pipelines are non-transactional (and reject WATCH) unless asked otherwise.
        with cast(Any, client).pipeline(transaction=True) as pipe:
            try:
                pipe.watch(CORRELATION_QUEUE_NAME)
                raw_items: list[str | bytes] = pipe.lrange(CORRELATION_QUEUE_NAME, 0, -1) or []
                rebuilt: list[str | bytes] = []
                migrated_count = 0

                for index, raw_item in enumerate(raw_items):
                    try:
                        parsed: object = json.loads(raw_item)
                    except (TypeError, ValueError):
                        logger.warning("Skipping unparseable correlation queue entry at index %d.", index)
                        parsed = None

                    if isinstance(parsed, str) and parsed:
                        parsed = {"id": parsed, "rule_id": None}
                    if isinstance(parsed, dict):
                        parsed_dict = cast(dict[str, Any], parsed)
                        if parsed_dict.get("trigger") is None:
                            rebuilt.append(json.dumps({**parsed_dict, "trigger": "create"}))
                            migrated_count += 1
                        else:
                            rebuilt.append(raw_item)
                    else:
                        rebuilt.append(raw_item)

                if not migrated_count:
                    pipe.unwatch()
                    return 0

                # Rebuild the list in one linear pass instead of issuing an O(N) LSET per entry,
                # which would block Redis for a large backlog. Preserve any expiry on the queue.
                ttl = pipe.pttl(CORRELATION_QUEUE_NAME)
                pipe.multi()
                pipe.delete(CORRELATION_QUEUE_NAME)
                for offset in range(0, len(rebuilt), QUEUE_REBUILD_CHUNK_SIZE):
                    pipe.rpush(CORRELATION_QUEUE_NAME, *rebuilt[offset : offset + QUEUE_REBUILD_CHUNK_SIZE])
                if isinstance(ttl, int) and ttl > 0:
                    pipe.pexpire(CORRELATION_QUEUE_NAME, ttl)
                pipe.execute()
                return migrated_count
            except redis.WatchError:
                continue

    logger.warning(
        "Correlation queue changed concurrently across %d migration attempts; "
        "remaining jobs will use the worker's default trigger fallback.",
        MAX_QUEUE_MIGRATION_ATTEMPTS,
    )
    return 0


class CaseRuleTriggersMigration(Migration):
    """Set default ``triggers: ["create"]`` on existing case rules and queued correlation jobs."""

    migration_id = "case-rule-triggers"

    def run(self, datastore: HowlerDatastore) -> int:
        """Backfill default ``triggers`` on existing case rules and queued correlation jobs.

        Args:
            datastore: Datastore handle used to update existing case documents.

        Returns:
            Number of case documents updated in Elasticsearch.
        """
        collection = datastore.case
        # Migrations need the raw update-by-query call, which has no public equivalent and is only partly typed.
        result = collection._update_async(  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
            collection.name,
            script={
                "lang": "painless",
                "source": (
                    "if (!ctx._source.containsKey('rules') || ctx._source.rules == null) { "
                    "ctx.op = 'noop'; return; } "
                    "boolean changed = false; "
                    "for (def rule : ctx._source.rules) { "
                    "if (rule instanceof Map && "
                    "(!rule.containsKey('triggers') || rule.triggers == null || rule.triggers.isEmpty())) { "
                    "rule.triggers = ['create']; "
                    "changed = true; } } "
                    "if (!changed) { ctx.op = 'noop'; }"
                ),
            },
            query={
                "bool": {
                    "filter": [{"exists": {"field": "rules.rule_id"}}],
                }
            },
            refresh=True,
        )
        updated = result.get("updated")
        if isinstance(updated, bool) or not isinstance(updated, int) or updated < 0:
            raise DataStoreException(
                "Case-rule-triggers migration received an invalid update count from Elasticsearch."
            )

        try:
            migrated_jobs = _migrate_queued_correlation_jobs()
        except (redis.RedisError, FileNotFoundError):
            # Optional: the correlation worker already treats jobs without a trigger as "create".
            logger.warning("Could not reach persistent Redis; queued correlation jobs keep the worker fallback.")
            migrated_jobs = 0
        if migrated_jobs:
            logger.info("Migrated %d queued correlation job(s) to default trigger='create'.", migrated_jobs)

        return updated
