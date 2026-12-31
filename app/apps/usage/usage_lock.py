"""
Short MongoDB leases that serialise usages touching the same coins.

Why: an enrollment's leftover is "the leftover stored on its latest usage".
Two usages computed at the same time both read the same leftover, and the
later write wins, so one draw is forgotten (docs/finance/saas.md R3).

How: before a usage is computed, it takes one lease per key it may touch
(the user, the workspace, and every active enrollment it can draw from), in
sorted order so two usages never wait on each other in a circle. Leases live
in the ``usage_locks`` collection, expire on their own after
``USAGE_LOCK_LEASE_SECONDS`` (a crashed holder never blocks for long), and a
waiter gives up after ``USAGE_LOCK_WAIT_SECONDS`` with a retryable 503. The wait
is longer than the lease, so a dead holder never makes a waiter fail.

Within one process the waiters of a key first stand in a fair queue (an
``asyncio.Lock``), so one of them polls MongoDB instead of all of them, and
the first to come is the first served: with polling alone an unlucky usage
lost every race until it timed out (GlitchTip 624, 2026-12-31).

MongoDB is the only store used, so this works whether or not Redis is up.
"""

import asyncio
import logging
import os
import time
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from weakref import WeakValueDictionary

from fastapi_mongo_base.core.exceptions import BaseHTTPException
from pymongo.errors import DuplicateKeyError

from apps.enrollment.models import Enrollment

logger = logging.getLogger(__name__)

COLLECTION = "usage_locks"
LEASE = timedelta(seconds=float(os.getenv("USAGE_LOCK_LEASE_SECONDS", "15")))
WAIT_SECONDS = float(os.getenv("USAGE_LOCK_WAIT_SECONDS", "20"))


def _collection() -> object:
    return Enrollment.get_pymongo_collection().database[COLLECTION]


def _now() -> datetime:
    # Naive UTC: what MongoDB hands back, so comparisons stay like for like.
    return datetime.now(UTC).replace(tzinfo=None)


async def _try_acquire(key: str, token: str) -> bool:
    now = _now()
    lease = {"token": token, "expires_at": now + LEASE}
    try:
        await _collection().insert_one({"_id": key, **lease})
    except DuplicateKeyError:
        # Taken. Only an expired lease (its holder died) may be taken over.
        taken = await _collection().find_one_and_update(
            {"_id": key, "expires_at": {"$lt": now}}, {"$set": lease}
        )
        if taken is not None:
            logger.warning("usage lock %s taken over after its lease expired", key)
        return taken is not None
    return True


# One queue per key; it disappears with its last holder or waiter.
_queues: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _busy(key: str) -> BaseHTTPException:
    logger.warning(
        "usage lock wait timed out",
        extra={"lock_key": key, "wait_seconds": WAIT_SECONDS},
    )
    return BaseHTTPException(
        status_code=503,
        error_code="usage_busy",
        message="A usage for the same coins is in progress; retry",
    )


@asynccontextmanager
async def hold(keys: Iterable[str]) -> AsyncGenerator[None]:
    """Hold every lease in ``keys`` for the duration of the block."""
    token = uuid4().hex
    held: list[str] = []
    queued: list[asyncio.Lock] = []
    deadline = time.monotonic() + WAIT_SECONDS
    try:
        for key in sorted(set(keys)):
            queue = _queues.setdefault(key, asyncio.Lock())
            try:
                async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                    await queue.acquire()
            except TimeoutError:
                raise _busy(key) from None
            queued.append(queue)
            delay = 0.01
            while not await _try_acquire(key, token):
                if time.monotonic() >= deadline:
                    raise _busy(key)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 0.2)
            held.append(key)
        yield
    finally:
        try:
            if held:
                await _collection().delete_many({"_id": {"$in": held}, "token": token})
        finally:
            for queue in queued:
                queue.release()


async def keys_for(
    tenant_id: str,
    user_id: str,
    workspace_id: str | None,
    asset: str,
    *,
    drawable: bool = False,
) -> set[str]:
    """
    Every key a usage for this user/workspace may touch.

    A usage draws from the workspace pool and then from anything owned by the
    user (create_usage), so both scopes and every active enrollment in them
    are covered. Enrollment keys catch two scopes sharing one enrollment, e.g.
    a team pack bought by one member and used by another.

    ``drawable=True`` (a new usage) skips enrollments with nothing left of
    ``asset``: a usage cannot draw from them, so it need not lock them. On a
    postpaid tenant each usage past the user's coins opens a credit entry that
    is used up at birth but stays active for 30 minutes; locking each one made
    a steady caller lock hundreds of keys per usage and time out (SAAS-C).
    Refunds keep the full set, since they may write to a used-up pack, and
    also hold the user key of each pack's owner: that owner's usages no longer
    lock the empty pack, so the user key is what makes them wait (a team pack
    is also drawn by its buyer's personal usages). record_usage re-reads these
    keys under its leases, so a pack that gains coins is locked before a draw.
    """
    keys = {f"{tenant_id}:user:{user_id}"}
    scopes: list[dict[str, str]] = [{"user_id": user_id}]
    if workspace_id:
        keys.add(f"{tenant_id}:workspace:{workspace_id}")
        scopes.append({"workspace_id": workspace_id})
    for scope in scopes:
        query = Enrollment.get_active_enrollments_base_query(
            tenant_id=tenant_id, asset=asset, **scope
        )
        enrollments = await Enrollment.balance_rows(query)
        if drawable and enrollments:
            # One aggregation, from the database (not the cache).
            leftovers = await Enrollment.get_leftover_bundles_map(
                enrollments, fresh=True
            )
            enrollments = [
                e
                for e in enrollments
                if any(b.asset == asset and b.quota > 0 for b in leftovers[e.uid])
            ]
        for enrollment in enrollments:
            keys.add(f"{tenant_id}:enrollment:{enrollment.uid}")
            if not drawable and enrollment.user_id:
                keys.add(f"{tenant_id}:user:{enrollment.user_id}")
    return keys
