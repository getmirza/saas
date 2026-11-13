"""The one-time repair of refunds that gave nothing back (apps.usage.repair_refunds)."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from apps.billing.invoice_services import issue_monthly_invoices
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import Bundle
from apps.usage import repair_refunds
from apps.usage.models import Usage
from apps.usage.schemas import UsageConsumption
from tests.test_cancel_restores_balance import (
    USER,
    _cancel,
    _charge,
    _pack,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture

# The same postpaid tenant fixture as the cancel tests.
tenant = tenant_fixture


async def _pay(tenant_id: str, amount: str | Decimal) -> Decimal:
    """A money payment: settles debt AND leaves the payment record the product
    writes, which the repair needs as evidence that money was paid."""
    from apps.billing.payment_history import record_payment
    from apps.billing.settlement import settle_borrowed_debt

    applied = await settle_borrowed_debt(
        tenant_id=tenant_id, user_id=USER, asset="coin", amount=Decimal(amount)
    )
    if applied > 0:
        await record_payment(
            tenant_id=tenant_id,
            user_id=USER,
            asset="coin",
            amount=applied,
            settled_debt=applied,
        )
    return applied


async def _settle(tenant_id: str, amount: str | Decimal) -> None:
    await _pay(tenant_id, amount)


async def _old_reversal(usage: Usage) -> Usage:
    """A reversal as saas 0.1.19 wrote it: only bundles still present grow."""
    consumptions = []
    for consumption in usage.consumptions:
        entry = await Enrollment.find_one({"uid": consumption.enrollment_id})
        leftover = await entry.get_leftover_bundles()
        for bundle in leftover:
            if bundle.asset == usage.asset:
                bundle.quota += consumption.amount
        consumptions.append(
            UsageConsumption(
                enrollment_id=entry.uid,
                amount=-consumption.amount,
                leftover_bundles=leftover,
            )
        )
    reversal = Usage(
        tenant_id=usage.tenant_id,
        user_id=usage.user_id,
        workspace_id=usage.workspace_id,
        asset=usage.asset,
        amount=usage.amount,
        consumptions=consumptions,
        idempotency_key=f"cancel:{usage.uid}",
    )
    await reversal.save()
    return reversal


async def _run(tenant_id: str, *, apply: bool = False) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    summary = await repair_refunds.run(
        days=30,
        tenant_id=tenant_id,
        apply=apply,
        invoices_paused=apply,
        show_ids=True,
        emit=rows.append,
    )
    return [
        r for r in rows if not ({"summary", "run", "selfcheck"} & set(r))
    ], summary


@pytest.mark.asyncio
async def test_dry_run_lists_the_missing_coins_and_changes_nothing(tenant: str) -> None:
    usage = await _charge(tenant, "0.022", 95301)
    await _old_reversal(usage)
    usages_before = await Usage.find({"user_id": USER}).count()
    debt_before = await _snapshot(tenant)

    rows, summary = await _run(tenant)

    [row] = [r for r in rows if r["charge"] == usage.uid]
    assert (row["action"], Decimal(row["missing"])) == ("repair", Decimal("0.022"))
    assert row["user"].startswith("u_") and USER[:8] not in str(row["user"])
    assert summary["mode"] == "dry_run"
    assert await Usage.find({"user_id": USER}).count() == usages_before
    assert await _snapshot(tenant) == debt_before


@pytest.mark.asyncio
async def test_apply_clears_the_debt_once_and_closes_the_entry(tenant: str) -> None:
    before = await _snapshot(tenant)
    usage = await _charge(tenant, "4.5", 95302)
    await _old_reversal(usage)
    assert (await _snapshot(tenant))[1] == before[1] + Decimal("4.5")

    rows, summary = await _run(tenant, apply=True)
    again, _ = await _run(tenant, apply=True)

    [row] = [r for r in rows if r["charge"] == usage.uid]
    assert row["applied"] is True and row["verified"] is True
    assert summary["totals"]["repaired"]["count"] == 1
    assert await _snapshot(tenant) == before
    entry = await Enrollment.find_one({"uid": usage.consumptions[0].enrollment_id})
    assert entry.status == "inactive"
    [rerun] = [r for r in again if r["charge"] == usage.uid]
    assert rerun.get("why") == "already_repaired"
    fixes = await Usage.find({"idempotency_key": {"$regex": "^refund-repair:"}}).count()
    assert fixes == 1


@pytest.mark.asyncio
async def test_apply_gives_back_a_pack_the_usage_emptied(tenant: str) -> None:
    await _pack(tenant, "5")
    before = await _snapshot(tenant)
    usage = await _charge(tenant, "8", 95303)  # 5 from the pack, 3 on credit
    await _old_reversal(usage)

    rows, _ = await _run(tenant, apply=True)

    assert {r["action"] for r in rows if r["charge"] == usage.uid} == {"repair"}
    assert await _snapshot(tenant) == before


@pytest.mark.asyncio
async def test_a_reversal_that_is_no_longer_latest_is_not_rewritten(
    tenant: str,
) -> None:
    usage = await _charge(tenant, "1", 95306)
    reversal = await _old_reversal(usage)
    entry_id = usage.consumptions[0].enrollment_id
    later = Usage(
        tenant_id=tenant,
        user_id=USER,
        asset="coin",
        amount=Decimal(0),
        consumptions=[
            UsageConsumption(
                enrollment_id=entry_id,
                amount=Decimal(0),
                leftover_bundles=[Bundle(asset="coin", quota=Decimal(0))],
            )
        ],
    )
    later.created_at = reversal.created_at.replace(year=reversal.created_at.year + 1)
    await later.save()

    rows, _ = await _run(tenant, apply=True)

    [row] = [r for r in rows if r["charge"] == usage.uid]
    assert (row["action"], row["why"]) == ("owner_decision", "reversal_not_latest")


@pytest.mark.asyncio
async def test_a_refund_made_by_the_fixed_cancel_needs_nothing(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "0.5", 95307)
    await _cancel(authenticated_client, usage)

    rows, _ = await _run(tenant)

    assert {r["action"] for r in rows if r["charge"] == usage.uid} == {"ok"}


def test_apply_refuses_to_run_while_invoices_may_run() -> None:
    assert repair_refunds.main(["--days", "45", "--apply"]) == 2


@pytest.mark.asyncio
async def test_an_old_double_credit_is_reported_not_hidden(tenant: str) -> None:
    """The old cancel credited every coin bundle of a pack; that excess is listed."""
    await _pack(
        tenant,
        "0",
        bundles=[
            Bundle(asset="coin", quota=Decimal(4)),
            Bundle(asset="coin", quota=Decimal(6)),
        ],
    )
    usage = await _charge(tenant, "3", 95308)
    await _old_reversal(usage)

    rows, _ = await _run(tenant, apply=True)

    [row] = [r for r in rows if r["charge"] == usage.uid]
    assert (row["action"], row["why"], Decimal(row["missing"])) == (
        "owner_decision",
        "over_credited",
        Decimal(-3),
    )


@pytest.mark.asyncio
async def test_a_stale_cached_leftover_is_reported_as_unverified(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A stale cache entry is cleared by the repair (the live cancel's protocol);
    when Redis cannot be cleared the item stays unverified, never "done".
    """
    from apps.enrollment import leftover_cache

    usage = await _charge(tenant, "4.5", 95309)
    await _old_reversal(usage)
    entry_id = usage.consumptions[0].enrollment_id
    await Enrollment.get_leftover_bundles_map([
        await Enrollment.find_one({"uid": entry_id})
    ])  # the old leftover is now cached

    async def cannot_clear(ids: list[str]) -> bool:
        await asyncio.sleep(0)
        return False  # Redis is unreachable

    with monkeypatch.context() as m:
        m.setattr(leftover_cache, "invalidate", cannot_clear)
        rows, summary = await _run(tenant, apply=True)

    [row] = [r for r in rows if r["charge"] == usage.uid]
    assert (row["applied"], row["verified"]) == (True, False)
    assert summary["totals"]["repaired_unverified"]["count"] == 1
    _, again = await _run(tenant, apply=True)  # Redis is back: finished and clean
    assert "repaired_unverified" not in again["totals"]


