"""
An enrollment is usable from the instant it starts.

MongoDB (and mongomock) keep datetimes to the millisecond. The active-enrollment
queries use ``start_at < now``, so an enrollment that starts in the same
millisecond as the usage is not active yet. A pack saved and spent in one fast
step (a test, or the transcribe trial created inside the usage request) then
gives 402 or skips the pack. This made billing tests fail at random: whether
two steps fell in one millisecond depended on machine speed.

The clock is frozen here so the same millisecond happens every time.
"""

from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal

import pytest

from apps.enrollment import billing_snapshot, models
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from tests.constants import StaticData

TENANT = StaticData.tenant_id_1
USER = "start-instant-user"
START = datetime(2026, 11, 13, 10, 0, 0, 0)


class _FrozenClock(datetime):
    @classmethod
    def now(cls, tz: object = None) -> datetime:
        # Same millisecond as START, as when save and spend follow each other.
        return START.replace(microsecond=400)


@pytest.fixture
async def pack(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Enrollment]:
    monkeypatch.setattr(models, "datetime", _FrozenClock)
    monkeypatch.setattr(billing_snapshot, "datetime", _FrozenClock)
    item = Enrollment(
        tenant_id=TENANT,
        user_id=USER,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        price=Decimal(0),
        start_at=START,
        bundles=[Bundle(asset="coin", quota=Decimal(50))],
    )
    await item.save()
    yield item
    await item.delete()


_PENDING_FIX = pytest.mark.xfail(
    strict=True,
    reason=(
        "start_at uses $lt; needs $lte in Enrollment.get_active_enrollments_base_query"
        " and billing_snapshot (finance code, awaiting owner approval)"
    ),
)


@_PENDING_FIX
async def test_active_query_includes_enrollment_starting_this_millisecond(
    pack: Enrollment,
) -> None:
    query = Enrollment.get_active_enrollments_base_query(
        tenant_id=TENANT, user_id=USER, asset="coin"
    )
    found = await Enrollment.find(query).to_list()
    assert [item.uid for item in found] == [pack.uid]


@_PENDING_FIX
async def test_snapshot_counts_enrollment_starting_this_millisecond(
    pack: Enrollment,
) -> None:
    snap = await build_billing_snapshot(tenant_id=TENANT, asset="coin", user_id=USER)
    assert snap.leftover == Decimal(50)
