"""
What a cancelled usage gives back to each entry it drew from.

Used by the cancel route. The one-time repair of past refunds ships in a
separate PR and follows the same rules.

Rules (Trello card 58, saas PR #11):
- The amount goes back to the first bundle of the asset (the one a usage
  draws from). An emptied entry gets a bundle shaped like the granted one.
- Nothing grows past what was granted. On a credit (borrowed) entry the part
  the user already paid (``settled_debt``) is not on the entry to give back
  (debt cannot go below 0); it is money paid, returned as "paid" for the
  owner to refund or credit.
- A credit entry already on an invoice keeps its debt and its invoice: the
  refund is only recorded with the invoice id and flagged for a manual credit
  (``manual_credit_needed`` on the reversal, and a structured warning with the
  trace id). Credit notes are a later PR.
- The part of a credit charge the user already paid goes to the user's wallet
  as available coins (a gifted pack, no money moves).
- A refund on an expired pack goes to an active pack of the same billing owner
  (the entry's team, or the user's personal packs) expiring soonest; with none,
  to the original pack, with a warning.
- A refunded credit entry is closed, so its coins can never be drawn again.
What is not restored on the entry is returned with its reason, for the reversal
to record and for the caller to hand to the wallet (or to flag for a manual
credit when the charge is on an invoice).
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from pymongo.errors import DuplicateKeyError

from apps.enrollment.billing_scope import resolve_billing_scope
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
    # Only a credit entry has a cap (granted minus what the user paid). A pack
    # may hold more than it was granted (a refund redirected from an expired
    # pack adds to it), so a cap there would turn real coins into "paid" ones.
    room = (
        max(Decimal(0), granted - settled - current)
        if _is_credit(enrollment)
        else amount
    )
    given = min(amount, room)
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
        # Split first: the paid part is the user's money (wallet); only the
        # unpaid part sits on the issued invoice and is flagged.
        _, paid = give_back(leftover, enrollment, asset, amount)
        unpaid = amount - paid
        if unpaid > 0:
            kept = {
                "amount": str(unpaid),
                "reason": INVOICED,
                "invoice_id": enrollment.invoice_id,
            }
            if paid > 0:
                kept["wallet_amount"] = str(paid)
            return [b.model_copy() for b in leftover], kept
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


async def leftover_db(enrollment: Enrollment) -> list[Bundle]:
    """The entry's leftover from the database (latest usage), not the cache."""
    latest = await Usage.get_latest_leftovers([enrollment.uid])
    return latest[enrollment.uid][1] if enrollment.uid in latest else enrollment.bundles


def is_unusable(enrollment: Enrollment, now: datetime) -> bool:
    """
    A pack that can no longer be drawn from: expired, deactivated or deleted.

    Coins put back on it would be hidden, so they are treated like those of an
    expired pack (moved to an active pack, or the fallback with a warning).
    """
    return not _is_credit(enrollment) and (
        is_expired(enrollment, now)
        or enrollment.is_deleted
        or enrollment.status != "active"
    )


def decimal_string(value: Decimal) -> str:
    """A Decimal as a plain string without exponent or trailing zeros (``10``)."""
    return format(value.normalize(), "f") if value else "0"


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


def billing_owner(
    user_id: str, workspace_id: str | None
) -> tuple[str | None, str | None]:
    """
    Who pays for / owns an enrollment: ``(user, None)`` or ``(None, team)``.

    The one shared rule (``resolve_billing_scope``, also used by PR #12): no
    workspace, an empty one, or a workspace equal to the user's own id is
    personal; any other workspace id is a team.
    """
    return resolve_billing_scope(
        authenticated_user_id=user_id, user_id=user_id, workspace_id=workspace_id
    )