# ---- the owner's three rules, applied to old refunds


def _only(rows: list[dict], usage: Usage) -> dict:
    [row] = [r for r in rows if r["charge"] == usage.uid]
    return row


@pytest.mark.asyncio
async def test_rule_1_an_invoiced_old_refund_is_listed_and_left_alone(
    tenant: str,
) -> None:
    from apps.billing.invoice_models import Invoice

    usage = await _charge(tenant, "2.4", 95305)
    await issue_monthly_invoices(tenant_id=tenant, force=True)
    entry = await Enrollment.find_one({"uid": usage.consumptions[0].enrollment_id})
    invoice = await Invoice.find_one({"uid": entry.invoice_id})
    await _old_reversal(usage)
    debt = await _snapshot(tenant)
    usages = await Usage.find({"user_id": USER}).count()

    rows, _ = await _run(tenant, apply=True)

    row = _only(rows, usage)
    assert (row["action"], row["why"], row["invoice_id"]) == (
        "owner_decision",
        "invoiced",
        invoice.uid,
    )
    assert await _snapshot(tenant) == debt
    assert await Usage.find({"user_id": USER}).count() == usages
    assert (await Invoice.find_one({"uid": invoice.uid})).coin_amount == Decimal("2.4")
    await invoice.delete()


@pytest.mark.asyncio
async def test_a_successful_live_paid_cancel_is_not_refunded_again(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4", 95320)
    await _settle(tenant, "4")
    await _cancel(authenticated_client, usage)  # wallet pack of 4 by the live cancel

    dry, _ = await _run(tenant)
    rows, _ = await _run(tenant, apply=True)

    assert _only(dry, usage)["action"] == "ok"
    assert _only(rows, usage)["action"] == "ok"
    wallets = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": USER,
        "meta_data.wallet_refund": True,
    }).to_list()
    assert [w.bundles[0].quota for w in wallets] == [Decimal(4)]


