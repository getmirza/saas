"""
One-time repair of refunds that gave nothing back (Trello card 58, PR #11).

Before saas 0.1.20 a cancel added the amount only to a bundle still present
in the entry's leftover. An emptied entry (a credit charge, or a pack drained
below the amount) got nothing back, but the reversal was saved.

This finds every such reversal and, per entry, what is missing. Dry run by
default: it prints one JSON line per entry and a summary, and writes nothing.

    python -m apps.usage.repair_refunds --days 45
    python -m apps.usage.repair_refunds --days 45 --apply --invoices-paused

The repair follows the same rules as the cancel route
(``apps.usage.refunds``), one ``kind`` per item:
- ``clear_debt``: an unpaid credit charge or an emptied pack gets its coins
  back (a new usage of amount 0 holds the corrected leftover; append-only). The
  part of a credit charge the user already paid goes to the wallet.
- ``wallet``: the charge is paid. A gifted pack gives the coins back.
- ``active_pack``: the refund went to a pack that had expired. An active pack
  of the same billing owner (team or personal), expiring soonest, gets the
  coins (a usage of amount 0). With none the original pack is repaired as
  before, with ``warning: no_active_pack``.
- A charge on an issued invoice is NOT repaired: it is listed as
  ``owner_decision`` / ``invoiced`` with the invoice id, for a manual credit.
The wallet pack uses the SAME key as the live cancel
(``refund-paid:cancel:<charge>:<entry>``), so a refund the live cancel already
made is recognised and never made twice; a smaller earlier wallet is topped up.
A dry run writes nothing: no database write and no Redis write (leftovers are
read from the database, never through the cache). Items left unfinished by an
earlier run are found whatever their date (``--days`` only limits where NEW
items are looked for); a dry run lists them and the exit code is non-zero.
Amounts are derived at the moment of each step, so a payment or a pack expiry
while an item is half done changes them correctly: the correction restores what
fits on the entry NOW, the wallet gets the rest, and coins never land on a pack
that can no longer be drawn from.

Each item has a persisted marker (``RefundRepairItem``, unique key
``refund-repair:<reversal>:<entry>``) with a state:
``planned`` -> ``closed`` (credit entry closed) -> ``corrected`` (correction
usage saved; then the wallet is granted) -> ``done``; or ``unverified``.
Once the marker exists
EVERY decision comes from it, never from paid_at, leftovers or debt, which
later payments change. ``run()`` sends every unfinished item to the right step
again: each step is safe to repeat, an unverified item repeats them (closing
the credit entry again, picking another pack if the first one expired: 3 tries,
then the original pack) and is verified again. Verification checks where the
product reads: the credit entry is closed, the wallet is complete, the coins
sit on a pack that can be drawn from, and cache and database agree. The exit
code is non-zero while any item is unverified or unfinished. A correction usage
has the key ``refund-repair:<reversal>:<entry>`` (``:r1``, ``:r2`` for another
pack, ``:fb`` for the original pack); the wallet key is the live cancel's.
A ``clear_debt`` also needs the reversal to be the latest usage on the entry
(otherwise a later usage already built on its leftover; repairing would rewrite
history).

``--invoices-paused`` is an operational gate: the operator states that the
invoice scheduler is off and drained; the script cannot verify it, and
``run(apply=True)`` refuses unless ``invoices_paused=True`` is passed. Besides
the pause, each item holds the user, entry and workspace locks that invoice runs
also take, so an invoice run for that scope waits while an item is written. That
guarantee has one limit: the lock is a 15 s lease with no renewal or fencing
(known weakness, Trello card 61).

Run it only on saas 0.1.20 or later (invoice runs hold the same scope lock) and
with the invoice scheduler paused and drained (INVOICE_SCHEDULER_ENABLED=false,
restart, no run in progress): ``--invoices-paused`` states that this was done.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import json
import sys
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

from apps.billing.models import PaymentRecord
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle

from . import usage_lock
from .models import RefundRepairItem, Usage
from .refunds import (
    _wallet_group,
    add_to_pack,
    allows_trial,
    billing_owner,
    clear_cache_for,
    close_credit_entry,
    find_active_pack,
    give_back,
    grant_wallet_coins,
    is_expired,
    pack_is_active,
)
from .schemas import UsageConsumption

REPAIR = "repair"
RESUME = "resume"
OWNER = "owner_decision"  # marker kind: an item deliberately not repaired
OK = "ok"
PLANNED = "planned"
CLOSED = "closed"
CORRECTED = "corrected"
DONE = "done"
UNVERIFIED = "unverified"
CLEAR_DEBT = "clear_debt"
WALLET = "wallet"
ACTIVE_PACK = "active_pack"


PRE_FLIGHT = """\
============================ APPLY MODE: PRE-FLIGHT ============================
This run WRITES: wallet packs, correction usages, closed credit entries.
The operator confirms, by passing --invoices-paused, that ALL of these are true
(the script cannot check them):
  1. saas 0.1.20 or later is deployed (invoice runs take the same scope lock).
  2. INVOICE_SCHEDULER_ENABLED=false, saas restarted, no invoice run in progress.
  3. The dry run was read and the owner approved its totals.
Limit: the per-scope usage lock is a 15 s lease without renewal (known weakness,
Trello card 61); a very slow step could overlap an invoice run, hence the pause.
Exit codes: exit 1 = work pending (a dry run lists repairs to do) or items
unfinished or unresolved: run again and read the rows; exit 3 = the automatic
repair is finished but coins are STILL OWED for items listed as owner_decision
(invoiced, gift-settled, unknown), the owner must decide.
Exit 0 means nothing is owed.
================================================================================
"""


def repair_key(reversal: Usage, entry_id: str) -> str:
    return f"refund-repair:{reversal.uid}:{entry_id}"


def _quota(bundles: list[Bundle], asset: str) -> Decimal:
    return sum((b.quota for b in bundles if b.asset == asset), Decimal(0))


async def _usages_on(entry_id: str) -> list[Usage]:
    return (
        await Usage
        .find({"consumptions.enrollment_id": entry_id, "is_deleted": False})
        .sort([("created_at", DESCENDING), ("seq", DESCENDING)])
        .to_list()
    )


def _leftover_in(usage: Usage, entry_id: str) -> list[Bundle]:
    for consumption in usage.consumptions:
        if consumption.enrollment_id == entry_id:
            return consumption.leftover_bundles
    return []


async def _leftover_db(enrollment: Enrollment) -> list[Bundle]:
    """
    The entry's leftover from the database, never through Redis.

    ``Enrollment.get_leftover_bundles`` fills the cache on a miss; a dry run
    must write nothing, and the repair must decide from the source of truth.
    """
    latest = await Usage.get_latest_leftovers([enrollment.uid])
    return latest[enrollment.uid][1] if enrollment.uid in latest else enrollment.bundles


def wallet_key(reversal: Usage, entry_id: str) -> str:
    """The wallet key of the live cancel for this charge and entry (shared)."""
    charge = (reversal.idempotency_key or "")[len("cancel:") :]
    return f"refund-paid:cancel:{charge}:{entry_id}"


def _is_ours(usage: Usage | None) -> bool:
    """A correction written by this repair: its key AND its marker fields."""
    return usage is not None and usage.actor_id == "refund-repair"


async def _find_usage(tenant_id: str, key: str) -> Usage | None:
    return await Usage.find_one({"tenant_id": tenant_id, "idempotency_key": key})


async def _done(
    kind: str, reversal: Usage, entry_id: str, wallet_coins: Decimal = Decimal(0)
) -> bool:
    """Whether this item's last write already exists."""
    if kind == WALLET:
        packs = await _wallet_group(reversal.tenant_id, wallet_key(reversal, entry_id))
        have = sum((p.bundles[0].quota for p in packs), Decimal(0))
        return have >= wallet_coins
    found = await _find_usage(reversal.tenant_id, repair_key(reversal, entry_id))
    return _is_ours(found)


