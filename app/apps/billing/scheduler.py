import asyncio
import logging
import math
import os
import sys

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .invoice_services import TEHRAN, issue_monthly_invoices
from .run_lock import InvoiceRunBusy

logger = logging.getLogger(__name__)

DEFAULT_SHUTDOWN_WAIT_SECONDS = 5.0

# Invoice runs in progress. APScheduler's AsyncIOExecutor cancels running jobs
# on shutdown, so stop_invoice_scheduler waits for these first.
_running_invoice_runs: set[asyncio.Task] = set()


def invoice_scheduler_enabled() -> bool:
    configured = os.getenv("INVOICE_SCHEDULER_ENABLED", "true").strip().lower()
    explicitly_disabled = configured in {"0", "false", "no", "off"}
    testing = "pytest" in sys.modules or os.getenv("TESTING", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return not explicitly_disabled and not testing


def shutdown_wait_seconds() -> float:
    """Return how long shutdown waits for a running invoice run to finish."""
    raw = os.getenv("INVOICE_SCHEDULER_SHUTDOWN_SECONDS", "").strip()
    if not raw:
        return DEFAULT_SHUTDOWN_WAIT_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        logger.warning(
            "Invalid INVOICE_SCHEDULER_SHUTDOWN_SECONDS=%r; using %s",
            raw,
            DEFAULT_SHUTDOWN_WAIT_SECONDS,
        )
        return DEFAULT_SHUTDOWN_WAIT_SECONDS
    return seconds


async def run_invoice_issuer() -> None:
    task = asyncio.current_task()
    if task is not None:
        _running_invoice_runs.add(task)
    try:
        result = await issue_monthly_invoices(force=False)
    except InvoiceRunBusy:
        # Another run (e.g. an admin's "issue now") holds the lock and is
        # issuing the same period; this run has nothing to add.
        logger.warning("invoice.issue.busy another invoice run holds the lock; skipped")
        return
    finally:
        _running_invoice_runs.discard(task)
    logger.info(
        "invoice.issue.complete issued=%s skipped=%s period_jalali=%s",
        result["issued"],
        result["skipped"],
        result["period_jalali"],
    )


def create_invoice_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=TEHRAN)
    scheduler.add_job(
        run_invoice_issuer,
        trigger="cron",
        hour=0,
        minute=10,
        id="issue-jalali-monthly-invoices",
        replace_existing=True,
    )
    return scheduler


async def stop_invoice_scheduler(
    scheduler: AsyncIOScheduler, wait_seconds: float | None = None
) -> None:
    """
    Stop starting new runs, let a running invoice run finish, then shut down.

    The wait is bounded so a stuck run cannot hold the container stop; a run
    still going at the deadline, or when this teardown is itself cancelled, is
    cancelled and logged as an error.
    """
    if wait_seconds is None:
        wait_seconds = shutdown_wait_seconds()
    scheduler.pause()
    try:
        # A run submitted in this same loop iteration registers itself only
        # once its task first runs; yield once so it is waited for too.
        await asyncio.sleep(0)
        running = {task for task in _running_invoice_runs if not task.done()}
        if running:
            logger.info(
                "invoice.scheduler.stop waiting for %d running invoice run(s), "
                "up to %.1fs",
                len(running),
                wait_seconds,
            )
            await asyncio.wait(running, timeout=wait_seconds)
    finally:
        # Also runs when the teardown itself is cancelled (forced exit), so
        # the scheduler always stops and a cut run is always logged.
        still_running = [task for task in _running_invoice_runs if not task.done()]
        if still_running:
            logger.error(
                "invoice.scheduler.stop cancelling %d invoice run(s) still "
                "running at shutdown (waited up to %.1fs); the period may be "
                "partially issued",
                len(still_running),
                wait_seconds,
            )
        scheduler.shutdown(wait=False)
    # AsyncIOScheduler runs shutdown via call_soon_threadsafe; yield once so it
    # has stopped before the rest of lifespan teardown runs.
    await asyncio.sleep(0)
