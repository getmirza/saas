"""
Metered sessions: usage that runs over time and is paid when it ends.

A service opens a session for an asset (for example ``dictation_seconds``),
sends heartbeats with the units used so far, and finishes it with the units
used. saas decides how the session is paid and charges it:

- **subscription**: the user has units of the asset (workspace pool, then
  personal, as ``create_usage`` draws them) and a free concurrency slot. At
  the end the units are drawn from the asset up to what is left; the rest
  goes to the *fallback* asset at the caller's unit price.
- **fallback**: no units, or no free slot, and the fallback can pay: the
  whole session is charged on the fallback asset.
- **refused**: neither.

A subscription session whose fallback cannot pay is *capped*: it may use the
units available minus what the user's other sessions have reserved, and the
caller must stop it there. Under the asset's minimum it is refused.

Rules that keep the money right:

- **Asked before drawn.** The amount is stored on the session (``asked``)
  before the usage is recorded. A replay (a repeated finish, the reconciler)
  records exactly that amount under the same idempotency key, whatever is
  left by then. Only a 402 means nothing was drawn.
- **One operation, one charge** (``operations``): parts that name the same
  ``operation_key`` cost what the largest one costs.
- **Never lost.** A session that never finishes is settled by the reconciler
  with its last heartbeat's units; a settle that failed is tried again.

Nothing here is specific to one asset or product: limits and minimums are
tenant configuration (``Configuration.metered_assets``).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi_mongo_base.core.exceptions import BaseHTTPException
from pymongo.errors import DuplicateKeyError

from apps.config.models import Configuration
from apps.config.schemas import MeteredAssetConfig
from apps.enrollment.billing_scope import resolve_billing_scope
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.usage.services import drawable_units, record_usage

from . import operations
from .models import MeteredSession
from .schemas import SessionCreateSchema

logger = logging.getLogger(__name__)

SLOTS = "metered_session_slots"
# A session's lease; a heartbeat renews it. A session without a heartbeat for
# this long is over: its slot is free and the reconciler settles it.
LEASE_SECONDS = 90.0
# What a finished session reserved stays reserved until it is settled, at
# most this long.
HOLD_SECONDS = 600.0
# The reconciler leaves a finish alone this long (it is being settled).
SETTLE_AFTER = timedelta(minutes=5)
RECONCILE_MAX_TRIES = 8
RECONCILE_MAX_WAIT = timedelta(hours=6)
UNLIMITED = 1e15
_UNITS = 3  # units are kept to a thousandth
_AMOUNT = 6


def _now() -> datetime:
    # Naive UTC: what MongoDB hands back, so comparisons stay like for like.
    return datetime.now(UTC).replace(tzinfo=None)


def _sessions() -> object:
    return MeteredSession.get_pymongo_collection()


def _slots() -> object:
    return Enrollment.get_pymongo_collection().database[SLOTS]


async def asset_rules(tenant_id: str, asset: str) -> MeteredAssetConfig:
    """Return the tenant's rules for the asset (no entry: no limits)."""
    config = await Configuration.get_config(tenant_id)
    rules = (getattr(config, "metered_assets", None) or {}).get(asset)
    return rules or MeteredAssetConfig()


# -------------------------------------------------------------------- slots


async def _take_slot(session: MeteredSession, limit: int, now: datetime) -> str | None:
    """
    Take a free concurrency slot of the user for the asset, or None.

    One document per slot with a unique ``_id``: each step is one atomic
    write, so simultaneous starts never hold more slots than the limit.
    """
    slots = _slots()
    lease = {
        "tenant_id": session.tenant_id,
        "user_id": session.user_id,
        "asset": session.asset,
        "session_id": session.uid,
        "lease_until": now + timedelta(seconds=LEASE_SECONDS),
    }
    for number in range(limit):
        slot = f"{session.tenant_id}:{session.user_id}:{session.asset}:{number}"
        # A dead session's slot: only one start matches the expired document.
        taken = await slots.update_one(
            {"_id": slot, "lease_until": {"$lte": now}}, {"$set": lease}
        )
        if taken.matched_count:
            return slot
        try:
            await slots.insert_one({"_id": slot, **lease})
        except DuplicateKeyError:
            continue  # in use by a running session
        return slot
    return None