async def _assess_expired(
    reversal: Usage,
    consumption: UsageConsumption,
    entry: Enrollment,
    row: dict,
    *,
    redirect: bool = True,
) -> dict | None:
    """
    Rule 3: a refund that went to a pack already expired goes to the user's
    active pack instead. Not for refunds the fixed cancel made without one.

    Returns the item's row when the rule decides it, else ``None`` (and sets
    ``warning`` on the row when there was no active pack).
    """
    if not is_expired(entry, reversal.created_at):
        return None
    if entry.uid in ((reversal.meta_data or {}).get("refund_no_active_pack") or []):
        return None
    target = (
        await find_active_pack(
            tenant_id=reversal.tenant_id,
            owner_user_id=entry.user_id,
            owner_workspace_id=entry.workspace_id,
            asset=reversal.asset,
            variant=reversal.variant,
            exclude={entry.uid},
            allow_trial=allows_trial(reversal.asset, reversal.meta_data),
        )
        if redirect
        else None
    )
    if target is None:
        row["warning"] = "no_active_pack"
        return None
    amount = -consumption.amount
    if await _done(ACTIVE_PACK, reversal, entry.uid):
        return {**row, "action": OK, "why": "already_repaired"}
    corrected = add_to_pack(await _leftover_db(target), target, reversal.asset, amount)
    return {
        **row,
        "action": REPAIR,
        "kind": ACTIVE_PACK,
        "target": target.uid,
        "missing": str(amount),
        "gives_back": str(amount),
        "leftover_after_repair": str(_quota(corrected, reversal.asset)),
    }


def _owner_reason(settled_by: str | None) -> str:
    """Why the part settled this way is for the owner (a row's ``why`` suffix)."""
    if settled_by and "gift" in settled_by:
        return "gift_settled"
    if settled_by == "unknown":
        return "settled_unknown"
    return "zero_debt_settled"


async def _settled_by(entry: Enrollment, asset: str) -> str:
    """
    How a credit entry was paid, inferred from the owner's records of ``asset``.

    ``payment``: a payment record with settled debt exists (money). ``gift``: a
    gift pack settled debt after the entry was created (free coins, not money)
    and no payment is recorded. ``payment+gift``: both exist, so the money part
    cannot be told apart. ``zero_debt``: nothing was recorded as paid on the
    entry. ``unknown``: debt was settled but there is no gift and no payment
    record to show by what (for example a deleted gift pack). Only ``payment``
    is treated as money. It is per owner, not per entry: the entries carry no
    source of their settlement.
    """
    settled = Decimal(str((entry.meta_data or {}).get("settled_debt", "0")))
    if settled <= 0:
        return "zero_debt"
    owner_user, owner_ws = billing_owner(entry.user_id, entry.workspace_id)
    scope: dict = {"tenant_id": entry.tenant_id, "is_deleted": False}
    if owner_ws:
        scope["workspace_id"] = owner_ws
    else:
        # Personal evidence only: a team's gift or payment (the same user may
        # belong to several teams) says nothing about a personal debt.
        scope |= {
            "user_id": owner_user,
            "workspace_id": {"$in": [None, "", owner_user]},
        }
    since = {"$gte": entry.created_at}
    gifts = await Enrollment.find({
        **scope,
        "acquisition_type": AcquisitionType.gifted,
        "meta_data.gift_settlement": True,
        "meta_data.settlement_asset": asset,
        "created_at": since,
    }).to_list()
    gift = any(
        Decimal(str((g.meta_data or {}).get("settled_debt", "0"))) > 0 for g in gifts
    )
    payments = await PaymentRecord.find({
        **scope,
        "asset": asset,
        "created_at": since,
    }).to_list()
    paid = any(p.settled_debt > 0 for p in payments)
    if gift and paid:
        return "payment+gift"
    if gift:
        return "gift"
    return "payment" if paid else "unknown"


def _decide_kind(
    row: dict, entry: Enrollment, asset: str, after: list[Bundle], missing: Decimal
) -> str:
    """The plan for a refund missing on a PACK: its coins go back on top of it."""
    corrected, unreturned = give_back(after, entry, asset, missing)
    row |= {
        "gives_back": str(missing - unreturned),
        "restored": str(missing - unreturned),
        "leftover_after_repair": str(_quota(corrected, asset)),
        "_corrected": _bundles_json(corrected),
        "action": REPAIR,
        "kind": CLEAR_DEBT,
    }
    return CLEAR_DEBT


def _base_row(reversal: Usage, consumption: UsageConsumption) -> dict:
    return {
        "reversal": reversal.uid,
        "charge": (reversal.idempotency_key or "")[len("cancel:") :],
        "entry": consumption.enrollment_id,
        "workspace": bool(reversal.workspace_id),
        "asset": reversal.asset,
        "refunded": str(-consumption.amount),
        "_user": reversal.user_id,
        "_tenant": reversal.tenant_id,
    }


async def _marker(reversal: Usage, entry_id: str) -> RefundRepairItem | None:
    return await RefundRepairItem.find_one({
        "tenant_id": reversal.tenant_id,
        "key": repair_key(reversal, entry_id),
    })


