"""A keyed enrollment is created once, however often the delivery is retried."""

import asyncio
import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from apps.enrollment import routes as enrollment_routes
from apps.enrollment.models import IDEMPOTENCY_INDEX_NAME, Enrollment
from tests.constants import StaticData

ENDPOINT = "/enrollments"
# A user of its own: these enrollments must not change other tests' quotas.
IDEM_USER = "user-idempotency-tests"


def _payload(constants: StaticData, key: str | None, **extra: object) -> dict:
    body = {
        "user_id": IDEM_USER,
        "bundles": [{"asset": "coin", "quota": 100}],
        "price": 50000,
        "purchase_id": "purchase-idem-1",
        "acquisition_type": "purchased",
        "duration": 30,
    } | extra
    if key is not None:
        body["idempotency_key"] = key
    return body


@pytest_asyncio.fixture(autouse=True)
async def cleanup() -> AsyncGenerator[None]:
    yield
    await Enrollment.get_pymongo_collection().delete_many({"user_id": IDEM_USER})


@pytest.fixture
def side_effects(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(enrollment_routes, "apply_enrollment_side_effects", mock)
    return mock


async def _count(key: str) -> int:
    return len(await Enrollment.find({"idempotency_key": key}).to_list())


@pytest.mark.asyncio
async def test_same_key_returns_the_first_enrollment(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    key = f"shop:{uuid.uuid4()}:item-1"
    first = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    second = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json()["uid"] == second.json()["uid"]
    assert await _count(key) == 1
    assert side_effects.await_count == 1


@pytest.mark.asyncio
async def test_concurrent_requests_with_one_key_create_one_enrollment(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    key = f"shop:{uuid.uuid4()}:item-1"
    responses = await asyncio.gather(*[
        authenticated_client.post(ENDPOINT, json=_payload(constants, key))
        for _ in range(5)
    ])
    assert {response.status_code for response in responses} == {201}
    assert len({response.json()["uid"] for response in responses}) == 1
    assert await _count(key) == 1


@pytest.mark.asyncio
async def test_key_reused_for_another_enrollment_is_rejected(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    key = f"shop:{uuid.uuid4()}:item-1"
    await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    conflict = await authenticated_client.post(
        ENDPOINT, json=_payload(constants, key, purchase_id="another-purchase")
    )
    assert conflict.status_code == 409
    assert await _count(key) == 1


@pytest.mark.asyncio
async def test_key_reused_with_other_bundles_or_price_is_rejected(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    key = f"shop:{uuid.uuid4()}:item-1"
    await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    other_price = await authenticated_client.post(
        ENDPOINT, json=_payload(constants, key, price=1)
    )
    other_bundles = await authenticated_client.post(
        ENDPOINT,
        json=_payload(constants, key, bundles=[{"asset": "coin", "quota": 9999}]),
    )
    assert other_price.status_code == 409
    assert other_bundles.status_code == 409


@pytest.mark.asyncio
async def test_replay_matches_after_side_effects_rewrote_bundles(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    """Postpaid settlement rewrites bundles; a retry must still be a replay."""
    key = f"shop:{uuid.uuid4()}:item-1"
    first = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    await Enrollment.get_pymongo_collection().update_one(
        {"uid": first.json()["uid"]},
        {"$set": {"bundles": [{"asset": "coin", "quota": "97", "order": 1}]}},
    )
    second = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    assert second.status_code == 201, second.text
    assert second.json()["uid"] == first.json()["uid"]


@pytest.mark.asyncio
async def test_side_effects_skipped_by_a_crash_are_applied_on_replay(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    key = f"shop:{uuid.uuid4()}:item-1"
    first = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    assert side_effects.await_count == 1
    # Simulate a crash between the insert and the side effects.
    await Enrollment.get_pymongo_collection().update_one(
        {"uid": first.json()["uid"]}, {"$set": {"side_effects_state": None}}
    )
    await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    stored = await Enrollment.find_one({"uid": first.json()["uid"]})
    assert side_effects.await_count == 2
    assert stored.side_effects_state == "applied"


@pytest.mark.asyncio
async def test_interrupted_side_effects_are_not_rerun(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    key = f"shop:{uuid.uuid4()}:item-1"
    first = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    old = datetime.now(UTC) - timedelta(hours=1)
    await Enrollment.get_pymongo_collection().update_one(
        {"uid": first.json()["uid"]},
        {"$set": {"side_effects_state": "applying", "side_effects_claimed_at": old}},
    )
    replay = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    # Never "delivered" while debt settlement may be half done: 503 keeps
    # Shop's delivery pending until a human looks.
    assert replay.status_code == 503
    assert replay.json()["error_code"] == "enrollment_side_effects_failed"
    assert side_effects.await_count == 1


@pytest.mark.asyncio
async def test_side_effects_in_progress_answer_retry_later(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    key = f"shop:{uuid.uuid4()}:item-1"
    first = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    await Enrollment.get_pymongo_collection().update_one(
        {"uid": first.json()["uid"]},
        {
            "$set": {
                "side_effects_state": "applying",
                "side_effects_claimed_at": datetime.now(UTC),
            }
        },
    )
    replay = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    assert replay.status_code == 503
    assert replay.json()["error_code"] == "enrollment_side_effects_in_progress"


@pytest.mark.asyncio
async def test_failing_side_effects_are_recorded_and_never_reported_done(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    side_effects.side_effect = RuntimeError("mongo blip")
    key = f"shop:{uuid.uuid4()}:item-1"
    with pytest.raises(RuntimeError):
        await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    stored = await Enrollment.find_one({"idempotency_key": key})
    assert stored.side_effects_state == "failed"
    assert "mongo blip" in stored.side_effects_error

    side_effects.side_effect = None
    replay = await authenticated_client.post(ENDPOINT, json=_payload(constants, key))
    assert replay.status_code == 503
    assert side_effects.await_count == 1  # not re-run: it may have half-applied


@pytest.mark.asyncio
async def test_unkeyed_enrollments_keep_old_behaviour(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    side_effects: AsyncMock,
) -> None:
    purchase = f"unkeyed-{uuid.uuid4()}"
    for _ in range(2):
        response = await authenticated_client.post(
            ENDPOINT, json=_payload(constants, None, purchase_id=purchase)
        )
        assert response.status_code == 201
    assert len(await Enrollment.find({"purchase_id": purchase}).to_list()) == 2


def test_model_declares_partial_unique_index() -> None:
    index = next(
        index.document
        for index in Enrollment.Settings.indexes
        if index.document.get("name") == IDEMPOTENCY_INDEX_NAME
    )
    assert index["unique"] is True
    assert index["partialFilterExpression"] == {"idempotency_key": {"$type": "string"}}
    assert list(index["key"].items()) == [("tenant_id", 1), ("idempotency_key", 1)]


MONGO_TEST_URI = os.getenv("MONGO_TEST_URI")


@pytest.mark.skipif(not MONGO_TEST_URI, reason="needs a throwaway MongoDB")
@pytest.mark.asyncio
async def test_index_on_real_mongo_allows_legacy_nulls_and_blocks_duplicates() -> None:
    from pymongo import AsyncMongoClient
    from pymongo.errors import DuplicateKeyError

    client = AsyncMongoClient(MONGO_TEST_URI)
    database = client[f"saas_test_{uuid.uuid4().hex[:8]}"]
    collection = database["Enrollment"]
    try:
        # Existing production documents: no key, or an explicit null.
        await collection.insert_many([
            {"tenant_id": "t", "uid": "legacy-1"},
            {"tenant_id": "t", "uid": "legacy-2", "idempotency_key": None},
            {"tenant_id": "t", "uid": "legacy-3", "idempotency_key": None},
        ])
        await collection.create_indexes(Enrollment.Settings.indexes)
        await collection.insert_one({
            "tenant_id": "t",
            "uid": "n1",
            "idempotency_key": "k-1234567",
        })
        await collection.insert_one({
            "tenant_id": "u",
            "uid": "n2",
            "idempotency_key": "k-1234567",
        })
        await collection.insert_one({
            "tenant_id": "t",
            "uid": "n3",
            "idempotency_key": None,
        })
        with pytest.raises(DuplicateKeyError):
            await collection.insert_one({
                "tenant_id": "t",
                "uid": "n4",
                "idempotency_key": "k-1234567",
            })
    finally:
        await client.drop_database(database.name)
        await client.close()