@pytest.mark.asyncio
async def test_a_successful_live_partly_paid_cancel_is_not_refunded_again(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 95321)
    await _settle(tenant, "1")
    await _cancel(authenticated_client, usage)

    rows, _ = await _run(tenant, apply=True)

    assert _only(rows, usage)["action"] == "ok"
    wallets = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": USER,
        "meta_data.wallet_refund": True,
    }).to_list()
    assert [w.bundles[0].quota for w in wallets] == [Decimal(1)]
    assert await _snapshot(tenant) == (Decimal(1), Decimal(0), Decimal(101))


@pytest.mark.asyncio
async def test_an_old_wallet_refund_for_the_same_charge_is_reconciled_not_doubled(
    tenant: str,
) -> None:
    """A wallet pack of the live key with a smaller amount is topped up once."""
    from apps.usage import refunds

    usage = await _charge(tenant, "4.5", 95322)
    entry = usage.consumptions[0].enrollment_id
    await _settle(tenant, "1")
    await _old_reversal(usage)
    await refunds.grant_wallet_coins(
        tenant_id=tenant,
        user_id=USER,
        workspace_id=None,
        asset="coin",
        amount=Decimal(1),
        variant=None,
        key=f"refund-paid:cancel:{usage.uid}:{entry}",
    )
    await _settle(tenant, "3.5")

    await _run(tenant, apply=True)
    await _run(tenant, apply=True)

    wallets = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": USER,
        "meta_data.wallet_refund": True,
    }).to_list()
    assert sum(w.bundles[0].quota for w in wallets) == Decimal("4.5")


