"""Credit limit formula and payment recording tests."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from apps.billing.credit_limit import (
    compute_credit_limit_from_payments,
    compute_credit_limit_from_received,
)
from apps.billing.purchase_handler import apply_purchase_side_effects
from apps.billing.settlement import settle_borrowed_debt
from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage.services import create_usage
from tests.constants import StaticData
from tests.conftest import uid


def test_credit_limit_warms_up_from_available_history() -> None:
    # One closed month of history: average over that month only, x1.5.
    assert compute_credit_limit_from_received(
        recent_months=(Decimal(200), Decimal(0), Decimal(0)),
        default_quota=Decimal(10),
        history_months=1,
    ) == Decimal(300)
    # No history yet: the tenant default applies.
    assert compute_credit_limit_from_received(
        recent_months=(Decimal(0), Decimal(0), Decimal(0)),
        default_quota=Decimal(10),
        history_months=0,
    ) == Decimal(10)


def test_credit_limit_simple_average_formula() -> None:
    # (30 + 20 + 10) / 3 * 1.5 = 30, below the default floor of 100.
    limit = compute_credit_limit_from_payments(
        last_month=Decimal(30),
        previous_month=Decimal(20),
        previous_previous_month=Decimal(10),
        default_quota=Decimal(100),
    )
    assert limit == Decimal(100)

    limit2 = compute_credit_limit_from_payments(
        last_month=Decimal(100),
        previous_month=Decimal(100),
        previous_previous_month=Decimal(100),
        default_quota=Decimal(10),
    )
    assert limit2 == Decimal(150)


@pytest.mark.asyncio
async def test_postpaid_purchase_settles_debt_not_leftover(
    constants: StaticData,
) -> None:
    user_id = uid(80)
    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="postpaid",
        default_credit_limit=Decimal("25"),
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
        idempotency_key=uid(8001),
    )
    await usage.save()

    purchase = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal("50"),
        bundles=[Bundle(asset="coin", quota=Decimal("15"))],
    )
    await purchase.save()
    await apply_purchase_side_effects(purchase, tenant_id=constants.tenant_id_1)

    snapshot = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
    )
    try:
        assert snapshot.leftover == Decimal(0)
        assert snapshot.outstanding_debt == Decimal("5")
        assert snapshot.consumed_unpaid == Decimal("5")
        assert snapshot.credit_limit >= Decimal("10")
    finally:
        await purchase.delete()
        await usage.delete()
        await config.delete()
        from apps.billing.models import PaymentRecord

        for row in await PaymentRecord.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()
        for row in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()


@pytest.mark.asyncio
async def test_prepaid_consumed_unpaid_is_zero(constants: StaticData) -> None:
    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="prepaid",
    )
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()
    await config.save()
    try:
        snapshot = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=constants.user_id_1_1,
        )
        assert snapshot.billing_mode == "prepaid"
        assert snapshot.consumed_unpaid == Decimal(0)
        assert snapshot.outstanding_debt == Decimal(0)
    finally:
        await config.delete()


@pytest.mark.asyncio
async def test_received_package_in_closed_month_raises_credit_limit(
    constants: StaticData,
) -> None:
    """Credit limit follows quota received in closed months, not cash paid."""
    user_id = uid(81)
    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="postpaid",
        default_credit_limit=Decimal("10"),
    )
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()
    await config.save()

    first_of_month = datetime.now().replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    received = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal("200"),
        bundles=[Bundle(asset="coin", quota=Decimal("200"))],
        created_at=first_of_month - timedelta(days=5),
    )
    await received.save()
    try:
        snapshot = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=user_id,
        )
        # One closed month of history: 200 / 1 * 1.5
        assert snapshot.credit_limit == Decimal("300")
    finally:
        await config.delete()
        await received.delete()
