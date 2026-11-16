"""
One operation is charged once, in units and on the fallback asset together.

Every part of one user operation names the same ``operation_key`` (a keyboard
dictation: its live links replay the same audio, and its file fallback is the
same audio again). The operation costs what its largest part costs.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.session import operations, services
from apps.session.models import MeteredSession
from apps.usage import usage_parts
from apps.usage.schemas import UsageCreateSchema
from apps.usage.services import record_usage
from tests.session_support import (
    COIN,
    PRICE,
    SECONDS,
    TENANT,
    a_user,
    coins_for,
    enable_logs,
    give,
    open_session,
    run,
    spent,
    tenant,
    usages,
)


@pytest.fixture(autouse=True)
async def _tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_logs(monkeypatch)
    await tenant()


@pytest.fixture
async def payer() -> SimpleNamespace:
    """Return a user with coins and an operation key; tests give the seconds."""
    user = a_user()
    user.operation = f"dictation-{uuid4()}"
    await give(user.uid, COIN, 1000)
    return user


async def live_part(
    user: SimpleNamespace, units: float, **options: object
) -> MeteredSession:
    """Run one live link of the operation to its end."""
    return await run(user, units, operation=user.operation, **options)


async def file_part(
    user: SimpleNamespace,
    units: float,
    *,
    extra: Decimal = Decimal(0),
    key: str | None = None,
    operation: str | None = "",
) -> usage_parts.PricedPart:
    """Charge another usage of the operation (its file) the way the route does."""
    cost = Decimal(str(units)) * PRICE
    named = user.operation if operation == "" else operation
    data = UsageCreateSchema(
        user_id=user.uid,
        asset=COIN,
        amount=cost + extra,
        idempotency_key=key or f"file-{uuid4()}",
        **(
            {
                "operation_key": named,
                "operation_asset": SECONDS,
                "units": Decimal(str(units)),
                "units_amount": cost if extra else None,
            }
            if named
            else {}
        ),
    )
    part = await usage_parts.price(TENANT, user.uid, data)
    if part.covered:
        return part
    try:
        await record_usage(
            tenant_id=TENANT,
            user_id=user.uid,
            asset=COIN,
            amount=part.amount,
            meta_data=part.meta_data,
            idempotency_key=data.idempotency_key,
        )
    except BaseHTTPException:
        await part.release()
        raise
    return part


async def seconds(user: SimpleNamespace) -> float:
    return await spent(user.uid, SECONDS)


async def coins(user: SimpleNamespace) -> float:
    return await spent(user.uid, COIN)


# --- live parts --------------------------------------------------------------


async def test_a_retry_that_replays_the_whole_audio_draws_nothing_more(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)

    await live_part(payer, 25)
    second = await live_part(payer, 25)

    assert await seconds(payer) == 25
    assert len(await usages(payer.uid, SECONDS)) == 1
    assert await coins(payer) == 0
    assert (second.asset_units_drawn, second.covered_units) == (0, 25)


async def test_a_longer_second_part_draws_only_the_difference(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)

    await live_part(payer, 25)
    await live_part(payer, 40)

    assert [float(u.amount) for u in await usages(payer.uid, SECONDS)] == [25, 15]
    assert await coins(payer) == 0


async def test_three_live_links_cost_the_largest_one(payer: SimpleNamespace) -> None:
    await give(payer.uid, SECONDS, 3600)

    for units in (5, 30, 12):
        await live_part(payer, units)

    assert await seconds(payer) == 30
    assert await coins(payer) == 0


async def test_parts_that_end_at_the_same_time_do_not_both_draw(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)
    sessions = [await open_session(payer, operation=payer.operation) for _ in range(2)]

    await asyncio.gather(
        *(services.finish(session, 25, f"finish-{uuid4()}") for session in sessions)
    )

    assert await seconds(payer) == 25
    assert await coins(payer) == 0


async def test_another_operation_and_another_user_draw_their_own(
    payer: SimpleNamespace,
) -> None:
    other = a_user()
    await give(payer.uid, SECONDS, 3600)
    await give(other.uid, SECONDS, 3600)
    await give(other.uid, COIN, 100)

    await live_part(payer, 25)
    await run(payer, 25, operation=f"dictation-{uuid4()}")
    await run(payer, 25)  # no operation
    await run(other, 25, operation=payer.operation)

    assert await seconds(payer) == 75
    assert await spent(other.uid, SECONDS) == 25


# --- a key used again and again is never free --------------------------------


async def test_a_fifth_live_part_of_one_operation_draws_its_full_units(
    payer: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    await give(payer.uid, SECONDS, 3600)
    for _ in range(4):
        await live_part(payer, 25)
    assert await seconds(payer) == 25

    with caplog.at_level(logging.WARNING):
        fifth = await live_part(payer, 25)
        await live_part(payer, 10)

    assert await seconds(payer) == 25 + 25 + 10
    assert fifth.in_operation is False
    assert "session.operation_closed" in caplog.text


async def test_the_part_limit_is_tenant_data(payer: SimpleNamespace) -> None:
    await tenant(max_session_parts=2)
    await give(payer.uid, SECONDS, 3600)

    for _ in range(3):
        await live_part(payer, 25)

    assert await seconds(payer) == 50


async def test_only_the_limit_of_many_simultaneous_parts_join_the_operation() -> None:
    user_id = a_user().uid

    claims = await asyncio.gather(
        *(
            operations.claim(TENANT, user_id, SECONDS, "op", f"k-{n}", 25)
            for n in range(9)
        )
    )

    joined = [c for c in claims if c is not None]
    assert sorted(c.units for c in joined) == [0, 0, 0, 25]


async def test_a_part_after_the_operations_window_is_charged_on_its_own(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)
    long_ago = operations._now() - operations.WINDOW - timedelta(hours=1)
    await operations._collection().update_one(
        {"_id": operations.doc_id(TENANT, payer.uid, SECONDS, payer.operation)},
        {"$set": {"created_at": long_ago, "expires_at": long_ago + operations.WINDOW}},
    )

    await live_part(payer, 25)

    assert await seconds(payer) == 50


async def test_files_beyond_one_operation_pay_their_full_price(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 60)
    await file_part(payer, 60)
    await file_part(payer, 60)
    assert await coins(payer) == 0

    # A third file is not this operation: the seconds do not make it cheaper.
    third = await file_part(payer, 60)
    await file_part(payer, 30)

    assert await coins(payer) == pytest.approx(coins_for(90))
    assert third.meta_data["operation_closed"] is True


# --- units and the fallback asset together -----------------------------------


async def test_a_replay_after_an_overflow_is_not_charged_again(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 10)
    await live_part(payer, 25)  # 10 s from the units, 15 s in coins
    assert await coins(payer) == pytest.approx(coins_for(15))

    # The retry replays the same 25 s; the user has bought more meanwhile.
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)

    assert await seconds(payer) == 10
    assert await coins(payer) == pytest.approx(coins_for(15))


async def test_a_longer_replay_after_an_overflow_pays_only_the_new_units(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 10)
    await live_part(payer, 25)

    await live_part(payer, 40)  # nothing left: the 15 new seconds in coins

    assert await seconds(payer) == 10
    assert await coins(payer) == pytest.approx(coins_for(30))


async def test_new_units_after_an_overflow_are_drawn_when_units_are_back(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 10)
    await live_part(payer, 25)

    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 40)

    assert await seconds(payer) == 25
    assert await coins(payer) == pytest.approx(coins_for(15))


async def test_units_paid_on_the_fallback_first_are_not_drawn_by_the_replay(
    payer: SimpleNamespace,
) -> None:
    # The first link ran on the fallback (no units then).
    first = await live_part(payer, 25)
    assert first.billing == "fallback"
    assert await coins(payer) == pytest.approx(coins_for(25))

    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)
    assert await seconds(payer) == 0

    await live_part(payer, 40)
    assert await seconds(payer) == 15
    assert await coins(payer) == pytest.approx(coins_for(25))


async def test_a_fallback_session_of_the_operation_counts_the_units_too(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 25)
    await live_part(payer, 25)

    # The retry found no units left and ran on the fallback.
    assert (await live_part(payer, 25)).billing == "fallback"
    assert await coins(payer) == 0

    await live_part(payer, 31)
    assert await coins(payer) == pytest.approx(coins_for(6))


# --- another usage of the operation (the file fallback) ----------------------


async def test_the_file_of_covered_audio_costs_nothing(payer: SimpleNamespace) -> None:
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)

    part = await file_part(payer, 25)

    assert part.covered is True
    assert await coins(payer) == 0
    body = part.covered_body(
        TENANT, payer.uid, UsageCreateSchema(user_id=payer.uid, asset=COIN, amount=1)
    )
    assert (body["uid"], body["amount"], body["consumptions"]) == (None, "0", [])


async def test_the_file_pays_only_for_the_units_not_covered(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)

    await file_part(payer, 40)

    [usage] = await usages(payer.uid, COIN)
    assert float(usage.amount) == pytest.approx(coins_for(15))
    assert usage.meta_data["operation_units_paid"] == 15
    assert usage.meta_data["operation_units_covered"] == 25
    assert usage.meta_data["price_before_operation"] == str(Decimal(40) * PRICE)


async def test_the_file_after_units_and_overflow_coins(payer: SimpleNamespace) -> None:
    await give(payer.uid, SECONDS, 10)
    await live_part(payer, 25)  # 10 s in units and 15 s in coins

    await file_part(payer, 25)
    assert await coins(payer) == pytest.approx(coins_for(15))

    await file_part(payer, 30)  # 5 s are new
    assert await coins(payer) == pytest.approx(coins_for(20))
    assert await seconds(payer) == 10


async def test_units_do_not_make_a_translation_cheaper(payer: SimpleNamespace) -> None:
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)

    await file_part(payer, 40, extra=Decimal(3))

    # 15 of the 40 s are not covered; the translation is paid in full.
    assert await coins(payer) == pytest.approx(coins_for(15) + 3)


async def test_a_repeated_file_usage_is_charged_once(payer: SimpleNamespace) -> None:
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)

    await file_part(payer, 40, key="file-0001")
    await file_part(payer, 40, key="file-0001")

    assert await coins(payer) == pytest.approx(coins_for(15))
    assert len(await usages(payer.uid, COIN)) == 1


async def test_a_file_then_a_live_part_is_charged_once(payer: SimpleNamespace) -> None:
    await file_part(payer, 30)
    assert await coins(payer) == pytest.approx(coins_for(30))

    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)
    assert await seconds(payer) == 0

    await live_part(payer, 40)
    assert await seconds(payer) == 10
    assert await coins(payer) == pytest.approx(coins_for(30))


async def test_a_refused_file_usage_is_not_counted(payer: SimpleNamespace) -> None:
    poor = a_user()
    poor.operation = payer.operation
    await give(poor.uid, SECONDS, 3600)
    await give(poor.uid, COIN, 2)  # enough to start, not for the file
    await live_part(poor, 10)

    with pytest.raises(BaseHTTPException):
        await file_part(poor, 3600)

    # The next file pays its units: the refused one paid nothing.
    await give(poor.uid, COIN, 10)
    await file_part(poor, 30)
    assert await spent(poor.uid, COIN) == pytest.approx(coins_for(20))


async def test_a_usage_without_an_operation_is_charged_as_before(
    payer: SimpleNamespace,
) -> None:
    await give(payer.uid, SECONDS, 3600)
    await live_part(payer, 25)

    part = await file_part(payer, 25, operation=None)

    assert part.meta_data is None
    assert await coins(payer) == pytest.approx(coins_for(25))


async def test_an_operation_without_units_costs_its_largest_part(
    payer: SimpleNamespace,
) -> None:
    # The fallback asset alone, as the caller's own attempt ledger did before.
    await live_part(payer, 25)
    await file_part(payer, 30)

    assert [float(u.amount) for u in await usages(payer.uid, COIN)] == [
        pytest.approx(coins_for(25)),
        pytest.approx(coins_for(5)),
    ]


# --- the record --------------------------------------------------------------


async def test_claims_are_the_units_above_every_earlier_claim() -> None:
    user_id = a_user().uid

    sizes = [
        (await operations.claim(TENANT, user_id, SECONDS, "op", f"k-{n}", upto)).units
        for n, upto in enumerate([10, 4, 25, 31.5])
    ]

    assert sizes == [10, 0, 15, 6.5]
    record = await operations.find(TENANT, user_id, SECONDS, "op")
    # For session parts, claims without an outcome count as covered.
    assert operations.covered_units(record) == pytest.approx(31.5)
    # For other parts, only what a usage confirms counts.
    assert operations.covered_units(record, confirmed_only=True) == 0
    await operations.set_drawn(TENANT, user_id, SECONDS, "op", "k-0", 10)
    await operations.set_drawn(TENANT, user_id, SECONDS, "op", "k-2", 3)
    record = await operations.find(TENANT, user_id, SECONDS, "op")
    assert operations.covered_units(record) == pytest.approx(10 + 3 + 6.5)
    assert operations.covered_units(record, confirmed_only=True) == 13
    assert operations.pending_units(record) == pytest.approx(6.5)
    again = await operations.claim(TENANT, user_id, SECONDS, "op", "k-2", 25)
    assert (again.units, again.drawn) == (15, 3)
    assert await operations.find(TENANT, user_id, SECONDS, "missing") is None


async def test_simultaneous_fallback_parts_never_pay_the_same_units() -> None:
    user_id = a_user().uid

    charges = await asyncio.gather(
        *(
            operations.reserve_charge(
                TENANT,
                user_id,
                SECONDS,
                "op",
                f"k-{n}",
                25,
                kind="session",
                max_parts=10,
                count_open_claims=False,
            )
            for n in range(6)
        )
    )

    assert sorted(c.units for c in charges) == [0, 0, 0, 0, 0, 25]
    again = await operations.reserve_charge(
        TENANT,
        user_id,
        SECONDS,
        "op",
        "k-0",
        25,
        kind="session",
        max_parts=10,
        count_open_claims=False,
    )
    assert again.new is False
