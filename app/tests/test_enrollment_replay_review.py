"""Review repro: a retried Shop delivery after postpaid debt settlement."""

import uuid
from decimal import Decimal

import httpx
import pytest

from apps.billing.models import PaymentRecord
from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.conftest import uid
from tests.constants import StaticData

USER = "user-rp-review-replay"


async def _reset(tenant_id: str) -> None:
    for model in (Enrollment, Usage, PaymentRecord):
        for row in await model.find({
            "tenant_id": tenant_id,
            "user_id": USER,
        }).to_list():
            await row.delete()


async def _postpaid(tenant_id: str) -> Configuration:
    existing = await Configuration.get_config(tenant_id)
    if existing:
        await existing.delete()
    config = Configuration(
        tenant_id=tenant_id, billing_mode="postpaid", default_credit_limit=Decimal(25)
    )
    await config.save()
    return config


def _body(key: str, purchase: str) -> dict:
    # Exactly what Shop's create_saas_enrollment sends for one basket item.
    return {
        "user_id": USER,
        "bundles": [{"asset": "coin", "quota": "100"}],
        "price": "50000",
        "purchase_id": purchase,
        "acquisition_type": "purchased",
        "status": "active",
        "duration": 30,
        "idempotency_key": key,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("debt", ["0", "3"])
async def test_retried_delivery_after_debt_settlement_returns_the_enrollment(
    authenticated_client: httpx.AsyncClient, constants: StaticData, debt: str
) -> None:
    tenant_id = constants.tenant_id_1
    await _reset(tenant_id)
    config = await _postpaid(tenant_id)
    try:
        if debt != "0":
            usage = await create_usage(
                tenant_id=tenant_id,
                user_id=USER,
                asset="coin",
                amount=Decimal(debt),
                borrow=True,
                idempotency_key=uid(99101),
            )
            await usage.save()
        purchase = str(uuid.uuid4())
        key = f"shop:{purchase}:item-1"
        first = await authenticated_client.post(
            "/enrollments", json=_body(key, purchase)
        )
        assert first.status_code == 201, first.text
        # Shop retries the same item (timeout, partial basket failure, stale claim).
        second = await authenticated_client.post(
            "/enrollments", json=_body(key, purchase)
        )
        assert second.status_code == 201, second.text
        assert second.json()["uid"] == first.json()["uid"]
    finally:
        await _reset(tenant_id)
        await config.delete()
