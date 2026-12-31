"""
A usage locks only the packs it can still draw from (GlitchTip SAAS-C/SAAS-D).

On a postpaid tenant every usage that runs past the user's coins opens a new
credit (borrowed) entry for exactly the missing amount, so the entry is used
up the moment it is born, yet it stays "active" for 30 minutes. The usage
lock took one lease per active entry, one MongoDB round trip each, so a
steady caller (about one usage per second) made every later usage wait for
hundreds of leases. On 2026-12-10 one account reached ~450 entries and
usages started failing with 503 "A usage for the same coins is in progress"
and "The coins for this usage keep changing".
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.usage import usage_lock
from apps.usage.models import Usage
from apps.usage.services import record_usage


@pytest.fixture
async def tenant() -> AsyncGenerator[str]:
    """A fresh postpaid tenant, cleaned up afterwards."""
    tenant_id = f"tenant-{uuid4()}"
    config = await Configuration(
        tenant_id=tenant_id,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
    ).save()
    yield tenant_id
    for model in (Usage, Enrollment):
        for item in await model.find({"tenant_id": tenant_id}).to_list():
            await item.delete()
    await config.delete()


async def test_used_up_credit_entries_are_not_locked(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id = f"user-{uuid4()}"
    locked: list[set[str]] = []
    original_hold = usage_lock.hold

    @asynccontextmanager
    async def recording_hold(keys: set[str]) -> AsyncGenerator[None]:
        locked.append(set(keys))
        async with original_hold(keys):
            yield

    monkeypatch.setattr(usage_lock, "hold", recording_hold)

    # Given: a postpaid user with no coins makes 10 usages; each one borrows.
    for _ in range(10):
        await record_usage(
            tenant_id=tenant,
            user_id=user_id,
            asset="coin",
            amount=Decimal("0.01"),
            borrow=True,
        )
    borrowed = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": user_id,
        "acquisition_type": "borrowed",
    }).count()
    assert borrowed == 10

    # When: one more usage arrives.
    locked.clear()
    await record_usage(
        tenant_id=tenant,
        user_id=user_id,
        asset="coin",
        amount=Decimal("0.01"),
        borrow=True,
    )

    # Then: it locks the user, not the 10 used-up credit entries, and the
    # debt is still recorded in full.
    assert locked == [{f"{tenant}:user:{user_id}"}]
    debt = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": user_id,
        "acquisition_type": "borrowed",
    }).to_list()
    assert sum(e.bundles[0].quota for e in debt) == Decimal("0.11")


async def test_a_pack_with_coins_left_is_still_locked(tenant: str) -> None:
    user_id = f"user-{uuid4()}"
    pack = Enrollment(
        tenant_id=tenant,
        user_id=user_id,
        status="active",
        price=0,
        acquisition_type="gifted",
        start_at=datetime.now() - timedelta(minutes=1),
        bundles=[{"asset": "coin", "quota": Decimal("1")}],
    )
    await pack.save()

    keys = await usage_lock.keys_for(tenant, user_id, None, "coin", drawable=True)

    assert f"{tenant}:enrollment:{pack.uid}" in keys


async def test_a_refund_waits_for_the_buyer_of_an_empty_team_pack(
    tenant: str,
) -> None:
    """
    A refund may move coins into an empty team pack. The member who bought it
    can draw from it in a personal usage, which no longer locks the empty
    pack, so the refund must hold that member's key.
    """
    buyer, member = f"user-{uuid4()}", f"user-{uuid4()}"
    workspace = f"ws-{uuid4()}"
    await Enrollment(
        tenant_id=tenant,
        user_id=buyer,
        workspace_id=workspace,
        status="active",
        price=0,
        acquisition_type="gifted",
        start_at=datetime.now() - timedelta(minutes=1),
        bundles=[{"asset": "coin", "quota": Decimal("0")}],
    ).save()

    buyers_usage = await usage_lock.keys_for(tenant, buyer, None, "coin", drawable=True)
    refund = await usage_lock.keys_for(tenant, member, workspace, "coin")

    assert refund & buyers_usage


async def test_waiters_are_served_in_the_order_they_came() -> None:
    key, order = f"queue-{uuid4()}", []

    async def use(number: int) -> None:
        async with usage_lock.hold({key}):
            order.append(number)
            await asyncio.sleep(0.02)

    tasks = []
    for number in range(8):
        tasks.append(asyncio.create_task(use(number)))
        await asyncio.sleep(0.002)
    await asyncio.gather(*tasks)

    assert order == list(range(8))


async def test_a_waiter_that_gives_up_leaves_the_queue_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = f"queue-{uuid4()}"
    monkeypatch.setattr(usage_lock, "WAIT_SECONDS", 0.05)
    async with usage_lock.hold({key}):
        with pytest.raises(BaseHTTPException) as refused:
            async with usage_lock.hold({key}):
                pass
    assert refused.value.error_code == "usage_busy"

    async with usage_lock.hold({key}):
        pass