async def _release_slot(session: MeteredSession) -> None:
    if session.slot:
        await _slots().delete_one({"_id": session.slot, "session_id": session.uid})


async def live_sessions(tenant_id: str, user_id: str, asset: str) -> int:
    """Count the user's running sessions that hold a slot for the asset."""
    return await _slots().count_documents({
        "tenant_id": tenant_id,
        "user_id": user_id,
        "asset": asset,
        "lease_until": {"$gt": _now()},
    })


async def reserved_by_others(session: MeteredSession) -> float:
    """
    Return the units the user's other sessions have reserved for the asset.

    A capped session reserves what it may use; a finished one keeps what it
    used reserved until it is settled, because the units available do not
    show it before that.
    """
    total = 0.0
    cursor = _sessions().find({
        "tenant_id": session.tenant_id,
        "user_id": session.user_id,
        "asset": session.asset,
        "uid": {"$ne": session.uid},
        "status": {"$in": ["open", "settling"]},
        "hold_until": {"$gt": _now()},
        "reserved_units": {"$gt": 0},
    })
    async for other in cursor:
        total += float(other.get("reserved_units") or 0.0)
    return total


# -------------------------------------------------------------------- start


async def _fallback_can_pay(session: MeteredSession) -> bool:
    """Tell whether the fallback asset can pay the caller's pre-check amount."""
    fallback = session.fallback
    if fallback is None:
        return False
    need = fallback.unit_price * fallback.precheck_units
    scoped_user, scoped_workspace = resolve_billing_scope(
        authenticated_user_id=session.user_id,
        user_id=session.user_id,
        workspace_id=session.workspace_id,
    )
    snapshot = await build_billing_snapshot(
        tenant_id=session.tenant_id,
        asset=fallback.asset,
        user_id=scoped_user,
        workspace_id=scoped_workspace,
    )
    # Overdue debt blocks what is paid on the fallback asset, not a session
    # the user's own units pay (intended: they paid for those units).
    return not snapshot.overdue and snapshot.available >= need


async def _available(session: MeteredSession) -> float:
    units = await drawable_units(
        session.tenant_id,
        session.user_id,
        session.asset,
        workspace_id=session.workspace_id,
        variant=session.variant,
    )
    # An enrollment without a limit: more than any session uses.
    return min(float(units), UNLIMITED) if units.is_finite() else UNLIMITED


async def _cap(session: MeteredSession, rules: MeteredAssetConfig) -> float | None:
    """
    Return the units a session may use when nothing pays above them, or None.

    The session was saved with all available units reserved, so of two
    sessions that start together at least one sees the other and gets less
    (or nothing): together they never get more than there is.
    """
    cap = session.units_available - await reserved_by_others(session)
    if cap <= 0 or cap < float(rules.min_cap_units):
        return None
    return round(cap, _UNITS)


async def open_session(
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str | None,
    data: SessionCreateSchema,
    actor: tuple[str | None, str | None] = (None, None),
) -> MeteredSession:
    """Decide how a new session is paid, and take what it needs."""
    now = _now()
    rules = await asset_rules(tenant_id, data.asset)
    session = MeteredSession(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        asset=data.asset,
        variant=data.variant or None,
        operation_key=data.operation_key,
        fallback=data.fallback,
        meta_data={
            **(data.meta_data or {}),
            "actor_type": actor[0],
            "actor_id": actor[1],
        },
        status="open",
        lease_until=now + timedelta(seconds=LEASE_SECONDS),
    )
    available = await _available(session)
    session.units_available = available
    fallback_ok = await _fallback_can_pay(session)

    reason: str | None = None
    if available <= 0:
        reason = "no_units"
    elif rules.max_sessions is not None:
        session.slot = await _take_slot(session, rules.max_sessions, now)
        if session.slot is None:
            reason = "session_limit"

    if reason is None and (fallback_ok or available >= UNLIMITED):
        session.billing = "subscription"
    elif reason is None:
        # Nothing pays above the units available: reserve them, then see what
        # the user's other sessions left.
        session.billing = "subscription"
        session.reserved_units = session.units_available
        session.hold_until = session.lease_until
        await session.save()
        cap = await _cap(session, rules)
        if cap is None:
            await _release_slot(session)
            session.slot = None
            reason = "no_units"
            session.reserved_units = 0.0
        else:
            session.cap_units = cap
            session.reserved_units = cap
    if reason is not None:
        session.billing = "fallback" if fallback_ok else "refused"
        session.reason = reason
    if session.billing == "refused":
        session.status = "refused"
        session.lease_until = None
        session.hold_until = None
    await session.save()
    logger.info(
        "session.opened tenant=%s user=%s session=%s asset=%s billing=%s reason=%s "
        "units_available=%g cap_units=%s operation=%s",
        tenant_id,
        user_id,
        session.uid,
        session.asset,
        session.billing,
        reason or "-",
        session.units_available,
        "-" if session.cap_units is None else f"{session.cap_units:g}",
        session.operation_key or "-",
    )
    return session


