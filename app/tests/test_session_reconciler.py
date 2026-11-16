"""
Sessions that did not settle by themselves are settled later, once.

- The amount is stored on the session before the usage is recorded; a replay
  records exactly that amount under the same key, whatever is left by then.
- A session that never finished is settled with its last heartbeat's units.
- A settle that failed is tried again, oldest due first, and given up loudly.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.session import operations, reconciler, services
from apps.session.models import MeteredSession
from apps.usage.services import record_usage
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
    spent,
    tenant,
    usages,
)
from tests.test_session_operations import file_part


@pytest.fixture(autouse=True)
async def _tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_logs(monkeypatch)
    await tenant()
    # Sessions other tests left open would be picked up by a pass.
    await services._sessions().delete_many({"status": {"$in": ["open", "settling"]}})


@pytest.fixture
async def payer() -> SimpleNamespace:
    user = a_user()
    user.operation = f"dictation-{uuid4()}"
    await give(user.uid, COIN, 1000)
    return user


class Saas:
    """Make the recording of usages fail the way a broken deploy does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fail: dict[str, int] = {}
        self.lose: dict[str, int] = {}
        self.calls: list[dict[str, object]] = []
        real = services.record_usage

        async def record(**usage: object) -> object:
            self.calls.append(usage)
            asset = usage["asset"]
            if self.fail.get(asset, 0) > 0:
                self.fail[asset] -= 1
                raise BaseHTTPException(503, "usage_busy", "try again")
            saved = await real(**usage)
            if self.lose.get(asset, 0) > 0:
                # Saved, but the process stops before it learns so.
                self.lose[asset] -= 1
                raise ConnectionError
            return saved

        monkeypatch.setattr(services, "record_usage", record)


@pytest.fixture
def saas(monkeypatch: pytest.MonkeyPatch) -> Saas:
    return Saas(monkeypatch)


def later(minutes: float = 6) -> datetime:
    return services._now() + timedelta(minutes=minutes)


async def finish(
    user: SimpleNamespace, units: float, **options: object
) -> MeteredSession:
    session = await open_session(user, **options)
    return await services.finish(session, units, f"finish-{uuid4()}")


# --- asked before drawn ------------------------------------------------------


async def test_a_usage_that_was_saved_but_not_noted_is_not_paid_on_the_fallback_too(
    payer: SimpleNamespace, saas: Saas
) -> None:
    # 60 s left, 60 s used. The usage is saved; the process stops before the
    # session learns it.
    await give(payer.uid, SECONDS, 60)
    saas.lose[SECONDS] = 1

    session = await finish(payer, 60, operation=payer.operation)

    assert session.status == "settling"
    assert session.asked == 60
    assert session.asset_units_drawn is None
    assert await left(payer.uid, SECONDS) == 0

    # The reconciler finds 0 s left. It must still record the 60 s first
    # asked, under the same key, and learn that they were drawn.
    counts = await reconciler.reconcile(now=later())

    assert counts == {"expired": 0, "settled": 1, "failed": 0}
    session = await MeteredSession.find_one({"uid": session.uid})
    assert session.status == "finished"
    assert session.asset_units_drawn == 60
    assert await spent(payer.uid, SECONDS) == 60
    assert await usages(payer.uid, COIN) == []
    last = saas.calls[-1]
    assert (last["asset"], last["amount"]) == (SECONDS, Decimal("60.0"))
    assert last["idempotency_key"] == f"session:{session.uid}:asset"
    # Its file is covered by those seconds.
    await file_part(payer, 60)
    assert await usages(payer.uid, COIN) == []


async def test_a_lost_outcome_without_an_operation_is_not_paid_twice(
    payer: SimpleNamespace, saas: Saas
) -> None:
    await give(payer.uid, SECONDS, 60)
    saas.lose[SECONDS] = 1
    session = await finish(payer, 60)

    await reconciler.reconcile(now=later())

    session = await MeteredSession.find_one({"uid": session.uid})
    assert (session.status, session.asset_units_drawn) == ("finished", 60)
    assert await usages(payer.uid, COIN) == []


