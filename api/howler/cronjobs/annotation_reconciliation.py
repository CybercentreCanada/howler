"""Periodic reconciliation for annotation staleness missed by query-driven updates."""

import os
from datetime import datetime
from typing import Any, cast

from apscheduler.triggers.cron import CronTrigger  # pyright: ignore[reportMissingTypeStubs]
from pytz import timezone

from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import DEBUG, config
from howler.services.annotation_queue_service import (
    ANNOTATION_STALENESS_FIELDS,
    enqueue_targets,
    targets_with_stale_mismatches,
)

logger = get_logger(__file__)
RECONCILIATION_CRONTAB = "*/5 * * * *"
RECONCILIATION_BATCH_SIZE = config.system.annotation_queue.batch_size
STREAM_BUFFER_SIZE = max(50, min(RECONCILIATION_BATCH_SIZE, 2000))


def execute() -> None:
    """Stream annotations and enqueue only targets with stale-state mismatches."""
    ds = datastore()
    batch: list[dict[str, Any]] = []
    annotations = ds.annotation.stream_search(
        "*:*",
        fl=",".join(ANNOTATION_STALENESS_FIELDS),
        item_buffer_size=STREAM_BUFFER_SIZE,
        as_obj=False,
    )
    for annotation in annotations:
        batch.append(annotation)
        if len(batch) >= RECONCILIATION_BATCH_SIZE:
            _enqueue_mismatches(ds, batch)
            batch.clear()

    if batch:
        _enqueue_mismatches(ds, batch)


def _enqueue_mismatches(ds: Any, annotations: list[dict[str, Any]]) -> None:
    """Read target batches and enqueue those with stale state that needs recalculation."""
    try:
        targets = targets_with_stale_mismatches(ds, annotations)
    except Exception:
        logger.exception("Unable to reconcile staleness for an annotation batch")
        return

    if targets:
        logger.info("Reconciling annotation staleness for %d distinct target(s)", len(targets))
        enqueue_targets(targets)


def setup_job(scheduler: Any) -> None:
    """Register the periodic annotation reconciliation job."""
    if scheduler.get_job("annotation_reconciliation"):
        logger.debug("Annotation reconciliation job already running")
        return

    kwargs: dict[str, Any] = {"next_run_time": datetime.now()} if DEBUG else {}
    cron_trigger = cast(Any, CronTrigger)
    scheduler.add_job(
        id="annotation_reconciliation",
        func=execute,
        trigger=cron_trigger.from_crontab(
            RECONCILIATION_CRONTAB,
            timezone=timezone(os.getenv("SCHEDULER_TZ", "America/Toronto")),
        ),
        **kwargs,
    )
    logger.debug("Annotation reconciliation scheduled with cron %s", RECONCILIATION_CRONTAB)
