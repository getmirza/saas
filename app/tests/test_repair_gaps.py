"""
The repair with events in the crash gap (fifth review of saas PR #11).

A crash leaves an item half done. Before it is resumed, the user may pay, a
pack may expire, or the date window may have moved on. The resumed repair must
derive its amounts from the state at the moment of each step, check that the
coins land on something usable, find unfinished items outside the date window,
and a dry run must write nothing (database or Redis).
"""

import asyncio
import contextlib
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from apps.enrollment.models import Enrollment
from apps.usage import repair_refunds
from apps.usage.models import RefundRepairItem, Usage
from tests.test_cancel_restores_balance import (
    USER,
    _charge,
    _pack,
    _settle,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture
from tests.test_repair_refunds import _old_reversal, _run
from tests.test_repair_state_machine import CrashError, _inject

tenant = tenant_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("nth", range(1, 9))
@pytest.mark.parametrize(("before", "gap"), [("0", "1"), ("0", "4.5"), ("1", "3.5")])
async def test_a_payment_in_the_crash_gap_is_returned_exactly(
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    gap: str,
    nth: int,
    after: bool,
) -> None:
    charge = await _charge(tenant, "4.5", 99501)
    if before != "0":
        await _settle(tenant, before)
    await _old_reversal(charge)
    state = _inject(monkeypatch, nth, after=after)
    with contextlib.suppress(CrashError):
        await _run(tenant, apply=True)
    monkeypatch.undo()
    if not state["fired"]:
        pytest.skip("this item has fewer writes")
    # The user pays while the item is half done. Once the correction has
    # cleared the debt there is nothing left to pay and nothing is applied.
    from apps.billing.settlement import settle_borrowed_debt

    applied = await settle_borrowed_debt(
        tenant_id=tenant, user_id=USER, asset="coin", amount=Decimal(gap)
    )

    await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    paid = Decimal(before) + applied
    assert (await _snapshot(tenant))[:2] == (paid, Decimal(0)), second
    assert repair_refunds.exit_code(second) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("nth", range(1, 9))
async def test_a_source_pack_that_expires_in_the_crash_gap_is_not_credited(
    tenant: str, monkeypatch: pytest.MonkeyPatch, nth: int, after: bool
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    charge = await _charge(tenant, "3", 99507)  # 2 from the pack, 1 on credit
    await _old_reversal(charge)
    target = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=2))
    state = _inject(monkeypatch, nth, after=after)
    with contextlib.suppress(CrashError):
        await _run(tenant, apply=True)
    monkeypatch.undo()
    if not state["fired"]:
        pytest.skip("this item has fewer writes")
    marker = await RefundRepairItem.find_one({"entry": old.uid})
    finished_first = marker is not None and marker.state == "done"
    await old.set({"expire_at": datetime.now() - timedelta(seconds=1)})

    await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    # An item still open when the pack expires moves its 2 coins to the target
    # (3 usable: its own 1 plus 2). One that was finished while the pack was
    # active stays there: the pack then simply expired later, as any pack does.
    usable = Decimal(1) if finished_first else Decimal(3)
    assert (await _snapshot(tenant))[:2] == (usable, Decimal(0)), second
    fresh = await Enrollment.find_one({"uid": target.uid})
    assert sum(b.quota for b in await fresh.get_leftover_bundles()) == usable
    assert repair_refunds.exit_code(second) == 0


@pytest.mark.asyncio
async def test_an_unfinished_item_is_found_outside_the_date_window(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    charge = await _charge(tenant, "4.5", 99506)
    reversal = await _old_reversal(charge)
    state = _inject(monkeypatch, 1, after=True)
    with contextlib.suppress(CrashError):
        await _run(tenant, apply=True)
    monkeypatch.undo()
    assert state["fired"]
    later = datetime.now() + timedelta(days=31)  # the reversal is outside --days 30

    dry = await repair_refunds.run(
        days=30, tenant_id=tenant, apply=False, now=later, emit=lambda _: None
    )
    assert repair_refunds.exit_code(dry) == 1  # listed, not forgotten
    done = await repair_refunds.run(
        days=30,
        tenant_id=tenant,
        apply=True,
        invoices_paused=True,
        now=later,
        emit=lambda _: None,
    )

    item = await RefundRepairItem.find_one({"reversal": reversal.uid})
    assert item.state == "done"
    assert repair_refunds.exit_code(done) == 0
    assert (await _snapshot(tenant))[:2] == (Decimal(0), Decimal(0))


@pytest.mark.asyncio
async def test_a_dry_run_writes_nothing_to_redis(
    tenant: str, leftover_redis: object
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    charge = await _charge(tenant, "2", 99509)
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    await _old_reversal(charge)
    await _pack(tenant, "1")
    await leftover_redis.flushdb()
    assert await leftover_redis.dbsize() == 0

    await _run(tenant)

    assert await leftover_redis.dbsize() == 0


@pytest.mark.asyncio
async def test_a_dry_run_writes_nothing_to_the_database(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    charge = await _charge(tenant, "4.5", 99505)
    await _old_reversal(charge)

    async def forbid(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(0)
        pytest.fail("a dry run tried to write")

    for model in (RefundRepairItem, Usage, Enrollment):
        for method in ("save", "set", "insert"):
            monkeypatch.setattr(model, method, forbid)

    rows, summary = await _run(tenant)

    assert rows[0]["missing"] == "4.5"
    assert summary["mode"] == "dry_run"