async def test_a_restart_before_anything_was_asked_draws_what_is_left(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 40)
    session = await open_session(payer)
    # The finish was noted, then the process stopped.
    await services._sessions().update_one(
        {"uid": session.uid},
        {
            "$set": {
                "status": "settling",
                "finish_key": "finish-restart",
                "finish_units": 60.0,
                "due_at": services._now(),
            }
        },
    )

    counts = await reconciler.reconcile(now=later())

    assert counts["settled"] == 1
    assert await spent(payer.uid, SECONDS) == 40
    assert await spent(payer.uid, COIN) == pytest.approx(coins_for(20))


async def test_a_replay_records_the_first_amount_whatever_is_left_now(
    payer: SimpleNamespace, saas: Saas
) -> None:
    await give(payer.uid, SECONDS, 40)
    saas.fail[SECONDS] = 1
    session = await finish(payer, 60)  # asks for 40 s; the recording fails
    assert (session.status, session.asked) == ("settling", 40)
    await give(payer.uid, SECONDS, 3600)  # the user bought more meanwhile

    await reconciler.reconcile(now=later())

    # The 40 s first asked, not 60: the rest of that session is coins.
    assert await spent(payer.uid, SECONDS) == 40
    assert await spent(payer.uid, COIN) == pytest.approx(coins_for(20))


async def test_a_replay_that_is_refused_draws_what_is_left_then_the_fallback(
    payer: SimpleNamespace, saas: Saas
) -> None:
    await give(payer.uid, SECONDS, 60)
    saas.fail[SECONDS] = 1
    session = await finish(payer, 60)
    # Another session spent 50 s meanwhile.
    await record_usage(
        tenant_id=TENANT, user_id=payer.uid, asset=SECONDS, amount=Decimal(50)
    )

    counts = await reconciler.reconcile(now=later())

    # A 402 is a sure "not recorded": the second try takes what is left.
    assert counts["settled"] == 1
    session = await MeteredSession.find_one({"uid": session.uid})
    assert session.asset_units_drawn == 10
    assert session.fallback_amount == pytest.approx(coins_for(50))


async def test_a_repeated_finish_settles_what_the_first_left_open(
    payer: SimpleNamespace, saas: Saas
) -> None:
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 1
    session = await open_session(payer)

    first = await services.finish(session, 25, "finish-again-1")
    again = await services.finish(session, 25, "finish-again-1")

    assert first.status == "settling"
    assert (again.status, again.asset_units_drawn) == ("finished", 25)
    assert await spent(payer.uid, SECONDS) == 25


# --- a draw without an outcome and the other parts ---------------------------


async def test_a_draw_without_an_outcome_does_not_make_the_file_cheaper(
    payer: SimpleNamespace, saas: Saas
) -> None:
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 1
    await finish(payer, 25, operation=payer.operation)

    await file_part(payer, 25)

    assert await usages(payer.uid, SECONDS) == []
    assert await spent(payer.uid, COIN) == pytest.approx(coins_for(25))


async def test_a_draw_without_an_outcome_is_not_drawn_by_a_replay_part(
    payer: SimpleNamespace, saas: Saas
) -> None:
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 1
    await finish(payer, 25, operation=payer.operation)

    await finish(payer, 25, operation=payer.operation)

    assert await usages(payer.uid, SECONDS) == []
    assert await usages(payer.uid, COIN) == []
    # The reconciler draws them once.
    await reconciler.reconcile(now=later())
    assert await spent(payer.uid, SECONDS) == 25
    assert await usages(payer.uid, COIN) == []


