"""
The repair as a state machine (fourth review of saas PR #11).

Each repair item has a persisted marker: planned -> closed -> corrected -> done
(or unverified). Decisions after the first write come ONLY from the marker,
never from paid_at, leftovers or debt, which later payments change. Every test
goes through the public ``run()`` and checks the exact number of coins.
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
    _charge,
    _pack,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture
from tests.test_repair_refunds import _old_reversal, _pay, _run, _settle

tenant = tenant_fixture

WRITES = ("wallet", "marker", "close", "fix")


class CrashError(RuntimeError):
    pass


def _inject(monkeypatch: pytest.MonkeyPatch, nth: int, *, after: bool) -> dict:
    """Crash at the nth write of one repair item (before or after it happens)."""
    state = {"count": 0, "fired": False}
    originals = {
        "enrollment_save": Enrollment.save,
        "enrollment_set": Enrollment.set,
        "usage_save": Usage.save,
        "marker_save": RefundRepairItem.save,
    }

    def wrap(name: str, kind: str, matches):  # ruff: ignore[missing-type-function-argument, missing-return-type-private-function]
        original = originals[name]

        async def inner(self, *args, **kwargs):  # ruff: ignore[missing-type-function-argument, missing-type-args, missing-type-kwargs, missing-return-type-private-function]
            if not matches(self, *args):
                return await original(self, *args, **kwargs)
            state["count"] += 1
            hit = state["count"] == nth and not state["fired"]
            if hit and not after:
                state["fired"] = True
                raise CrashError(kind)
            result = await original(self, *args, **kwargs)
            if hit and after:
                state["fired"] = True
                raise CrashError(kind)
            return result

        return inner

    monkeypatch.setattr(
        Enrollment,
        "save",
        wrap(
            "enrollment_save",
            "wallet",
            lambda s, *a: (s.idempotency_key or "").startswith("refund-paid:"),
        ),
    )
    monkeypatch.setattr(
        Enrollment,
        "set",
        wrap("enrollment_set", "close", lambda s, f, *a: f.get("status") == "inactive"),
    )
    monkeypatch.setattr(
        Usage,
        "save",
        wrap(
            "usage_save",
            "fix",
            lambda s, *a: (s.idempotency_key or "").startswith("refund-repair:"),
        ),
    )
    monkeypatch.setattr(
        RefundRepairItem, "save", wrap("marker_save", "marker", lambda s, *a: True)
    )
    return state


async def _entry_open(entry_id: str) -> bool:
    return (await Enrollment.find_one({"uid": entry_id})).status == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("nth", range(1, 9))
@pytest.mark.parametrize("paid", ["0", "1", "4.5"])
async def test_a_crash_at_any_write_is_finished_by_two_reruns_with_exact_coins(
    tenant: str, monkeypatch: pytest.MonkeyPatch, paid: str, nth: int, after: bool
) -> None:
    charge = await _charge(tenant, "4.5", 99401)
    if paid != "0":
        await _settle(tenant, paid)
    await _old_reversal(charge)
    entry_id = charge.consumptions[0].enrollment_id
    state = _inject(monkeypatch, nth, after=after)
    with contextlib.suppress(CrashError):
        await _run(tenant, apply=True)
    monkeypatch.undo()
    if not state["fired"]:
        pytest.skip("this item has fewer writes")

    await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    # Exactly the refunded coins: debt cleared, the paid part in the wallet.
    assert (await _snapshot(tenant))[:2] == (Decimal(paid), Decimal(0))
    assert not await _entry_open(entry_id)
    assert "repaired_unverified" not in second["totals"]
    assert not any(k.startswith("resume") for k in second["totals"])


@pytest.mark.asyncio
@pytest.mark.parametrize("paid", ["0", "1"])
async def test_a_later_payment_cannot_change_a_finished_repair(
    tenant: str, paid: str
) -> None:
    charge = await _charge(tenant, "4.5", 99406)
    if paid != "0":
        await _settle(tenant, paid)
    await _old_reversal(charge)
    await _run(tenant, apply=True)
    assert (await _snapshot(tenant))[:2] == (Decimal(paid), Decimal(0))
    await _charge(tenant, "2", 99407)  # later, unrelated usage
    await _settle(tenant, "2")  # settlement marks zero-debt entries paid
    before = await _snapshot(tenant)

    rows, _ = await _run(tenant, apply=True)

    assert await _snapshot(tenant) == before
    assert {r["action"] for r in rows if r.get("charge") == charge.uid} == {"ok"}


@pytest.mark.asyncio
async def test_a_half_done_repair_is_finished_by_the_public_runner(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction saved, credit entry still open: run() closes it."""
    charge = await _charge(tenant, "4.5", 99402)
    reversal = await _old_reversal(charge)
    entry_id = charge.consumptions[0].enrollment_id

    async def never_close(entry: Enrollment) -> None:
        await asyncio.sleep(0)

    with monkeypatch.context() as m:
        m.setattr(repair_refunds, "close_credit_entry", never_close)
        await repair_refunds._apply(reversal, entry_id, "first")
    assert await _entry_open(entry_id)

    _, summary = await _run(tenant, apply=True)

    assert not await _entry_open(entry_id)
    assert "repaired_unverified" not in summary["totals"]
    await _settle(tenant, "1")
    again = await _charge(tenant, "4.5", 99404)
    assert entry_id not in {c.enrollment_id for c in again.consumptions}


