"""
Fourth review of PR #13: a move ledger across hops, the live cancel's cache
protocol in the repair, billing-owner scoped evidence, coins counted once,
obligations that outlive the date window (and a way to resolve them), no raw
ids in the default output, and the built-in self-check.
"""

import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from apps.billing.enrollment_side_effects import apply_gift_side_effects
from apps.enrollment import leftover_cache
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import Bundle
from apps.usage import repair_refunds
from apps.usage.services import create_usage
from tests.test_cancel_restores_balance import USER, _charge, _pack, _snapshot
from tests.test_cancel_restores_balance import tenant as tenant_fixture
from tests.test_repair_refunds import _old_reversal, _pay, _run

tenant = tenant_fixture

D = Decimal


async def _avail(pack: Enrollment) -> Decimal:
    fresh = await Enrollment.find_one({"uid": pack.uid})
    return sum((b.quota for b in await fresh.get_leftover_bundles(fresh=True)), D(0))


def _numbers(owed: dict) -> dict[str, Decimal]:
    return {k: D(v) for k, v in owed.items()}


def _stale_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    real = Enrollment.get_leftover_bundles_map

    async def stale(cls_or_list: object, *args: object, **kwargs: object) -> dict:
        out = await real(cls_or_list, *args, **kwargs)
        return {k: [Bundle(asset="coin", quota=D(999))] for k in out}

    monkeypatch.setattr(Enrollment, "get_leftover_bundles_map", stale)


# ----------------------------------------------- 1. the move ledger across hops


