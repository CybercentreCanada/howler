"""Annotation queue worker cronjob — starts the Redis queue consumer thread."""

import threading
import time

from howler.common.logging import get_logger
from howler.config import config
from howler.services.annotation_queue_service import AnnotationTarget, get_annotation_queue, process_targets

logger = get_logger(__file__)

BATCH_SIZE: int = config.system.annotation_queue.batch_size
BATCH_TIMEOUT: int = config.system.annotation_queue.batch_timeout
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
                    process_targets(current_batch)
                except Exception:
                    logger.exception(
                        "Error processing annotation target batch; requeueing %d target(s)", len(current_batch)
                    )
                    queue.push(*current_batch)
                    time.sleep(BATCH_TIMEOUT)
        except Exception:
            logger.exception("Unexpected error in annotation queue worker loop")
            time.sleep(BATCH_TIMEOUT)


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
