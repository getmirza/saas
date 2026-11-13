"""
What a cancelled usage gives back to each entry it drew from.

Used by the cancel route and by the one-time repair of past refunds
(``apps.usage.repair_refunds``), so both follow the same rules.

Rules (Trello card 58, saas PR #11):
- The amount goes back to the first bundle of the asset (the one a usage
  draws from). An emptied entry gets a bundle shaped like the granted one.
- Nothing grows past what was granted. On a credit (borrowed) entry the part
  the user already paid (``settled_debt``) is not on the entry to give back
  (debt cannot go below 0); it is money paid, returned as "paid" for the
  owner to refund or credit.
- A credit entry already on an invoice keeps its debt and its invoice (owner
  decision, Trello card 58): the refund becomes a credit note that lowers the
  user's NEXT invoice, once (``apps.billing.invoice_services``).
- The part of a credit charge the user already paid goes to the user's wallet
  as available coins (a gifted pack, no money moves).
- A refund on an expired pack goes to the user's active pack for the asset
  (the one expiring soonest); with none, to the original pack, with a warning.
- A refunded credit entry is closed, so its coins can never be drawn again.
What is not restored on the entry is returned with its reason, for the reversal
to record and for the caller to hand to the credit note or the wallet.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from pymongo.errors import DuplicateKeyError

from apps.billing.invoice_services import record_credit_note
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.enrollment.variant_matching import enrollment_matches_consumption
from utils import tracing

from .models import Usage
from .schemas import UsageConsumption

PAID = "paid"
INVOICED = "invoiced"


def _is_credit(enrollment: Enrollment) -> bool:
    return enrollment.acquisition_type == AcquisitionType.borrowed


def give_back(
    leftover: list[Bundle], enrollment: Enrollment, asset: str, amount: Decimal
) -> tuple[list[Bundle], Decimal]:
    """Add up to ``amount`` back; return the new leftover and what did not fit."""
    leftover = [bundle.model_copy() for bundle in leftover]
    granted = sum((b.quota for b in enrollment.bundles if b.asset == asset), Decimal(0))
    # On a credit entry ``settled_debt`` is what the user paid of it. A pack
    # bought while in debt also stores ``settled_debt`` (the debt it paid off),
    # but its bundles already hold only the rest, so it is not subtracted.
    settled = (
        Decimal(str((enrollment.meta_data or {}).get("settled_debt", "0")))
        if _is_credit(enrollment)
        else Decimal(0)
    )
    current = sum((b.quota for b in leftover if b.asset == asset), Decimal(0))
    given = min(amount, max(Decimal(0), granted - settled - current))
    if given > 0:
        for bundle in leftover:
            if bundle.asset == asset:
                bundle.quota += given
                break
        else:
            shape = next(
                (b for b in enrollment.bundles if b.asset == asset),
                Bundle(asset=asset, quota=0),
            )
            leftover.append(shape.model_copy(update={"quota": given}))
    return leftover, amount - given


def refund_entry(
    leftover: list[Bundle], enrollment: Enrollment, asset: str, amount: Decimal
) -> tuple[list[Bundle], dict[str, str] | None]:
    """
    The entry's leftover after the refund, and what was not given back.

    The second value is ``None`` when everything was given back, else
    ``{"amount", "reason"[, "invoice_id"]}``.
    """
    if _is_credit(enrollment) and enrollment.invoice_id and not enrollment.paid_at:
        kept = {"amount": str(amount), "reason": INVOICED}
        return [b.model_copy() for b in leftover], {
            **kept,
            "invoice_id": enrollment.invoice_id,
        }
    new_leftover, unreturned = give_back(leftover, enrollment, asset, amount)
    if unreturned > 0:
        return new_leftover, {"amount": str(unreturned), "reason": PAID}
    return new_leftover, None


async def close_credit_entry(enrollment: Enrollment) -> None:
    """
    Make a refunded credit entry unusable for new usages.

    Settlement may later mark it paid (its debt reads 0), and a paid credit
    entry is drawable while it is open (``get_active_enrollments_base_query``);
    drawing from a paid entry creates no debt. An inactive entry is never
    drawn, and debt, settlement and invoices do not filter on status.
    """
    if _is_credit(enrollment) and enrollment.status == "active":
        await enrollment.set({"status": "inactive"})


def is_expired(enrollment: Enrollment, now: datetime) -> bool:
    """A pack (not a credit entry) whose end date has passed."""
    return (
        not _is_credit(enrollment)
        and enrollment.expire_at is not None
        and enrollment.expire_at <= now
    )


def add_to_pack(
    leftover: list[Bundle], enrollment: Enrollment, asset: str, amount: Decimal
) -> list[Bundle]:
    """
    Add ``amount`` to a pack that did not give those coins.

    Not capped at what the pack was granted: the coins were spent elsewhere
    (an expired pack), so this pack gains them.
    """
    leftover = [bundle.model_copy() for bundle in leftover]
    for bundle in leftover:
        if bundle.asset == asset:
            bundle.quota += amount
            return leftover
    shape = next(
        (b for b in enrollment.bundles if b.asset == asset),
        Bundle(asset=asset, quota=0),
    )
    return [*leftover, shape.model_copy(update={"quota": amount})]


async def find_active_pack(
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str | None,
    asset: str,
    variant: str | None,
    exclude: set[str] = frozenset(),
) -> Enrollment | None:
    """
    The user's pack to credit instead of an expired one: the active pack for
    the asset that expires soonest (a pack that never expires comes last).
    """
    scopes: list[dict[str, str]] = [{"user_id": user_id}]
    if workspace_id:
        scopes.append({"workspace_id": workspace_id})
    found: dict[str, Enrollment] = {}
    for scope in scopes:
        query = Enrollment.get_active_enrollments_base_query(
            tenant_id=tenant_id, asset=asset, **scope
        )
        query["acquisition_type"] = {"$in": list(AcquisitionType.normal_types())}
        for pack in await Enrollment.find(query).to_list():
            found[pack.uid] = pack
    candidates = [
        pack
        for pack in found.values()
        if pack.uid not in exclude
        and not (pack.meta_data and pack.meta_data.get("settlement_only"))
        and enrollment_matches_consumption(pack.variant, variant)
    ]
    return min(
        candidates,
        key=lambda p: (p.expire_at is None, p.expire_at or datetime.max, p.created_at),
        default=None,
    )


def refund_logger() -> logging.Logger:
    """
    The refund logger, looked up when used.

    The app's logging setup (dictConfig without ``disable_existing_loggers``)
    switches off every logger created at import time, so a module-level logger
    here would never print in production.
    """
    return logging.getLogger(__name__)


def warn_no_active_pack(*, usage_id: str, entry_id: str, amount: Decimal) -> None:
    """Structured warning: an expired pack is credited because nothing else is."""
    trace_id = tracing.get_trace_id() or tracing.new_trace_id()
    refund_logger().warning(
        "usage.cancel_no_active_pack trace_id=%s usage=%s entry=%s amount=%s",
        trace_id,
        usage_id,
        entry_id,
        amount,
    )


async def grant_wallet_coins(
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str | None,
    asset: str,
    amount: Decimal,
    variant: str | None,
    key: str,
    meta_data: dict | None = None,
) -> Enrollment:
    """
    Give coins back as available coins: a new gifted pack, once per ``key``.

    No money moves and no payment side effect runs (the pack is saved, not
    created through the enrollment route), so the coins are plain balance.
    """
    pack = Enrollment(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        start_at=datetime.now() - timedelta(seconds=1),
        bundles=[Bundle(asset=asset, quota=amount)],
        variant=variant,
        idempotency_key=key,
        meta_data={**(meta_data or {}), "wallet_refund": True},
    )
    try:
        return await pack.save()
    except DuplicateKeyError:
        existing = await Enrollment.get_by_idempotency_key(tenant_id, key)
        if existing is None:
            raise
        return existing


@dataclass
class ReversalPlan:
    """The lines of a reversal, and where the coins that moved elsewhere went."""

    lines: dict[str, UsageConsumption] = field(default_factory=dict)
    not_given_back: dict[str, dict[str, str]] = field(default_factory=dict)
    redirected: dict[str, dict[str, str]] = field(default_factory=dict)
    no_active_pack: list[str] = field(default_factory=list)

    def meta_data(self, original: dict | None) -> dict | None:
        extra: dict = {}
        if self.not_given_back:
            extra["refund_not_given_back"] = self.not_given_back
        if self.redirected:
            extra["refund_redirected"] = self.redirected
        if self.no_active_pack:
            # Read by the one-time repair: not to be moved later.
            extra["refund_no_active_pack"] = self.no_active_pack
        return {**(original or {}), **extra} if extra else original

    async def leftover_of(self, entry: Enrollment) -> list[Bundle]:
        line = self.lines.get(entry.uid)
        return line.leftover_bundles if line else await entry.get_leftover_bundles()

    def put(self, entry_id: str, amount: Decimal, leftover: list[Bundle]) -> None:
        line = self.lines.get(entry_id)
        self.lines[entry_id] = UsageConsumption(
            enrollment_id=entry_id,
            amount=(line.amount if line else Decimal(0)) + amount,
            leftover_bundles=leftover,
        )


async def _redirect_expired(
    plan: ReversalPlan, item: Usage, entry: Enrollment, amount: Decimal
) -> bool:
    """Rule 3: put the coins on the user's active pack. False if there is none."""
    target = await find_active_pack(
        tenant_id=item.tenant_id,
        user_id=item.user_id,
        workspace_id=item.workspace_id,
        asset=item.asset,
        variant=item.variant,
        exclude={entry.uid},
    )
    if target is None:
        plan.no_active_pack.append(entry.uid)
        warn_no_active_pack(usage_id=item.uid, entry_id=entry.uid, amount=amount)
        return False
    leftover = add_to_pack(await plan.leftover_of(target), target, item.asset, amount)
    plan.put(target.uid, -amount, leftover)
    plan.redirected[entry.uid] = {"to": target.uid, "amount": str(amount)}
    return True


