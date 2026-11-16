"""Postpaid billing snapshot + borrow headroom checks."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.constants import StaticData
from tests.conftest import uid


@pytest.mark.asyncio
async def test_is_postpaid_defaults_true_without_config(
    constants: StaticData,
) -> None:
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()

    assert await Configuration.is_postpaid(constants.tenant_id_1) is True


@pytest.mark.asyncio
async def test_is_postpaid_respects_prepaid_config(constants: StaticData) -> None:
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()

    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="prepaid",
        default_borrow_period=30,
    )
    await config.save()
    try:
        assert await Configuration.is_postpaid(constants.tenant_id_1) is False
    finally:
        await config.delete()


@pytest.mark.asyncio
async def test_postpaid_snapshot_default_credit_and_headroom(
    constants: StaticData,
) -> None:
    user_id = uid(93)
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()

    snapshot = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=user_id,
    )
    assert snapshot.billing_mode == "postpaid"
    assert snapshot.credit_limit == Decimal("100")
    assert snapshot.outstanding_debt == Decimal(0)
    assert snapshot.remaining_headroom == Decimal("100")
    assert snapshot.available == Decimal("100")
    assert snapshot.quota == snapshot.available


@pytest.mark.asyncio
async def test_postpaid_snapshot_reflects_outstanding_debt(
    constants: StaticData,
) -> None:
    user_id = uid(94)
    for item in await Enrollment.find({
        "tenant_id": constants.tenant_id_1,
        "user_id": user_id,
        "is_deleted": False,
    }).to_list():
        await item.delete()

    config = await Configuration.get_config(constants.tenant_id_1)
    if config is None:
        config = Configuration(
            tenant_id=constants.tenant_id_1,
            billing_mode="postpaid",
            default_credit_limit=Decimal("100"),
        )
        await config.save()
    else:
        config.billing_mode = "postpaid"
        config.default_credit_limit = Decimal("100")
        await config.save()

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("5"),
        borrow=True,
        idempotency_key=uid(9401),
    )
    await usage.save()
    try:
        snapshot = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=user_id,
        )
        assert snapshot.outstanding_debt == Decimal("5")
        assert snapshot.remaining_headroom == Decimal("95")
        assert snapshot.available == Decimal("95")
    finally:
        await usage.delete()
        for item in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
            "is_deleted": False,
        }).to_list():
            await item.delete()


@pytest.mark.asyncio
async def test_prepaid_snapshot_uses_leftover_only(constants: StaticData) -> None:
    config = await Configuration.get_config(constants.tenant_id_1)
    if config is None:
        config = Configuration(
            tenant_id=constants.tenant_id_1,
            billing_mode="prepaid",
        )
        await config.save()
    else:
        config.billing_mode = "prepaid"
        await config.save()

    snapshot = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="image",
        user_id=constants.user_id_1_1,
    )
    assert snapshot.billing_mode == "prepaid"
    assert snapshot.leftover >= Decimal(0)
    assert snapshot.available == snapshot.leftover
    assert snapshot.credit_limit == Decimal(0)


@pytest.mark.asyncio
async def test_create_usage_postpaid_borrow_with_zero_leftover(
    constants: StaticData,
) -> None:
    user_id = uid(90)
    for item in await Enrollment.find({
        "tenant_id": constants.tenant_id_1,
        "user_id": user_id,
        "is_deleted": False,
    }).to_list():
        await item.delete()

    config = await Configuration.get_config(constants.tenant_id_1)
    if config is None:
        config = Configuration(
            tenant_id=constants.tenant_id_1,
            billing_mode="postpaid",
            default_credit_limit=Decimal("100"),
            default_borrow_period=30,
        )
        await config.save()
    else:
        config.billing_mode = "postpaid"
        config.default_credit_limit = Decimal("100")
        config.default_borrow_period = 30
        await config.save()

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("2.2"),
        borrow=True,
        idempotency_key=uid(9001),
    )
    await usage.save()
    try:
        assert usage.amount == Decimal("2.2")
        snapshot = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=user_id,
        )
        assert snapshot.outstanding_debt == Decimal("2.2")
        assert snapshot.remaining_headroom == Decimal("97.8")
    finally:
        await usage.delete()
        for item in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
            "is_deleted": False,
        }).to_list():
            await item.delete()


@pytest.mark.asyncio
async def test_create_usage_postpaid_rejects_over_credit_limit(
    constants: StaticData,
) -> None:
    user_id = uid(95)
    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="postpaid",
        default_credit_limit=Decimal("1"),
        default_borrow_period=30,
    )
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()
    await config.save()
    try:
        with pytest.raises(BaseHTTPException) as exc_info:
            await create_usage(
                tenant_id=constants.tenant_id_1,
                user_id=user_id,
                asset="coin",
                amount=Decimal("2"),
                borrow=True,
                idempotency_key=uid(9501),
            )
        assert exc_info.value.status_code == 402
        assert exc_info.value.error_code == "insufficient_credit"
    finally:
        await config.delete()


@pytest.mark.asyncio
async def test_create_usage_without_borrow_fails_when_empty(
    constants: StaticData,
) -> None:
    user_id = uid(91)
    with pytest.raises(BaseHTTPException) as exc_info:
        await create_usage(
            tenant_id=constants.tenant_id_1,
            user_id=user_id,
            asset="coin",
            amount=Decimal("1"),
            borrow=False,
            idempotency_key=uid(9101),
        )
    assert exc_info.value.status_code == 402


@pytest.mark.asyncio
async def test_gifted_enrollment_visible_for_personal_pseudo_workspace(
    constants: StaticData,
) -> None:
    user_id = constants.user_id_1_1
    gift = Enrollment(
        uid=uid(960),
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        bundles=[Bundle(asset="coin", quota=Decimal("50"))],
        price=0,
    )
    await gift.save()
    try:
        snapshot = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=user_id,
            workspace_id=None,
        )
        assert snapshot.leftover == Decimal("50")
    finally:
        await gift.delete()


@pytest.mark.asyncio
async def test_overdue_blocks_postpaid_headroom_not_prepaid_leftover(
    constants: StaticData,
) -> None:
    user_id = uid(92)
    for item in await Enrollment.find({
        "tenant_id": constants.tenant_id_1,
        "user_id": user_id,
        "is_deleted": False,
    }).to_list():
        await item.delete()

    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
    )
    existing = await Configuration.get_config(constants.tenant_id_1)
    if existing:
        await existing.delete()
    await config.save()

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        asset="coin",
        amount=Decimal("5"),
        borrow=True,
        idempotency_key=uid(9401),
    )
    await usage.save()
    now = datetime.now()
    borrowed_id = usage.consumptions[0].enrollment_id
    borrowed = await Enrollment.find_one({
        "uid": borrowed_id,
        "tenant_id": constants.tenant_id_1,
    })
    assert borrowed is not None
    borrowed.due_date = now - timedelta(days=1)
    borrowed.expire_at = now - timedelta(days=1)
    await borrowed.save()

    try:
        postpaid = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=user_id,
        )
        assert postpaid.overdue is True
        assert postpaid.outstanding_debt == Decimal("5")
        assert postpaid.remaining_headroom == Decimal("95")
        assert postpaid.available == Decimal(0)

        config.billing_mode = "prepaid"
        await config.save()
        prepaid = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=user_id,
        )
        assert prepaid.available == Decimal(0)
    finally:
        await usage.delete()
        if borrowed:
            await borrowed.delete()
        await config.delete()
        for usage_row in await Usage.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
            "is_deleted": False,
        }).to_list():
            await usage_row.delete()


@pytest.mark.asyncio
async def test_service_key_personal_scope_zero_leftover_keeps_headroom(
    constants: StaticData,
) -> None:
    """API-key + USSO personal workspace must still expose postpaid headroom."""
    from apps.enrollment.billing_scope import resolve_billing_scope

    user_id = uid(92)
    scoped_user, scoped_ws = resolve_billing_scope(
        authenticated_user_id="service-api-key-user",
        user_id=user_id,
        workspace_id=user_id,
    )
    snapshot = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="coin",
        user_id=scoped_user,
        workspace_id=scoped_ws,
    )
    assert scoped_user == user_id
    assert scoped_ws is None
    assert snapshot.billing_mode == "postpaid"
    assert snapshot.leftover == Decimal(0)
    assert snapshot.available == snapshot.credit_limit
    assert snapshot.available >= Decimal("100")


@pytest.mark.asyncio
async def test_create_usage_postpaid_personal_workspace_id_borrows(
    constants: StaticData,
) -> None:
    """workspace_id == user_id (Telegram personal) with leftover=0 still borrows."""
    user_id = uid(91)
    for item in await Enrollment.find({
        "tenant_id": constants.tenant_id_1,
        "user_id": user_id,
        "is_deleted": False,
    }).to_list():
        await item.delete()

    config = await Configuration.get_config(constants.tenant_id_1)
    if config is None:
        config = Configuration(
            tenant_id=constants.tenant_id_1,
            billing_mode="postpaid",
            default_credit_limit=Decimal("100"),
            default_borrow_period=30,
        )
        await config.save()
    else:
        config.billing_mode = "postpaid"
        config.default_credit_limit = Decimal("100")
        config.default_borrow_period = 30
        await config.save()

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=user_id,
        workspace_id=user_id,
        asset="coin",
        amount=Decimal("3.74"),
        borrow=True,
        idempotency_key=uid(9101),
    )
    await usage.save()
    try:
        assert usage.amount == Decimal("3.74")
        snapshot = await build_billing_snapshot(
            tenant_id=constants.tenant_id_1,
            asset="coin",
            user_id=user_id,
        )
        assert snapshot.outstanding_debt == Decimal("3.74")
        assert snapshot.remaining_headroom == Decimal("96.26")
    finally:
        await usage.delete()
        for item in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "$or": [{"user_id": user_id}, {"workspace_id": user_id}],
            "is_deleted": False,
        }).to_list():
            await item.delete()


async def _set_postpaid(constants: StaticData) -> None:
    config = await Configuration.get_config(constants.tenant_id_1)
    if config is None:
        config = Configuration(tenant_id=constants.tenant_id_1)
    config.billing_mode = "postpaid"
    config.default_credit_limit = Decimal("100")
    config.default_borrow_period = 30
    await config.save()


@pytest.mark.asyncio
async def test_non_coin_asset_never_borrows(constants: StaticData) -> None:
    user_id = uid(97)
    await _set_postpaid(constants)
    query = {
        "tenant_id": constants.tenant_id_1,
        "user_id": user_id,
        "is_deleted": False,
    }
    for item in await Enrollment.find(query).to_list():
        await item.delete()

    snapshot = await build_billing_snapshot(
        tenant_id=constants.tenant_id_1,
        asset="dictation_seconds",
        user_id=user_id,
    )
    assert snapshot.remaining_headroom == Decimal(0)
    assert snapshot.available == Decimal(0)

    with pytest.raises(BaseHTTPException) as exc_info:
        await create_usage(
            tenant_id=constants.tenant_id_1,
            user_id=user_id,
            asset="dictation_seconds",
            amount=Decimal("5"),
            borrow=True,
            idempotency_key=uid(9701),
        )
    assert exc_info.value.status_code == 402
    assert exc_info.value.error_code == "insufficient_enrollment"
    assert await Enrollment.find(query).to_list() == []
