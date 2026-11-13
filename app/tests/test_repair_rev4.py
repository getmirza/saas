"""
Third review of PR #13: a partly gift-settled charge keeps its unpaid part
cleared, several items on one expired pack never move the same coin twice,
the dry run exits non-zero while work is pending, unknown settlement is an
owner decision, and gifts of another asset do not cancel a money payment.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from apps.billing.enrollment_side_effects import apply_gift_side_effects
from apps.billing.settlement import settle_borrowed_debt
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage import repair_refunds
from apps.usage.services import create_usage
from tests.test_cancel_restores_balance import USER, _charge, _pack, _snapshot
from tests.test_cancel_restores_balance import tenant as tenant_fixture
from tests.test_repair_refunds import _old_reversal, _pay, _run

tenant = tenant_fixture


def _row(rows: list[dict], charge_uid: str) -> dict:
    return next(r for r in rows if r.get("charge") == charge_uid)


async def _wallets(tenant_id: str) -> Decimal:
    rows = await Enrollment.find({
        "tenant_id": tenant_id,
        "meta_data.wallet_refund": True,
    }).to_list()
    return sum((r.bundles[0].quota for r in rows), Decimal(0))


# ----------------------------------- 1. a partly settled charge keeps its debt cleared


@pytest.mark.asyncio
async def test_a_gift_on_part_of_a_charge_still_clears_the_unpaid_debt(
    tenant: str,
) -> None:
    charge = await _charge(tenant, "4.5", 98001)
    await _old_reversal(charge)
    await apply_gift_side_effects(await _pack(tenant, "1"), tenant_id=tenant)

    dry, _ = await _run(tenant)
    row = _row(dry, charge.uid)
    assert (row["action"], row["kind"]) == ("repair", "clear_debt")
    assert Decimal(row["debt_cleared"]) == Decimal("3.5")
    assert Decimal(row["wallet_auto"]) == 0
    assert Decimal(row["wallet_owner_decision"]) == 1
    assert row["settled_by"] == "gift"

    _, summary = await _run(tenant, apply=True)

    assert (await _snapshot(tenant))[1] == Decimal(0)  # nothing left to invoice
    assert await _wallets(tenant) == 0  # the gift-paid coin waits for the owner
    assert repair_refunds.exit_code(summary) == 3


@pytest.mark.asyncio
async def test_money_on_part_of_a_charge_clears_the_debt_and_pays_the_wallet(
    tenant: str,
) -> None:
    charge = await _charge(tenant, "4.5", 98002)
    await _old_reversal(charge)
    await _pay(tenant, "1")

    rows, summary = await _run(tenant, apply=True)

    row = _row(rows, charge.uid)
    assert Decimal(row["wallet_auto"]) == 1
    assert "wallet_owner_decision" not in row
    assert (await _snapshot(tenant))[:2] == (Decimal(1), Decimal(0))
    assert repair_refunds.exit_code(summary) == 0


# ---------------------------- 4. no evidence of how it was settled is not money


@pytest.mark.asyncio
async def test_a_settlement_without_any_record_is_an_owner_decision(
    tenant: str,
) -> None:
    charge = await _charge(tenant, "4.5", 98011)
    await _old_reversal(charge)
    await settle_borrowed_debt(  # no payment record, no gift: nothing to show it
        tenant_id=tenant, user_id=USER, asset="coin", amount=Decimal(1)
    )

    rows, summary = await _run(tenant, apply=True)

    row = _row(rows, charge.uid)
    assert row["settled_by"] == "unknown"
    assert Decimal(row["wallet_owner_decision"]) == 1
    assert await _wallets(tenant) == 0
    assert (await _snapshot(tenant))[1] == Decimal(0)
    assert repair_refunds.exit_code(summary) == 3


# ------------------------------------------ 5. a gift of another asset is no gift


@pytest.mark.asyncio
async def test_a_gift_of_another_asset_does_not_turn_money_into_a_gift(
    tenant: str,
) -> None:
    charge = await _charge(tenant, "4.5", 98021)
    await _old_reversal(charge)
    await _pay(tenant, "1")
    other = Enrollment(
        tenant_id=tenant,
        user_id=USER,
        status="inactive",
        acquisition_type=AcquisitionType.gifted,
        bundles=[Bundle(asset="image", quota=Decimal(0))],
        meta_data={
            "gift_settlement": True,
            "settled_debt": "5",
            "settlement_asset": "image",
        },
    )
    await other.save()

    rows, _ = await _run(tenant, apply=True)

    row = _row(rows, charge.uid)
    assert row["settled_by"] == "payment"
    assert Decimal(row["wallet_auto"]) == 1
    assert await _wallets(tenant) == 1


# ------------------------------------------------------- 3. dry run exit code


@pytest.mark.asyncio
async def test_a_dry_run_exits_non_zero_while_work_is_pending(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "4.5", 98031))

    _, dry = await _run(tenant)
    assert repair_refunds.exit_code(dry) == 1  # something is owed

    await _run(tenant, apply=True)
    _, after = await _run(tenant)
    assert repair_refunds.exit_code(after) == 0  # everything done, nothing owed


def test_the_docs_say_exit_0_means_nothing_is_owed() -> None:
    assert "nothing is owed" in repair_refunds.PRE_FLIGHT
    assert "dry run" in (repair_refunds.exit_code.__doc__ or "").lower()


# ---------------------- 2. several items on one pack share the unspent coins


async def _spend(tenant_id: str, pack: Enrollment, amount: str, key: str) -> None:
    usage = await create_usage(
        tenant_id=tenant_id,
        user_id=USER,
        asset="coin",
        amount=Decimal(amount),
        enrollment_id=pack.uid,
        idempotency_key=key,
    )
    await usage.save()


async def _avail(pack: Enrollment) -> Decimal:
    fresh = await Enrollment.find_one({"uid": pack.uid})
    return sum((b.quota for b in await fresh.get_leftover_bundles()), Decimal(0))


def _stale_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    real = Enrollment.get_leftover_bundles_map

    async def stale(cls_or_list: object, *args: object, **kwargs: object) -> dict:
        out = await real(cls_or_list, *args, **kwargs)
        return {k: [Bundle(asset="coin", quota=Decimal(999))] for k in out}

    monkeypatch.setattr(Enrollment, "get_leftover_bundles_map", stale)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("charges", "spent", "unspent"),
    [
        # The last charge is bigger than what the pack has left, so the pack
        # is dropped from the leftover and every old refund on it was lost.
        (("2", "3"), "3", "1"),  # two items (2 + 2), 1 coin left
        (("2", "2", "3"), "4", "2"),  # three items (2 + 2 + 2), 2 coins left
        (("2", "2", "3"), "5", "1"),  # three items, 1 coin left
        (("2", "3"), "4", "0"),  # all spent: nothing to move
    ],
)
async def test_items_on_one_dead_pack_move_each_unspent_coin_once(
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
    charges: tuple[str, ...],
    spent: str,
    unspent: str,
) -> None:
    from_pack = [Decimal(c) for c in charges[:-1]] + [Decimal(2)]
    total = sum(from_pack)  # what the pack held: 2 coins per item
    pack = await _pack(tenant, str(total), expire_at=datetime.now() + timedelta(days=1))
    made = [await _charge(tenant, c, 98100 + i) for i, c in enumerate(charges)]
    for charge in made:
        await _old_reversal(charge)
    target = await _pack(tenant, "0.0001", expire_at=datetime.now() + timedelta(days=5))
    with monkeypatch.context() as m:
        _stale_cache(m)
        _, first = await _run(tenant, apply=True)
    assert "repaired_unverified" in first["totals"]
    assert await _avail(pack) == total  # every refund is back on the pack
    await _spend(tenant, pack, spent, "spend-98190")
    await pack.set({"expire_at": datetime.now() - timedelta(seconds=1)})
    before = await _avail(target)

    await _run(tenant, apply=True)
    _, last = await _run(tenant, apply=True)

    assert await _avail(target) - before == Decimal(unspent)
    assert repair_refunds.exit_code(last) == 0
