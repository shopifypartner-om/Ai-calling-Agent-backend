# scheduler.py - APScheduler wrapper for auto Shopify sync + call dispatch
# The actual sync job function is defined in app.py and passed here at startup.

import os
import logging
from typing import Callable, Awaitable, Optional

logger = logging.getLogger(__name__)

SCHEDULER_ENABLED          = os.getenv("SCHEDULER_ENABLED", "false").lower() == "true"
SCHEDULER_INTERVAL_MINUTES = int(os.getenv("SCHEDULER_INTERVAL_MINUTES", 30))

_scheduler = None


def _get_scheduler():
    global _scheduler
    if _scheduler is None:
        try:
            from apscheduler.schedulers.asyncio import AsyncIOScheduler
            _scheduler = AsyncIOScheduler(timezone="UTC")
        except ImportError:
            logger.warning(
                "[SCHEDULER] apscheduler not installed. "
                "Run: pip install apscheduler  to enable auto-trigger."
            )
    return _scheduler


def start_scheduler(job_fn: Callable[[], Awaitable[None]]) -> bool:
    """
    Register `job_fn` as a recurring async job and start the scheduler.
    Returns True if started successfully.
    """
    if not SCHEDULER_ENABLED:
        logger.info(
            "[SCHEDULER] Disabled. Set SCHEDULER_ENABLED=true in .env to enable."
        )
        return False

    sched = _get_scheduler()
    if sched is None:
        return False

    sched.add_job(
        job_fn,
        trigger="interval",
        minutes=SCHEDULER_INTERVAL_MINUTES,
        id="shopify_auto_sync",
        replace_existing=True,
        misfire_grace_time=60,
    )
    try:
        sched.start()
        logger.info(
            f"[SCHEDULER] Started — Shopify sync every "
            f"{SCHEDULER_INTERVAL_MINUTES} min"
        )
        return True
    except Exception as e:
        logger.error(f"[SCHEDULER] Failed to start: {e}")
        return False


def stop_scheduler():
    sched = _get_scheduler()
    if sched and sched.running:
        sched.shutdown(wait=False)
        logger.info("[SCHEDULER] Stopped")


def is_running() -> bool:
    sched = _get_scheduler()
    return bool(sched and sched.running)


def get_next_run() -> Optional[str]:
    """Return ISO string of next scheduled run, or None."""
    sched = _get_scheduler()
    if not sched or not sched.running:
        return None
    try:
        job = sched.get_job("shopify_auto_sync")
        if job and job.next_run_time:
            return job.next_run_time.isoformat()
    except Exception:
        pass
    return None
