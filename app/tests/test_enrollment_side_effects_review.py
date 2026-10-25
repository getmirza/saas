"""Review repro: side effects that raise once are never applied on replay."""

import uuid

import httpx
import pytest

from apps.billing import enrollment_side_effects
from apps.enrollment import routes as enrollment_routes
from apps.enrollment.models import Enrollment
from tests.constants import StaticData

USER = "user-rp-side-effects"


@pytest.mark.asyncio
async def test_side_effects_failing_once_are_applied_on_the_retry(
    authenticated_client: httpx.AsyncClient,
    constants: StaticData,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = enrollment_side_effects.apply_enrollment_side_effects

    async def flaky(enrollment: Enrollment, *, tenant_id: str) -> None:
        calls.append(enrollment.uid)
        if len(calls) == 1:
            # e.g. a Mongo hiccup in Configuration.is_postpaid, before any write
            raise RuntimeError("transient")
        await real(enrollment, tenant_id=tenant_id)

    monkeypatch.setattr(enrollment_routes, "apply_enrollment_side_effects", flaky)
    purchase = str(uuid.uuid4())
    body = {
        "user_id": USER,
        "bundles": [{"asset": "coin", "quota": "100"}],
        "price": "50000",
        "purchase_id": purchase,
        "acquisition_type": "purchased",
        "status": "active",
        "idempotency_key": f"shop:{purchase}:item-1",
    }
    try:
        with pytest.raises(RuntimeError):
            await authenticated_client.post("/enrollments", json=body)
        retry = await authenticated_client.post("/enrollments", json=body)
        stored = await Enrollment.find_one({"purchase_id": purchase})
        assert stored.side_effects_state == "failed"
        # Shop treats 201 as delivered; the side effects must have run by then.
        assert retry.status_code != 201 or len(calls) == 2
    finally:
        await Enrollment.get_pymongo_collection().delete_many({"user_id": USER})
