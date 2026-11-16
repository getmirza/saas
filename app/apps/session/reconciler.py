"""
Settle metered sessions that did not settle by themselves.

Two kinds, each oldest first:

- a session that never finished (its service stopped, the link broke): when
  its lease is over it is finished with the units of its last heartbeat;
- a finish whose settle got no outcome (a failure, a restart): it is settled
  again. Every step is kept under the session's finish key, and a draw is
  replayed with the amount first asked, so nothing is charged twice.

A session is claimed with one atomic write before it is worked on, so several
workers can run this at the same time.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pymongo import ASCENDING, ReturnDocument

from . import services
from .models import MeteredSession

logger = logging.getLogger(__name__)

BATCH = 50
INTERVAL_SECONDS = float(os.getenv("SESSION_RECONCILER_INTERVAL_SECONDS", "60"))


def reconciler_enabled() -> bool:
    configured = os.getenv("SESSION_RECONCILER_ENABLED", "true").strip().lower()
    testing = "pytest" in sys.modules or os.getenv("TESTING", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return configured not in {"0", "false", "no", "off"} and not testing


async def _finish_expired(now: datetime) -> int:
    """Finish open sessions whose lease is over, with their last heartbeat."""
    sessions = services._sessions()
    cursor = (
        sessions
        .find({"status": "open", "lease_until": {"$lt": now}})
        .sort("lease_until", ASCENDING)
        .limit(BATCH)
    )
    count = 0
    for doc in await cursor.to_list():
        claimed = await sessions.find_one_and_update(
            {"uid": doc["uid"], "status": "open", "lease_until": {"$lt": now}},
            {
                "$set": {
                    "status": "settling",
                    "finish_key": f"session:{doc['uid']}:expired",
                    "finish_units": float(doc.get("units_used") or 0.0),
                    "finished_by": "reconciler",
                    "due_at": now,
                    "hold_until": now + timedelta(seconds=services.HOLD_SECONDS),
                    "reserved_units": min(
                        float(doc.get("reserved_units") or 0.0),
                        float(doc.get("units_used") or 0.0),
                    ),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if claimed is None:
            continue  # it finished, or another worker took it
        count += 1
        if claimed.get("slot"):
            await services._slots().delete_one({
                "_id": claimed["slot"],
                "session_id": claimed["uid"],
            })
        logger.warning(
            "session.expired tenant=%s user=%s session=%s asset=%s units_used=%g "
            "(no finish; settled with the last heartbeat)",
            claimed.get("tenant_id"),
            claimed.get("user_id"),
            claimed["uid"],
            claimed.get("asset"),
            float(claimed.get("units_used") or 0.0),
        )
    return count


async def _settle_one(doc: dict[str, Any], now: datetime) -> bool | None:
    """Settle one due session; None when another worker has it."""
    tries = int(doc.get("tries") or 0) + 1
    wait = min(services.SETTLE_AFTER * 2**tries, services.RECONCILE_MAX_WAIT)
    claimed = await services._sessions().update_one(
        {"uid": doc["uid"], "status": "settling", "due_at": doc.get("due_at")},
        {"$set": {"due_at": now + wait}, "$inc": {"tries": 1}},
    )
    if not claimed.matched_count:
        return None
    session = await MeteredSession.find_one({"uid": doc["uid"]})
    try:
        await services.settle(session)
    except Exception as error:
        last = tries >= services.RECONCILE_MAX_TRIES
        logger.warning(
            "session.reconcile_failed tenant=%s user=%s session=%s tries=%d error=%s",
            doc.get("tenant_id"),
            doc.get("user_id"),
            doc["uid"],
            tries,
            type(error).__name__,
            exc_info=True,
        )
        if last:
            given_up = await services._sessions().update_one(
                {"uid": doc["uid"], "status": "settling"},
                {"$set": {"status": "failed", "due_at": None}},
            )
            if given_up.modified_count:
                # What it reserved in its operation was never paid. Only when
                # this write failed the session: another worker may have
                # settled it meanwhile, and then its charge was paid.
                await services.release_reserved(session)
            # A person must look: this session was never charged in full.
            logger.error(  # ruff: ignore[error-instead-of-exception] - summary line
                "session.reconcile_gave_up tenant=%s user=%s session=%s tries=%d",
                doc.get("tenant_id"),
                doc.get("user_id"),
                doc["uid"],
                tries,
            )
        return False
    logger.info(
        "session.reconciled tenant=%s user=%s session=%s tries=%d",
        doc.get("tenant_id"),
        doc.get("user_id"),
        doc["uid"],
        tries,
    )
    return True


async def reconcile(*, now: datetime | None = None) -> dict[str, int]:
    """Run one pass; return how many sessions expired, settled and failed."""
    now = now or services._now()
    counts = {"expired": await _finish_expired(now), "settled": 0, "failed": 0}
    # Only due sessions, oldest first: sessions that wait for their next try
    # (a long outage leaves many) cannot keep newer ones from being settled.
    cursor = (
        services
        ._sessions()
        .find({"status": "settling", "due_at": {"$lte": now}})
        .sort("due_at", ASCENDING)
        .limit(BATCH)
    )
    for doc in await cursor.to_list():
        settled = await _settle_one(doc, now)
        if settled is not None:
            counts["settled" if settled else "failed"] += 1
    return counts


async def run_reconciler() -> None:
    """Run one pass as a scheduler job. Never raises."""
    try:
        counts = await reconcile()
    except Exception:
        logger.exception("session.reconcile_pass_failed")
        return
    if any(counts.values()):
        logger.warning("session.reconcile_pass %s", counts)


def new_scheduler() -> AsyncIOScheduler:
    """Return a scheduler for the pass when the app has no other one."""
    return AsyncIOScheduler(timezone="UTC")


def add_reconciler_job(scheduler: AsyncIOScheduler) -> None:
    """Add the pass to the app's scheduler (see ``server.server``)."""
    scheduler.add_job(
        run_reconciler,
        trigger="interval",
        seconds=INTERVAL_SECONDS,
        id="settle-metered-sessions",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
