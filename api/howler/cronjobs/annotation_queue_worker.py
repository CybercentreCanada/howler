"""Annotation queue worker cronjob — starts the Redis queue consumer thread."""

import threading
import time

from howler.common.logging import get_logger
from howler.config import config
from howler.remote.datatypes.queues.named import NamedQueue
from howler.services.annotation_queue_service import AnnotationTarget, get_annotation_queue, process_targets

logger = get_logger(__file__)

BATCH_SIZE: int = config.system.annotation_queue.batch_size
BATCH_TIMEOUT: int = config.system.annotation_queue.batch_timeout
MAX_TARGET_ATTEMPTS = 3
_thread: threading.Thread | None = None


def run_worker() -> None:  # pragma: no cover – long-running loop; batch processing is tested at its service seam
    """Block on the annotation queue and flush each target batch by size or timeout."""
    if not config.system.annotation_queue.enabled:
        logger.info("Annotation queue worker disabled by configuration")
        return

    queue = get_annotation_queue()
    logger.info("Annotation queue worker started (batch_size=%d, timeout=%ds)", BATCH_SIZE, BATCH_TIMEOUT)
    batch: list[AnnotationTarget] = []

    while True:
        try:
            item = queue.pop(blocking=True, timeout=BATCH_TIMEOUT)
            if item is not None:
                batch.append(item)

            if len(batch) >= BATCH_SIZE or (item is None and batch):
                current_batch = batch
                batch = []
                try:
                    failed_targets = process_targets(current_batch)
                    _requeue_failed_targets(queue, failed_targets)
                except Exception:
                    logger.exception("Unexpected annotation batch failure; retrying the affected target batch")
                    _requeue_failed_targets(queue, current_batch)
                    time.sleep(BATCH_TIMEOUT)
        except Exception:
            logger.exception("Unexpected error in annotation queue worker loop")
            time.sleep(BATCH_TIMEOUT)


def _requeue_failed_targets(queue: NamedQueue[AnnotationTarget], targets: list[AnnotationTarget]) -> None:
    """Retry only failed targets, dropping exhausted items for reconciliation to recover."""
    for target in targets:
        attempts = target.get("attempts", 0) + 1
        if attempts >= MAX_TARGET_ATTEMPTS:
            logger.error(
                "Dropping target type=%s id=%s after %d failed attempts; reconciliation will retry later",
                target["type"],
                target["id"],
                attempts,
            )
            continue

        retry_target: AnnotationTarget = {"type": target["type"], "id": target["id"], "attempts": attempts}
        try:
            queue.push(retry_target)
        except Exception:
            logger.exception("Unable to requeue failed annotation target type=%s id=%s", target["type"], target["id"])


def setup_job(_scheduler: object) -> None:
    """Start the single annotation queue consumer thread when enabled."""
    global _thread

    if not config.system.annotation_queue.enabled:
        logger.info("Annotation queue worker disabled by configuration")
        return

    if _thread is not None and _thread.is_alive():
        logger.debug("Annotation queue worker thread already running")
        return

    _thread = threading.Thread(target=run_worker, name="annotation-queue", daemon=True)
    _thread.start()
    logger.info("Annotation queue worker thread started")
