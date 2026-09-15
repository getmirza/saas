import logging
import os
import sys

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .invoice_services import TEHRAN, issue_monthly_invoices

logger = logging.getLogger(__name__)


def invoice_scheduler_enabled() -> bool:
    configured = os.getenv("INVOICE_SCHEDULER_ENABLED", "true").strip().lower()
    explicitly_disabled = configured in {"0", "false", "no", "off"}
    testing = "pytest" in sys.modules or os.getenv("TESTING", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return not explicitly_disabled and not testing


async def run_invoice_issuer() -> None:
    result = await issue_monthly_invoices(force=False)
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
