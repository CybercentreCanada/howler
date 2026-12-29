"""Periodic reconciliation for annotation staleness missed by query-driven updates."""

import os
from datetime import datetime
from typing import Any, cast

from apscheduler.triggers.cron import CronTrigger  # pyright: ignore[reportMissingTypeStubs]
from pytz import timezone

from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import DEBUG
from howler.services.annotation_queue_service import AnnotationTarget, enqueue_targets

logger = get_logger(__file__)
RECONCILIATION_CRONTAB = "*/5 * * * *"


def execute() -> None:
    """Recheck every annotated target so query-driven bulk writes cannot leave stale values behind."""
    targets: dict[tuple[str, str], AnnotationTarget] = {}
    annotations = datastore().annotation.stream_search("*:*", fl="link.type,link.id", as_obj=False)
    for raw_annotation in annotations:
        link = raw_annotation.get("link")
        if not isinstance(link, dict):
            continue
        link = cast("dict[str, Any]", link)

        target_type, target_id = link.get("type"), link.get("id")
        if target_type not in ("hit", "event") or not isinstance(target_id, str) or not target_id:
            continue

        target: AnnotationTarget = {"type": target_type, "id": target_id}
        targets[(target_type, target_id)] = target

    if targets:
        logger.info("Reconciling annotation staleness for %d distinct target(s)", len(targets))
        enqueue_targets(targets.values())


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
