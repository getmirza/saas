"""A usage can be read and cancelled by its uid (partners use this to refund holds)."""

from decimal import Decimal

import httpx
import pytest

from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.conftest import uid
from tests.constants import StaticData


@pytest.fixture
async def held_usage(constants: StaticData) -> Usage:
    tenant_id, user_id = constants.tenant_id_1, uid(9401)
    for row in await Usage.find({"tenant_id": tenant_id, "user_id": user_id}).to_list():
        await row.delete()
    item = await create_usage(
        tenant_id=tenant_id,
        user_id=user_id,
        asset="coin",
        amount=Decimal(45),
        borrow=True,
        idempotency_key=uid(94011),
    )
    await item.save()
    yield item
    for row in await Usage.find({"tenant_id": tenant_id, "user_id": user_id}).to_list():
        await row.delete()


@pytest.mark.asyncio
async def test_cancel_records_a_reversal_instead_of_failing(
    authenticated_client: httpx.AsyncClient, held_usage: Usage
) -> None:
    response = await authenticated_client.post(f"/usages/{held_usage.uid}/cancel")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["uid"] != held_usage.uid
    assert body["user_id"] == held_usage.user_id
    assert Decimal(str(body["amount"])) == Decimal(45)


@pytest.mark.asyncio
async def test_cancelling_an_unknown_usage_is_a_404(
    authenticated_client: httpx.AsyncClient,
) -> None:
    response = await authenticated_client.post(f"/usages/{uid(94099)}/cancel")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_usage_can_be_read_by_its_uid(
    authenticated_client: httpx.AsyncClient, held_usage: Usage
) -> None:
    response = await authenticated_client.get(f"/usages/{held_usage.uid}")

    assert response.status_code == 200, response.text
    assert response.json()["uid"] == held_usage.uid


@pytest.mark.asyncio
async def test_cancelling_twice_returns_the_same_reversal(
    authenticated_client: httpx.AsyncClient, held_usage: Usage
) -> None:
    first = await authenticated_client.post(f"/usages/{held_usage.uid}/cancel")
    again = await authenticated_client.post(f"/usages/{held_usage.uid}/cancel")

    assert first.status_code == 200, first.text
    assert again.status_code == 200, again.text
    assert again.json()["uid"] == first.json()["uid"]
    reversals = await Usage.find({
        "tenant_id": held_usage.tenant_id,
        "user_id": held_usage.user_id,
        "idempotency_key": f"cancel:{held_usage.uid}",
    }).to_list()
    assert len(reversals) == 1


@pytest.mark.asyncio
async def test_a_reversal_cannot_itself_be_cancelled(
    authenticated_client: httpx.AsyncClient, held_usage: Usage
) -> None:
    from apps.enrollment.models import Enrollment
    from apps.enrollment.schemas import AcquisitionType, Bundle

    gift = Enrollment(
        tenant_id=held_usage.tenant_id,
        user_id=uid(9402),
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        bundles=[Bundle(asset="coin", quota=Decimal(100))],
    )
    await gift.save()
    spent = await create_usage(
        tenant_id=held_usage.tenant_id,
        user_id=uid(9402),
        asset="coin",
        amount=Decimal(10),
        idempotency_key=uid(94021),
    )
    await spent.save()
    try:
        reversal = await authenticated_client.post(f"/usages/{spent.uid}/cancel")
        assert reversal.status_code == 200, reversal.text
        reversed_consumption = reversal.json()["consumptions"][0]
        assert Decimal(str(reversed_consumption["amount"])) == Decimal(-10)
        restored = {
            b["asset"]: Decimal(str(b["quota"]))
            for b in reversed_consumption["leftover_bundles"]
        }
        assert restored["coin"] == Decimal(100)

        response = await authenticated_client.post(
            f"/usages/{reversal.json()['uid']}/cancel"
        )

        assert response.status_code == 409
    finally:
        for row in await Usage.find({"user_id": uid(9402)}).to_list():
            await row.delete()
        await gift.delete()


@pytest.mark.asyncio
async def test_cancelling_a_usage_of_another_tenant_is_a_404(
    authenticated_client: httpx.AsyncClient, constants: StaticData
) -> None:
    foreign = await create_usage(
        tenant_id=constants.tenant_id_2,
        user_id=uid(9403),
        asset="coin",
        amount=Decimal(5),
        borrow=True,
        idempotency_key=uid(94031),
    )
    await foreign.save()
    try:
        response = await authenticated_client.post(f"/usages/{foreign.uid}/cancel")

        assert response.status_code == 404
    finally:
        await foreign.delete()