@pytest.mark.asyncio
async def test_rule_2_a_paid_old_refund_goes_to_the_wallet_once(tenant: str) -> None:
    usage = await _charge(tenant, "1.2", 95304)
    await _settle(tenant, "1.2")
    await _old_reversal(usage)

    dry, _ = await _run(tenant)
    rows, _ = await _run(tenant, apply=True)
    again, _ = await _run(tenant, apply=True)

    assert _only(dry, usage)["kind"] == "wallet"
    assert _only(rows, usage)["applied"] is True
    assert _only(again, usage).get("why") == "already_repaired"
    wallets = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": USER,
        "meta_data.wallet_refund": True,
    }).to_list()
    assert [w.bundles[0].quota for w in wallets] == [Decimal("1.2")]
    assert await _snapshot(tenant) == (Decimal("1.2"), Decimal(0), Decimal("101.2"))


@pytest.mark.asyncio
async def test_rule_2_a_partly_paid_old_refund_clears_the_rest_and_pays_the_paid_part(
    tenant: str,
) -> None:
    usage = await _charge(tenant, "4.5", 95310)
    await _settle(tenant, "1")
    await _old_reversal(usage)

    await _run(tenant, apply=True)
    await _run(tenant, apply=True)

    wallets = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": USER,
        "meta_data.wallet_refund": True,
    }).to_list()
    assert [w.bundles[0].quota for w in wallets] == [Decimal(1)]
    assert await _snapshot(tenant) == (Decimal(1), Decimal(0), Decimal(101))


async def _expired_drained_pack(tenant: str, charge_key: int) -> Usage:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", charge_key)
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    return usage


async def _leftover_of(pack: Enrollment) -> Decimal:
    fresh = await Enrollment.find_one({"uid": pack.uid})
    return sum((b.quota for b in await fresh.get_leftover_bundles()), Decimal(0))


@pytest.mark.asyncio
async def test_rule_3_an_old_refund_on_an_expired_pack_goes_to_the_soonest_active_pack(
    tenant: str,
) -> None:
    usage = await _expired_drained_pack(tenant, 95311)
    await _old_reversal(usage)
    never = await _pack(tenant, "1")
    soon = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=2))
    later = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=9))

    dry, _ = await _run(tenant)
    await _run(tenant, apply=True)
    await _run(tenant, apply=True)  # repeat: once

    assert _only(dry, usage)["kind"] == "active_pack"
    assert [await _leftover_of(p) for p in (never, soon, later)] == [
        Decimal(1),
        Decimal(3),
        Decimal(1),
    ]


@pytest.mark.asyncio
async def test_rule_3_with_no_active_pack_the_original_pack_is_repaired_as_before(
    tenant: str,
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "3", 95312)  # 2 from the pack, 1 on credit
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    await _old_reversal(usage)  # the drained pack is dropped: nothing went back

    rows, _ = await _run(tenant, apply=True)

    [row] = [r for r in rows if r["entry"] == old.uid]
    assert (row["kind"], row["warning"], row["applied"]) == (
        "clear_debt",
        "no_active_pack",
        True,
    )
    assert await _leftover_of(old) == Decimal(2)