def _plan_row(item: RefundRepairItem) -> dict:
    """The row a marker stands for (its plan, state and kind)."""
    return {
        **{
            k: v
            for k, v in item.plan.items()
            if not k.startswith("_") and k != "run_id"
        },
        "kind": item.kind,
        "state": item.state,
    }


async def assess(
    reversal: Usage, consumption: UsageConsumption, *, redirect: bool = True
) -> dict:
    """
    What to do with one refund item.

    Once the item has a marker, ONLY the marker decides (done: nothing; any
    other state: resume). Without a marker the refund is judged from the
    reversal and the entry, as before.
    """
    item = await _marker(reversal, consumption.enrollment_id)
    if item is None:
        return await _assess_new(reversal, consumption, redirect=redirect)
    row = {**_base_row(reversal, consumption), **_plan_row(item)}
    if item.kind == OWNER:
        if item.plan.get("owed_open"):
            return {**row, "action": "owner_decision", "why": item.plan["why"]}
        return {**row, "action": OK, "why": "resolved"}
    if item.state == DONE:
        return {**row, "action": OK, "why": "already_repaired"}
    return {**row, "action": RESUME}


async def _assess_credit(
    row: dict,
    entry: Enrollment,
    reversal: Usage,
    after: list[Bundle],
    missing: Decimal,
    *,
    check_done: bool,
) -> dict:
    """
    The plan for a refund missing on a credit entry, split the way the live
    cancel splits it.

    * The UNPAID part clears the debt (``clear_debt``), always, unless the
      entry is on an issued invoice: then it is left for a manual credit.
    * The SETTLED part (what the user paid) goes to the wallet only when money
      paid it; a gift, no record at all or a mix of both is an owner decision.
    The row reports ``debt_cleared``, ``wallet_auto``, ``wallet_owner_decision``
    and ``manual_credit``.
    """
    asset = reversal.asset
    corrected, settled_part = give_back(after, entry, asset, missing)
    unpaid = missing - settled_part
    invoiced = bool(entry.invoice_id) and not entry.paid_at
    by = None
    if settled_part > 0:
        by = await _settled_by(entry, asset)
        row["settled_by"] = by
    wallet_auto = settled_part if by == "payment" else Decimal(0)
    owner_part = settled_part - wallet_auto
    cleared = Decimal(0) if invoiced else unpaid
    manual = unpaid if invoiced else Decimal(0)
    row |= {
        "debt_cleared": str(cleared),
        "restored": str(cleared),
        "wallet_auto": str(wallet_auto),
    }
    if owner_part > 0:
        row |= {
            "wallet_owner_decision": str(owner_part),
            "owner_reason": _owner_reason(by),
        }
    if manual > 0:
        row |= {"manual_credit": str(manual), "invoice_id": entry.invoice_id}
    if cleared <= 0 and wallet_auto <= 0:
        why = "invoiced" if manual > 0 else _owner_reason(by)
        return {**row, "action": "owner_decision", "why": why}
    kind = CLEAR_DEBT if cleared > 0 else WALLET
    if cleared > 0:
        row |= {
            "gives_back": str(cleared),
            "leftover_after_repair": str(_quota(corrected, asset)),
            "_corrected": _bundles_json(corrected),
        }
    if wallet_auto > 0:
        row["wallet_coins"] = str(wallet_auto)
    if entry.paid_at and entry.invoice_id:
        row["note"] = "paid, invoiced: invoice untouched"
    elif manual > 0:
        row["note"] = "invoiced: the unpaid part is left for a manual credit"
    row |= {"action": REPAIR, "kind": kind}
    if check_done and await _done(kind, reversal, entry.uid, wallet_auto):
        return {**row, "action": OK, "why": "already_repaired"}
    return row


async def _assess_new(
    reversal: Usage,
    consumption: UsageConsumption,
    *,
    redirect: bool = True,
    check_done: bool = True,
) -> dict:
    """What this reversal failed to give back to one entry, and what to do."""
    entry_id = consumption.enrollment_id
    row: dict = _base_row(reversal, consumption)
    entry = await Enrollment.find_one({"uid": entry_id})
    if entry is None:
        return {**row, "action": "owner_decision", "why": "entry_missing"}
    row["entry_type"] = str(entry.acquisition_type)

    moved = await _assess_expired(reversal, consumption, entry, row, redirect=redirect)
    if moved is not None:
        return moved

    usages = await _usages_on(entry_id)
    # This item's own correction (``:r1``, ``:fb`` too) is not a "later usage":
    # it must not stop the item from being finished.
    own = repair_key(reversal, entry_id)
    order = [u.uid for u in usages if not (u.idempotency_key or "").startswith(own)]
    if reversal.uid not in order:
        return {**row, "action": "owner_decision", "why": "reversal_not_found"}
    before = next(
        (
            _leftover_in(u, entry_id)
            for u in usages
            if u.created_at < reversal.created_at
            and u.uid != reversal.uid
            and not (u.idempotency_key or "").startswith("refund-repair:")
        ),
        entry.bundles,
    )
    after = consumption.leftover_bundles
    given = _quota(after, reversal.asset) - _quota(before, reversal.asset)
    missing = -consumption.amount - given
    row["missing"] = str(missing)
    if missing < 0:
        # The old cancel added the amount to every bundle of the asset, so an
        # entry with two such bundles got back more than it gave.
        return {**row, "action": "owner_decision", "why": "over_credited"}
    if missing == 0:
        return {**row, "action": OK}

    credit = entry.acquisition_type == AcquisitionType.borrowed
    if credit:
        decided = await _assess_credit(
            row, entry, reversal, after, missing, check_done=check_done
        )
        if decided["action"] != REPAIR or decided["kind"] != CLEAR_DEBT:
            return decided
        # A credit entry is per usage; a later usage on it would have built on
        # the reversal's leftover. (A pack is corrected on top of its balance.)
        if order[0] != reversal.uid:
            return {**decided, "action": "owner_decision", "why": "reversal_not_latest"}
        return decided
    kind = _decide_kind(row, entry, reversal.asset, after, missing)
    if check_done and await _done(
        kind, reversal, entry_id, Decimal(row.get("wallet_coins", "0"))
    ):
        return {**row, "action": OK, "why": "already_repaired"}
    return row


def _bundles_json(bundles: list[Bundle]) -> list[dict]:
    return [
        {"asset": b.asset, "quota": str(b.quota), "order": b.order, "unit": b.unit}
        for b in bundles
    ]


def _bundles_from(rows: list[dict]) -> list[Bundle]:
    return [Bundle.model_validate(r) for r in rows]