async def test_units_paid_in_coins_while_a_draw_was_open_are_reported(
    payer: SimpleNamespace, saas: Saas, caplog: pytest.LogCaptureFixture
) -> None:
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 1
    await finish(payer, 25, operation=payer.operation)  # 25 s asked, no outcome
    await file_part(payer, 25)  # pays its full price: nothing is confirmed

    with caplog.at_level(logging.WARNING):
        await reconciler.reconcile(now=later())

    # The replay must record the 25 s first asked (they may have been saved).
    # Known limit: the units are then paid in both, and a person is told.
    assert await spent(payer.uid, SECONDS) == 25
    assert await spent(payer.uid, COIN) == pytest.approx(coins_for(25))
    [line] = [r.getMessage() for r in caplog.records if "paid_twice" in r.message]
    assert "twice_units=25" in line


# --- sessions that never finished --------------------------------------------


async def test_a_session_that_never_finished_is_settled_with_its_last_heartbeat(
    payer: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    await give(payer.uid, SECONDS, 3600)
    session = await open_session(payer)
    await services.heartbeat(session, 30)
    await services.heartbeat(session, 42)

    # Its lease is not over: left alone.
    assert await reconciler.reconcile() == {"expired": 0, "settled": 0, "failed": 0}

    with caplog.at_level(logging.INFO):
        counts = await reconciler.reconcile(now=later(3))

    assert counts == {"expired": 1, "settled": 1, "failed": 0}
    session = await MeteredSession.find_one({"uid": session.uid})
    assert (session.status, session.finished_by) == ("finished", "reconciler")
    assert session.asset_units_drawn == 42
    assert await services.live_sessions(TENANT, payer.uid, SECONDS) == 0
    assert "session.expired" in caplog.text
    assert "session.settled" in caplog.text
    # A finish that arrives after that gets the outcome; nothing more is drawn.
    late = await services.finish(session, 50, "finish-too-late")
    assert late.asset_units_drawn == 42
    assert await spent(payer.uid, SECONDS) == 42


async def test_a_session_without_any_heartbeat_is_closed_without_a_charge(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)
    session = await open_session(payer)

    await reconciler.reconcile(now=later(3))

    session = await MeteredSession.find_one({"uid": session.uid})
    assert (session.status, session.asset_units_drawn) == ("finished", 0)
    assert await usages(payer.uid, SECONDS) == []


async def test_a_fallback_session_that_never_finished_is_charged_too(
    payer: SimpleNamespace,
) -> None:
    session = await open_session(payer)
    assert session.billing == "fallback"
    await services.heartbeat(session, 30)

    await reconciler.reconcile(now=later(3))

    assert await spent(payer.uid, COIN) == pytest.approx(coins_for(30))


# --- trying again ------------------------------------------------------------


async def test_a_failed_settle_is_left_alone_at_first_then_tried(
    payer: SimpleNamespace, saas: Saas, caplog: pytest.LogCaptureFixture
) -> None:
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 2
    session = await finish(payer, 25)
    assert session.status == "settling"

    # Too early: the finish may still be settling.
    assert (await reconciler.reconcile())["settled"] == 0

    with caplog.at_level(logging.WARNING):
        assert await reconciler.reconcile(now=later()) == {
            "expired": 0,
            "settled": 0,
            "failed": 1,
        }
    assert "session.reconcile_failed" in caplog.text
    # It waits before the next try, then settles.
    assert (await reconciler.reconcile(now=later(7)))["settled"] == 0
    assert (await reconciler.reconcile(now=later(60)))["settled"] == 1
    assert await spent(payer.uid, SECONDS) == 25


async def test_the_reconciler_gives_up_after_its_last_try(
    payer: SimpleNamespace, saas: Saas, caplog: pytest.LogCaptureFixture
) -> None:
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 1000
    session = await finish(payer, 25)
    calls = len(saas.calls)

    with caplog.at_level(logging.WARNING):
        for day in range(services.RECONCILE_MAX_TRIES + 3):
            await reconciler.reconcile(now=later(60 * 24 * (day + 1)))

    assert len(saas.calls) - calls == services.RECONCILE_MAX_TRIES
    session = await MeteredSession.find_one({"uid": session.uid})
    assert session.status == "failed"
    assert "session.reconcile_gave_up" in caplog.text


async def test_sessions_that_wait_for_their_next_try_do_not_hide_a_due_one(
    payer: SimpleNamespace, saas: Saas
) -> None:
    # A long outage left many settles that are not due yet.
    for n in range(reconciler.BATCH + 10):
        await MeteredSession(
            tenant_id=TENANT,
            user_id=f"waiting-{n}",
            asset=SECONDS,
            status="settling",
            billing="subscription",
            finish_key=f"finish-waiting-{n}",
            finish_units=1.0,
            due_at=services._now() + timedelta(hours=5),
        ).save()
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 1
    await finish(payer, 25)

    counts = await reconciler.reconcile(now=later())

    assert counts == {"expired": 0, "settled": 1, "failed": 0}
    assert await spent(payer.uid, SECONDS) == 25
    await services._sessions().delete_many({"user_id": {"$regex": "^waiting-"}})


async def test_due_sessions_are_settled_oldest_first(
    payer: SimpleNamespace, saas: Saas
) -> None:
    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 3
    sessions = [await finish(payer, units) for units in (3, 1, 2)]
    now = services._now()
    for minutes, session in zip((3, 1, 2), sessions, strict=True):
        await services._sessions().update_one(
            {"uid": session.uid},
            {"$set": {"due_at": now - timedelta(minutes=minutes)}},
        )
    saas.calls.clear()

    await reconciler.reconcile(now=now)

    assert [float(call["amount"]) for call in saas.calls] == [3, 2, 1]


async def test_two_workers_do_not_settle_the_same_session_twice(
    payer: SimpleNamespace, saas: Saas
) -> None:
    import asyncio

    await give(payer.uid, SECONDS, 3600)
    saas.fail[SECONDS] = 1
    await finish(payer, 25)
    now = later()

    passes = await asyncio.gather(*(reconciler.reconcile(now=now) for _ in range(3)))

    assert sum(p["settled"] for p in passes) == 1
    assert await spent(payer.uid, SECONDS) == 25
    assert len(await usages(payer.uid, SECONDS)) == 1


async def test_an_operation_record_is_not_needed_to_settle(
    payer: SimpleNamespace,
) -> None:
    # The claim's record is gone (its window is over); the session still settles.
    await give(payer.uid, SECONDS, 3600)
    session = await open_session(payer, operation=payer.operation)
    await services._sessions().update_one(
        {"uid": session.uid},
        {
            "$set": {
                "status": "settling",
                "finish_key": "finish-old",
                "finish_units": 25.0,
                "due_at": services._now(),
            }
        },
    )
    await operations._collection().delete_many({"user_id": payer.uid})

    await reconciler.reconcile(now=later())

    assert await spent(payer.uid, SECONDS) == 25


async def test_the_pass_is_a_scheduler_job_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Off under tests, like the invoice scheduler; on in a deploy.
    assert reconciler.reconciler_enabled() is False
    monkeypatch.delitem(__import__("sys").modules, "pytest")
    monkeypatch.delenv("TESTING", raising=False)
    assert reconciler.reconciler_enabled() is True
    monkeypatch.setenv("SESSION_RECONCILER_ENABLED", "false")
    assert reconciler.reconciler_enabled() is False

    scheduler = reconciler.new_scheduler()
    reconciler.add_reconciler_job(scheduler)

    [job] = scheduler.get_jobs()
    assert job.id == "settle-metered-sessions"
    assert job.func is reconciler.run_reconciler

    # A failing pass never raises into the scheduler.
    async def broken() -> dict[str, int]:  # ruff: ignore[unused-async] -- replaces an async function
        raise ConnectionError

    monkeypatch.setattr(reconciler, "reconcile", broken)
    await reconciler.run_reconciler()
