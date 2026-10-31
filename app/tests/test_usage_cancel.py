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
