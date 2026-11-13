"""The one-time repair of refunds that gave nothing back (apps.usage.repair_refunds)."""

import asyncio
from decimal import Decimal

import httpx
import pytest

from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import Bundle
from apps.usage import repair_refunds
from apps.usage.models import Usage
from apps.usage.schemas import UsageConsumption
from tests.conftest import uid
from tests.test_cancel_restores_balance import (
    USER,
    _cancel,
    _charge,
    _pack,
    _settle,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture

# The same postpaid tenant fixture as the cancel tests.
tenant = tenant_fixture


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
        days=30, tenant_id=tenant_id, apply=apply, emit=rows.append
    )
    return [r for r in rows if "summary" not in r], summary


@pytest.mark.asyncio
async def test_dry_run_lists_the_missing_coins_and_changes_nothing(tenant: str) -> None:
    usage = await _charge(tenant, "0.022", 95301)
    await _old_reversal(usage)
    usages_before = await Usage.find({"user_id": USER}).count()
    debt_before = await _snapshot(tenant)

    rows, summary = await _run(tenant)

    [row] = [r for r in rows if r["charge"] == usage.uid]
    assert (row["action"], Decimal(row["missing"])) == ("repair", Decimal("0.022"))
    assert row["user_prefix"] == USER[:8]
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
async def test_a_paid_or_invoiced_entry_is_left_for_the_owner(tenant: str) -> None:
    paid = await _charge(tenant, "1.2", 95304)
    await _settle(tenant, "1.2")
    await _old_reversal(paid)
    billed = await _charge(tenant, "2.4", 95305)
    entry = await Enrollment.find_one({"uid": billed.consumptions[0].enrollment_id})
    await entry.set({"invoice_id": uid(95399)})
    await _old_reversal(billed)
    debt = await _snapshot(tenant)

    rows, _ = await _run(tenant, apply=True)

    why = {r["charge"]: (r["action"], r.get("why")) for r in rows}
    assert why[paid.uid] == ("owner_decision", "paid")
    assert why[billed.uid] == ("owner_decision", "invoiced")
    assert await _snapshot(tenant) == debt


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
    """A failed cache write must not pass the read-back check."""
    from apps.enrollment import leftover_cache

    usage = await _charge(tenant, "4.5", 95309)
    await _old_reversal(usage)
    entry_id = usage.consumptions[0].enrollment_id
    await Enrollment.get_leftover_bundles_map([
        await Enrollment.find_one({"uid": entry_id})
    ])  # the old leftover is now cached

    async def failing_write(entries: dict) -> None:
        await asyncio.sleep(0)  # the write is lost, like a Redis error

    monkeypatch.setattr(leftover_cache, "set_many", failing_write)

    rows, summary = await _run(tenant, apply=True)

    [row] = [r for r in rows if r["charge"] == usage.uid]
    assert (row["applied"], row["verified"]) == (True, False)
    assert summary["totals"]["repaired_unverified"]["count"] == 1