async def heartbeat(session: MeteredSession, units_used: float) -> MeteredSession:
    """Renew the session's lease and keep the units used so far."""
    now = _now()
    lease_until = now + timedelta(seconds=LEASE_SECONDS)
    update: dict[str, Any] = {
        "$set": {"heartbeat_at": now, "lease_until": lease_until},
        "$max": {"units_used": round(float(units_used), _UNITS)},
    }
    if session.reserved_units:
        update["$set"]["hold_until"] = lease_until
    renewed = await _sessions().update_one(
        {"uid": session.uid, "status": "open"}, update
    )
    if renewed.matched_count and session.slot:
        await _slots().update_one(
            {"_id": session.slot, "session_id": session.uid},
            {"$set": {"lease_until": lease_until}},
        )
    return await MeteredSession.find_one({"uid": session.uid})


# ---------------------------------------------------------------- settling


def _usage_meta(session: MeteredSession, billing: str, units: float) -> dict:
    meta = dict(session.meta_data or {})
    for name in ("actor_type", "actor_id"):
        meta.pop(name, None)
    return {
        **meta,
        "session_id": session.uid,
        "billing": billing,
        "units": units,
        **({"operation_key": session.operation_key} if session.operation_key else {}),
    }


def _actor(session: MeteredSession) -> dict[str, str | None]:
    meta = session.meta_data or {}
    return {"actor_type": meta.get("actor_type"), "actor_id": meta.get("actor_id")}


async def _record(
    session: MeteredSession,
    *,
    asset: str,
    amount: float,
    key: str,
    billing: str,
    units: float,
    borrow: bool,
) -> float | None:
    """Record a usage of the session; None for a 402 (surely not recorded)."""
    try:
        usage = await record_usage(
            tenant_id=session.tenant_id,
            user_id=session.user_id,
            asset=asset,
            workspace_id=session.workspace_id,
            amount=Decimal(str(amount)),
            variant=session.variant if asset == session.asset else None,
            meta_data=_usage_meta(session, billing, units),
            borrow=borrow,
            idempotency_key=key,
            **_actor(session),
        )
    except BaseHTTPException as error:
        if error.status_code != 402:
            raise
        return None
    if usage.uid not in session.usage_ids:
        session.usage_ids.append(usage.uid)
    return float(usage.amount)


async def _draw(session: MeteredSession, want: float) -> float:
    """
    Draw up to ``want`` units of the session's asset; return what was drawn.

    The amount is stored on the session before the usage is recorded. A
    session that already has an ``asked`` amount (an earlier settle got no
    outcome) records exactly that again under the same key, whatever is left
    now: the first usage may have been saved, and then a balance of 0 would
    wrongly read as "nothing drawn". Only a 402 says nothing was recorded;
    then what is left now is asked once more.
    """
    key = f"{session.finish_key}:asset"
    for last in (False, True):
        if session.asked is None:
            session.asked = round(min(want, await _available(session)), _UNITS)
            await session.save()
        if session.asked <= 0:
            return 0.0
        drawn = await _record(
            session,
            asset=session.asset,
            amount=session.asked,
            key=key,
            billing="subscription",
            units=session.finish_units or 0.0,
            borrow=False,
        )
        if drawn is not None:
            return drawn
        if last:
            session.asked = 0.0
            await session.save()
            return 0.0
        session.asked = None  # a sure "not recorded": ask for what is left
    return 0.0


