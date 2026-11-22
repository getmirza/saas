"""Aggressive matrix tests for prepaid/postpaid truth model + diverse bundles."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.billing.enrollment_side_effects import apply_enrollment_side_effects
from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.conftest import uid
from tests.constants import StaticData

MATRIX_USERS = [uid(i) for i in range(201, 212)]


@pytest.fixture(autouse=True)
async def remove_matrix_rows() -> AsyncIterator[None]:
    """
    Clean up even when a test fails before its own ``finally``.

    Several tests create a pack before their ``try``; when the spend raised,
    the pack stayed and test_enrollment_endpoint_list later counted it.
    """
    yield
    owners = {"user_id": {"$in": MATRIX_USERS}}
    await Enrollment.find(owners).delete()
    await Usage.find(owners).delete()
    await Configuration.find({"tenant_id": StaticData.tenant_id_1}).delete()


async def _set_mode(
    tenant_id: str,
    mode: str,
    *,
    credit_limit: Decimal = Decimal("100"),
) -> Configuration:
    existing = await Configuration.get_config(tenant_id)
    if existing:
        await existing.delete()
    config = Configuration(
        tenant_id=tenant_id,
        billing_mode=mode,
        default_credit_limit=credit_limit,
        default_borrow_period=30,
    )
    await config.save()
    return config


async def _cleanup(tenant_id: str, user_id: str, *rows: object) -> None:
    for row in rows:
        if row is None:
            continue
        try:
            await row.delete()
        except Exception:
            pass
    for item in await Enrollment.find({
        "tenant_id": tenant_id,
        "user_id": user_id,
    }).to_list():
        await item.delete()


@pytest.mark.asyncio
async def test_prepaid_volume_only_bundle(constants: StaticData) -> None:
    user_id = uid(201)
    config = await _set_mode(constants.tenant_id_1, "prepaid")
    pack = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal("10"),
        expire_at=None,
        bundles=[Bundle(asset="coin", quota=Decimal("50"))],
    )
    await pack.save()
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("12"),
        borrow=False,
        idempotency_key=uid(20101),
    )
    await usage.save()
    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    try:
        assert snap.billing_mode == "prepaid"
        assert snap.leftover == Decimal("38")
        assert snap.available == Decimal("38")
        assert snap.consumed_unpaid == 0
        assert snap.credit_limit == 0
    finally:
        await _cleanup(constants.tenant_id_1, user_id, pack, usage, config)


@pytest.mark.asyncio
async def test_prepaid_duration_only_expires(constants: StaticData) -> None:
    user_id = uid(202)
    config = await _set_mode(constants.tenant_id_1, "prepaid")
    pack = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal("10"),
        expire_at=datetime.now() - timedelta(minutes=1),
        bundles=[Bundle(asset="coin", quota=Decimal("999"))],
    )
    await pack.save()
    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    try:
        assert snap.leftover == 0
        with pytest.raises(BaseHTTPException) as exc:
            await create_usage(
                tenant_id=constants.tenant_id_1,
                user_id=user_id,
                asset="coin",
                amount=Decimal("1"),
                borrow=False,
                idempotency_key=uid(20201),
            )
        assert exc.value.error_code == "insufficient_enrollment"
    finally:
        await _cleanup(constants.tenant_id_1, user_id, pack, config)


@pytest.mark.asyncio
async def test_prepaid_volume_and_duration_whichever_first(
    constants: StaticData,
) -> None:
    user_id = uid(203)
    config = await _set_mode(constants.tenant_id_1, "prepaid")
    pack = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        expire_at=datetime.now() + timedelta(days=7),
        bundles=[Bundle(asset="coin", quota=Decimal("5"))],
    )
    await pack.save()
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("5"),
        borrow=False,
        idempotency_key=uid(20301),
    )
    await usage.save()
    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    try:
        assert snap.leftover == 0
        with pytest.raises(BaseHTTPException):
            await create_usage(
                tenant_id=constants.tenant_id_1,
                user_id=user_id,
                asset="coin",
                amount=Decimal("1"),
                borrow=False,
                idempotency_key=uid(20302),
            )
    finally:
        await _cleanup(constants.tenant_id_1, user_id, pack, usage, config)


@pytest.mark.asyncio
async def test_prepaid_rejects_borrow_flag(constants: StaticData) -> None:
    """Defensive: prepaid must never open unlimited borrow via borrow=True."""
    user_id = uid(204)
    config = await _set_mode(constants.tenant_id_1, "prepaid")
    try:
        with pytest.raises(BaseHTTPException) as exc:
            await create_usage(
                tenant_id=constants.tenant_id_1,
                user_id=user_id,
                asset="coin",
                amount=Decimal("1"),
                borrow=True,
                idempotency_key=uid(20401),
            )
        assert exc.value.error_code == "insufficient_enrollment"
    finally:
        await _cleanup(constants.tenant_id_1, user_id, config)


@pytest.mark.asyncio
async def test_postpaid_gift_before_borrow_priority(constants: StaticData) -> None:
    user_id = uid(205)
    config = await _set_mode(constants.tenant_id_1, "postpaid", credit_limit=Decimal("40"))
    gift = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        bundles=[Bundle(asset="coin", quota=Decimal("10"))],
    )
    await gift.save()
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("7"),
        borrow=True,
        idempotency_key=uid(20501),
    )
    await usage.save()
    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    try:
        assert snap.leftover == Decimal("3")
        assert snap.outstanding_debt == 0
        assert snap.remaining_headroom == Decimal("40")
    finally:
        await _cleanup(constants.tenant_id_1, user_id, gift, usage, config)


@pytest.mark.asyncio
async def test_postpaid_overflow_to_borrow_headroom(constants: StaticData) -> None:
    user_id = uid(206)
    config = await _set_mode(constants.tenant_id_1, "postpaid", credit_limit=Decimal("30"))
    gift = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        bundles=[Bundle(asset="coin", quota=Decimal("5"))],
    )
    await gift.save()
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("20"),
        borrow=True,
        idempotency_key=uid(20601),
    )
    await usage.save()
    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    try:
        assert snap.leftover == 0
        assert snap.outstanding_debt == Decimal("15")
        assert snap.remaining_headroom == Decimal("15")
        assert snap.available == Decimal("15")
    finally:
        await _cleanup(constants.tenant_id_1, user_id, gift, usage, config)


@pytest.mark.asyncio
async def test_postpaid_purchase_settles_not_leftover(constants: StaticData) -> None:
    user_id = uid(207)
    config = await _set_mode(constants.tenant_id_1, "postpaid", credit_limit=Decimal("50"))
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("20"),
        borrow=True,
        idempotency_key=uid(20701),
    )
    await usage.save()
    purchase = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal("100"),
        bundles=[Bundle(asset="coin", quota=Decimal("20"))],
    )
    await purchase.save()
    await apply_enrollment_side_effects(purchase, tenant_id=constants.tenant_id_1)
    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    try:
        assert snap.outstanding_debt == 0
        assert snap.leftover == 0  # settlement_only, no consumable grant
        assert snap.overdue is False
    finally:
        await _cleanup(constants.tenant_id_1, user_id, purchase, usage, config)


@pytest.mark.asyncio
async def test_variant_exact_vs_null_vs_wildcard(constants: StaticData) -> None:
    user_id = uid(208)
    config = await _set_mode(constants.tenant_id_1, "prepaid")
    general = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=0,
        variant=None,
        bundles=[Bundle(asset="coin", quota=Decimal("10"))],
    )
    car_only = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=0,
        variant="car",
        bundles=[Bundle(asset="coin", quota=Decimal("7"))],
    )
    car_wild = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=0,
        variant="car/*",
        bundles=[Bundle(asset="coin", quota=Decimal("3"))],
    )
    home = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=0,
        variant="home",
        bundles=[Bundle(asset="coin", quota=Decimal("100"))],
    )
    await general.save()
    await car_only.save()
    await car_wild.save()
    await home.save()

    car_snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
        variant="car",
    )
    car_star = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
        variant="car/star",
    )
    home_snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
        variant="home",
    )
    try:
        # null + exact car + car/* = 10+7+3
        assert car_snap.leftover == Decimal("20")
        # null + car/* (exact car does not match car/star) = 10+3
        assert car_star.leftover == Decimal("13")
        # null + home = 10+100
        assert home_snap.leftover == Decimal("110")
    finally:
        await _cleanup(
            constants.tenant_id_1,
            user_id,
            general,
            car_only,
            car_wild,
            home,
            config,
        )


@pytest.mark.asyncio
async def test_multi_asset_bundle_only_charges_requested_asset(
    constants: StaticData,
) -> None:
    user_id = uid(209)
    config = await _set_mode(constants.tenant_id_1, "prepaid")
    pack = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal("5"),
        bundles=[
            Bundle(asset="coin", quota=Decimal("20")),
            Bundle(asset="image", quota=Decimal("8")),
        ],
    )
    await pack.save()
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("5"),
        borrow=False,
        idempotency_key=uid(20901),
    )
    await usage.save()
    coin = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="coin", user_id=user_id
    )
    image = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1, asset="image", user_id=user_id
    )
    try:
        assert coin.leftover == Decimal("15")
        assert image.leftover == Decimal("8")
    finally:
        await _cleanup(constants.tenant_id_1, user_id, pack, usage, config)


@pytest.mark.asyncio
async def test_empty_variant_string_normalized(constants: StaticData) -> None:
    user_id = uid(210)
    config = await _set_mode(constants.tenant_id_1, "postpaid", credit_limit=Decimal("10"))
    pack = Enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=0,
        variant=None,
        bundles=[Bundle(asset="coin", quota=Decimal("4"))],
    )
    await pack.save()
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("2"),
        variant="",  # type: ignore[arg-type]
        borrow=True,
        idempotency_key=uid(21001),
    )
    await usage.save()
    snap = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
        variant="",
    )
    try:
        assert usage.variant is None
        assert snap.leftover == Decimal("2")
        assert snap.outstanding_debt == 0
    finally:
        await _cleanup(constants.tenant_id_1, user_id, pack, usage, config)


@pytest.mark.asyncio
async def test_invalid_amount_rejected(constants: StaticData) -> None:
    with pytest.raises(BaseHTTPException) as exc:
        await create_usage(
            tenant_id=constants.tenant_id_1,
            user_id=uid(211),
            asset="coin",
            amount=Decimal("0"),
            borrow=True,
            idempotency_key=uid(21101),
        )
    assert exc.value.status_code == 422
