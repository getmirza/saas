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
import json
import sys
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle

from . import usage_lock
from .models import RefundRepairItem, Usage
from .refunds import (
    _wallet_group,
    add_to_pack,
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
Re-run until the exit code is 0 (a non-zero exit means unfinished items).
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
        .sort([("created_at", DESCENDING)])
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


async def _done(
    kind: str, reversal: Usage, entry_id: str, wallet_coins: Decimal = Decimal(0)
) -> bool:
    """Whether this item's last write already exists."""
    if kind == WALLET:
        packs = await _wallet_group(reversal.tenant_id, wallet_key(reversal, entry_id))
        have = sum((p.bundles[0].quota for p in packs), Decimal(0))
        return have >= wallet_coins
    found = await Usage.find_one({
        "tenant_id": reversal.tenant_id,
        "idempotency_key": repair_key(reversal, entry_id),
    })
    return found is not None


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


def _decide_kind(
    row: dict, entry: Enrollment, asset: str, after: list[Bundle], missing: Decimal
) -> str:
    """Pick the rule for ``missing`` coins and fill the row's plan (module doc)."""
    credit = entry.acquisition_type == AcquisitionType.borrowed
    kind = CLEAR_DEBT
    if credit and entry.paid_at:
        # Rule 2: already paid, the coins go to the wallet.
        kind = WALLET
        row["wallet_coins"] = str(missing)
        if entry.invoice_id:
            # Rule 2 wins: a paid charge goes to the wallet. Its invoice stays.
            row["note"] = "paid, invoiced: invoice untouched"
    else:
        corrected, unreturned = give_back(after, entry, asset, missing)
        row |= {
            "gives_back": str(missing - unreturned),
            "leftover_after_repair": str(_quota(corrected, asset)),
            "_corrected": _bundles_json(corrected),
        }
        if unreturned > 0 and credit:
            row["wallet_coins"] = str(unreturned)  # the paid part (rule 2)
        elif unreturned > 0:
            row["not_given_back"] = {"amount": str(unreturned), "reason": "paid"}
        if credit and missing == unreturned:
            kind = WALLET
    row |= {"action": REPAIR, "kind": kind}
    return kind


def _base_row(reversal: Usage, consumption: UsageConsumption) -> dict:
    return {
        "reversal": reversal.uid,
        "charge": (reversal.idempotency_key or "")[len("cancel:") :],
        "entry": consumption.enrollment_id,
        "user_prefix": reversal.user_id[:8],
        "workspace": bool(reversal.workspace_id),
        "asset": reversal.asset,
        "refunded": str(-consumption.amount),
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
    if item.state == DONE:
        return {**row, "action": OK, "why": "already_repaired"}
    return {**row, "action": RESUME}


async def _assess_new(
    reversal: Usage,
    consumption: UsageConsumption,
    *,
    redirect: bool = True,
    check_done: bool = True,
) -> dict:
    """What this reversal failed to give back to one entry, and what to do."""
    entry_id = consumption.enrollment_id
    row: dict = {
        "reversal": reversal.uid,
        "charge": (reversal.idempotency_key or "")[len("cancel:") :],
        "entry": entry_id,
        "user_prefix": reversal.user_id[:8],
        "workspace": bool(reversal.workspace_id),
        "asset": reversal.asset,
        "refunded": str(-consumption.amount),
    }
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

    if (
        entry.acquisition_type == AcquisitionType.borrowed
        and entry.invoice_id
        and not entry.paid_at
    ):
        # On an issued invoice: not repaired, listed for a manual credit.
        return {
            **row,
            "action": "owner_decision",
            "why": "invoiced",
            "invoice_id": entry.invoice_id,
        }
    kind = _decide_kind(row, entry, reversal.asset, after, missing)
    if check_done and await _done(
        kind, reversal, entry_id, Decimal(row.get("wallet_coins", "0"))
    ):
        return {**row, "action": OK, "why": "already_repaired"}
    if kind == CLEAR_DEBT and order[0] != reversal.uid:
        return {
            **row,
            "action": "owner_decision",
            "why": "reversal_not_latest",
        }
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
    if item.state in {CLOSED, UNVERIFIED}:
        if item.kind in {CLEAR_DEBT, ACTIVE_PACK}:
            wrote = await _correct(item, fresh, consumption, entry)
        await _move(item, CORRECTED)
    await _grant_wallet(item, fresh, entry)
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
    found = await Usage.find_one({
        "tenant_id": fresh.tenant_id,
        "idempotency_key": item.plan["usage_key"],
    })
    if found is None or item.kind != CLEAR_DEBT:
        return Decimal(0)
    return Decimal(str((found.meta_data or {}).get("gives_back", "0")))


async def _grant_wallet(
    item: RefundRepairItem, fresh: Usage, entry: Enrollment
) -> None:
    """
    The paid part of the refund goes to the wallet: whatever the correction did
    not restore on the entry, measured now (never from the plan).
    """
    if entry.acquisition_type != AcquisitionType.borrowed:
        return
    missing = Decimal(item.plan["missing"])
    due = (
        missing
        if item.kind == WALLET
        else missing - await _given_back(item, fresh)
        if item.kind == CLEAR_DEBT
        else Decimal(0)
    )
    item.plan = {**item.plan, "wallet_due": str(due)}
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


async def _reselect(
    item: RefundRepairItem, fresh: Usage, consumption: UsageConsumption
) -> None:
    """The coins' pack is gone: pick another (3 tries), else the original pack."""
    plan = item.plan
    plan["attempt"] = plan.get("attempt", 0) + 1
    target = None
    if plan["attempt"] < 3:
        entry = await Enrollment.find_one({"uid": item.entry})
        target = await find_active_pack(
            tenant_id=fresh.tenant_id,
            owner_user_id=entry.user_id,
            owner_workspace_id=entry.workspace_id,
            asset=fresh.asset,
            variant=fresh.variant,
            exclude={item.entry},
        )
    if target is not None:
        if item.kind != ACTIVE_PACK:
            # The source pack expired after planning: its coins move.
            plan["missing"] = plan["gives_back"]
            item.kind = ACTIVE_PACK
        plan["target"] = target.uid
        plan["usage_key"] = f"{item.key}:r{plan['attempt']}"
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
        else:
            plan["unresolved"] = sub.get("why", "owner_decision")
    item.plan = dict(plan)
    await item.save()


async def _pack_gone(item: RefundRepairItem, fresh: Usage, entry: Enrollment) -> bool:
    """Whether the pack the coins would land on can no longer be drawn from."""
    plan = item.plan
    if plan.get("fallback"):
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
    if await Usage.find_one({
        "tenant_id": fresh.tenant_id,
        "idempotency_key": plan["usage_key"],
    }):
        return False
    if item.kind == ACTIVE_PACK:
        holder = await Enrollment.find_one({"uid": plan["target"]})
        corrected = add_to_pack(
            await _leftover_db(holder),
            holder,
            fresh.asset,
            Decimal(plan["missing"]),
        )
        gives_back = Decimal(plan["missing"])
    else:
        # Derived now: a payment since the plan lowers what fits on the entry
        # (the rest goes to the wallet, see ``_grant_wallet``).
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
    plan["want"] = str(_quota(corrected, fresh.asset))
    plan["holder"] = holder.uid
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
) -> list[tuple[Usage, UsageConsumption]]:
    """The (reversal, consumption) of every marker that is not done."""
    query: dict = {"state": {"$ne": DONE}}
    if tenant_id:
        query["tenant_id"] = tenant_id
    found = []
    items = await RefundRepairItem.find(query).sort([("key", 1)]).to_list()
    for item in items:
        reversal = await Usage.find_one({"uid": item.reversal})
        consumption = next(
            (c for c in reversal.consumptions if c.enrollment_id == item.entry), None
        )
        if consumption is not None:
            found.append((reversal, consumption))
    return found


def _bucket_key(row: dict) -> str:
    """The summary bucket of one emitted row."""
    if row.get("applied") is True:
        return "repaired" if row.get("verified") else "repaired_unverified"
    detail = row.get("why") or (
        row.get("state") if row["action"] == RESUME else row.get("kind")
    )
    return row["action"] + (f":{detail}" if detail else "")


class InvoicesNotPausedError(RuntimeError):
    """``run(apply=True)`` was called without the operator's pause confirmation."""


async def run(
    *,
    days: int,
    tenant_id: str | None = None,
    apply: bool = False,
    invoices_paused: bool = False,
    emit: Callable[[dict], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """
    Assess (and with ``apply``, repair) reversals of the last ``days``.

    ``apply`` needs ``invoices_paused=True``: the operator's statement that the
    invoice scheduler is off and drained. The code cannot check it.

    The emitted rows and the summary are canonical: stable order and keys, no
    ids or times of this execution, so two dry runs on unchanged data (and the
    same ``now``) are identical. Execution metadata is in ``summary["run"]``
    (and, in apply mode, in a last separate line).
    """
    if apply and not invoices_paused:
        raise InvoicesNotPausedError(
            "apply needs invoices_paused=True: pause and drain invoice runs first"
        )
    emit = emit or _print_line
    run_id = uuid.uuid4().hex
    since = (now or datetime.now()) - timedelta(days=days)
    query: dict = {
        "idempotency_key": {"$regex": "^cancel:"},
        "created_at": {"$gte": since},
        "is_deleted": False,
    }
    if tenant_id:
        query["tenant_id"] = tenant_id
    summary: dict = {
        "mode": "apply" if apply else "dry_run",
        "since": since.isoformat(),
        "tenant_id": tenant_id,
    }
    totals: dict[str, dict[str, object]] = {}
    seen: set[tuple[str, str]] = set()

    async def handle(reversal: Usage, consumption: UsageConsumption) -> None:
        seen.add((reversal.uid, consumption.enrollment_id))
        row = await assess(reversal, consumption)
        if apply and row["action"] in {REPAIR, RESUME}:
            row = await _apply(reversal, consumption.enrollment_id, run_id)
        row = {k: v for k, v in row.items() if not k.startswith("_")}
        key = _bucket_key(row)
        bucket = totals.setdefault(key, {"count": 0, "coins": Decimal(0)})
        bucket["count"] += 1
        bucket["coins"] += Decimal(row.get("missing", "0"))
        emit(row)

    found = await Usage.find(query).sort([("created_at", 1), ("uid", 1)]).to_list()
    for reversal in found:
        for consumption in reversal.consumptions:
            await handle(reversal, consumption)
    # An item started earlier and left unfinished is found whatever its date:
    # the window only limits where NEW items are looked for.
    for reversal, consumption in await _unfinished(tenant_id):
        if (reversal.uid, consumption.enrollment_id) not in seen:
            await handle(reversal, consumption)
    summary["totals"] = {
        k: {"count": v["count"], "coins": str(v["coins"])} for k, v in totals.items()
    }
    emit({"summary": summary})
    summary = {**summary, "run": {"run_id": run_id, "mode": summary["mode"]}}
    if apply:
        emit({"run": summary["run"]})
    return summary


def _print_line(row: dict) -> None:
    sys.stdout.write(json.dumps(row, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    # No default: cover every refund since saas 0.1.19 went live, and say so.
    parser.add_argument("--days", type=int, required=True)
    parser.add_argument("--tenant")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--invoices-paused", action="store_true")
    args = parser.parse_args(argv)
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
        )

    return exit_code(asyncio.run(_main()))


def exit_code(summary: dict) -> int:
    """1 while any item is unverified or unfinished, else 0."""
    totals = summary["totals"]
    unfinished = "repaired_unverified" in totals or any(
        k.startswith("resume") for k in totals
    )
    return 1 if unfinished else 0


if __name__ == "__main__":
    sys.exit(main())