async def _draw_part(
    session: MeteredSession, units: float, rules: MeteredAssetConfig
) -> tuple[float, bool]:
    """Draw the session's own share of its operation; return (drawn, in it)."""
    key = session.finish_key or ""
    scope = (session.tenant_id, session.user_id)
    part = None
    if session.operation_key:
        part = await operations.claim(
            *scope,
            session.operation_key,
            key,
            units,
            session_id=session.uid,
            max_parts=rules.max_session_parts,
            max_usage_parts=rules.max_usage_parts,
        )
    if part is None:
        # No operation, or one that takes no more parts: drawn on its own.
        return await _draw(session, units), False
    if part.drawn is not None:
        return part.drawn, True
    replay = session.asked is not None
    record = await operations.find(*scope, session.operation_key)
    paid = operations.covered_units(record, except_key=key) + operations.fallback_units(
        record
    )
    drawn = await _draw(session, min(part.units, max(0.0, units - paid)))
    await operations.set_drawn(*scope, session.operation_key, key, drawn)
    twice = drawn + paid - units
    if replay and drawn > 0 and twice > 10**-_UNITS:
        # While this draw had no outcome another part paid its full price on
        # the fallback asset. Nothing is given back automatically (known
        # limit): this line is for a person to refund.
        logger.error(
            "session.paid_twice tenant=%s user=%s session=%s operation=%s "
            "units_drawn=%g twice_units=%g",
            session.tenant_id,
            session.user_id,
            session.uid,
            session.operation_key,
            drawn,
            min(twice, drawn),
        )
    return drawn, True


async def _fallback_share(
    session: MeteredSession,
    units: float,
    drawn: float,
    in_operation: bool,
    rules: MeteredAssetConfig,
) -> tuple[float, float]:
    """Return (units the session pays on the fallback asset, units covered)."""
    key = f"{session.finish_key}:fallback"
    own = session.billing == "subscription"
    if session.operation_key and (in_operation or not own):
        charge = await operations.reserve_charge(
            session.tenant_id,
            session.user_id,
            session.operation_key,
            key,
            units,
            kind="session",
            max_parts=rules.max_session_parts,
            # Its own overflow: open draws of the operation will be settled.
            count_open_claims=own,
        )
        if charge is not None:
            return charge.units, min(units, charge.covered)
    return round(max(0.0, units - drawn), _UNITS), drawn


async def _charge_fallback(session: MeteredSession, pay_units: float) -> None:
    """Charge the units the asset does not cover on the fallback asset."""
    session.fallback_units = pay_units
    session.fallback_amount = 0.0
    session.fallback_unpaid = 0.0
    fallback = session.fallback
    if pay_units <= 0:
        return
    if fallback is None:
        logger.warning(
            "session.uncovered tenant=%s user=%s session=%s units=%g (no fallback)",
            session.tenant_id,
            session.user_id,
            session.uid,
            pay_units,
        )
        return
    amount = round(pay_units * float(fallback.unit_price), _AMOUNT)
    if amount <= 0:
        return
    paid = await _record(
        session,
        asset=fallback.asset,
        amount=amount,
        key=f"{session.finish_key}:fallback",
        billing=(
            "subscription_overflow" if session.billing == "subscription" else "fallback"
        ),
        units=pay_units,
        borrow=await Configuration.is_postpaid(session.tenant_id),
    )
    if paid is not None:
        session.fallback_amount = paid
        return
    # Refused (no coins, no credit): surely not recorded.
    session.fallback_unpaid = amount
    if session.operation_key:
        await operations.release_charge(
            session.tenant_id,
            session.user_id,
            session.operation_key,
            f"{session.finish_key}:fallback",
        )
    logger.warning(
        "session.fallback_unpaid tenant=%s user=%s session=%s asset=%s units=%g "
        "amount=%g",
        session.tenant_id,
        session.user_id,
        session.uid,
        fallback.asset,
        pay_units,
        amount,
    )