def _scope_keys(reversal: Usage, entry_id: str) -> set[str]:
    keys = {
        f"{reversal.tenant_id}:user:{reversal.user_id}",
        f"{reversal.tenant_id}:enrollment:{entry_id}",
    }
    if reversal.workspace_id:
        keys.add(f"{reversal.tenant_id}:workspace:{reversal.workspace_id}")
    return keys


async def _apply(reversal: Usage, entry_id: str, run_id: str) -> dict:
    """Do (or resume) one item under the usage locks; see ``_drive``."""
    # The user's active packs are locked too: rule 3 may credit one of them.
    keys = _scope_keys(reversal, entry_id) | await usage_lock.keys_for(
        reversal.tenant_id, reversal.user_id, reversal.workspace_id, reversal.asset
    )
    async with usage_lock.hold(keys):
        fresh = await Usage.find_one({"uid": reversal.uid})
        consumption = next(c for c in fresh.consumptions if c.enrollment_id == entry_id)
        item = await _marker(fresh, entry_id)
        if item is None:
            # The chosen pack is checked again right before anything is
            # written; a pack that expired meanwhile is replaced (3 tries),
            # then the original pack is repaired.
            for redirect in (True, True, True, False):
                row = await _assess_new(fresh, consumption, redirect=redirect)
                if row.get("kind") != ACTIVE_PACK or await pack_is_active(
                    fresh.tenant_id, row["target"]
                ):
                    break
            if row["action"] != REPAIR:
                return {**row, "applied": False}
            item = await _create_marker(fresh, entry_id, row, run_id)
        elif item.state == DONE:
            row = await assess(fresh, consumption)
            return {**row, "applied": False}
        return await _drive(item, fresh, consumption, run_id)


async def _remember_owner_decision(
    reversal: Usage, consumption: UsageConsumption, row: dict, run_id: str
) -> None:
    """
    Keep a deliberately skipped item in the database (state done, kind
    ``owner_decision``), so the obligation is reported whatever the date window
    until the owner resolves it. Writes only this marker.
    """
    entry_id = consumption.enrollment_id
    key = repair_key(reversal, entry_id)
    plan = {k: v for k, v in row.items() if k not in _base_row_keys() and k != "action"}
    plan |= {"usage_key": key, "run_id": run_id, "owed_open": True}
    item = RefundRepairItem(
        tenant_id=reversal.tenant_id,
        user_id=reversal.user_id,
        workspace_id=reversal.workspace_id,
        key=key,
        reversal=reversal.uid,
        entry=entry_id,
        kind=OWNER,
        state=DONE,
        plan=plan,
    )
    with contextlib.suppress(DuplicateKeyError):
        await item.save()


async def _create_marker(
    reversal: Usage, entry_id: str, row: dict, run_id: str
) -> RefundRepairItem:
    key = repair_key(reversal, entry_id)
    plan = {
        k: v
        for k, v in row.items()
        if k not in _base_row_keys() and k not in {"action", "kind"}
    }
    plan |= {
        "usage_key": key,
        "attempt": 0,
        "run_id": run_id,
        # Credited to the original pack because no active pack existed: its
        # availability is not checked (that was the rule's explicit fallback).
        "fallback": row.get("warning") == "no_active_pack",
        "owed_open": bool(_owed(row)),
    }
    item = RefundRepairItem(
        tenant_id=reversal.tenant_id,
        user_id=reversal.user_id,
        workspace_id=reversal.workspace_id,
        key=key,
        reversal=reversal.uid,
        entry=entry_id,
        kind=row["kind"],
        state=PLANNED,
        plan=plan,
    )
    try:
        return await item.save()
    except DuplicateKeyError:
        existing = await _marker(reversal, entry_id)
        if existing is None:
            raise
        return existing


def _base_row_keys() -> set[str]:
    return {
        "reversal",
        "charge",
        "entry",
        "user_prefix",
        "workspace",
        "asset",
        "refunded",
        "entry_type",
    }


async def _move(item: RefundRepairItem, state: str) -> None:
    item.state = state
    await item.save()


async def _drive(
    item: RefundRepairItem, fresh: Usage, consumption: UsageConsumption, run_id: str
) -> dict:
    """
    Run every remaining step of one item; each step is safe to repeat.

    planned -> close the credit entry -> closed -> correction -> corrected ->
    wallet -> verify -> done | unverified. Amounts are derived from the state
    at the moment of each step (a payment or an expiry in a crash gap changes
    them); the wallet comes after the correction because the correction decides
    how much of the refund is left for it. An unverified item repeats all the
    idempotent steps and is verified again.
    """
    entry = await Enrollment.find_one({"uid": item.entry})
    if item.state in {PLANNED, UNVERIFIED}:
        # Closed BEFORE the correction is saved: a crash in between leaves a
        # closed entry (harmless), never restored credit that can be spent.
        await close_credit_entry(entry)
        if item.state == PLANNED:
            await _move(item, CLOSED)
    wrote = False
    try:
        if item.state in {CLOSED, UNVERIFIED}:
            if item.kind in {CLEAR_DEBT, ACTIVE_PACK}:
                wrote = await _correct(item, fresh, consumption, entry)
            await _move(item, CORRECTED)
        # The live cancel's protocol: clear before the write (in ``_correct``)
        # and again after it, every time, so a replay also clears a stale or
        # poisoned entry. Only clears, never writes a value.
        ids = [x for x in (item.plan.get("holder"), item.entry) if x]
        await _require_cleared(ids)
    except RepairCacheError:
        item.plan = {**item.plan, "cache": "unavailable"}
        await _move(item, UNVERIFIED)
        return {
            **_base_row(fresh, consumption),
            **_plan_row(item),
            "action": REPAIR,
            "applied": True,
            "verified": False,
        }
    await _grant_wallet(item, fresh, entry)
    item.plan = {k: v for k, v in item.plan.items() if k != "cache"}
    verified = await _verify(item, fresh, wrote=wrote)
    await _move(item, DONE if verified else UNVERIFIED)
    return {
        **_base_row(fresh, consumption),
        **_plan_row(item),
        "action": REPAIR,
        "applied": True,
        "verified": verified,
    }


async def _given_back(item: RefundRepairItem, fresh: Usage) -> Decimal:
    """What the correction usage of this item restored (0 if it wrote none)."""
    found = await _find_usage(fresh.tenant_id, item.plan["usage_key"])
    if not _is_ours(found) or item.kind != CLEAR_DEBT:
        return Decimal(0)
    return Decimal(str((found.meta_data or {}).get("gives_back", "0")))


