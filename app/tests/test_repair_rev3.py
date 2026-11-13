"""
Second review of PR #13 (repair): no over-credit on re-runs, two lost refunds on
one pack, gift-settled entries, orphan markers, pseudonymised output, a
deterministic CLI, and reserved usage keys.
"""

import json
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import Bundle
from apps.usage import repair_refunds
from apps.usage.models import RefundRepairItem, Usage
from apps.usage.services import create_usage
from tests.test_cancel_restores_balance import (
    USER,
    _charge,
    _pack,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture
from tests.test_repair_refunds import _old_reversal, _pay, _run, _settle

tenant = tenant_fixture


async def _avail(pack_id: str) -> Decimal:
    pack = await Enrollment.find_one({"uid": pack_id})
    return sum((b.quota for b in await pack.get_leftover_bundles()), Decimal(0))


def _stale_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the product-side read disagree with the database (a cache blip)."""
    real = Enrollment.get_leftover_bundles_map

    async def stale(cls_or_list: object, *args: object, **kwargs: object) -> dict:
        out = await real(cls_or_list, *args, **kwargs)
        return {k: [Bundle(asset="coin", quota=Decimal(999))] for k in out}

    monkeypatch.setattr(Enrollment, "get_leftover_bundles_map", stale)


# ------------------------------------------------ 1. no over-credit on re-run


@pytest.mark.asyncio
async def test_a_rerun_moves_only_what_is_still_unspent(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack = await _pack(tenant, "5", expire_at=datetime.now() + timedelta(days=1))
    await _old_reversal(await _charge(tenant, "8", 97001))  # 5 pack + 3 credit
    other = await _pack(tenant, "0.0001", expire_at=datetime.now() + timedelta(days=5))
    with monkeypatch.context() as m:
        _stale_cache(m)
        _, first = await _run(tenant, apply=True)
    assert "repaired_unverified" in first["totals"]
    assert await _avail(pack.uid) == 5  # the refunded coins are back and spendable
    spend = await create_usage(
        tenant_id=tenant,
        user_id=USER,
        asset="coin",
        amount=Decimal(3),
        enrollment_id=pack.uid,
        idempotency_key="spend-97002",
    )
    await spend.save()
    await pack.set({"expire_at": datetime.now() - timedelta(seconds=1)})
    before = await _avail(other.uid)

    _, second = await _run(tenant, apply=True)
    _, third = await _run(tenant, apply=True)

    # Owed 5; the user already used 3 of them; only the 2 left are moved.
    assert await _avail(other.uid) - before == Decimal(2)
    assert repair_refunds.exit_code(third) == 0, (second, third)


@pytest.mark.asyncio
async def test_a_rerun_after_a_move_to_another_pack_moves_only_the_unspent_rest(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    await _old_reversal(await _charge(tenant, "2", 97011))
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    first_target = await _pack(
        tenant, "1", expire_at=datetime.now() + timedelta(days=1)
    )
    with monkeypatch.context() as m:
        _stale_cache(m)
        await _run(tenant, apply=True)  # 2 coins moved onto first_target (3)
    assert await _avail(first_target.uid) == 3
    spend = await create_usage(
        tenant_id=tenant,
        user_id=USER,
        asset="coin",
        amount=Decimal(3),
        enrollment_id=first_target.uid,
        idempotency_key="spend-97012",
    )
    await spend.save()
    await first_target.set({"expire_at": datetime.now() - timedelta(seconds=1)})
    second_target = await _pack(
        tenant, "0.0001", expire_at=datetime.now() + timedelta(days=3)
    )
    before = await _avail(second_target.uid)

    await _run(tenant, apply=True)
    await _run(tenant, apply=True)

    assert await _avail(second_target.uid) == before  # nothing was left to move


# ---------------------------------------- 2. two lost refunds on one pack


@pytest.mark.asyncio
async def test_two_lost_refunds_on_one_pack_are_both_repaired(tenant: str) -> None:
    pack = await _pack(tenant, "4")
    a = await _charge(tenant, "2", 97201)
    b = await _charge(tenant, "3", 97202)  # 2 from the pack, 1 on credit
    await _old_reversal(a)
    await _old_reversal(b)

    _, first = await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    assert await _avail(pack.uid) == 4  # both 2-coin refunds, once each
    assert (await _snapshot(tenant))[1] == Decimal(0)
    assert repair_refunds.exit_code(second) == 0, (first, second)


@pytest.mark.asyncio
async def test_an_item_that_is_not_repaired_makes_the_exit_non_zero(
    tenant: str,
) -> None:
    from apps.usage.schemas import UsageConsumption

    charge = await _charge(tenant, "1", 97211)
    reversal = await _old_reversal(charge)
    entry_id = charge.consumptions[0].enrollment_id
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
    later.created_at = reversal.created_at + timedelta(days=1)
    await later.save()

    rows, summary = await _run(tenant, apply=True)

    assert any(r.get("why") == "reversal_not_latest" for r in rows)
    assert repair_refunds.exit_code(summary) == 1


@pytest.mark.asyncio
async def test_a_deliberate_skip_gives_exit_3_not_0(tenant: str) -> None:
    charge = await _charge(tenant, "3", 97501)
    await _old_reversal(charge)
    entry = await Enrollment.find_one({"uid": charge.consumptions[0].enrollment_id})
    await entry.set({"invoice_id": "inv-x"})

    _, summary = await _run(tenant, apply=True)

    assert repair_refunds.exit_code(summary) == 3  # finished, but coins are owed


def test_the_checklist_does_not_promise_exit_0_while_coins_are_owed() -> None:
    text = repair_refunds.PRE_FLIGHT
    assert "until the exit code is 0" not in text
    assert "exit 3" in text.lower() or "exit code 3" in text.lower()


@pytest.mark.asyncio
async def test_a_partly_paid_invoiced_entry_splits_like_the_live_cancel(
    tenant: str,
) -> None:
    from apps.billing.invoice_services import issue_monthly_invoices

    charge = await _charge(tenant, "4.5", 97601)
    await _settle(tenant, "1")
    await issue_monthly_invoices(tenant_id=tenant, force=True)
    await _old_reversal(charge)

    rows, summary = await _run(tenant, apply=True)

    row = next(r for r in rows if r.get("charge") == charge.uid)
    assert row["kind"] == "wallet"
    assert (Decimal(row["wallet_coins"]), Decimal(row["manual_credit"])) == (
        Decimal(1),
        Decimal("3.5"),
    )
    assert (await _snapshot(tenant))[0] == Decimal(1)  # the paid part
    assert (await _snapshot(tenant))[1] == Decimal("3.5")  # the invoiced rest stays
    assert repair_refunds.exit_code(summary) == 3


# ------------------------------------------------- 3. gift-settled entries


@pytest.mark.asyncio
async def test_a_gift_settled_entry_is_not_repaired_automatically(tenant: str) -> None:
    from apps.billing.enrollment_side_effects import apply_gift_side_effects

    charge = await _charge(tenant, "4.5", 97101)
    await _old_reversal(charge)
    gift = await _pack(tenant, "4.5")
    await apply_gift_side_effects(gift, tenant_id=tenant)

    rows, summary = await _run(tenant, apply=True)

    row = next(r for r in rows if r.get("charge") == charge.uid)
    assert (row["action"], row["why"], row["settled_by"]) == (
        "owner_decision",
        "gift_settled",
        "gift",
    )
    wallets = await Enrollment.find({
        "tenant_id": tenant,
        "meta_data.wallet_refund": True,
    }).to_list()
    assert wallets == []
    assert repair_refunds.exit_code(summary) == 3


@pytest.mark.asyncio
async def test_a_money_paid_entry_says_so_and_goes_to_the_wallet(tenant: str) -> None:
    charge = await _charge(tenant, "4.5", 97102)
    await _settle(tenant, "4.5")
    await _old_reversal(charge)

    rows, _ = await _run(tenant)

    row = next(r for r in rows if r.get("charge") == charge.uid)
    assert (row["kind"], row["settled_by"]) == ("wallet", "payment")


# ------------------------------------------------------------- 5/6. CLI, orphan


@pytest.mark.asyncio
async def test_two_dry_runs_without_a_pinned_time_are_identical(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "1", 97301))
    out: list[list[dict]] = []
    for _ in range(2):
        lines: list[dict] = []
        await repair_refunds.run(days=30, tenant_id=tenant, emit=lines.append)
        out.append(lines)
    assert out[0] == out[1]
    assert "since" not in json.dumps(out[0])


def test_the_cli_accepts_a_pinned_time_and_show_ids() -> None:
    parsed = repair_refunds.parse_args([
        "--days",
        "30",
        "--now",
        "2026-11-14T10:00:00",
        "--show-ids",
    ])

    assert parsed.now == datetime(2026, 11, 14, 10, 0)
    assert parsed.show_ids is True


@pytest.mark.asyncio
async def test_an_orphan_marker_is_listed_and_never_crashes(tenant: str) -> None:
    await RefundRepairItem(
        tenant_id=tenant,
        user_id=USER,
        key="refund-repair:gone:entry",
        reversal="gone",
        entry="entry",
        kind="clear_debt",
    ).save()

    rows, summary = await _run(tenant)
    rows_apply, summary_apply = await _run(tenant, apply=True)

    assert any(r.get("why") == "orphan" for r in rows)
    assert repair_refunds.exit_code(summary) == 1
    assert repair_refunds.exit_code(summary_apply) == 1
    assert any(r.get("why") == "orphan" for r in rows_apply)


# ----------------------------------------------------- 7. pseudonymised output


@pytest.mark.asyncio
async def test_output_hides_ids_unless_asked(tenant: str) -> None:
    charge = await _charge(tenant, "1", 97401)
    reversal = await _old_reversal(charge)
    entry = charge.consumptions[0].enrollment_id
    plain: list[dict] = []
    shown: list[dict] = []
    again: list[dict] = []
    await repair_refunds.run(days=30, tenant_id=tenant, emit=plain.append)
    await repair_refunds.run(days=30, tenant_id=tenant, emit=again.append)
    await repair_refunds.run(
        days=30, tenant_id=tenant, show_ids=True, emit=shown.append
    )

    text = json.dumps(plain)
    for secret in (USER, USER[:8], reversal.uid, charge.uid, entry):
        assert secret not in text
    row = plain[0]
    assert row["user"].startswith("u_") and row["item"].startswith("i_")
    assert plain == again  # stable pseudonyms
    shown_row = shown[0]
    assert (shown_row["reversal"], shown_row["charge"], shown_row["entry"]) == (
        reversal.uid,
        charge.uid,
        entry,
    )
    assert shown_row["user"] == row["user"]


# ------------------------------------------------ 8. reserved usage key prefix


@pytest.mark.asyncio
async def test_a_client_cannot_use_the_reserved_repair_key(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    response = await authenticated_client.post(
        "/usages",
        json={
            "user_id": USER,
            "asset": "coin",
            "amount": "1",
            "idempotency_key": "refund-repair:abc:def",
        },
    )

    assert response.status_code in {400, 422}


@pytest.mark.asyncio
async def test_a_foreign_usage_with_a_repair_key_does_not_hide_the_repair(
    tenant: str,
) -> None:
    charge = await _charge(tenant, "1", 97402)  # on credit
    reversal = await _old_reversal(charge)
    entry = charge.consumptions[0].enrollment_id
    pack = await _pack(tenant, "50")
    foreign = await create_usage(
        tenant_id=tenant,
        user_id=USER,
        asset="coin",
        amount=Decimal(1),
        enrollment_id=pack.uid,
        idempotency_key=f"refund-repair:{reversal.uid}:{entry}",
    )
    await foreign.save()

    rows, _ = await _run(tenant)

    row = next(r for r in rows if r.get("charge") == charge.uid)
    assert row["action"] == "repair"
