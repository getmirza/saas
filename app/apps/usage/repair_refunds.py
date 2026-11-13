"""
One-time repair of refunds that gave nothing back (Trello card 58, PR #11).

Before saas 0.1.20 a cancel added the amount only to a bundle still present
in the entry's leftover. An emptied entry (a credit charge, or a pack drained
below the amount) got nothing back, but the reversal was saved.

This finds every such reversal and, per entry, what is missing. Dry run by
default: it prints one JSON line per entry and a summary, and writes nothing.

    python -m apps.usage.repair_refunds --days 45
    python -m apps.usage.repair_refunds --days 45 --apply --invoices-paused

The repair follows the owner's three rules, the same as the cancel route
(``apps.usage.refunds``), one ``kind`` per item:
- ``clear_debt``: an unpaid credit charge or an emptied pack gets its coins
  back (a new usage of amount 0 holds the corrected leftover; append-only). The
  part of a credit charge the user already paid goes to the wallet.
- ``credit_note``: the charge is on an issued invoice. Invoice and debt stay;
  a credit note lowers the user's next invoice.
- ``wallet``: the charge is paid. A gifted pack gives the coins back.
- ``active_pack``: the refund went to a pack that had expired. The user's active
  pack expiring soonest gets the coins (a usage of amount 0). With no active
  pack the original pack is repaired as before, with ``warning: no_active_pack``.
Each item is re-checked under the usage lock of its scope and entry; a
``clear_debt`` also needs the reversal to be the latest usage on the entry
(otherwise a later usage already built on its leftover; repairing would rewrite
history). The repair key ``refund-repair:<reversal>:<entry>`` is unique (usage,
credit note and wallet pack all carry it), so a rerun or a crash-and-retry never
repairs twice. A credit entry is closed after its repair, and a corrected
leftover is read back (cache first) and checked.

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

from apps.billing.invoice_models import CreditNote
from apps.billing.invoice_services import record_credit_note
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle

from . import usage_lock
from .models import Usage
from .refunds import (
    add_to_pack,
    close_credit_entry,
    find_active_pack,
    give_back,
    grant_wallet_coins,
    is_expired,
)
from .schemas import UsageConsumption

REPAIR = "repair"
OK = "ok"
CLEAR_DEBT = "clear_debt"
CREDIT_NOTE = "credit_note"
WALLET = "wallet"
ACTIVE_PACK = "active_pack"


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


async def _done(kind: str, reversal: Usage, entry_id: str) -> bool:
    """Whether this item's last write already exists (the repair key is unique)."""
    key = repair_key(reversal, entry_id)
    tenant = reversal.tenant_id
    if kind == CREDIT_NOTE:
        found = await CreditNote.find_one({
            "tenant_id": tenant,
            "idempotency_key": f"credit-note:{key}",
        })
    elif kind == WALLET:
        found = await Enrollment.get_by_idempotency_key(tenant, f"refund-paid:{key}")
    else:
        found = await Usage.find_one({"tenant_id": tenant, "idempotency_key": key})
    return found is not None