async def _grant_wallet(
    item: RefundRepairItem, fresh: Usage, entry: Enrollment
) -> None:
    """
    The paid part of the refund goes to the wallet: whatever the correction did
    not restore on the entry, measured now (never from the plan) and only if
    money paid it. A part settled by a gift (or with no record of how) is left
    for the owner and reported as ``wallet_owner_decision``.
    """
    if entry.acquisition_type != AcquisitionType.borrowed:
        return
    plan = dict(item.plan)
    missing = Decimal(plan["missing"])
    if item.kind == WALLET:
        due = Decimal(plan["wallet_coins"])
    elif item.kind == CLEAR_DEBT:
        due = missing - await _given_back(item, fresh)
    else:
        due = Decimal(0)
    if due > 0 and item.kind == CLEAR_DEBT:
        by = await _settled_by(entry, fresh.asset)
        plan["settled_by"] = by
        if by != "payment":
            plan |= {
                "wallet_owner_decision": str(due),
                "owner_reason": _owner_reason(by),
                "owed_open": plan.get("resolved") is None,
            }
            due = Decimal(0)
    plan["wallet_due"] = str(due)
    item.plan = plan
    if due > 0:
        await grant_wallet_coins(
            tenant_id=fresh.tenant_id,
            user_id=fresh.user_id,
            workspace_id=fresh.workspace_id,
            asset=fresh.asset,
            amount=due,
            variant=entry.variant,
            key=wallet_key(fresh, item.entry),
            meta_data={"charge": fresh.uid, "entry": item.entry},
        )


async def _taken_from(tenant_id: str, pack_id: str, *, except_key: str) -> Decimal:
    """
    Coins other items already moved off this dead pack, from every item's move
    ledger (``plan["moves"]``, append-only: a later hop never erases an earlier
    one, so the accounting of the first source survives any number of hops).
    """
    others = await RefundRepairItem.find({
        "tenant_id": tenant_id,
        "plan.moves.from": pack_id,
    }).to_list()
    return sum(
        (
            Decimal(move["amount"])
            for item in others
            if item.key != except_key
            for move in item.plan.get("moves", [])
            if move["from"] == pack_id
        ),
        Decimal(0),
    )


async def _reselect(
    item: RefundRepairItem, fresh: Usage, consumption: UsageConsumption
) -> None:
    """
    The pack holding the coins is gone: put them on another (3 tries), else leave
    them with the explicit fallback.

    If the correction is already written, the coins are on the dead pack and
    the user may have spent some: only what is still unspent there (at most
    what the correction put) is moved, never more. A new pack is picked for a
    full amount only while no correction exists yet.
    """
    plan = item.plan
    written = _is_ours(await _find_usage(fresh.tenant_id, plan["usage_key"]))
    if written:
        holder = await Enrollment.find_one({"uid": plan.get("holder") or item.entry})
        # The dead pack's balance is shared by every item that credited it, and
        # a move writes nothing to it: coins other items already took are not
        # there to take again.
        taken = await _taken_from(fresh.tenant_id, holder.uid, except_key=item.key)
        remaining = _quota(await _leftover_db(holder), fresh.asset) - taken
        move = min(Decimal(plan.get("credited", "0")), remaining)
        plan["credit_amount"] = str(max(move, Decimal(0)))
    else:
        plan.pop("credit_amount", None)
    plan["attempt"] = plan.get("attempt", 0) + 1
    target = None
    if plan["attempt"] < 3 and plan.get("credit_amount", "1") != "0":
        entry = await Enrollment.find_one({"uid": item.entry})
        target = await find_active_pack(
            tenant_id=fresh.tenant_id,
            owner_user_id=entry.user_id,
            owner_workspace_id=entry.workspace_id,
            asset=fresh.asset,
            variant=fresh.variant,
            exclude={item.entry, plan.get("holder") or item.entry},
            allow_trial=allows_trial(fresh.asset, fresh.meta_data),
        )
    if written and plan.get("credit_amount") == "0":
        # Everything the correction put there was spent: nothing is left to move.
        plan |= {"nothing_to_write": True, "holder_settled": True}
    elif target is not None:
        if item.kind != ACTIVE_PACK:
            # The source pack expired after planning: its coins move.
            plan["missing"] = plan["gives_back"]
            item.kind = ACTIVE_PACK
        plan["target"] = target.uid
        plan["usage_key"] = f"{item.key}:r{plan['attempt']}"
        if written:
            # Recorded in the ledger only now that a pack takes the coins.
            plan["moves"] = [
                *plan.get("moves", []),
                {"from": holder.uid, "amount": plan["credit_amount"]},
            ]
    elif written:
        # No pack to move the unspent rest to: it stays where it is (warned).
        plan |= {
            "warning": "no_active_pack",
            "fallback": True,
            "nothing_to_write": True,
            "holder_settled": True,
        }
    else:
        # The original pack, as for a refund with no active pack.
        sub = await _assess_new(fresh, consumption, redirect=False, check_done=False)
        plan |= {"warning": "no_active_pack", "fallback": True}
        if sub["action"] == REPAIR:
            item.kind = sub["kind"]
            plan |= {k: v for k, v in sub.items() if k in {"missing", "gives_back"}} | {
                "leftover_after_repair": sub.get("leftover_after_repair"),
                "_corrected": sub.get("_corrected"),
                "usage_key": f"{item.key}:fb",
            }
        elif sub["action"] == OK:
            plan["nothing_to_write"] = True
            plan["already_restored"] = plan["missing"]
        else:
            plan["unresolved"] = sub.get("why", "owner_decision")
    item.plan = dict(plan)
    await item.save()


async def _pack_gone(item: RefundRepairItem, fresh: Usage, entry: Enrollment) -> bool:
    """Whether the pack the coins would land on can no longer be drawn from."""
    plan = item.plan
    if plan.get("fallback") or plan.get("holder_settled"):
        return False
    if item.kind == ACTIVE_PACK:
        return not await pack_is_active(fresh.tenant_id, plan["target"])
    if item.kind == CLEAR_DEBT and entry.acquisition_type != AcquisitionType.borrowed:
        return not await pack_is_active(fresh.tenant_id, entry.uid)
    return False