async def _hand_over(
    item: Usage, entry: Enrollment, kept: dict[str, str], key: str
) -> dict[str, str]:
    """Rules 1 and 2: where the coins that stay off the entry go."""
    amount = Decimal(kept["amount"])
    if kept["reason"] == INVOICED:
        note = await record_credit_note(
            tenant_id=item.tenant_id,
            invoice_id=kept["invoice_id"],
            amount=amount,
            key=key,
            user_id=item.user_id,
            workspace_id=item.workspace_id,
            meta_data={"charge": item.uid, "entry": entry.uid},
        )
        return kept | {"given_as": "credit_note", "credit_note_id": note.uid}
    wallet = await grant_wallet_coins(
        tenant_id=item.tenant_id,
        user_id=item.user_id,
        workspace_id=item.workspace_id,
        asset=item.asset,
        amount=amount,
        variant=entry.variant,
        key=f"refund-paid:{key}",
        meta_data={"charge": item.uid, "entry": entry.uid},
    )
    return kept | {"given_as": "wallet", "wallet_entry_id": wallet.uid}


async def plan_reversal(
    *, tenant_id: str, item: Usage, cancel_key: str
) -> ReversalPlan:
    """
    Work out the reversal of ``item`` and make the side records it needs.

    Call it under the usage locks of the user, the entries and the workspace.
    Every side record has a key derived from ``cancel_key``, so a retry after
    a crash reuses it. Closing a credit entry happens here too, before the
    reversal is saved: a crash in between leaves a closed entry (harmless),
    never refunded coins that can be spent.
    """
    plan = ReversalPlan()
    entries = {
        e.uid: e
        for e in await Enrollment.find({
            "uid": {"$in": [c.enrollment_id for c in item.consumptions]},
            "is_deleted": False,
        }).to_list()
    }
    now = datetime.now()
    for consumption in item.consumptions:
        entry = entries.get(consumption.enrollment_id)
        if not entry:
            continue
        if is_expired(entry, now) and await _redirect_expired(
            plan, item, entry, consumption.amount
        ):
            continue
        leftover, kept = refund_entry(
            await plan.leftover_of(entry), entry, item.asset, consumption.amount
        )
        if kept:
            plan.not_given_back[entry.uid] = await _hand_over(
                item, entry, kept, f"{cancel_key}:{entry.uid}"
            )
        await close_credit_entry(entry)
        plan.put(entry.uid, -consumption.amount, leftover)
    return plan