async def find_active_pack(
    *,
    tenant_id: str,
    owner_user_id: str,
    owner_workspace_id: str | None,
    asset: str,
    variant: str | None,
    exclude: set[str] = frozenset(),
    allow_trial: bool = False,
    lockable: set[str] | None = None,
) -> Enrollment | None:
    """
    The pack to credit instead of an expired one, inside one billing owner.

    The transcribe-only trial pack is skipped unless ``allow_trial`` (the
    refunded usage was a transcription): coins there cannot pay for other use.
    With ``lockable``, only packs whose lock key is in the set qualify, so the
    cancel never writes to a pack it did not lock.

    The owner is the one of the expired (source) entry: its team, or, for a
    personal entry, the user's personal packs (a team pack the user bought
    belongs to that team, not to the user). Among active packs the one
    expiring soonest wins; a pack that never expires comes last; equal expiry
    is broken by the pack id, so the choice is always the same.
    """
    owner = billing_owner(owner_user_id, owner_workspace_id)
    scope = {"workspace_id": owner[1]} if owner[1] else {"user_id": owner[0]}
    query = Enrollment.get_active_enrollments_base_query(
        tenant_id=tenant_id, asset=asset, **scope
    )
    types = [
        t
        for t in AcquisitionType.normal_types()
        if allow_trial or t != AcquisitionType.trial
    ]
    query["acquisition_type"] = {"$in": types}
    candidates = [
        pack
        for pack in await Enrollment.find(query).to_list()
        if pack.uid not in exclude
        and (lockable is None or f"{tenant_id}:enrollment:{pack.uid}" in lockable)
        and billing_owner(pack.user_id, pack.workspace_id) == owner
        and not (pack.meta_data and pack.meta_data.get("settlement_only"))
        and enrollment_matches_consumption(pack.variant, variant)
    ]
    return min(
        candidates,
        key=lambda p: (p.expire_at is None, p.expire_at or datetime.max, p.uid),
        default=None,
    )


def allows_trial(asset: str, meta_data: dict | None) -> bool:
    """Whether a usage may be paid from the trial pack (a transcription)."""
    return asset == "coin" and (meta_data or {}).get("service") == "transcribe"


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


class RefundConflictError(RuntimeError):
    """A refund side record from an earlier attempt contradicts the plan."""


async def _wallet_group(tenant_id: str, key: str) -> list[Enrollment]:
    """The wallet packs of one refund: the base pack and its top-ups."""
    return (
        await Enrollment
        .find({
            "tenant_id": tenant_id,
            "idempotency_key": {"$regex": f"^{re.escape(key)}(:to:.*)?$"},
        })
        .sort([("created_at", 1)])
        .to_list()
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
) -> list[Enrollment]:
    """
    Make the wallet of one refund hold exactly ``amount`` coins, once per ``key``.

    The wallet is a gifted pack: no money moves and no payment side effect runs
    (it is saved, not created through the enrollment route), so the coins are
    plain available coins. A retry after a crash may find the pack of an
    earlier attempt with a smaller amount (the user paid more in between): the
    difference goes into a top-up pack with the deterministic key
    ``<key>:to:<amount>``. A group already holding MORE than ``amount`` is a
    contradiction and raises :class:`RefundConflictError` (no silent success).
    """
    packs = await _wallet_group(tenant_id, key)
    have = sum((p.bundles[0].quota for p in packs), Decimal(0))
    if have > amount:
        raise RefundConflictError(
            f"wallet for {key} holds {have}, the refund plan is {amount}"
        )
    if packs and have == amount:
        return packs
    pack = Enrollment(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        start_at=datetime.now() - timedelta(seconds=1),
        bundles=[Bundle(asset=asset, quota=amount - have)],
        variant=variant,
        idempotency_key=key if not packs else f"{key}:to:{amount}",
        meta_data={**(meta_data or {}), "wallet_refund": True},
    )
    try:
        await pack.save()
    except DuplicateKeyError:
        # The same plan ran at the same time: take what it made.
        again = await _wallet_group(tenant_id, key)
        if sum((p.bundles[0].quota for p in again), Decimal(0)) != amount:
            raise RefundConflictError(
                f"wallet for {key} changed while planning"
            ) from None
        return again
    return [*packs, pack]


def warn_manual_credit(
    *, usage_id: str, entry_id: str, invoice_id: str, amount: Decimal
) -> None:
    """Structured warning: an invoiced charge was refunded and needs a manual credit."""
    trace_id = tracing.get_trace_id() or tracing.new_trace_id()
    refund_logger().warning(
        "usage.cancel_manual_credit_needed trace_id=%s usage=%s entry=%s "
        "invoice=%s amount=%s",
        trace_id,
        usage_id,
        entry_id,
        invoice_id,
        amount,
    )