async def _correct(
    item: RefundRepairItem,
    fresh: Usage,
    consumption: UsageConsumption,
    entry: Enrollment,
) -> bool:
    """Write the correction usage once per choice; True if this call wrote it."""
    for _ in range(4):
        if not await _pack_gone(item, fresh, entry):
            break
        await _reselect(item, fresh, consumption)
    plan = item.plan
    if plan.get("nothing_to_write") or plan.get("unresolved"):
        return False
    existing = await _find_usage(fresh.tenant_id, plan["usage_key"])
    if existing is not None:
        if not _is_ours(existing):
            # A usage that is not ours holds the key: never taken for a repair.
            plan["unresolved"] = "key_taken"
            item.plan = dict(plan)
            await item.save()
        return False
    if entry.acquisition_type == AcquisitionType.borrowed:
        # A credit entry: what fits now (a payment since the plan lowers it);
        # the wallet gets the rest, see ``_grant_wallet``.
        holder = entry
        corrected, unreturned = give_back(
            consumption.leftover_bundles,
            entry,
            fresh.asset,
            Decimal(plan["missing"]),
        )
        gives_back = Decimal(plan["missing"]) - unreturned
        if gives_back <= 0:
            plan["want"] = None
            return False
    else:
        # A pack: on top of its CURRENT balance, so later usages and other
        # lost refunds on the same pack need no history rewrite.
        holder = (
            await Enrollment.find_one({"uid": plan["target"]})
            if item.kind == ACTIVE_PACK
            else entry
        )
        gives_back = Decimal(plan.get("credit_amount", plan["missing"]))
        corrected = add_to_pack(
            await _leftover_db(holder), holder, fresh.asset, gives_back
        )
    plan["want"] = str(_quota(corrected, fresh.asset))
    plan["holder"] = holder.uid
    plan["credited"] = str(gives_back)
    fix = Usage(
        tenant_id=fresh.tenant_id,
        user_id=fresh.user_id,
        workspace_id=fresh.workspace_id,
        asset=fresh.asset,
        amount=Decimal(0),
        variant=fresh.variant,
        meta_data={
            "refund_repair": plan.get("run_id"),
            "reversal": fresh.uid,
            "gives_back": str(gives_back),
            "kind": item.kind,
        },
        idempotency_key=plan["usage_key"],
        actor_type="system",
        actor_id="refund-repair",
        consumptions=[
            UsageConsumption(
                enrollment_id=holder.uid,
                amount=Decimal(0),
                leftover_bundles=corrected,
            )
        ],
    )
    item.plan = dict(plan)
    await item.save()
    await _require_cleared([holder.uid])  # before the write
    try:
        await fix.save()
    except DuplicateKeyError:
        return False
    return True


async def _verify(item: RefundRepairItem, fresh: Usage, *, wrote: bool) -> bool:
    """
    The repair is really in effect, checked where the product reads it.

    Credit entry closed; wallet complete; a correction usage exists and the
    coins sit on a pack that can be drawn from (not expired), whatever kind of
    pack it is. Right after a write the stored and cached quotas must also
    match what was planned.
    """
    plan = item.plan
    entry = await Enrollment.find_one({"uid": item.entry})
    if plan.get("unresolved"):
        return False
    if entry.acquisition_type == AcquisitionType.borrowed and entry.status == "active":
        return False
    wallet_due = Decimal(plan.get("wallet_due", "0"))
    if wallet_due > 0:
        packs = await _wallet_group(fresh.tenant_id, wallet_key(fresh, item.entry))
        if sum((p.bundles[0].quota for p in packs), Decimal(0)) < wallet_due:
            return False
    if item.kind not in {CLEAR_DEBT, ACTIVE_PACK} or plan.get("nothing_to_write"):
        return True
    if not plan.get("holder"):
        return True  # nothing needed restoring on the entry (all of it was paid)
    holder = await Enrollment.find_one({"uid": plan["holder"]})
    if (
        holder.acquisition_type != AcquisitionType.borrowed
        and not plan.get("fallback")
        and not plan.get("holder_settled")
        and not await pack_is_active(fresh.tenant_id, holder.uid)
    ):
        return False
    stored = (await Usage.get_latest_leftovers([holder.uid]))[holder.uid][1]
    seen = (await Enrollment.get_leftover_bundles_map([holder]))[holder.uid]
    if wrote and plan.get("want") is not None:
        want = Decimal(plan["want"])
        return _quota(stored, fresh.asset) == want == _quota(seen, fresh.asset)
    # A repair read again later: other usages may have used the coins since,
    # so the cache must simply agree with the database.
    return _quota(stored, fresh.asset) == _quota(seen, fresh.asset)


async def _unfinished(
    tenant_id: str | None,
) -> list[tuple[Usage | None, UsageConsumption | None, RefundRepairItem]]:
    """
    Every marker that is not done, with its reversal and consumption.

    A marker whose reversal (or consumption) no longer exists is an orphan: it
    is returned with ``None`` so it is listed, never a crash.
    """
    query: dict = {"$or": [{"state": {"$ne": DONE}}, {"plan.owed_open": True}]}
    if tenant_id:
        query["tenant_id"] = tenant_id
    found = []
    items = await RefundRepairItem.find(query).sort([("key", 1)]).to_list()
    for item in items:
        reversal = await Usage.find_one({"uid": item.reversal})
        consumption = next(
            (
                c
                for c in (reversal.consumptions if reversal else [])
                if c.enrollment_id == item.entry
            ),
            None,
        )
        found.append((reversal, consumption, item))
    return found


PSEUDONYM_LABEL = b"saas-refund-repair-v1"
ID_FIELDS = (
    "reversal",
    "charge",
    "entry",
    "target",
    "holder",
    "invoice_id",
    "wallet_entry",
    "usage_key",
    "moves",
)


def _pseudonym(prefix: str, tenant_id: str, value: str) -> str:
    """
    A short keyed hash: stable between runs (the key is a fixed label plus the
    tenant, so two dry runs match) and not the raw id. This is pseudonymisation,
    not anonymisation: anyone holding the user list can recompute it.
    """
    key = PSEUDONYM_LABEL + b"/" + tenant_id.encode()
    return f"{prefix}_" + hmac.new(key, value.encode(), hashlib.sha256).hexdigest()[:10]


def _present(row: dict, *, show_ids: bool) -> dict:
    """The row as printed: pseudonyms for user and item, raw ids only on request."""
    tenant = row.get("_tenant", "")
    out = {k: v for k, v in row.items() if not k.startswith("_")}
    if row.get("_user"):
        out["user"] = _pseudonym("u", tenant, row["_user"])
    if row.get("reversal") and row.get("entry"):
        out["item"] = _pseudonym("i", tenant, f"{row['reversal']}:{row['entry']}")
    if not show_ids:
        for field in ID_FIELDS:
            out.pop(field, None)
    return out


DELIBERATE = {
    "owner_decision:invoiced",
    "owner_decision:gift_settled",
    "owner_decision:zero_debt_settled",
    "owner_decision:settled_unknown",
    "manual_credit",
}