@pytest.mark.asyncio
async def test_an_unverified_item_is_retried_on_the_next_run(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    charge = await _charge(tenant, "2", 99405)
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    await _old_reversal(charge)
    target = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=1))
    later = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=2))
    original = Usage.save

    async def expire_while_saving(
        self: Usage, *args: object, **kwargs: object
    ) -> object:
        if (self.idempotency_key or "").startswith("refund-repair:"):
            await target.set({"expire_at": datetime.now() - timedelta(seconds=1)})
        return await original(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Usage, "save", expire_while_saving)
        _, first = await _run(tenant, apply=True)
    assert first["totals"]["repaired_unverified"]["count"] == 1
    assert (await _snapshot(tenant))[0] == Decimal(1)  # only `later` is usable

    _, second = await _run(tenant, apply=True)
    _, third = await _run(tenant, apply=True)

    assert "repaired_unverified" not in second["totals"]
    assert "repaired_unverified" not in third["totals"]
    assert (await _snapshot(tenant))[0] == Decimal(3)  # exactly the 2 refunded coins
    fresh = await Enrollment.find_one({"uid": later.uid})
    assert sum(b.quota for b in await fresh.get_leftover_bundles()) == Decimal(3)


@pytest.mark.asyncio
async def test_an_item_that_stays_unverified_makes_the_exit_code_non_zero(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    charge = await _charge(tenant, "4.5", 99411)
    await _old_reversal(charge)

    async def never_close(entry: Enrollment) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(repair_refunds, "close_credit_entry", never_close)
    _, first = await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    assert first["totals"]["repaired_unverified"]["count"] == 1
    assert second["totals"]["repaired_unverified"]["count"] == 1  # not "ok"
    assert repair_refunds.exit_code(second) == 1


def test_exit_code_mapping() -> None:
    assert repair_refunds.exit_code({"totals": {"repaired_unverified": {}}}) == 1
    assert repair_refunds.exit_code({"totals": {"resume:closed": {}}}) == 1
    assert repair_refunds.exit_code({"totals": {"repaired": {}, "ok": {}}}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("nth", range(1, 6))
async def test_a_crash_while_moving_to_the_active_pack_never_double_credits(
    tenant: str, monkeypatch: pytest.MonkeyPatch, nth: int, after: bool
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    charge = await _charge(tenant, "2", 99408)
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    await _old_reversal(charge)
    target = await _pack(tenant, "1")
    state = _inject(monkeypatch, nth, after=after)
    with contextlib.suppress(CrashError):
        await _run(tenant, apply=True)
    monkeypatch.undo()
    if not state["fired"]:
        pytest.skip("this item has fewer writes")

    await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    assert (await _snapshot(tenant))[:2] == (Decimal(3), Decimal(0))
    fresh = await Enrollment.find_one({"uid": target.uid})
    assert sum(b.quota for b in await fresh.get_leftover_bundles()) == Decimal(3)
    assert "repaired_unverified" not in second["totals"]


@pytest.mark.asyncio
async def test_three_expiring_targets_then_the_original_pack(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    charge = await _charge(tenant, "2", 99409)
    await old.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    reversal = await _old_reversal(charge)
    targets = [
        await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=i))
        for i in (1, 2, 3)
    ]
    original = repair_refunds.find_active_pack
    selected: list[str] = []

    async def expiring(**kwargs: object) -> Enrollment | None:
        found = await original(**kwargs)
        if found:
            selected.append(found.uid)
            await found.set({"expire_at": datetime.now() - timedelta(seconds=1)})
        return found

    monkeypatch.setattr(repair_refunds, "find_active_pack", expiring)

    row = await repair_refunds._apply(reversal, old.uid, "test")

    assert selected == [p.uid for p in targets]
    assert row["warning"] == "no_active_pack"
    assert sum(b.quota for b in await old.get_leftover_bundles()) == Decimal(2)