@pytest.mark.asyncio
async def test_a_coin_is_never_moved_twice_across_two_hops_and_two_items(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = await _pack(tenant, "4", expire_at=datetime.now() + timedelta(days=1))
    a = await _charge(tenant, "2", 83001)
    b = await _charge(tenant, "3", 83002)  # 2 from P (drained), 1 on credit
    await _old_reversal(a)
    await _old_reversal(b)
    q = await _pack(tenant, "0.0001", expire_at=datetime.now() + timedelta(days=2))
    r = await _pack(tenant, "0.0001", expire_at=datetime.now() + timedelta(days=3))
    with monkeypatch.context() as m:
        _stale_cache(m)
        await _run(tenant, apply=True)  # both corrected on P, unverified
    assert await _avail(p) == 4
    spend = await create_usage(
        tenant_id=tenant,
        user_id=USER,
        asset="coin",
        amount=D(3),
        enrollment_id=p.uid,
        idempotency_key="spend-83003",
    )
    await spend.save()  # 1 coin of the 4 is left on P
    await p.set({"expire_at": datetime.now() - timedelta(seconds=1)})
    with monkeypatch.context() as m:
        _stale_cache(m)
        await _run(tenant, apply=True)  # that coin moves P -> Q (once), unverified
    assert await _avail(q) == D("1.0001")
    await q.set({"expire_at": datetime.now() - timedelta(seconds=1)})

    await _run(tenant, apply=True)  # Q -> R
    _, last = await _run(tenant, apply=True)

    assert await _avail(r) == D("1.0001")  # the one coin, not two
    assert repair_refunds.exit_code(last) == 0


@pytest.mark.asyncio
async def test_the_second_hop_of_one_item_keeps_the_first_hops_accounting(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item A hops P -> Q -> R before item B is looked at again."""
    p = await _pack(tenant, "4", expire_at=datetime.now() + timedelta(days=1))
    a = await _charge(tenant, "2", 83011)
    b = await _charge(tenant, "3", 83012)
    reversal_a = await _old_reversal(a)
    await _old_reversal(b)
    q = await _pack(tenant, "0.0001", expire_at=datetime.now() + timedelta(days=2))
    r = await _pack(tenant, "0.0001", expire_at=datetime.now() + timedelta(days=3))
    with monkeypatch.context() as m:
        _stale_cache(m)
        await _run(tenant, apply=True)
    spend = await create_usage(
        tenant_id=tenant,
        user_id=USER,
        asset="coin",
        amount=D(3),
        enrollment_id=p.uid,
        idempotency_key="spend-83013",
    )
    await spend.save()
    await p.set({"expire_at": datetime.now() - timedelta(seconds=1)})
    with monkeypatch.context() as m:
        _stale_cache(m)
        await repair_refunds._apply(reversal_a, p.uid, "hop-1")  # P -> Q
    await q.set({"expire_at": datetime.now() - timedelta(seconds=1)})
    await repair_refunds._apply(reversal_a, p.uid, "hop-2")  # Q -> R

    await _run(tenant, apply=True)  # now item B is looked at again
    await _run(tenant, apply=True)

    assert await _avail(r) == D("1.0001")  # the one unspent coin, once


# ------------------------------------------- 2. the cache protocol of the live cancel


@pytest.mark.asyncio
async def test_the_repair_clears_a_poisoned_cache_entry(
    tenant: str, leftover_redis: object
) -> None:
    p = await _pack(tenant, "5")
    await _old_reversal(await _charge(tenant, "8", 81001))  # 5 pack + 3 credit
    await leftover_redis.hset(
        leftover_cache.KEY_PREFIX + p.uid,
        mapping={
            "ts": str(leftover_cache.usage_ts(datetime.now() + timedelta(days=1))),
            "v": '[{"asset":"coin","quota":"999"}]',
        },
    )

    _, first = await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    assert await _avail(p) == 5
    fresh = await Enrollment.find_one({"uid": p.uid})
    shown = await fresh.get_leftover_bundles()  # the cache-first read (display)
    assert sum((b.quota for b in shown), D(0)) == 5  # not the poisoned 999
    assert repair_refunds.exit_code(second) == 0, first


@pytest.mark.asyncio
async def test_a_repair_stops_unverified_when_the_cache_cannot_be_cleared(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _pack(tenant, "5")
    charge = await _charge(tenant, "8", 81011)
    await _old_reversal(charge)

    async def down(ids: list[str]) -> bool:
        await asyncio.sleep(0)
        return False

    with monkeypatch.context() as m:
        m.setattr(leftover_cache, "invalidate", down)
        _, first = await _run(tenant, apply=True)
    assert repair_refunds.exit_code(first) == 1  # not done, not hidden

    _, second = await _run(tenant, apply=True)  # Redis is back
    assert repair_refunds.exit_code(second) == 0
    assert (await _snapshot(tenant))[1] == 0


# ------------------------------------------------ 3. evidence of the billing owner


@pytest.mark.asyncio
async def test_a_team_gift_does_not_taint_a_personal_money_payment(
    tenant: str,
) -> None:
    charge = await _charge(tenant, "3", 81002)
    await _old_reversal(charge)
    await _pay(tenant, "3")
    await _charge(tenant, "2", 81022, workspace_id="team-other")
    gift = await _pack(tenant, "2", workspace_id="team-other")
    await apply_gift_side_effects(gift, tenant_id=tenant)

    rows, _ = await _run(tenant, apply=True)

    row = next(r for r in rows if r.get("charge") == charge.uid)
    assert row["settled_by"] == "payment"
    assert (await _snapshot(tenant))[0] == 3  # the wallet got the paid coins


# ---------------------------------------------------- 4. coins counted exactly once


@pytest.mark.asyncio
async def test_a_fully_gift_settled_refund_is_counted_once(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "3", 81003))
    await apply_gift_side_effects(await _pack(tenant, "3"), tenant_id=tenant)

    _, summary = await _run(tenant)

    bucket = summary["totals"]["owner_decision:gift_settled"]
    assert (bucket["count"], D(bucket["coins"])) == (1, D(3))
    assert _numbers(summary["owed"]) == {"owner_decision:gift_settled": D(3)}


async def _fixture_credit_unpaid(t: str) -> None:
    await _old_reversal(await _charge(t, "4.5", 81101))


async def _fixture_credit_money(t: str) -> None:
    await _old_reversal(await _charge(t, "4.5", 81102))
    await _pay(t, "1")


async def _fixture_credit_gift_part(t: str) -> None:
    await _old_reversal(await _charge(t, "4.5", 81103))
    await apply_gift_side_effects(await _pack(t, "1"), tenant_id=t)


async def _fixture_credit_gift_full(t: str) -> None:
    await _old_reversal(await _charge(t, "3", 81104))
    await apply_gift_side_effects(await _pack(t, "3"), tenant_id=t)


async def _fixture_invoiced(t: str) -> None:
    from apps.billing.invoice_services import issue_monthly_invoices

    charge = await _charge(t, "4.5", 81105)
    await _pay(t, "1")
    await issue_monthly_invoices(tenant_id=t, force=True)
    await _old_reversal(charge)


async def _fixture_two_on_pack(t: str) -> None:
    await _pack(t, "4")
    first = await _charge(t, "2", 81106)
    second = await _charge(t, "3", 81107)  # drains the pack: both refunds are lost
    await _old_reversal(first)
    await _old_reversal(second)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture",
    [
        _fixture_credit_unpaid,
        _fixture_credit_money,
        _fixture_credit_gift_part,
        _fixture_credit_gift_full,
        _fixture_invoiced,
        _fixture_two_on_pack,
    ],
)
async def test_every_coin_is_in_exactly_one_disposition(
    tenant: str, fixture: object
) -> None:
    await fixture(tenant)

    rows, summary = await _run(tenant)

    item_rows = [r for r in rows if r.get("action") in {"repair", "owner_decision"}]
    assert item_rows
    for row in item_rows:
        parts = ("restored", "wallet_auto", "wallet_owner_decision", "manual_credit")
        assert sum(D(row.get(k, "0")) for k in parts) == D(row["missing"]), row
    # The totals count each row's coins once.
    assert sum(D(v["coins"]) for v in summary["totals"].values()) == sum(
        D(r["missing"]) for r in rows if "missing" in r
    )


# ------------------------------------- 5. obligations outlive the date window


async def _outside_window(tenant_id: str, *, apply: bool = False) -> dict:
    return await repair_refunds.run(
        days=30,
        tenant_id=tenant_id,
        apply=apply,
        invoices_paused=apply,
        now=datetime.now() + timedelta(days=31),
        emit=lambda _: None,
    )


@pytest.mark.asyncio
async def test_an_owed_coin_stays_visible_after_the_window_until_resolved(
    tenant: str,
) -> None:
    charge = await _charge(tenant, "4.5", 81004)
    await _old_reversal(charge)
    await apply_gift_side_effects(await _pack(tenant, "1"), tenant_id=tenant)
    _, first = await _run(tenant, apply=True)
    assert repair_refunds.exit_code(first) == 3

    later = await _outside_window(tenant)
    assert repair_refunds.exit_code(later) == 3
    assert _numbers(later["owed"]) == {"owner_decision:gift_settled": D(1)}

    rows: list[dict] = []
    await repair_refunds.run(days=30, tenant_id=tenant, emit=rows.append)
    item = next(r["item"] for r in rows if "item" in r and r.get("charge") is None)
    resolved = await repair_refunds.resolve(
        tenant_id=tenant, item_ref=item, note="gift was the compensation"
    )
    assert resolved == 1
    assert repair_refunds.exit_code(await _outside_window(tenant)) == 0


@pytest.mark.asyncio
async def test_a_fully_skipped_item_is_remembered_by_an_apply(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "3", 81014))
    await apply_gift_side_effects(await _pack(tenant, "3"), tenant_id=tenant)
    _, first = await _run(tenant, apply=True)
    assert repair_refunds.exit_code(first) == 3

    later = await _outside_window(tenant)

    assert _numbers(later["owed"]) == {"owner_decision:gift_settled": D(3)}
    assert repair_refunds.exit_code(later) == 3


# --------------------------------------------------------- 6. no raw ids by default


@pytest.mark.asyncio
async def test_the_ledger_does_not_leak_raw_ids(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    await _old_reversal(await _charge(tenant, "2", 81006))
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    target = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=1))
    await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=2))
    with monkeypatch.context() as m:
        _stale_cache(m)
        await _run(tenant, apply=True)
    await target.set({"expire_at": datetime.now() - timedelta(seconds=1)})
    await _run(tenant, apply=True)
    lines: list[dict] = []

    await repair_refunds.run(days=30, tenant_id=tenant, emit=lines.append)

    text = json.dumps(lines)
    for pack in (old, target):
        assert pack.uid not in text


# ------------------------------------------------------------- the self-check


@pytest.mark.asyncio
async def test_apply_prints_and_passes_the_self_check(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "4.5", 81201))
    await _pay(tenant, "1")
    lines: list[dict] = []

    summary = await repair_refunds.run(
        days=30,
        tenant_id=tenant,
        apply=True,
        invoices_paused=True,
        emit=lines.append,
    )

    check = summary["selfcheck"]
    assert check["ok"] is True
    assert set(check) >= {"before", "after", "ok"}
    printed = [line for line in lines if "selfcheck" in line]
    assert printed
    (user,) = check["after"]
    assert user.startswith("u_")
    assert check["after"][user]["restored"] == "4.5"
    assert check["after"][user]["expected"] == "4.5"
    assert repair_refunds.exit_code(summary) == 0


@pytest.mark.asyncio
async def test_a_broken_invariant_makes_apply_exit_non_zero(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "4.5", 81202))
    await _pay(tenant, "1")
    await _run(tenant, apply=True)
    for pack in await Enrollment.find({
        "tenant_id": tenant,
        "meta_data.wallet_refund": True,
    }).to_list():
        await pack.delete()  # coins that should exist are gone

    summary = await repair_refunds.run(
        days=30,
        tenant_id=tenant,
        apply=True,
        invoices_paused=True,
        emit=lambda _: None,
    )

    assert summary["selfcheck"]["ok"] is False
    assert repair_refunds.exit_code(summary) == 4