def _bucket_key(row: dict) -> str:
    """The summary bucket of one emitted row."""
    if row.get("applied") is True:
        return "repaired" if row.get("verified") else "repaired_unverified"
    detail = row.get("why") or (
        row.get("state") if row["action"] == RESUME else row.get("kind")
    )
    return row["action"] + (f":{detail}" if detail else "")


def _window_query(since: datetime, tenant_id: str | None) -> dict:
    """The reversals (cancel usages) of the window where NEW items are looked for."""
    query: dict = {
        "idempotency_key": {"$regex": "^cancel:"},
        "created_at": {"$gte": since},
        "is_deleted": False,
    }
    if tenant_id:
        query["tenant_id"] = tenant_id
    return query


def _owed(fields: dict) -> dict[str, Decimal]:
    """The coins a row/plan leaves for the owner, by reason (each coin once)."""
    owed: dict[str, Decimal] = {}
    if fields.get("manual_credit"):
        owed["manual_credit"] = Decimal(fields["manual_credit"])
    if fields.get("wallet_owner_decision"):
        reason = fields.get("owner_reason", "zero_debt_settled")
        key = f"owner_decision:{reason}"
        owed[key] = owed.get(key, Decimal(0)) + Decimal(fields["wallet_owner_decision"])
    return owed


async def _act(
    apply: bool, reversal: Usage, consumption: UsageConsumption, run_id: str
) -> dict:
    """Assess one item; in apply mode also repair it or remember the skip."""
    row = await assess(reversal, consumption)
    if not apply:
        return row
    if row["action"] in {REPAIR, RESUME}:
        return await _apply(reversal, consumption.enrollment_id, run_id)
    if row["action"] == "owner_decision" and (
        f"owner_decision:{row.get('why')}" in DELIBERATE
    ):
        await _remember_owner_decision(reversal, consumption, row, run_id)
    return row


def _count(totals: dict, row: dict) -> None:
    """Add one emitted row, once, to the summary buckets (coins = its refund)."""
    bucket = totals.setdefault(_bucket_key(row), {"count": 0, "coins": Decimal(0)})
    bucket["count"] += 1
    bucket["coins"] += Decimal(row.get("missing", "0"))


def _add_owed(owed: dict, row: dict) -> None:
    """Coins still owed to the owner, unless the owner already resolved them."""
    if row.get("owed_open", True) is False:
        return
    for key, coins in _owed(row).items():
        owed[key] = owed.get(key, Decimal(0)) + coins


def _orphan_row(item: RefundRepairItem) -> dict:
    """A marker whose reversal is gone: listed for the owner, never a crash."""
    return {
        "action": "owner_decision",
        "why": "orphan",
        "state": item.state,
        "kind": item.kind,
        "reversal": item.reversal,
        "entry": item.entry,
        "_user": item.user_id,
        "_tenant": item.tenant_id,
    }


async def _delivered(item: RefundRepairItem, reversal: Usage) -> Decimal:
    """
    Coins this item put back, measured in the database: its FIRST correction
    usage (a move to another pack later does not deliver more), plus its wallet
    packs, plus what an older reversal had already restored.
    """
    keys = [item.key, *(f"{item.key}:r{n}" for n in (1, 2)), f"{item.key}:fb"]
    found = [
        u for u in [await _find_usage(item.tenant_id, k) for k in keys] if _is_ours(u)
    ]
    first = min(found, key=lambda u: (u.created_at, u.seq), default=None)
    gives = Decimal(str((first.meta_data or {}).get("gives_back", "0"))) if first else 0
    packs = await _wallet_group(item.tenant_id, wallet_key(reversal, item.entry))
    wallet = sum((p.bundles[0].quota for p in packs), Decimal(0))
    return Decimal(gives) + wallet + Decimal(item.plan.get("already_restored", "0"))


async def selfcheck(tenant_id: str | None) -> dict[str, dict]:
    """
    Per user: coins restored (from the database) == coins refunded and missing
    minus coins deliberately left for the owner (``manual_credit``, owner
    decisions, resolved or not). Only finished items count. ``ok`` is false for
    any user where it does not hold.
    """
    query: dict = {"state": DONE}
    if tenant_id:
        query["tenant_id"] = tenant_id
    users: dict[str, dict[str, Decimal]] = {}
    for item in await RefundRepairItem.find(query).sort([("key", 1)]).to_list():
        reversal = await Usage.find_one({"uid": item.reversal})
        if reversal is None:
            continue
        expected = Decimal(item.plan.get("missing", "0")) - sum(
            _owed(item.plan).values(), Decimal(0)
        )
        user = _pseudonym("u", item.tenant_id, item.user_id)
        total = users.setdefault(user, {"restored": Decimal(0), "expected": Decimal(0)})
        total["restored"] += await _delivered(item, reversal)
        total["expected"] += expected
    return {
        user: {
            "restored": str(t["restored"]),
            "expected": str(t["expected"]),
            "ok": t["restored"] == t["expected"],
        }
        for user, t in users.items()
    }


async def resolve(*, tenant_id: str | None, item_ref: str, note: str) -> int:
    """
    The owner has dealt with an obligation (credited it by hand, or decided the
    gift was the compensation): mark the item resolved so it stops being
    reported. ``item_ref`` is the ``item`` pseudonym printed in the rows. Writes
    only the marker. Returns how many markers were resolved.
    """
    query: dict = {"plan.owed_open": True}
    if tenant_id:
        query["tenant_id"] = tenant_id
    resolved = 0
    for item in await RefundRepairItem.find(query).to_list():
        ref = _pseudonym("i", item.tenant_id, f"{item.reversal}:{item.entry}")
        if ref == item_ref:
            item.plan = {
                **item.plan,
                "owed_open": False,
                "resolved": {"note": note, "at": datetime.now().isoformat()},
            }
            await item.save()
            resolved += 1
    return resolved


async def _require_cleared(ids: list[str]) -> None:
    """Clear these balances from Redis (the live cancel's helper) or stop the item."""
    if not await clear_cache_for(ids):
        raise RepairCacheError


class RepairCacheError(RuntimeError):
    """Redis could not be cleared: the item stays unfinished (never hidden)."""


async def _check_before(apply: bool, tenant_id: str | None) -> dict | None:
    """The mandatory self-check before an apply: a past mistake stops the run."""
    if not apply:
        return None
    before = await selfcheck(tenant_id)
    return {"before": before, "ok": all(v["ok"] for v in before.values())}


