"""Fuzz / property-style tests for SaaS billing invariants."""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.billing.credit_limit import compute_credit_limit_from_payments
from apps.billing.enrollment_side_effects import apply_enrollment_side_effects
from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.enrollment.variant_matching import enrollment_matches_consumption
from apps.usage.services import create_usage
from tests.constants import StaticData
from tests.conftest import uid


@pytest.mark.parametrize("seed", range(25))
def test_credit_limit_formula_invariants(seed: int) -> None:
    rng = random.Random(seed)
    last = Decimal(rng.randint(0, 500))
    prev = Decimal(rng.randint(0, 500))
    prev2 = Decimal(rng.randint(0, 500))
    default = Decimal(rng.randint(1, 200))
    limit = compute_credit_limit_from_payments(
        last_month=last,
        previous_month=prev,
        previous_previous_month=prev2,
        default_quota=default,
    )
    assert limit >= default
    average = (last + prev + prev2) / Decimal(3)
    assert limit == max(average * Decimal("1.5"), default)


@pytest.mark.parametrize(
    ("enr", "cons", "ok"),
    [
        (None, "car", True),
        (None, None, True),
        ("", "anything", True),
        ("car", "car", True),
        ("car", "home", False),
        ("car/*", "car", True),
        ("car/*", "car/x", True),
        ("car/*", "cargo", False),
        ("car*", "cargo", True),
        ("home", None, False),
        ("home", "", False),
    ],
)
def test_variant_match_table(enr: str | None, cons: str | None, ok: bool) -> None:
    assert enrollment_matches_consumption(enr, cons) is ok


async def _reset_postpaid(tenant_id: str, credit: Decimal) -> Configuration:
    existing = await Configuration.get_config(tenant_id)
    if existing:
        await existing.delete()
    config = Configuration(
        tenant_id=tenant_id,
        billing_mode="postpaid",
        default_credit_limit=credit,
        default_borrow_period=30,
    )
    await config.save()
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(12))
async def test_fuzz_postpaid_consume_never_exceeds_available(
    constants: StaticData,
    seed: int,
) -> None:
    """
    Random gift + random spend: either succeeds within available, or 402.
    Snapshot invariants always hold.
    """
    rng = random.Random(1000 + seed)
    user_id = uid(300 + seed)
    credit = Decimal(rng.randint(10, 80))
    gift_amt = Decimal(rng.randint(0, 40))
    spend = Decimal(rng.randint(1, 100))

    config = await _reset_postpaid(constants.tenant_id_1, credit)
    gift = None
    usage = None
    if gift_amt > 0:
        gift = Enrollment(
            tenant_id=constants.tenant_id_1,
            user_id=user_id,
            status="active",
            acquisition_type=AcquisitionType.gifted,
            price=0,
            bundles=[Bundle(asset="coin", quota=gift_amt)],
        )
        await gift.save()

    before = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    assert before.leftover >= 0
    assert before.outstanding_debt >= 0
    assert before.remaining_headroom >= 0
    assert before.available == before.leftover + before.remaining_headroom
    assert before.available == before.quota

    try:
        if spend <= before.available:
            usage = await create_usage(
                tenant_id=constants.tenant_id_1,
                user_id=user_id,
                asset="coin",
                amount=spend,
                borrow=True,
                idempotency_key=uid(31000 + seed),
            )
            await usage.save()
            after = await build_billing_snapshot(
                tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
            )
            assert after.leftover >= 0
            assert after.outstanding_debt >= 0
            assert after.remaining_headroom >= 0
            # Overdue blocks every usage, so nothing is available then.
            assert after.available == (
                Decimal(0)
                if after.overdue
                else after.leftover + after.remaining_headroom
            )
            # spent from leftover first, then debt
            from_leftover = min(spend, before.leftover)
            from_debt = spend - from_leftover
            assert after.leftover == before.leftover - from_leftover
            assert after.outstanding_debt == before.outstanding_debt + from_debt
        else:
            with pytest.raises(BaseHTTPException) as exc:
                await create_usage(
                    tenant_id=constants.tenant_id_1,
                    user_id=user_id,
                    asset="coin",
                    amount=spend,
                    borrow=True,
                    idempotency_key=uid(32000 + seed),
                )
            assert exc.value.status_code == 402
    finally:
        if usage:
            await usage.delete()
        if gift:
            await gift.delete()
        await config.delete()
        for row in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(8))
async def test_fuzz_gift_settlement_clears_or_keeps_overdue(
    constants: StaticData,
    seed: int,
) -> None:
    rng = random.Random(2000 + seed)
    user_id = uid(400 + seed)
    debt_amt = Decimal(rng.randint(5, 40))
    gift_amt = Decimal(rng.randint(1, 50))
    config = await _reset_postpaid(constants.tenant_id_1, Decimal("100"))

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=debt_amt,
        borrow=True,
        idempotency_key=uid(41000 + seed),
    )
    await usage.save()
    borrowed_id = usage.consumptions[0].enrollment_id
    borrowed = await Enrollment.find_one({"uid": borrowed_id})
    assert borrowed is not None
    borrowed.due_date = datetime.now() - timedelta(days=1)
    await borrowed.save()

    gift = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=0,
        bundles=[Bundle(asset="coin", quota=gift_amt)],
    )
    await gift.save()
    await apply_enrollment_side_effects(gift, tenant_id=constants.tenant_id_1)

    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    try:
        remaining_debt = max(Decimal(0), debt_amt - gift_amt)
        remaining_gift = max(Decimal(0), gift_amt - debt_amt)
        assert snap.outstanding_debt == remaining_debt
        assert snap.leftover == remaining_gift
        if remaining_debt > 0:
            assert snap.overdue is True
            assert snap.available == remaining_gift  # headroom blocked
        else:
            assert snap.overdue is False
    finally:
        await gift.delete()
        await usage.delete()
        await config.delete()
        for row in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()