@dataclass
class ReversalPlan:
    """The lines of a reversal, and where the coins that moved elsewhere went."""

    lines: dict[str, UsageConsumption] = field(default_factory=dict)
    not_given_back: dict[str, dict[str, str]] = field(default_factory=dict)
    redirected: dict[str, dict[str, str]] = field(default_factory=dict)
    no_active_pack: list[str] = field(default_factory=list)
    manual_credit: bool = False
    # Lock keys held by the cancel; a redirect target must be one of them.
    lockable: set[str] | None = None
    # The cancel contract (see ``contract``): coins by what became of them.
    returned: Decimal = Decimal(0)  # restored in a form the user can spend
    manual: Decimal = Decimal(0)  # invoiced part still owed to the user
    unusable: Decimal = Decimal(0)  # written to a pack that cannot be spent

    def meta_data(self, original: dict | None) -> dict | None:
        extra: dict = {}
        if self.not_given_back:
            extra["refund_not_given_back"] = self.not_given_back
        if self.redirected:
            extra["refund_redirected"] = self.redirected
        if self.no_active_pack:
            # Read by the one-time repair (separate PR): not to be moved later.
            extra["refund_no_active_pack"] = self.no_active_pack
        if self.manual_credit:
            extra["manual_credit_needed"] = True
        extra["refund_result"] = self.contract()
        return {**(original or {}), **extra}

    def contract(self) -> dict:
        """
        The stable cancel contract, version 1, stored on the reversal so a
        replay returns the same numbers. The three amounts add up to the refund.

        ``returned_coins``: ONLY the spendable value restored (debt cleared +
        wallet pack + coins redirected to an active pack); never counts
        ``unusable_coins``. ``manual_credit_coins``: the invoiced part still
        owed to the user. ``unusable_coins``: coins written only to an expired,
        inactive or deleted pack (the fallback): they cannot be spent.
        ``usable``: ``unusable_coins`` is zero.
        ``outcome``: ``partial`` (something spendable returned AND something
        owed or unusable), ``manual_credit`` (nothing returned, a part owed),
        ``unusable_fallback`` (nothing returned, only unusable coins),
        ``restored`` (everything returned and spendable).
        """
        if self.returned > 0 and (self.unusable > 0 or self.manual > 0):
            outcome = "partial"
        elif self.manual > 0:
            outcome = "manual_credit"
        elif self.unusable > 0:
            outcome = "unusable_fallback"
        else:
            outcome = "restored"
        return {
            "refund_contract": 1,
            "returned_coins": decimal_string(self.returned),
            "manual_credit_coins": decimal_string(self.manual),
            "unusable_coins": decimal_string(self.unusable),
            "usable": self.unusable <= 0,
            "outcome": outcome,
        }

    async def leftover_of(self, entry: Enrollment) -> list[Bundle]:
        # From the database, never the cache: a refund decides from the source
        # of truth (a stale cache entry must not shape what is written).
        line = self.lines.get(entry.uid)
        return line.leftover_bundles if line else await leftover_db(entry)

    def put(self, entry_id: str, amount: Decimal, leftover: list[Bundle]) -> None:
        line = self.lines.get(entry_id)
        self.lines[entry_id] = UsageConsumption(
            enrollment_id=entry_id,
            amount=(line.amount if line else Decimal(0)) + amount,
            leftover_bundles=leftover,
        )


async def _redirect_expired(
    plan: ReversalPlan,
    item: Usage,
    entry: Enrollment,
    amount: Decimal,
    *,
    allow: bool,
) -> bool:
    """Rule 3: put the coins on an active pack of the same owner; False if none."""
    target = (
        await find_active_pack(
            tenant_id=item.tenant_id,
            owner_user_id=entry.user_id,
            owner_workspace_id=entry.workspace_id,
            asset=item.asset,
            variant=item.variant,
            exclude={entry.uid},
            allow_trial=allows_trial(item.asset, item.meta_data),
            lockable=plan.lockable,
        )
        if allow
        else None
    )
    if target is None:
        plan.no_active_pack.append(entry.uid)
        warn_no_active_pack(usage_id=item.uid, entry_id=entry.uid, amount=amount)
        return False
    leftover = add_to_pack(await plan.leftover_of(target), target, item.asset, amount)
    plan.put(target.uid, -amount, leftover)
    plan.redirected[entry.uid] = {"to": target.uid, "amount": str(amount)}
    return True


async def _plan_wallet(
    item: Usage, entry: Enrollment, amount: Decimal, key: str
) -> str | None:
    """
    Rule 2: make the wallet of this refund hold exactly ``amount``.

    The wallet of an earlier attempt is reused (or topped up) by its key. A
    wallet that exists although the plan now has none, or a larger one, means
    the allocation changed under us: fail loudly instead of creating value twice.
    """
    wallet_key = f"refund-paid:{key}"
    if amount <= 0:
        if await _wallet_group(item.tenant_id, wallet_key):
            raise RefundConflictError(
                f"{wallet_key} has a wallet pack but the refund plan has none"
            )
        return None
    packs = await grant_wallet_coins(
        tenant_id=item.tenant_id,
        user_id=item.user_id,
        workspace_id=item.workspace_id,
        asset=item.asset,
        amount=amount,
        variant=entry.variant,
        key=wallet_key,
        meta_data={"charge": item.uid, "entry": entry.uid},
    )
    return packs[0].uid