async def _check_after(check: dict, tenant_id: str | None) -> dict:
    after = await selfcheck(tenant_id)
    return {
        **check,
        "after": after,
        "ok": check["ok"] and all(v["ok"] for v in after.values()),
    }


class InvoicesNotPausedError(RuntimeError):
    """``run(apply=True)`` was called without the operator's pause confirmation."""


async def run(
    *,
    days: int,
    tenant_id: str | None = None,
    apply: bool = False,
    invoices_paused: bool = False,
    show_ids: bool = False,
    emit: Callable[[dict], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """
    Assess (and with ``apply``, repair) reversals of the last ``days``.

    ``apply`` needs ``invoices_paused=True``: the operator's statement that the
    invoice scheduler is off and drained. The code cannot check it.

    The emitted rows and the summary are canonical: stable order and keys, no
    ids or times of this execution, so two dry runs on unchanged data (and the
    same ``now``) are identical, also without a pinned ``now`` (the window start
    is execution metadata). Users and items are pseudonyms; raw ids only with
    ``show_ids``. Execution metadata is in ``summary["run"]`` (and, in apply
    mode, in a last separate line).
    """
    if apply and not invoices_paused:
        raise InvoicesNotPausedError(
            "apply needs invoices_paused=True: pause and drain invoice runs first"
        )
    emit = emit or _print_line
    run_id = uuid.uuid4().hex
    since = (now or datetime.now()) - timedelta(days=days)
    check = await _check_before(apply, tenant_id)
    if check is not None and not check["ok"]:
        summary = {"mode": "apply", "tenant_id": tenant_id, "totals": {}}
        summary["selfcheck"] = {**check, "after": None, "refused": True}
        emit({"selfcheck": summary["selfcheck"]})
        return summary
    query = _window_query(since, tenant_id)
    summary: dict = {"mode": "apply" if apply else "dry_run", "tenant_id": tenant_id}
    totals: dict[str, dict[str, object]] = {}
    seen: set[tuple[str, str]] = set()

    owed: dict[str, Decimal] = {}

    async def handle(reversal: Usage, consumption: UsageConsumption) -> None:
        seen.add((reversal.uid, consumption.enrollment_id))
        row = await _act(apply, reversal, consumption, run_id)
        _count(totals, row)
        _add_owed(owed, row)
        emit(_present(row, show_ids=show_ids))

    found = await Usage.find(query).sort([("created_at", 1), ("uid", 1)]).to_list()
    for reversal in found:
        for consumption in reversal.consumptions:
            await handle(reversal, consumption)
    # An item started earlier and left unfinished is found whatever its date:
    # the window only limits where NEW items are looked for.
    for reversal, consumption, item in await _unfinished(tenant_id):
        if reversal is None or consumption is None:
            row = _orphan_row(item)
            _count(totals, row)
            emit(_present(row, show_ids=show_ids))
        elif (reversal.uid, consumption.enrollment_id) not in seen:
            await handle(reversal, consumption)
    summary["totals"] = {
        k: {"count": v["count"], "coins": str(v["coins"])} for k, v in totals.items()
    }
    summary["owed"] = {k: str(v) for k, v in sorted(owed.items())}
    emit({"summary": summary})
    run_info = {"run_id": run_id, "mode": summary["mode"], "since": since.isoformat()}
    summary = {**summary, "run": run_info}
    if apply:
        summary["selfcheck"] = await _check_after(check, tenant_id)
        emit({"selfcheck": summary["selfcheck"]})
        emit({"run": run_info})
    return summary


def _print_line(row: dict) -> None:
    sys.stdout.write(json.dumps(row, sort_keys=True) + "\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    # No default: cover every refund since saas 0.1.19 went live, and say so.
    parser.add_argument("--days", type=int, required=True)
    parser.add_argument("--tenant")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--invoices-paused", action="store_true")
    parser.add_argument(
        "--now",
        type=datetime.fromisoformat,
        help="pin the clock (ISO time) so a review run can be repeated exactly",
    )
    parser.add_argument(
        "--resolve",
        metavar="ITEM",
        help="mark the obligation of this item (the 'item' value of a row) resolved",
    )
    parser.add_argument("--note", help="what the owner did (needed with --resolve)")
    parser.add_argument(
        "--show-ids",
        action="store_true",
        help="print raw reversal/charge/entry/invoice ids (default: pseudonyms)",
    )
    return parser.parse_args(argv)


def _main_resolve(args: argparse.Namespace) -> int:
    if not args.note:
        sys.stderr.write("--resolve needs --note: say what was done\n")
        return 2

    async def _go() -> int:
        from fastapi_mongo_base.core.db import init_mongo_db

        from server.config import Settings

        await init_mongo_db(Settings())
        return await resolve(
            tenant_id=args.tenant, item_ref=args.resolve, note=args.note
        )

    count = asyncio.run(_go())
    sys.stdout.write(json.dumps({"resolved": count}) + "\n")
    return 0 if count else 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.resolve:
        return _main_resolve(args)
    if args.apply and not args.invoices_paused:
        sys.stderr.write(
            "--apply needs --invoices-paused: pause and drain invoice runs first\n"
        )
        return 2

    if args.apply:
        sys.stderr.write(PRE_FLIGHT)

    async def _main() -> dict:
        from fastapi_mongo_base.core.db import init_mongo_db

        from server.config import Settings

        await init_mongo_db(Settings())
        return await run(
            days=args.days,
            tenant_id=args.tenant,
            apply=args.apply,
            invoices_paused=args.invoices_paused,
            show_ids=args.show_ids,
            now=args.now,
        )

    return exit_code(asyncio.run(_main()))


def exit_code(summary: dict) -> int:
    """
    1: work is pending or unresolved: a DRY RUN that lists repairs still to do,
       or items unverified, unfinished or not repairable (look at the rows).
    3: all automatic work is done, but coins are still owed for items that were
       deliberately NOT repaired (``DELIBERATE``): the owner decides.
    4: the built-in self-check failed (restored != refunded - deliberately
       skipped, per user): stop and look.
    0: nothing is owed (so exit 0 always means there is nothing left to do).
    """
    if (summary.get("selfcheck") or {}).get("ok") is False:
        return 4
    totals = summary["totals"]
    pending = (
        "repaired_unverified" in totals
        or any(k.startswith(("resume", "repair:")) for k in totals)
        or any(k.startswith("owner_decision") and k not in DELIBERATE for k in totals)
    )
    if pending:
        return 1
    owes = any(k in DELIBERATE for k in totals) or bool(summary.get("owed"))
    return 3 if owes else 0


if __name__ == "__main__":
    sys.exit(main())
