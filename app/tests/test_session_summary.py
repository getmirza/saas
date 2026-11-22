"""``GET /sessions/summary``: what a user has of a metered asset, for the app."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from server.config import Settings
from server.server import app as fastapi_app
from tests.session_support import COIN, SECONDS, TENANT, a_user, give, tenant

SERVICE = ["manage:finance/*/*"]


@pytest.fixture(autouse=True)
async def _tenant() -> None:
    await tenant()


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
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


async def summary(api: httpx.AsyncClient, user_id: str) -> dict:
    response = await api.get(
        "/sessions/summary", params={"asset": SECONDS, "user_id": user_id}
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_nothing_bought(api: httpx.AsyncClient) -> None:
    user = a_user()
    await give(user.uid, COIN, 100)

    result = await summary(api, user.uid)

    assert float(result["units_left"]) == pytest.approx(0)
    assert result["expire_at"] is None
    assert result["live_sessions"] == 0
    assert result["max_sessions"] == 2


async def test_units_and_the_last_end(api: httpx.AsyncClient) -> None:
    user = a_user()
    soon = datetime.now() + timedelta(days=3)
    later = datetime.now() + timedelta(days=30)
    await give(user.uid, SECONDS, 3600, expire_at=soon)
    await give(user.uid, SECONDS, 18000, expire_at=later)
    # An expired package does not count.
    await give(user.uid, SECONDS, 999, expire_at=datetime.now() - timedelta(days=1))

    result = await summary(api, user.uid)

    assert float(result["units_left"]) == pytest.approx(21600)
    end = datetime.fromisoformat(result["expire_at"])
    assert abs(end - later) < timedelta(seconds=1)


async def test_a_running_session_is_counted(api: httpx.AsyncClient) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 600)
    await give(user.uid, COIN, 100)
    opened = await api.post(
        "/sessions",
        json={
            "user_id": user.uid,
            "asset": SECONDS,
            "fallback": {"asset": COIN, "unit_price": "0.02", "precheck_units": 60},
        },
    )
    assert opened.json()["billing"] == "subscription"

    result = await summary(api, user.uid)

    assert result["live_sessions"] == 1
    assert result["max_sessions"] == 2


async def test_a_person_reads_only_their_own(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    me, other = a_user(), a_user()
    await give(me.uid, SECONDS, 60)
    caller["user"] = UserData(sub=me.uid, tenant_id=TENANT, scopes=[])

    own = await api.get("/sessions/summary", params={"asset": SECONDS})
    theirs = await api.get(
        "/sessions/summary", params={"asset": SECONDS, "user_id": other.uid}
    )

    assert own.status_code == 200, own.text
    assert float(own.json()["units_left"]) == pytest.approx(60)
    assert theirs.status_code == 403


async def test_the_trial_is_flagged_while_it_has_units(
    api: httpx.AsyncClient,
) -> None:
    # The gift's key is "trial:<asset>:<user>" (shop client gift); only that
    # enrollment, while it still has units, makes the summary say trial.
    user = a_user()
    later = datetime.now() + timedelta(days=7)
    await give(
        user.uid,
        SECONDS,
        3600,
        expire_at=later,
        acquisition_type="promotion",
        idempotency_key=f"trial:{SECONDS}:{user.uid}",
    )

    result = await summary(api, user.uid)

    assert result["trial"] is True


async def test_a_paid_package_is_not_a_trial(api: httpx.AsyncClient) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600, expire_at=datetime.now() + timedelta(days=30))

    assert (await summary(api, user.uid))["trial"] is False


async def test_an_expired_trial_is_not_flagged(api: httpx.AsyncClient) -> None:
    user = a_user()
    await give(
        user.uid,
        SECONDS,
        3600,
        expire_at=datetime.now() - timedelta(days=1),
        acquisition_type="promotion",
        idempotency_key=f"trial:{SECONDS}:{user.uid}",
    )

    assert (await summary(api, user.uid))["trial"] is False