async def _assess_expired(
    reversal: Usage, consumption: UsageConsumption, entry: Enrollment, row: dict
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
    target = await find_active_pack(
        tenant_id=reversal.tenant_id,
        user_id=reversal.user_id,
        workspace_id=reversal.workspace_id,
        asset=reversal.asset,
        variant=reversal.variant,
        exclude={entry.uid},
    )
    if target is None:
        row["warning"] = "no_active_pack"
        return None
    amount = -consumption.amount
    if await _done(ACTIVE_PACK, reversal, entry.uid):
        return {**row, "action": OK, "why": "already_repaired"}
    corrected = add_to_pack(
        await target.get_leftover_bundles(), target, reversal.asset, amount
    )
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
    elif credit and entry.invoice_id:
        # Rule 1: on an issued invoice, a credit note lowers the next one.
        kind = CREDIT_NOTE
        row["invoice_id"] = entry.invoice_id
    else:
        corrected, unreturned = give_back(after, entry, asset, missing)
        row |= {
            "gives_back": str(missing - unreturned),
            "leftover_after_repair": str(_quota(corrected, asset)),
        }
        if unreturned > 0 and credit:
            row["wallet_coins"] = str(unreturned)  # the paid part (rule 2)
        elif unreturned > 0:
            row["not_given_back"] = {"amount": str(unreturned), "reason": "paid"}
        if credit and missing == unreturned:
            kind = WALLET
    row |= {"action": REPAIR, "kind": kind}
    return kind


async def assess(reversal: Usage, consumption: UsageConsumption) -> dict:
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

    moved = await _assess_expired(reversal, consumption, entry, row)
    if moved is not None:
        return moved

    usages = await _usages_on(entry_id)
    order = [u.uid for u in usages]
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

    kind = _decide_kind(row, entry, reversal.asset, after, missing)
    if await _done(kind, reversal, entry_id):
        return {**row, "action": OK, "why": "already_repaired"}
    if kind == CLEAR_DEBT and order[0] != reversal.uid:
        return {
            **row,
            "action": "owner_decision",
            "why": "reversal_not_latest",
        }
    return row


def _scope_keys(reversal: Usage, entry_id: str) -> set[str]:
    keys = {
        f"{reversal.tenant_id}:user:{reversal.user_id}",
        f"{reversal.tenant_id}:enrollment:{entry_id}",
    }
    if reversal.workspace_id:
        keys.add(f"{reversal.tenant_id}:workspace:{reversal.workspace_id}")
    return keys


async def _apply(reversal: Usage, entry_id: str, run_id: str) -> dict:
    # The user's active packs are locked too: rule 3 may credit one of them.
    keys = _scope_keys(reversal, entry_id) | await usage_lock.keys_for(
        reversal.tenant_id, reversal.user_id, reversal.workspace_id, reversal.asset
    )
    async with usage_lock.hold(keys):
        # Everything is decided again under the lock; nothing read before it
        # is trusted.
        fresh = await Usage.find_one({"uid": reversal.uid})
        consumption = next(c for c in fresh.consumptions if c.enrollment_id == entry_id)
        row = await assess(fresh, consumption)
        if row["action"] != REPAIR:
            return {**row, "applied": False}
        entry = await Enrollment.find_one({"uid": entry_id})
        key = repair_key(fresh, entry_id)
        meta = {"charge": fresh.uid, "entry": entry_id, "repair": run_id}
        kind = row["kind"]

        if kind == CREDIT_NOTE:
            note = await record_credit_note(
                tenant_id=fresh.tenant_id,
                invoice_id=entry.invoice_id,
                amount=Decimal(row["missing"]),
                key=key,
                user_id=fresh.user_id,
                workspace_id=fresh.workspace_id,
                meta_data=meta,
            )
            await close_credit_entry(entry)
            return {**row, "applied": True, "credit_note": note.uid, "verified": True}

        # The wallet pack comes before the usage that marks the item repaired:
        # a crash in between is repaired on rerun (the wallet key is unique).
        wallet_coins = Decimal(row.get("wallet_coins", "0"))
        if wallet_coins > 0:
            wallet = await grant_wallet_coins(
                tenant_id=fresh.tenant_id,
                user_id=fresh.user_id,
                workspace_id=fresh.workspace_id,
                asset=fresh.asset,
                amount=wallet_coins,
                variant=entry.variant,
                key=f"refund-paid:{key}",
                meta_data=meta,
            )
            row["wallet_entry"] = wallet.uid
        if kind == WALLET:
            await close_credit_entry(entry)
            return {**row, "applied": True, "verified": True}

        if kind == ACTIVE_PACK:
            holder = await Enrollment.find_one({"uid": row["target"]})
            corrected = add_to_pack(
                await holder.get_leftover_bundles(),
                holder,
                fresh.asset,
                Decimal(row["missing"]),
            )
        else:
            holder = entry
            corrected, _ = give_back(
                consumption.leftover_bundles,
                entry,
                fresh.asset,
                Decimal(row["missing"]),
            )
        fix = Usage(
            tenant_id=fresh.tenant_id,
            user_id=fresh.user_id,
            workspace_id=fresh.workspace_id,
            asset=fresh.asset,
            amount=Decimal(0),
            variant=fresh.variant,
            meta_data={
                "refund_repair": run_id,
                "reversal": fresh.uid,
                "gives_back": row["gives_back"],
                "kind": kind,
            },
            idempotency_key=key,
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
        try:
            await fix.save()
        except DuplicateKeyError:
            return {**row, "applied": False, "why": "already_repaired"}
        await close_credit_entry(entry)
        # Checked in the database (the source of truth) and as the product
        # reads it (cache first): a failed cache write leaves the old leftover
        # cached until its expiry, so that reads as "repaired_unverified".
        want = Decimal(row["leftover_after_repair"])
        stored = (await Usage.get_latest_leftovers([holder.uid]))[holder.uid][1]
        seen = (await Enrollment.get_leftover_bundles_map([holder]))[holder.uid]
        verified = (
            _quota(stored, fresh.asset) == want and _quota(seen, fresh.asset) == want
        )
        return {**row, "applied": True, "repair_usage": fix.uid, "verified": verified}


async def run(
    *,
    days: int,
    tenant_id: str | None = None,
    apply: bool = False,
    emit: Callable[[dict], None] | None = None,
    now: datetime | None = None,
) -> dict:
    """Assess (and with ``apply``, repair) reversals of the last ``days``."""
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
        "run_id": run_id,
        "mode": "apply" if apply else "dry_run",
        "since": since.isoformat(),
        "tenant_id": tenant_id,
    }
    totals: dict[str, dict[str, object]] = {}
    for reversal in await Usage.find(query).sort([("created_at", 1)]).to_list():
        for consumption in reversal.consumptions:
            row = await assess(reversal, consumption)
            if apply and row["action"] == REPAIR:
                row = await _apply(reversal, consumption.enrollment_id, run_id)
            key = row["action"] + (
                f":{row['why']}"
                if row.get("why")
                else f":{row['kind']}"
                if row.get("kind")
                else ""
            )
            if row.get("applied") is True:
                key = "repaired" if row.get("verified") else "repaired_unverified"
            bucket = totals.setdefault(key, {"count": 0, "coins": Decimal(0)})
            bucket["count"] += 1
            bucket["coins"] += Decimal(row.get("missing", "0"))
            emit({"run_id": run_id, **row})
    summary["totals"] = {
        k: {"count": v["count"], "coins": str(v["coins"])} for k, v in totals.items()
    }
    emit({"run_id": run_id, "summary": summary})
    return summary


def _print_line(row: dict) -> None:
    sys.stdout.write(json.dumps(row) + "\n")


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

    async def _main() -> dict:
        from fastapi_mongo_base.core.db import init_mongo_db

        from server.config import Settings

        await init_mongo_db(Settings())
        return await run(days=args.days, tenant_id=args.tenant, apply=args.apply)

    summary = asyncio.run(_main())
    bad = summary["totals"].get("repaired_unverified")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