async def _build(
    item: Usage,
    entries: dict[str, Enrollment],
    cancel_key: str,
    *,
    allow: bool,
    lockable: set[str] | None = None,
) -> ReversalPlan:
    plan = ReversalPlan(lockable=lockable)
    now = datetime.now()
    for consumption in item.consumptions:
        entry = entries.get(consumption.enrollment_id)
        if not entry:
            continue
        key = f"{cancel_key}:{entry.uid}"
        unusable = is_unusable(entry, now)
        if unusable and await _redirect_expired(
            plan, item, entry, consumption.amount, allow=allow
        ):
            plan.returned += consumption.amount
            await _plan_wallet(item, entry, Decimal(0), key)
            continue
        leftover, kept = refund_entry(
            await plan.leftover_of(entry), entry, item.asset, consumption.amount
        )
        wallet_amount = Decimal(0)
        if kept and kept["reason"] == INVOICED:
            # Not credited here: recorded with the invoice, flagged, warned.
            kept["manual_credit_needed"] = "true"
            plan.manual_credit = True
            wallet_amount = Decimal(kept.get("wallet_amount", "0"))
            warn_manual_credit(
                usage_id=item.uid,
                entry_id=entry.uid,
                invoice_id=kept["invoice_id"],
                amount=Decimal(kept["amount"]),
            )
        elif kept:
            wallet_amount = Decimal(kept["amount"])
            kept["given_as"] = "wallet"
        owed = Decimal(kept["amount"]) if kept and kept["reason"] == INVOICED else 0
        if unusable:
            plan.unusable += consumption.amount
        else:
            plan.manual += owed
            plan.returned += consumption.amount - owed
        wallet_id = await _plan_wallet(item, entry, wallet_amount, key)
        if kept and wallet_id:
            kept["wallet_entry_id"] = wallet_id
        if kept:
            plan.not_given_back[entry.uid] = kept
        await close_credit_entry(entry)
        plan.put(entry.uid, -consumption.amount, leftover)
    return plan


async def pack_is_active(tenant_id: str, pack_id: str) -> bool:
    """Whether a pack can be drawn from right now (exists, active, not expired)."""
    pack = await Enrollment.find_one({"tenant_id": tenant_id, "uid": pack_id})
    return not (
        pack is None
        or pack.is_deleted
        or pack.status != "active"
        or (pack.expire_at is not None and pack.expire_at <= datetime.now())
    )


async def _targets_still_active(plan: ReversalPlan, tenant_id: str) -> bool:
    """Whether every pack that gets redirected coins is still active right now."""
    return all([
        await pack_is_active(tenant_id, moved["to"])
        for moved in plan.redirected.values()
    ])


async def plan_reversal(
    *,
    tenant_id: str,
    item: Usage,
    cancel_key: str,
    lockable: set[str] | None = None,
) -> ReversalPlan:
    """
    Work out the reversal of ``item`` and make the side records it needs.

    Call it under the usage locks of the user, the entries and the workspace.
    Every side record has a key derived from ``cancel_key``, so a retry after
    a crash reuses it. Closing a credit entry happens here too, before the
    reversal is saved: a crash in between leaves a closed entry (harmless),
    never refunded coins that can be spent.

    The chosen packs are checked once more right before the plan is returned
    (the caller saves the reversal next). A pack that expired meanwhile is
    replaced; after three tries the original pack is credited instead. This
    protection is best-effort: a pack can still expire in the short time
    between this check and the save of the reversal (no transaction spans the
    two), and then the coins sit on an expired pack until someone notices.
    """
    entries = {
        e.uid: e
        for e in await Enrollment.find({
            "uid": {"$in": [c.enrollment_id for c in item.consumptions]},
        }).to_list()  # deleted packs too: their coins must not vanish
    }
    for _ in range(3):
        plan = await _build(item, entries, cancel_key, allow=True, lockable=lockable)
        if await _targets_still_active(plan, tenant_id):
            return plan
    return await _build(item, entries, cancel_key, allow=False, lockable=lockable)
