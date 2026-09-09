"""Postpaid gift settles debt before becoming leftover."""

from decimal import Decimal

import pytest

from apps.billing.enrollment_side_effects import apply_enrollment_side_effects
from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage.services import create_usage
from tests.constants import StaticData
from tests.conftest import uid


@pytest.mark.asyncio
async def test_postpaid_gift_settles_debt_and_clears_overdue(
    constants: StaticData,
) -> None:
    user_id = uid(82)
    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
        default_borrow_period=30,
    )
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()
    await config.save()

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("20"),
        borrow=True,
        idempotency_key=uid(8201),
    )
    await usage.save()

    gift = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        bundles=[Bundle(asset="coin", quota=Decimal("50"))],
    )
    await gift.save()
    await apply_enrollment_side_effects(gift, tenant_id=constants.tenant_id_1)

    snapshot = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
    )
    try:
        assert snapshot.outstanding_debt == Decimal(0)
        assert snapshot.leftover == Decimal("30")
        assert snapshot.overdue is False
    finally:
        await gift.delete()
        await usage.delete()
        await config.delete()
        for row in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()


@pytest.mark.asyncio
async def test_postpaid_gift_partial_settlement_stays_overdue(
    constants: StaticData,
) -> None:
    user_id = uid(83)
    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
        default_borrow_period=30,
    )
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()
    await config.save()

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("80"),
        borrow=True,
        idempotency_key=uid(8301),
    )
    await usage.save()

    borrowed_id = usage.consumptions[0].enrollment_id
    borrowed = await Enrollment.find_one({"uid": borrowed_id})
    assert borrowed is not None
    from datetime import datetime, timedelta

    borrowed.due_date = datetime.now() - timedelta(days=1)
    await borrowed.save()

    gift = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        bundles=[Bundle(asset="coin", quota=Decimal("50"))],
    )
    await gift.save()
    await apply_enrollment_side_effects(gift, tenant_id=constants.tenant_id_1)

    snapshot = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
    )
    try:
        assert snapshot.outstanding_debt == Decimal("30")
        assert snapshot.leftover == Decimal(0)
        assert snapshot.overdue is True
    finally:
        await gift.delete()
        await usage.delete()
        await config.delete()
        for row in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()
