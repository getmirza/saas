"""
One invoice-issuing run at a time, kept by a lease in MongoDB.

Why: two overlapping runs (the daily scheduler and an admin's "issue now", or a
second replica) can both see "no invoice yet" for a scope and bill it twice;
the unique index stops only the case where the same member is the invoice's
owner. One lock for the whole run closes the gap whichever path starts the run.

How: a single document ``invoice_run_locks/{KEY}`` with an owner token and an
expiry (``INVOICE_RUN_LOCK_LEASE_SECONDS``, default 120). The run takes it before
it reads any debt and renews it before every scope, so a long run never loses it
while it is alive, and a crashed process leaves a lock that expires on its own
(the next run takes it over; recovery then completes whatever was left half
done). A run that finds the lock gone or stolen stops at once
(``InvoiceRunLockLost``). A run that finds the lock held does nothing
(``InvoiceRunBusy``): the scheduler logs and skips, the web route answers 409.

MongoDB is the only store used, so this works whether or not Redis is up.
"""

import logging
import os
from datetime import UTC, datetime, timedelta
from types import TracebackType
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from apps.enrollment.models import Enrollment

logger = logging.getLogger(__name__)

COLLECTION = "invoice_run_locks"
KEY = "issue-monthly-invoices"
LEASE = timedelta(seconds=float(os.getenv("INVOICE_RUN_LOCK_LEASE_SECONDS", "120")))


class InvoiceRunBusy(Exception):  # ruff: ignore[error-suffix-on-exception-name] -- reads as a condition, not a failure
    """Another invoice run holds the lock; this one did nothing."""


class InvoiceRunLockLost(Exception):  # ruff: ignore[error-suffix-on-exception-name]
    """The lease was lost mid-run (expired and taken over); the run stopped."""


def collection() -> object:
    return Enrollment.get_pymongo_collection().database[COLLECTION]


def _now() -> datetime:
    # Naive UTC: what MongoDB hands back, so comparisons stay like for like.
    return datetime.now(UTC).replace(tzinfo=None)


class hold:  # ruff: ignore[invalid-class-name] -- used as ``async with run_lock.hold() as lock``
    """Take the run lock for a block; ``await lock.renew()`` between scopes."""

    def __init__(self) -> None:
        self.token = uuid4().hex

    async def __aenter__(self) -> "hold":
        now = _now()
        lease = {"token": self.token, "expires_at": now + LEASE}
        try:
            await collection().insert_one({"_id": KEY, **lease})
        except DuplicateKeyError:
            # Held. Only an expired lease (its holder died) may be taken over.
            taken = await collection().find_one_and_update(
                {"_id": KEY, "expires_at": {"$lt": now}}, {"$set": lease}
            )
            if taken is None:
                raise InvoiceRunBusy from None
            logger.warning(
                "invoice.run_lock taken over after its lease expired "
                "(the previous run did not finish)"
            )
        return self

    async def renew(self) -> None:
        """Extend the lease; stop the run if the lock is no longer ours."""
        result = await collection().update_one(
            {"_id": KEY, "token": self.token},
            {"$set": {"expires_at": _now() + LEASE}},
        )
        if result.matched_count == 0:
            logger.error("invoice.run_lock lost; the run stops")
            raise InvoiceRunLockLost

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # Only our own lock: a stolen one belongs to the run that took it.
        await collection().delete_one({"_id": KEY, "token": self.token})
