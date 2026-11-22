"""
Findings of the review of the metered sessions (saas PR 20), each as it was
reported.

1. A person could end a service's session with 0 units, and read sessions.
2. A person could poison an operation so that its real parts were free.
3. A finish key used again made a later session free.
4. An operation part without an idempotency key left a charge nothing paid.
5. A failed usage kept its place in the operation.
6. Which assets a postpaid tenant may borrow was fixed in code.
7. A session whose slot was taken by another went on as if it held it.
8. A stale copy of a session could overwrite a settled one.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from usso import UserData

from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.session import operations, reconciler, services
from apps.session.models import MeteredSession
from apps.usage.services import record_usage
from tests import test_session_api as api_tests
from tests.session_support import (
    COIN,
    SECONDS,
    TENANT,
    a_user,
    coins_for,
    enable_logs,
    give,
    left,
    open_session,
    run,
    spent,
    tenant,
    usages,
)
from tests.test_session_api import SERVICE, body

api = api_tests.api
caller = api_tests.caller


@pytest.fixture(autouse=True)
async def _tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_logs(monkeypatch)
    await tenant()
    await services._sessions().delete_many({"status": {"$in": ["open", "settling"]}})


def person(user: SimpleNamespace) -> UserData:
    """A signed-in end user: no finance scope."""
    return UserData(sub=user.uid, tenant_id=TENANT, amr=["password"], scopes=[])


def service_key(name: str = "toolkit") -> UserData:
    return UserData(
        sub=f"key-{name}",
        tenant_id=TENANT,
        amr=["api_key"],
        sub_type="api_key",
        scopes=SERVICE,
    )


def finish_body(units: float, key: str | None = None) -> dict[str, object]:
    return {"units_used": units, "idempotency_key": key or f"finish-{uuid4()}"}


# --- 1. a person and a service's session -------------------------------------


async def test_a_person_cannot_end_or_read_a_session_a_service_runs_for_them(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    caller["user"] = service_key()
    uid = (await api.post("/sessions", json=body(user))).json()["session_id"]

    # The user dictates for an hour and tells saas it was 0 seconds.
    caller["user"] = person(user)
    ended = await api.post(f"/sessions/{uid}/finish", json=finish_body(0))
    beat = await api.post(f"/sessions/{uid}/heartbeat", json={"units_used": 0})
    read = await api.get(f"/sessions/{uid}")
    listed = await api.get("/sessions")

    assert (ended.status_code, beat.status_code) == (403, 403)
    assert read.status_code == 403
    assert listed.status_code in {404, 405}
    session = await MeteredSession.find_one({"uid": uid})
    assert session.status == "open"

    # The service ends it with what was really used.
    caller["user"] = service_key()
    done = await api.post(f"/sessions/{uid}/finish", json=finish_body(3600))
    assert done.status_code == 200, done.text
    assert await spent(user.uid, SECONDS) == pytest.approx(3600)


async def test_another_service_with_the_scope_may_end_the_session(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)
    await give(user.uid, COIN, 100)
    caller["user"] = service_key("toolkit")
    uid = (await api.post("/sessions", json=body(user))).json()["session_id"]

    caller["user"] = service_key("support")
    done = await api.post(f"/sessions/{uid}/finish", json=finish_body(10))
    read = await api.get(f"/sessions/{uid}")

    assert done.status_code == 200
    assert read.status_code == 200
    assert read.json()["status"] == "finished"


async def test_a_person_runs_and_ends_only_a_session_they_opened_themselves(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user, other = a_user(), a_user()
    await give(user.uid, SECONDS, 60)
    await give(user.uid, COIN, 100)
    caller["user"] = person(user)
    opened = await api.post("/sessions", json={**body(user), "user_id": None})
    uid = opened.json()["session_id"]

    caller["user"] = person(other)
    assert (
        await api.post(f"/sessions/{uid}/finish", json=finish_body(0))
    ).status_code == 403

    caller["user"] = person(user)
    beat = await api.post(f"/sessions/{uid}/heartbeat", json={"units_used": 5})
    done = await api.post(f"/sessions/{uid}/finish", json=finish_body(10))
    assert (beat.status_code, done.status_code) == (200, 200)
    assert float(done.json()["asset_units_drawn"]) == pytest.approx(10)


async def test_coverage_is_for_services_only(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    caller["user"] = person(user)

    own = await api.get(f"/operations/x/coverage?asset={SECONDS}")

    assert own.status_code == 403


# --- 2. poisoning an operation -----------------------------------------------


async def test_a_person_cannot_name_an_operation(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    operation = f"dictation-{uuid4()}"
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    caller["user"] = person(user)

    # A junk asset, a free fallback and the key of a real dictation ...
    session = await api.post(
        "/sessions",
        json={
            "asset": "junk",
            "operation_key": operation,
            "fallback": {"asset": COIN, "unit_price": "0.000001"},
        },
    )
    # ... or a tiny usage that says it measured a million units.
    usage = await api.post(
        "/usages",
        json={
            "user_id": user.uid,
            "asset": COIN,
            "amount": "0.000001",
            "idempotency_key": f"poison-{uuid4()}",
            "operation_key": operation,
            "operation_asset": SECONDS,
            "units": 1_000_000,
        },
    )

    assert (session.status_code, usage.status_code) == (403, 403)
    assert await operations.find(TENANT, user.uid, SECONDS, operation) is None
    # The real part is charged in full.
    caller["user"] = service_key()
    real = (
        await api.post("/sessions", json=body(user, operation_key=operation))
    ).json()
    done = await api.post(
        f"/sessions/{real['session_id']}/finish", json=finish_body(25)
    )
    assert float(done.json()["asset_units_drawn"]) == pytest.approx(25)


async def test_an_operation_of_another_asset_does_not_cover_this_one() -> None:
    user = a_user()
    operation = f"dictation-{uuid4()}"
    await give(user.uid, "junk", 2_000_000)
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)

    await run(user, 1_000_000, asset="junk", operation=operation)
    real = await run(user, 25, operation=operation)

    assert real.asset_units_drawn == pytest.approx(25)
    assert await spent(user.uid, SECONDS) == pytest.approx(25)


async def test_a_fallback_that_is_free_is_not_accepted(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)

    refused = await api.post(
        "/sessions",
        json={**body(user), "fallback": {"asset": COIN, "unit_price": 0}},
    )

    assert refused.status_code == 422


async def test_units_nothing_paid_are_not_counted_as_paid() -> None:
    # A session without a fallback uses more than its units: 15 s are unpaid.
    user = a_user()
    user.operation = f"dictation-{uuid4()}"
    await give(user.uid, SECONDS, 10)
    session = await run(user, 25, operation=user.operation, fallback=False)
    assert (session.asset_units_drawn, session.fallback_amount) == (10, 0)

    # The file of the same audio pays for them.
    from tests.test_session_operations import file_part

    await give(user.uid, COIN, 100)
    await file_part(user, 25)

    assert await spent(user.uid, COIN) == pytest.approx(coins_for(15))


async def test_a_session_that_is_given_up_frees_what_it_reserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = a_user()
    user.operation = f"dictation-{uuid4()}"
    await give(user.uid, COIN, 100)
    real = services.record_usage

    async def broken(  # ruff: ignore[unused-async] -- replaces an async function
        **usage: object,
    ) -> object:
        raise BaseHTTPException(503, "usage_busy", "try again")

    monkeypatch.setattr(services, "record_usage", broken)
    session = await run(user, 25, operation=user.operation)  # a fallback session
    assert session.status == "settling"
    for day in range(services.RECONCILE_MAX_TRIES + 1):
        await reconciler.reconcile(now=services._now() + timedelta(days=day + 1))
    session = await MeteredSession.find_one({"uid": session.uid})
    assert session.status == "failed"

    # Nothing was paid for those 25 s: the file pays them.
    monkeypatch.setattr(services, "record_usage", real)
    from tests.test_session_operations import file_part

    await file_part(user, 25)
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(25))


# --- 3. a finish key used again ----------------------------------------------


async def test_a_finish_key_used_for_another_session_does_not_make_it_free() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 10)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    second = await open_session(user)

    first = await services.finish(first, 25, "finish-same-key")
    second = await services.finish(second, 25, "finish-same-key")

    # 10 s and 15 s in coins, then 25 s in coins: nothing is free.
    assert first.asset_units_drawn == pytest.approx(10)
    assert second.status == "finished"
    assert second.fallback_amount == pytest.approx(coins_for(25))
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(40))
    keys = [u.idempotency_key for u in await usages(user.uid, COIN)]
    assert keys == [f"session:{first.uid}:fallback", f"session:{second.uid}:fallback"]


# --- 4 and 5. operation parts and their keys ---------------------------------


async def test_a_usage_that_names_an_operation_needs_its_own_key(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    await give(user.uid, COIN, 100)
    usage = {
        "user_id": user.uid,
        "asset": COIN,
        "amount": "1",
        "operation_key": f"dictation-{uuid4()}",
        "operation_asset": SECONDS,
        "units": 50,
    }

    no_key = await api.post("/usages", json=usage)
    no_asset = await api.post(
        "/usages",
        json={**usage, "idempotency_key": "file-0001-x", "operation_asset": None},
    )
    no_units = await api.post(
        "/usages", json={**usage, "idempotency_key": "file-0002-x", "units": None}
    )

    assert (no_key.status_code, no_asset.status_code, no_units.status_code) == (
        422,
        422,
        422,
    )
    assert await usages(user.uid, COIN) == []


async def test_a_usage_that_failed_keeps_no_place_in_its_operation(
    api: httpx.AsyncClient, caller: dict[str, object]
) -> None:
    user = a_user()
    operation = f"dictation-{uuid4()}"
    await give(user.uid, COIN, 1)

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

    refused = await api.post("/usages", json=file(3600, "file-too-much"))
    assert refused.status_code == 402
    record = await operations.find(TENANT, user.uid, SECONDS, operation)
    assert operations.fallback_units(record) == 0

    # The retry with the same key, now with coins, is charged in full.
    await give(user.uid, COIN, 100)
    paid = await api.post("/usages", json=file(3600, "file-too-much"))
    again = await api.post("/usages", json=file(3600, "file-too-much"))

    assert paid.status_code == 201, paid.text
    assert again.json()["uid"] == paid.json()["uid"]
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(3600))
    record = await operations.find(TENANT, user.uid, SECONDS, operation)
    assert operations.fallback_units(record) == pytest.approx(3600)


async def test_a_usage_that_was_saved_but_reported_failed_keeps_its_place(
    api: httpx.AsyncClient,
    caller: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.usage import routes as usage_routes

    user = a_user()
    operation = f"dictation-{uuid4()}"
    await give(user.uid, COIN, 100)
    usage = {
        "user_id": user.uid,
        "asset": COIN,
        "amount": str(coins_for(30)),
        "idempotency_key": "file-lost-answer",
        "operation_key": operation,
        "operation_asset": SECONDS,
        "units": 30,
    }
    real = usage_routes.record_usage

    async def saved_then_lost(**fields: object) -> object:
        await real(**fields)
        raise BaseHTTPException(503, "cache_unavailable", "retry")

    monkeypatch.setattr(usage_routes, "record_usage", saved_then_lost)
    assert (await api.post("/usages", json=usage)).status_code == 503
    monkeypatch.setattr(usage_routes, "record_usage", real)

    # The retry returns the usage and the operation counts its 30 s again.
    retry = await api.post("/usages", json=usage)

    assert retry.status_code == 201, retry.text
    record = await operations.find(TENANT, user.uid, SECONDS, operation)
    assert operations.fallback_units(record) == pytest.approx(30)
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(30))


# --- 6. which assets a tenant may borrow -------------------------------------


async def test_borrowable_assets_are_tenant_configuration() -> None:
    config = await tenant(billing_mode="postpaid")
    user = a_user()

    # By default only coins are borrowed.
    assert config.borrowable_assets == ["coin"]
    for asset, headroom in ((COIN, Decimal(100)), ("credits", Decimal(0))):
        snapshot = await build_billing_snapshot(
            tenant_id=TENANT, asset=asset, user_id=user.uid
        )
        assert snapshot.remaining_headroom == headroom
    with pytest.raises(BaseHTTPException):
        await record_usage(
            tenant_id=TENANT,
            user_id=user.uid,
            asset="credits",
            amount=Decimal(5),
            borrow=True,
        )

    # A tenant that sells credits on credit says so in its configuration.
    config.borrowable_assets = ["coin", "credits"]
    await config.save()
    snapshot = await build_billing_snapshot(
        tenant_id=TENANT, asset="credits", user_id=user.uid
    )
    assert snapshot.remaining_headroom == Decimal(100)
    usage = await record_usage(
        tenant_id=TENANT,
        user_id=user.uid,
        asset="credits",
        amount=Decimal(5),
        borrow=True,
    )
    assert usage.amount == Decimal(5)

    # And one that lends nothing: not even coins.
    config.borrowable_assets = []
    await config.save()
    other = a_user()
    with pytest.raises(BaseHTTPException):
        await record_usage(
            tenant_id=TENANT,
            user_id=other.uid,
            asset=COIN,
            amount=Decimal(1),
            borrow=True,
        )
    config.borrowable_assets = ["coin"]
    await config.save()


async def test_a_tenant_without_configuration_borrows_coins_only() -> None:
    assert await Configuration.borrowable(f"tenant-{uuid4()}") == ["coin"]


# --- 7. a session that lost its slot -----------------------------------------


async def _lose_slot(session: MeteredSession) -> None:
    long_ago = services._now() - timedelta(minutes=10)
    await services._slots().update_one(
        {"_id": session.slot}, {"$set": {"lease_until": long_ago}}
    )
    await services._sessions().update_one(
        {"uid": session.uid}, {"$set": {"lease_until": long_ago}}
    )


async def test_a_session_that_lost_its_slot_takes_a_free_one_again() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    await _lose_slot(first)
    third = await open_session(user)  # takes the slot the first one lost
    assert third.slot == first.slot

    beaten = await services.heartbeat(first, 30)

    # One slot was still free: the session goes on as it was.
    assert beaten.billing == "subscription"
    assert beaten.slot is not None
    assert beaten.slot != third.slot
    assert await services.live_sessions(TENANT, user.uid, SECONDS) == 2


async def test_a_session_that_lost_its_slot_to_a_full_limit_goes_to_the_fallback() -> (
    None
):
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    await open_session(user)
    await _lose_slot(first)
    await open_session(user)  # the limit of 2 is full again without the first

    beaten = await services.heartbeat(first, 30)

    # The caller is told; the session is no longer paid from the units.
    assert (beaten.billing, beaten.reason) == ("fallback", "session_limit")
    assert beaten.slot is None
    assert await services.live_sessions(TENANT, user.uid, SECONDS) == 2
    assert beaten.subscription_units == pytest.approx(30)
    # The 30 s it used while it was a subscription session are drawn from the
    # units; only the 10 s after the switch go to the fallback.
    done = await services.finish(beaten, 40, f"finish-{uuid4()}")
    assert done.asset_units_drawn == pytest.approx(30)
    assert done.fallback_units == pytest.approx(10)
    assert done.fallback_amount == pytest.approx(coins_for(10))
    assert await spent(user.uid, SECONDS) == pytest.approx(30)


async def test_a_switched_session_draws_only_the_units_that_are_left() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 20)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    await open_session(user)
    await _lose_slot(first)
    await open_session(user)
    beaten = await services.heartbeat(first, 30)
    assert beaten.billing == "fallback"

    # 30 s were used before the switch, but only 20 s of units are left: the
    # rest of those 30 s and the 5 s after the switch go to the fallback.
    done = await services.finish(beaten, 35, f"finish-{uuid4()}")

    assert done.asset_units_drawn == pytest.approx(20)
    assert done.fallback_amount == pytest.approx(coins_for(15))


async def test_a_switched_session_of_an_operation_is_charged_once() -> None:
    user = a_user()
    operation = f"dictation-{uuid4()}"
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    first = await open_session(user, operation=operation)
    await open_session(user)
    await _lose_slot(first)
    await open_session(user)
    beaten = await services.heartbeat(first, 30)
    await services.finish(beaten, 40, f"finish-{uuid4()}")

    # The retry replays the same 40 s: the 30 s drawn and the 10 s paid in
    # coins cover it.
    again = await run(user, 40, operation=operation)

    assert await spent(user.uid, SECONDS) == pytest.approx(30)
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(10))
    assert again.covered_units == pytest.approx(30)


# --- 8. a stale copy of a session --------------------------------------------


async def test_a_stale_copy_cannot_undo_a_settled_session() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    session = await open_session(user)
    await services._sessions().update_one(
        {"uid": session.uid},
        {
            "$set": {
                "status": "settling",
                "finish_key": "finish-stale-1",
                "finish_units": 25.0,
            }
        },
    )
    stale = await MeteredSession.find_one({"uid": session.uid})
    fresh = await MeteredSession.find_one({"uid": session.uid})

    settled = await services.settle(fresh)
    # A second worker still holds the copy from before.
    again = await services.settle(stale)

    assert (settled.status, again.status) == ("finished", "finished")
    stored = await MeteredSession.find_one({"uid": session.uid})
    assert stored.status == "finished"
    assert stored.asset_units_drawn == pytest.approx(25)
    assert stored.asked == pytest.approx(25)
    assert len(stored.usage_ids) == 1
    assert await spent(user.uid, SECONDS) == pytest.approx(25)
    assert await left(user.uid, SECONDS) == pytest.approx(3575)


async def test_a_heartbeat_during_a_settle_is_not_lost_or_undone() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    session = await open_session(user)
    stale = await MeteredSession.find_one({"uid": session.uid})

    done = await services.finish(session, 25, f"finish-{uuid4()}")
    late = await services.heartbeat(stale, 99)

    assert (done.status, late.status) == ("finished", "finished")
    assert late.finish_units == pytest.approx(25)
    assert late.asset_units_drawn == pytest.approx(25)


# --- a given-up session that another worker settled -------------------------


async def test_giving_up_frees_the_reservation_only_when_the_session_was_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = a_user()
    user.operation = f"dictation-{uuid4()}"
    await give(user.uid, COIN, 100)
    session = await open_session(user, operation=user.operation)
    await services._sessions().update_one(
        {"uid": session.uid},
        {
            "$set": {
                "status": "settling",
                "finish_key": "finish-given-up-1",
                "finish_units": 25.0,
                "due_at": services._now(),
                "tries": services.RECONCILE_MAX_TRIES - 1,
            }
        },
    )
    settle = services.settle
    released: list[str] = []
    release = services.release_reserved

    async def settled_by_another_worker(stale: MeteredSession) -> MeteredSession:
        # Another worker settles it; this one fails on its last try.
        await settle(await MeteredSession.find_one({"uid": stale.uid}))
        raise ConnectionError

    async def spy(target: MeteredSession) -> None:
        released.append(target.uid)
        await release(target)

    monkeypatch.setattr(services, "settle", settled_by_another_worker)
    monkeypatch.setattr(services, "release_reserved", spy)

    await reconciler.reconcile(now=services._now() + timedelta(minutes=1))

    stored = await MeteredSession.find_one({"uid": session.uid})
    assert stored.status == "finished"
    assert released == []
    # The 25 s it paid still count: the file of the same audio is covered.
    record = await operations.find(TENANT, user.uid, SECONDS, user.operation)
    assert operations.fallback_units(record) == pytest.approx(25)
