"""
Review of PR #13: fallback after a crash, paid invoiced items, the apply gate
and a deterministic dry run.
"""

import contextlib
import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from apps.enrollment.models import Enrollment
from apps.usage import repair_refunds
from tests.test_cancel_restores_balance import (
    _charge,
    _pack,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture
from tests.test_repair_refunds import _old_reversal, _pay, _run, _settle
from tests.test_repair_state_machine import CrashError, _inject

tenant = tenant_fixture


@pytest.mark.asyncio
async def test_the_fallback_ignores_the_repairs_own_correction(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Crash right after the correction was saved on the source pack, then the
    source expires and no other pack exists: the fallback must finish, not
    mistake its own correction for a later usage.
    """
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(days=1))
    await _old_reversal(await _charge(tenant, "3", 99905))  # 2 pack + 1 credit
    state = _inject(monkeypatch, 4, after=True)
    with contextlib.suppress(CrashError):
        await _run(tenant, apply=True)
    monkeypatch.undo()
    assert state["fired"]
    await old.set({"expire_at": datetime.now() - timedelta(seconds=1)})

    await _run(tenant, apply=True)
    _, second = await _run(tenant, apply=True)

    assert repair_refunds.exit_code(second) == 0, second
    assert (await _snapshot(tenant))[1] == Decimal(0)


@pytest.mark.asyncio
async def test_a_paid_invoiced_entry_goes_to_the_wallet_and_says_so(
    tenant: str,
) -> None:
    """Rule 2: a paid charge goes to the wallet; its invoice is not touched."""
    charge = await _charge(tenant, "4.5", 99903)
    await _settle(tenant, "4.5")
    entry = await Enrollment.find_one({"uid": charge.consumptions[0].enrollment_id})
    await entry.set({"invoice_id": "issued-and-paid-invoice"})
    await _old_reversal(charge)

    rows, _ = await _run(tenant)

    row = next(r for r in rows if r.get("charge") == charge.uid)
    assert (row["action"], row["kind"]) == ("repair", "wallet")
    assert row["note"] == "paid, invoiced: invoice untouched"
    await _run(tenant, apply=True)
    assert (await Enrollment.find_one({"uid": entry.uid})).invoice_id == (
        "issued-and-paid-invoice"
    )
    assert (await _snapshot(tenant))[:2] == (Decimal("4.5"), Decimal(0))


@pytest.mark.asyncio
async def test_an_unpaid_invoiced_entry_stays_an_owner_decision(tenant: str) -> None:
    charge = await _charge(tenant, "4.5", 99902)
    entry = await Enrollment.find_one({"uid": charge.consumptions[0].enrollment_id})
    await entry.set({"invoice_id": "issued-invoice"})
    await _old_reversal(charge)

    rows, _ = await _run(tenant)

    row = next(r for r in rows if r.get("charge") == charge.uid)
    assert (row["action"], row["why"]) == ("owner_decision", "invoiced")


@pytest.mark.asyncio
async def test_run_refuses_to_apply_without_the_pause_flag(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "4.5", 99906))

    with pytest.raises(repair_refunds.InvoicesNotPausedError):
        await repair_refunds.run(days=30, tenant_id=tenant, apply=True)

    assert (await _snapshot(tenant))[1] == Decimal("4.5")  # nothing was done


def test_apply_prints_a_pre_flight_checklist(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        repair_refunds.asyncio, "run", lambda coro: coro.close() or {"totals": {}}
    )

    assert repair_refunds.main(["--days", "30", "--apply", "--invoices-paused"]) == 0

    err = capsys.readouterr().err
    assert "INVOICE_SCHEDULER_ENABLED=false" in err
    assert "operator" in err.lower()


@pytest.mark.asyncio
async def test_two_dry_runs_on_unchanged_data_are_identical(tenant: str) -> None:
    await _old_reversal(await _charge(tenant, "4.5", 99904))
    await _old_reversal(await _charge(tenant, "2", 99907))
    now = datetime.now()
    first: list[dict] = []
    second: list[dict] = []

    one = await repair_refunds.run(
        days=30, tenant_id=tenant, now=now, emit=first.append
    )
    two = await repair_refunds.run(
        days=30, tenant_id=tenant, now=now, emit=second.append
    )

    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert "run_id" not in json.dumps(first)
    assert one["run"]["run_id"] != two["run"]["run_id"]  # metadata is kept apart
    assert {k: v for k, v in one.items() if k != "run"} == {
        k: v for k, v in two.items() if k != "run"
    }
