"""A postpaid purchase pays borrowed debt first and keeps the rest as balance."""

from decimal import Decimal

import pytest

from apps.billing.enrollment_side_effects import apply_purchase_side_effects
from apps.billing.models import PaymentRecord
from apps.billing.payment_history import _received_quota
from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.conftest import uid
from tests.constants import StaticData


async def _reset(tenant_id: str, user_id: str) -> None:
    for model in (Enrollment, Usage, PaymentRecord):
        for row in await model.find({
            "tenant_id": tenant_id,
            "user_id": user_id,
        }).to_list():
            await row.delete()


async def _postpaid_tenant(tenant_id: str) -> Configuration:
    existing = await Configuration.get_config(tenant_id)
    if existing:
        await existing.delete()
    config = Configuration(
        tenant_id=tenant_id,
        billing_mode="postpaid",
        default_credit_limit=Decimal("25"),
    )
    await config.save()
    return config


async def _borrow(tenant_id: str, user_id: str, coins: str, key: int) -> None:
    usage = await create_usage(
        tenant_id=tenant_id,
        user_id=user_id,
        asset="coin",
        amount=Decimal(coins),
        borrow=True,
        idempotency_key=uid(key),
    )
    await usage.save()


async def _buy(tenant_id: str, user_id: str, coins: str) -> Enrollment:
    purchase = Enrollment(
        tenant_id=tenant_id,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal("50000"),
        bundles=[Bundle(asset="coin", quota=Decimal(coins))],
    )
    await purchase.save()
    await apply_purchase_side_effects(purchase, tenant_id=tenant_id)
    stored = await Enrollment.find_one({"uid": purchase.uid})
    assert stored is not None
    return stored


@pytest.mark.asyncio
async def test_purchase_larger_than_debt_keeps_the_remainder(
    constants: StaticData,
) -> None:
    tenant_id, user_id = constants.tenant_id_1, uid(8201)
    await _reset(tenant_id, user_id)
    config = await _postpaid_tenant(tenant_id)
    try:
        await _borrow(tenant_id, user_id, "3", 82011)

        bought = await _buy(tenant_id, user_id, "10")

        snapshot = await build_billing_snapshot(
            tenant_id=tenant_id, asset="coin", user_id=user_id
        )
        assert snapshot.outstanding_debt == Decimal(0)
        assert snapshot.leftover == Decimal(7)
        assert bought.status == "active"
        assert [bundle.quota for bundle in bought.bundles] == [Decimal(7)]
        assert "settlement_only" not in (bought.meta_data or {})
        assert Decimal(bought.meta_data["settled_debt"]) == Decimal(3)
        assert Decimal(bought.meta_data["settlement_capacity"]) == Decimal(10)
        record = await PaymentRecord.find_one({"enrollment_id": bought.uid})
        assert record is not None
        assert record.amount == Decimal(50000)
        assert record.settled_debt == Decimal(3)
    finally:
        await _reset(tenant_id, user_id)
        await config.delete()


@pytest.mark.asyncio
async def test_remainder_is_spendable_without_borrowing(
    constants: StaticData,
) -> None:
    tenant_id, user_id = constants.tenant_id_1, uid(8202)
    await _reset(tenant_id, user_id)
    config = await _postpaid_tenant(tenant_id)
    try:
        await _borrow(tenant_id, user_id, "3", 82021)
        bought = await _buy(tenant_id, user_id, "10")

        usage = await create_usage(
            tenant_id=tenant_id,
            user_id=user_id,
            asset="coin",
            amount=Decimal(7),
            borrow=False,
            idempotency_key=uid(82022),
        )
        await usage.save()

        assert [c.enrollment_id for c in usage.consumptions] == [bought.uid]
        snapshot = await build_billing_snapshot(
            tenant_id=tenant_id, asset="coin", user_id=user_id
        )
        assert snapshot.leftover == Decimal(0)
        assert snapshot.outstanding_debt == Decimal(0)
    finally:
        await _reset(tenant_id, user_id)
        await config.delete()


@pytest.mark.asyncio
async def test_purchase_equal_to_debt_leaves_no_balance(
    constants: StaticData,
) -> None:
    tenant_id, user_id = constants.tenant_id_1, uid(8203)
    await _reset(tenant_id, user_id)
    config = await _postpaid_tenant(tenant_id)
    try:
        await _borrow(tenant_id, user_id, "10", 82031)

        bought = await _buy(tenant_id, user_id, "10")

        snapshot = await build_billing_snapshot(
            tenant_id=tenant_id, asset="coin", user_id=user_id
        )
        assert snapshot.outstanding_debt == Decimal(0)
        assert snapshot.leftover == Decimal(0)
        assert bought.status == "inactive"
        assert bought.meta_data["settlement_only"] is True
    finally:
        await _reset(tenant_id, user_id)
        await config.delete()


@pytest.mark.asyncio
async def test_purchase_without_debt_is_fully_usable(constants: StaticData) -> None:
    tenant_id, user_id = constants.tenant_id_1, uid(8204)
    await _reset(tenant_id, user_id)
    config = await _postpaid_tenant(tenant_id)
    try:
        bought = await _buy(tenant_id, user_id, "10")

        snapshot = await build_billing_snapshot(
            tenant_id=tenant_id, asset="coin", user_id=user_id
        )
        assert snapshot.leftover == Decimal(10)
        assert bought.status == "active"
        assert "settlement_only" not in (bought.meta_data or {})
    finally:
        await _reset(tenant_id, user_id)
        await config.delete()


@pytest.mark.asyncio
async def test_credit_history_counts_the_whole_purchase(constants: StaticData) -> None:
    tenant_id, user_id = constants.tenant_id_1, uid(8205)
    await _reset(tenant_id, user_id)
    config = await _postpaid_tenant(tenant_id)
    try:
        await _borrow(tenant_id, user_id, "3", 82051)

        bought = await _buy(tenant_id, user_id, "10")

        assert _received_quota(bought, asset="coin") == Decimal(10)
    finally:
        await _reset(tenant_id, user_id)
        await config.delete()