async def settle(session: MeteredSession) -> MeteredSession:
    """
    Charge a finished session. Safe to repeat until it is ``finished``.

    Every step is kept under the session's finish key: a repeated settle
    records nothing twice.
    """
    if session.status != "settling":
        return session
    rules = await asset_rules(session.tenant_id, session.asset)
    units = round(float(session.finish_units or 0.0), _UNITS)
    drawn, in_operation = 0.0, False
    if session.billing == "subscription" and units > 0:
        if session.asset_units_drawn is None:
            drawn, in_operation = await _draw_part(session, units, rules)
            session.asset_units_drawn = drawn
            session.in_operation = in_operation
            await session.save()
        else:
            drawn, in_operation = session.asset_units_drawn, bool(session.in_operation)
    pay_units, covered = 0.0, drawn
    if units > 0:
        pay_units, covered = await _fallback_share(
            session, units, drawn, in_operation, rules
        )
    await _charge_fallback(session, pay_units)
    session.asset_units_drawn = drawn
    session.covered_units = covered
    session.status = "finished"
    session.settled_at = _now()
    session.reserved_units = 0.0
    session.hold_until = None
    session.due_at = None
    await session.save()
    logger.info(
        "session.settled tenant=%s user=%s session=%s asset=%s billing=%s units=%g "
        "asset_units_drawn=%g covered_units=%g fallback_units=%g fallback_amount=%g "
        "fallback_unpaid=%g operation=%s by=%s",
        session.tenant_id,
        session.user_id,
        session.uid,
        session.asset,
        session.billing,
        units,
        drawn,
        covered,
        session.fallback_units or 0.0,
        session.fallback_amount or 0.0,
        session.fallback_unpaid or 0.0,
        session.operation_key or "-",
        session.finished_by,
    )
    return session


async def finish(
    session: MeteredSession,
    units_used: float,
    idempotency_key: str,
    meta_data: dict | None = None,
) -> MeteredSession:
    """
    End the session and charge it; return it settled, or still ``settling``.

    The first finish wins: a repeated one (same or another key) gets the
    outcome of the first. A settle that fails leaves the session ``settling``
    for the reconciler; nothing is lost and nothing is charged twice.
    """
    now = _now()
    changes: dict[str, Any] = {
        "status": "settling",
        "finish_key": idempotency_key,
        "finish_units": round(float(units_used), _UNITS),
        "finished_by": "client",
        "units_used": round(float(units_used), _UNITS),
        "due_at": now + SETTLE_AFTER,
        "hold_until": now + timedelta(seconds=HOLD_SECONDS),
    }
    if session.reserved_units:
        # Until it is settled, what it used is not in the units available.
        changes["reserved_units"] = min(session.reserved_units, changes["finish_units"])
    if meta_data:
        changes["meta_data"] = {**(session.meta_data or {}), **meta_data}
    won = await _sessions().update_one(
        {"uid": session.uid, "status": "open"}, {"$set": changes}
    )
    session = await MeteredSession.find_one({"uid": session.uid})
    if won.matched_count:
        await _release_slot(session)
    elif session.finish_key != idempotency_key:
        logger.warning(
            "session.finish_repeated tenant=%s user=%s session=%s status=%s by=%s",
            session.tenant_id,
            session.user_id,
            session.uid,
            session.status,
            session.finished_by,
        )
    try:
        return await settle(session)
    except Exception as error:
        logger.warning(
            "session.settle_failed tenant=%s user=%s session=%s error=%s",
            session.tenant_id,
            session.user_id,
            session.uid,
            type(error).__name__,
            exc_info=True,
        )
        return await MeteredSession.find_one({"uid": session.uid})


async def init_indexes() -> None:
    """Expire dead slots and old operation records."""
    await _slots().create_index("lease_until", expireAfterSeconds=0)
    await operations.init_indexes()