@pytest.mark.asyncio
async def test_a_refund_by_the_fixed_cancel_without_active_pack_is_not_moved_later(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _expired_drained_pack(tenant, 95313)
    await _cancel(authenticated_client, usage)
    later = await _pack(tenant, "1")  # bought after the refund

    rows, _ = await _run(tenant, apply=True)

    assert _only(rows, usage)["action"] == "ok"
    assert await _leftover_of(later) == Decimal(1)


# ---- third review: crash safety and expiry in the repair


@pytest.mark.asyncio
async def test_a_crash_after_the_repair_usage_never_leaves_a_spendable_credit(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    charge = await _charge(tenant, "4.5", 95330)
    entry_id = charge.consumptions[0].enrollment_id
    reversal = await _old_reversal(charge)
    original = Usage.save
    fired = False

    async def crash_after_save(self: Usage, *args: object, **kwargs: object) -> object:
        nonlocal fired
        result = await original(self, *args, **kwargs)
        if (self.idempotency_key or "").startswith("refund-repair:") and not fired:
            fired = True
            raise RuntimeError("crash after the repair usage was saved")
        return result

    monkeypatch.setattr(Usage, "save", crash_after_save)
    with pytest.raises(RuntimeError):
        await repair_refunds._apply(reversal, entry_id, "test")
    await repair_refunds._apply(reversal, entry_id, "test")  # the retry

    entry = await Enrollment.find_one({"uid": entry_id})
    assert entry.status == "inactive"
    await _settle(tenant, "1")
    again = await _charge(tenant, "4.5", 95331)
    assert entry_id not in {c.enrollment_id for c in again.consumptions}
    assert (await _snapshot(tenant))[1] == Decimal("4.5")  # new debt, not free


@pytest.mark.asyncio
async def test_a_repair_saved_but_not_closed_is_finished_and_verified_on_retry(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-done repair (usage saved, entry still open) is finished by a rerun."""
    charge = await _charge(tenant, "4.5", 95332)
    entry_id = charge.consumptions[0].enrollment_id
    reversal = await _old_reversal(charge)

    async def never_closes(entry: Enrollment) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(repair_refunds, "close_credit_entry", never_closes)
    await repair_refunds._apply(reversal, entry_id, "test")
    assert (await Enrollment.find_one({"uid": entry_id})).status == "active"
    monkeypatch.undo()

    row = await repair_refunds._apply(reversal, entry_id, "test")

    assert row["verified"] is True
    assert (await Enrollment.find_one({"uid": entry_id})).status == "inactive"


async def _old_refund_on_expired_pack(
    tenant: str, key: int
) -> tuple[Enrollment, Usage]:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    charge = await _charge(tenant, "2", key)
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    return old, await _old_reversal(charge)


@pytest.mark.asyncio
async def test_repair_replaces_a_target_that_expired_after_it_was_chosen(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, reversal = await _old_refund_on_expired_pack(tenant, 95333)
    soon = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=1))
    later = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=2))
    original = repair_refunds.find_active_pack
    picked: list[str] = []

    async def expiring(**kwargs: object) -> Enrollment | None:
        found = await original(**kwargs)
        if found and not picked:
            picked.append(found.uid)
            await found.set({"expire_at": datetime.now() - timedelta(seconds=1)})
        return found

    monkeypatch.setattr(repair_refunds, "find_active_pack", expiring)

    row = await repair_refunds._apply(reversal, old.uid, "test")

    assert picked == [soon.uid]
    assert row["verified"] is True
    assert await _leftover_of(soon) == Decimal(1)
    assert await _leftover_of(later) == Decimal(3)


@pytest.mark.asyncio
async def test_repair_falls_back_to_the_original_pack_when_every_target_expires(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, reversal = await _old_refund_on_expired_pack(tenant, 95334)
    only = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=1))
    original = repair_refunds.find_active_pack

    async def always_expiring(**kwargs: object) -> Enrollment | None:
        found = await original(**kwargs)
        if found:
            await found.set({"expire_at": datetime.now() - timedelta(seconds=1)})
        return found

    monkeypatch.setattr(repair_refunds, "find_active_pack", always_expiring)

    row = await repair_refunds._apply(reversal, old.uid, "test")

    assert row["warning"] == "no_active_pack"
    assert await _leftover_of(only) == Decimal(1)  # never credited


@pytest.mark.asyncio
async def test_repair_does_not_report_verified_for_coins_that_are_unavailable(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, reversal = await _old_refund_on_expired_pack(tenant, 95335)
    target = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=1))
    original = Usage.save

    async def expire_while_saving(
        self: Usage, *args: object, **kwargs: object
    ) -> object:
        if (self.idempotency_key or "").startswith("refund-repair:"):
            await target.set({"expire_at": datetime.now() - timedelta(seconds=1)})
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Usage, "save", expire_while_saving)

    row = await repair_refunds._apply(reversal, old.uid, "test")

    assert (row["applied"], row["verified"]) == (True, False)
