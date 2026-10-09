"""N+1 removal and Redis cache for leftover bundles (zero-drift contract)."""

from decimal import Decimal

import pytest
from fakeredis import FakeAsyncRedis

from apps.enrollment import leftover_cache
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.constants import StaticData



class _QueryCounter:
    """Counts Usage reads that hit the database."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.latest_calls = 0
        self.batch_calls = 0
        original_latest = Usage.get_latest_usage.__func__
        original_batch = Usage.get_latest_leftovers.__func__

        async def latest(cls: type, enrollment_id: str) -> object:
            self.latest_calls += 1
            return await original_latest(cls, enrollment_id)

        async def batch(cls: type, ids: list[str]) -> object:
            self.batch_calls += 1
            return await original_batch(cls, ids)

        monkeypatch.setattr(Usage, "get_latest_usage", classmethod(latest))
        monkeypatch.setattr(Usage, "get_latest_leftovers", classmethod(batch))


async def _db_truth(enrollment: Enrollment) -> list:
    """The pre-cache definition of leftover, straight from the database."""
    latest = await Usage.get_latest_usage(enrollment.uid)
    if latest:
        for consumption in latest.consumptions:
            if consumption.enrollment_id == enrollment.uid:
                return consumption.leftover_bundles
    return enrollment.bundles


@pytest.mark.asyncio
async def test_quotas_uses_one_batch_query_not_n_plus_one(
    constants: StaticData,
    enrollments: list[Enrollment],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter = _QueryCounter(monkeypatch)
    total = await Enrollment.quotas(
        tenant_id=constants.tenant_id_1,
        asset="image",
        user_id=constants.user_id_1_1,
    )
    assert total > 0
    assert counter.latest_calls == 0
    assert counter.batch_calls == 1


@pytest.mark.asyncio
async def test_second_read_is_served_from_redis(
    constants: StaticData,
    enrollments: list[Enrollment],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter = _QueryCounter(monkeypatch)
    kwargs = {
        "tenant_id": constants.tenant_id_1,
        "asset": "image",
        "user_id": constants.user_id_1_1,
    }
    first = await Enrollment.quotas(**kwargs)
    second = await Enrollment.quotas(**kwargs)
    assert first == second
    assert counter.batch_calls == 1


@pytest.mark.asyncio
async def test_usage_updates_cache_and_matches_database(
    constants: StaticData,
    enrollments: list[Enrollment],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = enrollments[1]  # no expiry, 10 image
    kwargs = {
        "tenant_id": constants.tenant_id_1,
        "asset": "image",
        "user_id": constants.user_id_1_1,
    }
    before = await Enrollment.quotas(**kwargs)  # warms the cache

    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_1,
        asset="image",
        amount=Decimal(3),
        enrollment_id=target.uid,
        idempotency_key="leftover-cache-1",
    )
    await usage.save()

    counter = _QueryCounter(monkeypatch)
    after = await Enrollment.quotas(**kwargs)
    assert after == before - 3
    assert counter.batch_calls == 0  # write-through, no refill needed

    mapped = await Enrollment.get_leftover_bundles_map(enrollments)
    for enrollment in enrollments:
        assert mapped[enrollment.uid] == await _db_truth(enrollment)


@pytest.mark.asyncio
async def test_empty_redis_rebuilds_identical_values(
    constants: StaticData,
    enrollments: list[Enrollment],
    leftover_redis: FakeAsyncRedis,
) -> None:
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_1,
        asset="image",
        amount=Decimal(2),
        enrollment_id=enrollments[1].uid,
        idempotency_key="leftover-cache-2",
    )
    await usage.save()
    warm = await Enrollment.get_leftover_bundles_map(enrollments)
    await leftover_redis.flushall()
    cold = await Enrollment.get_leftover_bundles_map(enrollments)
    assert warm == cold
    for enrollment in enrollments:
        assert cold[enrollment.uid] == await _db_truth(enrollment)


@pytest.mark.asyncio
async def test_stale_fill_cannot_overwrite_newer_usage(
    enrollments: list[Enrollment],
    leftover_redis: FakeAsyncRedis,
) -> None:
    enrollment = enrollments[1]
    newer = [enrollment.bundles[0].model_copy(update={"quota": Decimal(1)})]
    older = [enrollment.bundles[0].model_copy(update={"quota": Decimal(9)})]
    await leftover_cache.set_many({enrollment.uid: (2000, newer)})
    await leftover_cache.set_many({enrollment.uid: (1000, older)})  # slow reader
    cached = await leftover_cache.get_many([enrollment.uid])
    assert cached[enrollment.uid][0].quota == Decimal(1)


@pytest.mark.asyncio
async def test_redis_outage_falls_back_to_database(
    constants: StaticData,
    enrollments: list[Enrollment],
) -> None:
    class Broken:
        def pipeline(self, *args: object, **kwargs: object) -> object:
            raise ConnectionError("redis down")

    leftover_cache.set_client(Broken())
    mapped = await Enrollment.get_leftover_bundles_map(enrollments)
    for enrollment in enrollments:
        assert mapped[enrollment.uid] == await _db_truth(enrollment)


@pytest.mark.asyncio
async def test_cached_bundles_are_independent_copies(
    enrollments: list[Enrollment],
) -> None:
    usage_enrollment = enrollments[1]
    usage = await create_usage(
        tenant_id=usage_enrollment.tenant_id,
        user_id=usage_enrollment.user_id,
        asset="image",
        amount=Decimal(1),
        enrollment_id=usage_enrollment.uid,
        idempotency_key="leftover-cache-3",
    )
    await usage.save()
    first = await usage_enrollment.get_leftover_bundles()
    first[0].quota = Decimal(0)  # callers mutate (use_enrollment_quota)
    second = await usage_enrollment.get_leftover_bundles()
    assert second[0].quota != 0


