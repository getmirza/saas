"""
Metered sessions: how a session is paid, its slot, its cap, and its charge.

Ported from the reviewed rules of ai-toolkit PR 136 (keyboard subscription):
a session draws the user's units of an asset first and puts the rest on the
fallback asset; at most N sessions run on the asset at the same time; a
session nothing else can pay is cut at the units that are free.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest

from apps.session import services
from apps.session.models import MeteredSession
from tests.session_support import (
    COIN,
    SECONDS,
    TENANT,
    a_user,
    coins_for,
    give,
    left,
    open_session,
    run,
    spent,
    tenant,
    usages,
)


@pytest.fixture(autouse=True)
async def _tenant() -> None:
    await tenant()


# --- how a session is paid ---------------------------------------------------


async def test_units_and_coins_make_a_subscription_session_without_a_cap() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)

    session = await open_session(user)

    assert session.billing == "subscription"
    assert session.reason is None
    assert session.units_available == 3600
    assert session.cap_units is None
    assert session.reserved_units == 0
    assert session.status == "open"


async def test_a_session_within_the_units_left_costs_no_coins() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 100)
    await give(user.uid, COIN, 100)

    session = await run(user, 12.5, key="finish-0001")

    assert session.status == "finished"
    assert session.asset_units_drawn == pytest.approx(12.5)
    assert session.fallback_amount == 0
    [usage] = await usages(user.uid, SECONDS)
    assert float(usage.amount) == pytest.approx(12.5)
    assert usage.idempotency_key == f"session:{session.uid}:asset"
    assert usage.meta_data["billing"] == "subscription"
    assert usage.meta_data["session_id"] == session.uid
    assert (usage.actor_type, usage.actor_id) == ("api_key", "test-key")
    assert await left(user.uid, SECONDS) == pytest.approx(87.5)
    assert await usages(user.uid, COIN) == []


async def test_units_above_what_is_left_go_to_the_fallback_asset() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 10)
    await give(user.uid, COIN, 100)

    session = await run(user, 25, key="finish-0002")

    assert session.asset_units_drawn == 10
    assert session.fallback_units == 15
    assert session.fallback_amount == pytest.approx(coins_for(15))
    assert await left(user.uid, SECONDS) == 0
    [coins] = await usages(user.uid, COIN)
    assert float(coins.amount) == pytest.approx(coins_for(15))
    assert coins.idempotency_key == f"session:{session.uid}:fallback"
    assert coins.meta_data["billing"] == "subscription_overflow"
    assert coins.meta_data["units"] == 15
    assert len(session.usage_ids) == 2


async def test_no_units_is_a_fallback_session() -> None:
    user = a_user()
    await give(user.uid, COIN, 100)

    session = await open_session(user)
    assert (session.billing, session.reason) == ("fallback", "no_units")
    assert session.slot is None

    session = await services.finish(session, 30, "finish-0003")

    assert session.asset_units_drawn == 0
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(30))
    [coins] = await usages(user.uid, COIN)
    assert coins.meta_data["billing"] == "fallback"


async def test_nothing_to_pay_with_is_refused() -> None:
    user = a_user()

    session = await open_session(user)

    assert (session.billing, session.status, session.reason) == (
        "refused",
        "refused",
        "no_units",
    )
    assert session.lease_until is None


async def test_the_fallback_precheck_is_the_callers_amount() -> None:
    # 60 s at the caller's price is 1.2 coins: 1 coin is not enough.
    user = a_user()
    await give(user.uid, COIN, 1)
    assert (await open_session(user)).billing == "refused"

    await give(user.uid, COIN, 1)
    assert (await open_session(user)).billing == "fallback"


async def test_overdue_fallback_debt_does_not_stop_a_subscription_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Intended: the user paid for these units. The debt only stops what is
    # paid in coins, so the session is capped at the units left.
    user = a_user()
    await give(user.uid, SECONDS, 60)
    await give(user.uid, COIN, 100)
    snapshot = services.build_billing_snapshot

    async def overdue(**scope: object) -> object:
        return (await snapshot(**scope)).model_copy(update={"overdue": True})

    monkeypatch.setattr(services, "build_billing_snapshot", overdue)

    session = await open_session(user)

    assert session.billing == "subscription"
    assert session.cap_units == 60
    # Without units the same user is refused.
    assert (await open_session(a_user())).billing == "refused"


# --- the concurrency slot ----------------------------------------------------


async def test_a_third_session_at_the_same_time_runs_on_the_fallback() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    second = await open_session(user)

    third = await open_session(user)

    assert (first.billing, second.billing) == ("subscription", "subscription")
    assert (third.billing, third.reason) == ("fallback", "session_limit")
    assert await services.live_sessions(TENANT, user.uid, SECONDS) == 2
    # A finished session frees its slot.
    await services.finish(first, 1, "finish-0004")
    assert (await open_session(user)).billing == "subscription"


async def test_only_the_limit_of_many_simultaneous_starts_get_a_slot() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)

    sessions = await asyncio.gather(*(open_session(user) for _ in range(8)))

    assert [s.billing for s in sessions].count("subscription") == 2
    assert [s.reason for s in sessions].count("session_limit") == 6
    # Another user is not affected.
    other = a_user()
    await give(other.uid, SECONDS, 60)
    await give(other.uid, COIN, 100)
    assert (await open_session(other)).billing == "subscription"


async def test_the_limit_is_tenant_data_per_asset() -> None:
    await tenant(max_sessions=1)
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, "ocr_pages", 100)
    await give(user.uid, COIN, 100)

    assert (await open_session(user)).billing == "subscription"
    assert (await open_session(user)).reason == "session_limit"
    # An asset without rules has no limit.
    pages = [await open_session(user, asset="ocr_pages") for _ in range(5)]
    assert {s.billing for s in pages} == {"subscription"}
    assert {s.slot for s in pages} == {None}


async def test_a_session_without_a_heartbeat_loses_its_slot() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    second = await open_session(user)
    long_ago = services._now() - timedelta(minutes=10)
    await services._slots().update_many(
        {"session_id": first.uid}, {"$set": {"lease_until": long_ago}}
    )

    assert await services.live_sessions(TENANT, user.uid, SECONDS) == 1
    third = await open_session(user)

    assert third.billing == "subscription"
    assert third.slot == first.slot
    # The dead session cannot take the slot back with a late heartbeat.
    await services.heartbeat(first, 5)
    slot = await services._slots().find_one({"_id": first.slot})
    assert slot["session_id"] == third.uid
    assert second.slot != third.slot


async def test_a_heartbeat_renews_the_lease_and_keeps_the_units() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 3600)
    await give(user.uid, COIN, 100)
    session = await open_session(user)
    soon = services._now() + timedelta(seconds=1)
    await services._sessions().update_one(
        {"uid": session.uid}, {"$set": {"lease_until": soon}}
    )

    beaten = await services.heartbeat(session, 12)
    beaten = await services.heartbeat(beaten, 7)  # an older report: kept at 12

    assert beaten.units_used == 12
    assert beaten.lease_until - soon > timedelta(seconds=80)
    slot = await services._slots().find_one({"_id": session.slot})
    assert slot["lease_until"] - soon > timedelta(seconds=80)


# --- a session nothing else can pay ------------------------------------------


async def test_without_a_fallback_the_session_is_capped_at_the_units_left() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)

    session = await open_session(user)

    assert session.billing == "subscription"
    assert session.cap_units == 60
    assert session.reserved_units == 60

    session = await services.finish(session, 45, "finish-0005")

    assert session.asset_units_drawn == 45
    assert session.reserved_units == 0
    assert await left(user.uid, SECONDS) == 15


async def test_under_the_assets_minimum_a_capped_session_is_refused() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 4.9)

    session = await open_session(user)

    assert (session.billing, session.reason) == ("refused", "no_units")
    assert await services.live_sessions(TENANT, user.uid, SECONDS) == 0
    assert session.reserved_units == 0


async def test_with_a_fallback_a_few_units_still_start_a_session() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 0.4)
    await give(user.uid, COIN, 100)

    session = await run(user, 3)

    assert session.cap_units is None
    assert session.asset_units_drawn == pytest.approx(0.4)
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(2.6))


async def test_a_second_capped_session_gets_only_the_units_not_reserved() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)
    first = await open_session(user)
    await services._sessions().update_one(
        {"uid": first.uid}, {"$set": {"reserved_units": 40.0, "cap_units": 40.0}}
    )

    second = await open_session(user)

    assert second.cap_units == 20
    assert second.reserved_units == 20


async def test_a_second_capped_session_is_refused_when_too_little_is_free() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)
    first = await open_session(user)
    assert first.cap_units == 60

    second = await open_session(user)

    assert (second.billing, second.reason) == ("refused", "no_units")
    assert await services.live_sessions(TENANT, user.uid, SECONDS) == 1


async def test_units_stay_reserved_until_the_finished_session_is_settled() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)
    first = await open_session(user)
    # Its finish arrived, its usage is not recorded yet.
    await services._sessions().update_one(
        {"uid": first.uid},
        {
            "$set": {
                "status": "settling",
                "finish_key": "finish-0006",
                "finish_units": 45.0,
                "reserved_units": 45.0,
                "hold_until": services._now() + timedelta(minutes=10),
            }
        },
    )
    await services._slots().delete_many({"session_id": first.uid})

    second = await open_session(user)
    assert second.cap_units == 15

    # Settled: its units are drawn, nothing stays reserved.
    await services.settle(await MeteredSession.find_one({"uid": first.uid}))
    await services.finish(second, 0, "finish-0007")
    third = await open_session(user)
    assert third.cap_units == 15


async def test_two_capped_sessions_starting_together_share_what_is_left() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 60)

    sessions = await asyncio.gather(*(open_session(user) for _ in range(2)))

    assert sum(s.cap_units or 0 for s in sessions) <= 60


async def test_a_session_with_a_fallback_reserves_nothing() -> None:
    from apps.usage.services import record_usage

    user = a_user()
    await give(user.uid, SECONDS, 60)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    assert (first.cap_units, first.reserved_units) == (None, 0)
    # The coins are gone when the second one starts: it is capped, at all 60.
    await record_usage(
        tenant_id=TENANT, user_id=user.uid, asset=COIN, amount=Decimal(100)
    )

    second = await open_session(user)

    assert second.cap_units == 60


# --- workspace and personal units --------------------------------------------


async def test_personal_units_pay_a_session_in_a_team_workspace() -> None:
    user = a_user(workspace_id=f"team-{a_user().uid}")
    await give(user.uid, SECONDS, 120)
    await give(user.uid, COIN, 100)

    session = await run(user, 20)

    assert session.billing == "subscription"
    assert session.units_available == 120
    assert session.asset_units_drawn == 20
    assert await left(user.uid, SECONDS) == 100
    [usage] = await usages(user.uid, SECONDS)
    assert usage.workspace_id == user.workspace_id


async def test_workspace_units_are_drawn_before_personal_ones() -> None:
    team = f"team-{a_user().uid}"
    user = a_user(workspace_id=team)
    await give("the-team-owner", SECONDS, 30, workspace_id=team)
    await give(user.uid, SECONDS, 50)
    await give(user.uid, COIN, 100)

    session = await run(user, 70)

    assert session.units_available == 80
    assert session.asset_units_drawn == 70
    assert await left("the-team-owner", SECONDS, workspace_id=team) == 0
    assert await left(user.uid, SECONDS) == 10
    assert await usages(user.uid, COIN) == []


async def test_a_team_pack_the_user_bought_is_counted_once() -> None:
    # It shows in the workspace's enrollments and in the user's own.
    team = f"team-{a_user().uid}"
    user = a_user(workspace_id=team)
    await give(user.uid, SECONDS, 50, workspace_id=team)
    await give(user.uid, COIN, 100)

    session = await run(user, 80)

    assert session.units_available == 50
    assert session.asset_units_drawn == 50
    assert await spent(user.uid, COIN) == pytest.approx(coins_for(30))


# --- finishing ---------------------------------------------------------------


async def test_a_repeated_finish_charges_nothing_more() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 10)
    await give(user.uid, COIN, 100)
    session = await open_session(user)

    first = await services.finish(session, 25, "finish-0008")
    again = await services.finish(session, 25, "finish-0008")
    other = await services.finish(session, 99, "finish-0009")

    for result in (again, other):
        assert result.status == "finished"
        assert result.asset_units_drawn == first.asset_units_drawn == 10
        assert result.fallback_amount == first.fallback_amount
        assert result.finish_units == 25
    assert len(await usages(user.uid, SECONDS)) == 1
    assert len(await usages(user.uid, COIN)) == 1


async def test_two_finishes_at_the_same_time_charge_once() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 100)
    await give(user.uid, COIN, 100)
    session = await open_session(user)

    await asyncio.gather(
        *(services.finish(session, 25, f"finish-race-{n}") for n in range(4))
    )

    assert await spent(user.uid, SECONDS) == 25
    assert len(await usages(user.uid, SECONDS)) == 1


async def test_units_spent_by_another_session_meanwhile_go_to_the_fallback() -> None:
    # Both sessions started with 30 s left; the other one ended first.
    user = a_user()
    await give(user.uid, SECONDS, 30)
    await give(user.uid, COIN, 100)
    first = await open_session(user)
    second = await open_session(user)

    await services.finish(first, 30, "finish-0010")
    second = await services.finish(second, 20, "finish-0011")

    assert second.asset_units_drawn == 0
    assert second.fallback_amount == pytest.approx(coins_for(20))


async def test_missing_coins_for_the_overflow_are_reported_not_raised() -> None:
    user = a_user()
    await give(user.uid, SECONDS, 10)
    await give(user.uid, COIN, 1.2)
    session = await open_session(user)
    # The coins are spent while the session runs.
    from apps.usage.services import record_usage

    await record_usage(
        tenant_id=TENANT, user_id=user.uid, asset=COIN, amount=Decimal("1.2")
    )

    session = await services.finish(session, 25, "finish-0012")

    assert session.status == "finished"
    assert session.asset_units_drawn == 10
    assert session.fallback_amount == 0
    assert session.fallback_unpaid == pytest.approx(coins_for(15))


async def test_units_are_never_borrowed_on_a_postpaid_tenant() -> None:
    await tenant(billing_mode="postpaid")
    user = a_user()
    await give(user.uid, SECONDS, 10)

    session = await run(user, 25)

    # The tenant's credit pays the overflow in coins; seconds get no debt.
    assert session.billing == "subscription"
    assert session.cap_units is None
    assert session.asset_units_drawn == 10
    assert session.fallback_amount == pytest.approx(coins_for(15))
    assert await spent(user.uid, SECONDS) == 10
