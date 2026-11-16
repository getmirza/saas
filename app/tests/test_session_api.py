"""The HTTP contract of metered sessions, operation coverage and the trial."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.enrollment.models import Enrollment
from server.config import Settings
from server.server import app as fastapi_app
from tests.session_support import (
    COIN,
    SECONDS,
    TENANT,
    a_user,
    coins_for,
    give,
    left,
    spent,
    tenant,
    usages,
)

SERVICE = ["manage:finance/*/*"]


@pytest.fixture(autouse=True)
async def _tenant() -> None:
    await tenant()


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Who the request comes from; a service key by default."""
    who: dict[str, object] = {
        "user": UserData(sub="service-key", tenant_id=TENANT, scopes=SERVICE)
    }

    async def get_user(  # ruff: ignore[unused-async] -- replaces an async method
        self: object, request: object, **kwargs: object
    ) -> UserData:
        return who["user"]

    monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", get_user)
    return who


@pytest.fixture
async def api(caller: dict[str, object]) -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url=f"https://test.uln.me{Settings.base_path}",
    ) as client:
        yield client


def body(user: SimpleNamespace, **fields: object) -> dict[str, object]:
    return {
        "user_id": user.uid,
        "asset": SECONDS,
        "fallback": {"asset": COIN, "unit_price": "0.02", "precheck_units": 60},
        **fields,
    }


async def test_open_heartbeat_finish(api: httpx.AsyncClient) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 10)
    await give(user.uid, COIN, 100)

    opened = await api.post("/sessions", json=body(user, meta_data={"service": "x"}))

    assert opened.status_code == 201, opened.text
    session = opened.json()
    assert session["billing"] == "subscription"
    assert float(session["units_available"]) == pytest.approx(10)
    assert session["cap_units"] is None
    assert session["reason"] is None
    assert session["lease_seconds"] == 90
    uid = session["session_id"]

    beat = await api.post(f"/sessions/{uid}/heartbeat", json={"units_used": 12})
    assert beat.status_code == 200, beat.text
    assert beat.json()["status"] == "open"

    finish = {"units_used": 25, "idempotency_key": f"finish-{uuid4()}"}
    done = await api.post(f"/sessions/{uid}/finish", json=finish)
    again = await api.post(f"/sessions/{uid}/finish", json=finish)

    assert done.status_code == 200, done.text
    result = done.json()
    assert again.json() == result
    assert result["settled"] is True
    assert result["status"] == "finished"
    assert float(result["asset_units_drawn"]) == pytest.approx(10)
    assert float(result["fallback_units"]) == pytest.approx(15)
    assert float(result["fallback_amount"]) == pytest.approx(coins_for(15))
    assert len(result["usages"]) == 2
    assert await left(user.uid, SECONDS) == 0
    [coins] = await usages(user.uid, COIN)
    assert coins.meta_data["service"] == "x"
    assert (coins.actor_type, coins.actor_id) == ("user", "service-key")
    # A heartbeat after the end tells the caller that the session is over.
    late = await api.post(f"/sessions/{uid}/heartbeat", json={"units_used": 30})
    assert late.json()["status"] == "finished"


async def test_a_capped_session_and_a_refused_one(api: httpx.AsyncClient) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)

    capped = (await api.post("/sessions", json=body(user))).json()
    refused = (await api.post("/sessions", json=body(user))).json()

    assert (capped["billing"], float(capped["cap_units"])) == ("subscription", 60)
    assert (refused["billing"], refused["reason"]) == ("refused", "no_units")
    finish = await api.post(
        f"/sessions/{refused['session_id']}/finish",
        json={"units_used": 5, "idempotency_key": "finish-refused"},
    )
    assert finish.status_code == 409
    assert "session_refused" in finish.text


async def test_a_missing_session_is_a_404(api: httpx.AsyncClient) -> None:
    response = await api.post("/sessions/nope/heartbeat", json={"units_used": 1})

    assert response.status_code == 404


