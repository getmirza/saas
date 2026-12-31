"""
A usage of an account with many unpaid credit entries stays cheap and exact
(GlitchTip 624/693, 2026-12-31: 1,800 entries, each usage held the lock ~0.5 s).
"""

from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import debt_by_enrollment, outstanding_debt
from apps.enrollment.models import Enrollment
from apps.enrollment.services import get_active_enrollments
from apps.usage.models import Usage
from apps.usage.services import record_usage


@pytest.fixture
async def tenant() -> AsyncGenerator[str]:
    tenant_id = f"tenant-{uuid4()}"
    config = await Configuration(
        tenant_id=tenant_id,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
    ).save()
    yield tenant_id
    for model in (Usage, Enrollment):
        await model.find({"tenant_id": tenant_id}).delete()
    await config.delete()


async def _spend(tenant: str, user: str, amount: str) -> Usage:
    return await record_usage(
        tenant_id=tenant,
        user_id=user,
        asset="coin",
        amount=Decimal(amount),
        borrow=True,
    )


async def test_a_usage_does_not_load_each_credit_entry_as_a_document(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = f"user-{uuid4()}"
    for _ in range(12):
        await _spend(tenant, user, "0.01")

    built: list[object] = []
    original = Enrollment.__init__

    def counting(self: Enrollment, *args: object, **kwargs: object) -> None:
        built.append(self)
        original(self, *args, **kwargs)

    monkeypatch.setattr(Enrollment, "__init__", counting)
    await _spend(tenant, user, "0.01")

    # Only the new credit entry, however many are unpaid.
    assert len(built) <= 2
    debt = await outstanding_debt(tenant_id=tenant, asset="coin", user_id=user)
    assert debt == Decimal("0.13")


async def test_light_debt_equals_the_document_debt(tenant: str) -> None:
    user = f"user-{uuid4()}"
    for amount in ("1.5", "2.25", "3"):
        await _spend(tenant, user, amount)
    part_paid = await Enrollment.find_one({"tenant_id": tenant, "user_id": user})
    await part_paid.set({"meta_data": {"settled_debt": "0.5"}})

    light = await outstanding_debt(tenant_id=tenant, asset="coin", user_id=user)
    documents = await debt_by_enrollment(tenant_id=tenant, asset="coin", user_id=user)

    assert light == sum(debt for _, debt in documents) == Decimal("6.25")


async def test_the_pack_that_expires_first_is_still_drawn_first(tenant: str) -> None:
    user, now = f"user-{uuid4()}", datetime.now()
    packs = {}
    for name, expire_at in (
        ("never", None),
        ("late", now + timedelta(days=9)),
        ("soon", now + timedelta(days=1)),
    ):
        packs[name] = await Enrollment(
            tenant_id=tenant,
            user_id=user,
            acquisition_type="gifted",
            start_at=now - timedelta(minutes=1),
            expire_at=expire_at,
            bundles=[{"asset": "coin", "quota": Decimal("1")}],
        ).save()

    rows = await get_active_enrollments(tenant, "coin", user_id=user)
    usage = await _spend(tenant, user, "1.5")

    assert [r.uid for r in rows] == [packs[n].uid for n in ("soon", "late", "never")]
    assert [(c.enrollment_id, c.amount) for c in usage.consumptions] == [
        (packs["soon"].uid, Decimal("1")),
        (packs["late"].uid, Decimal("0.5")),
    ]