async def test_a_person_may_not_run_a_session_for_another_user(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    owner, intruder = a_user(), a_user()
    await give(owner.uid, SECONDS, 60)
    await give(owner.uid, COIN, 100)
    opened = (await api.post("/sessions", json=body(owner))).json()

    caller["user"] = UserData(sub=intruder.uid, tenant_id=TENANT, scopes=[])

    assert (await api.post("/sessions", json=body(owner))).status_code == 403
    uid = opened["session_id"]
    for path, payload in (
        ("heartbeat", {"units_used": 1}),
        ("finish", {"units_used": 1, "idempotency_key": "finish-intruder"}),
    ):
        response = await api.post(f"/sessions/{uid}/{path}", json=payload)
        assert response.status_code == 403, path
    coverage = await api.get(
        f"/operations/x/coverage?asset={SECONDS}&user_id={owner.uid}"
    )
    assert coverage.status_code == 403
    # Their own units: allowed without a scope.
    await give(intruder.uid, SECONDS, 60)
    own = await api.post("/sessions", json={**body(intruder), "user_id": None})
    assert own.status_code == 201
    assert own.json()["billing"] == "subscription"


async def test_coverage_and_a_usage_that_names_its_operation(
    api: httpx.AsyncClient,
) -> None:
    user = a_user()
    operation = f"dictation-{uuid4()}"
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    nothing = (
        await api.get(
            f"/operations/{operation}/coverage?asset={SECONDS}&user_id={user.uid}"
        )
    ).json()
    assert nothing == {
        "operation_key": operation,
        "asset": SECONDS,
        "exists": False,
        "covered_units": "0",
        "pending_units": "0",
        "fallback_units": "0",
        "parts": 0,
    }
    opened = (
        await api.post("/sessions", json=body(user, operation_key=operation))
    ).json()
    await api.post(
        f"/sessions/{opened['session_id']}/finish",
        json={"units_used": 25, "idempotency_key": f"finish-{uuid4()}"},
    )

    coverage = (
        await api.get(
            f"/operations/{operation}/coverage?asset={SECONDS}&user_id={user.uid}"
        )
    ).json()
    assert coverage["exists"] is True
    assert float(coverage["covered_units"]) == pytest.approx(25)
    assert float(coverage["pending_units"]) == pytest.approx(0)

    def file(units: float, key: str) -> dict[str, object]:
        return {
            "user_id": user.uid,
            "asset": COIN,
            "amount": str(coins_for(units)),
            "idempotency_key": key,
            "operation_key": operation,
            "operation_asset": SECONDS,
            "units": units,
        }

    # The file of the same 25 s: covered in full, nothing is recorded.
    covered = await api.post("/usages", json=file(25, "file-covered-1"))
    assert covered.status_code == 200, covered.text
    assert covered.json()["uid"] is None
    assert covered.json()["amount"] == "0"
    assert covered.json()["consumptions"] == []
    assert covered.json()["meta_data"]["operation_units_paid"] == 0
    assert await usages(user.uid, COIN) == []

    # A longer file: only the 15 s above the coverage.
    partly = await api.post("/usages", json=file(40, "file-partly-1"))
    assert partly.status_code == 201, partly.text
    assert float(partly.json()["amount"]) == pytest.approx(coins_for(15))
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(15))
    after = (
        await api.get(
            f"/operations/{operation}/coverage?asset={SECONDS}&user_id={user.uid}"
        )
    ).json()
    assert float(after["fallback_units"]) == pytest.approx(15)

    # A usage without an operation is charged as before.
    plain = await api.post(
        "/usages",
        json={"user_id": user.uid, "asset": COIN, "amount": "1"},
    )
    assert float(plain.json()["amount"]) == pytest.approx(1)


async def test_a_trial_is_granted_once_per_user_and_asset(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    trial = {"user_id": user.uid, "asset": SECONDS, "quota": 1800, "days": 7}

    first = await api.post("/enrollments/trial", json=trial)
    again = await api.post("/enrollments/trial", json={**trial, "quota": 99999})

    assert first.status_code == 200, first.text
    granted = first.json()
    assert again.json()["uid"] == granted["uid"]
    assert granted["acquisition_type"] == "promotion"
    assert granted["idempotency_key"] == f"trial:{SECONDS}:{user.uid}"
    assert granted["meta_data"]["trial"] is True
    assert float(granted["bundles"][0]["quota"]) == pytest.approx(1800)
    assert granted["duration"] == 7
    assert await left(user.uid, SECONDS) == 1800
    enrollments = await Enrollment.find({
        "tenant_id": TENANT,
        "user_id": user.uid,
    }).to_list()
    assert len(enrollments) == 1
    # The trial pays a session; another asset has its own trial.
    session = (await api.post("/sessions", json=body(user))).json()
    assert session["billing"] == "subscription"
    other = await api.post("/enrollments/trial", json={**trial, "asset": "ocr_pages"})
    assert other.json()["uid"] != granted["uid"]
    # Only a service grants a trial, never the person who gets it.
    caller["user"] = UserData(sub=user.uid, tenant_id=TENANT, scopes=[])
    denied = await api.post("/enrollments/trial", json=trial)
    assert denied.status_code == 403


async def test_a_used_up_or_ended_trial_is_not_granted_again(
    api: httpx.AsyncClient,
) -> None:
    from datetime import datetime, timedelta

    user = a_user()
    trial = {"user_id": user.uid, "asset": SECONDS, "quota": 60, "days": 7}
    granted = (await api.post("/enrollments/trial", json=trial)).json()
    enrollment = await Enrollment.find_one({"uid": granted["uid"]})
    enrollment.expire_at = datetime.now() - timedelta(days=1)
    await enrollment.save()

    again = await api.post("/enrollments/trial", json=trial)

    assert again.json()["uid"] == granted["uid"]
    assert await left(user.uid, SECONDS) == 0


async def test_sessions_can_be_listed_for_support(api: httpx.AsyncClient) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)
    await give(user.uid, COIN, 100)
    opened = (await api.post("/sessions", json=body(user))).json()

    one = await api.get(f"/sessions/{opened['session_id']}")

    assert one.status_code == 200, one.text
    assert one.json()["billing"] == "subscription"
    assert one.json()["asset"] == SECONDS


async def test_an_operation_exists_from_the_moment_its_session_opens(
    api: httpx.AsyncClient,
) -> None:
    # A service asks "is this an operation saas keeps?" before it charges the
    # file of a dictation. The live session may not be settled yet.
    user = a_user()
    operation = f"dictation-{uuid4()}"
    await give(user.uid, SECONDS, 60)
    await give(user.uid, COIN, 100)
    url = f"/operations/{operation}/coverage?asset={SECONDS}&user_id={user.uid}"
    assert (await api.get(url)).json()["exists"] is False

    await api.post("/sessions", json=body(user, operation_key=operation))

    coverage = (await api.get(url)).json()
    assert coverage["exists"] is True
    assert float(coverage["covered_units"]) == pytest.approx(0)
    assert coverage["parts"] == 0
    # A refused session opens nothing.
    poor = a_user()
    refused = await api.post("/sessions", json=body(poor, operation_key=operation))
    assert refused.json()["billing"] == "refused"
    poor_url = f"/operations/{operation}/coverage?asset={SECONDS}&user_id={poor.uid}"
    assert (await api.get(poor_url)).json()["exists"] is False
