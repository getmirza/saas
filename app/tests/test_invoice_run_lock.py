"""One invoice-issuing run at a time, with a lease that expires and is renewed."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio

from apps.billing import invoice_services, run_lock, scheduler
from apps.billing.invoice_models import Invoice
from apps.billing.invoice_services import issue_monthly_invoices
from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage

REFERENCE = datetime(2026, 3, 21, 0, 5, tzinfo=UTC)  # 1405/01/01


@pytest.fixture(autouse=True)
def _loggers_captured() -> None:
    # Settings.config_logger() disables loggers that already exist.
    saved = []
    for log in (run_lock.logger, scheduler.logger):
        saved.append((log, log.disabled, log.propagate, log.level))
        log.disabled, log.propagate, log.level = False, True, logging.INFO
    yield
    for log, disabled, propagate, level in saved:
        log.disabled, log.propagate, log.level = disabled, propagate, level


@pytest_asyncio.fixture
async def tenant_id() -> AsyncGenerator[str]:
    tenant = f"tenant-{uuid4()}"
    config = await Configuration(
        tenant_id=tenant,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
        coin_unit_price_irr=Decimal("1000"),
        invoice_due_days=7,
    ).save()
    await run_lock.collection().delete_many({})
    yield tenant
    await run_lock.collection().delete_many({})
    for model in (Usage, Enrollment, Invoice):
        for item in await model.find({"tenant_id": tenant}).to_list():
            await item.delete()
    await config.delete()


async def _borrow(tenant: str, user: str, amount: str) -> None:
    usage = await create_usage(
        tenant_id=tenant,
        user_id=user,
        asset="coin",
        amount=Decimal(amount),
        borrow=True,
        idempotency_key=str(uuid4()),
    )
    await usage.save()


async def _run(tenant: str) -> dict:
    return await issue_monthly_invoices(
        reference=REFERENCE, tenant_id=tenant, force=True
    )


async def _invoices(tenant: str) -> list[Invoice]:
    return await Invoice.find({"tenant_id": tenant}).to_list()


async def _plant_lock(token: str, expires_in: timedelta) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    await run_lock.collection().insert_one({
        "_id": run_lock.KEY,
        "token": token,
        "expires_at": now + expires_in,
    })


@pytest.mark.asyncio
async def test_a_second_run_is_refused_while_the_first_is_in_progress(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _borrow(tenant_id, f"user-{uuid4()}", "2")
    inside, release = asyncio.Event(), asyncio.Event()
    original = invoice_services._bill_debt

    async def slow(ids: list[str], invoice_id: str, due_date: datetime) -> None:
        inside.set()
        await release.wait()
        await original(ids, invoice_id, due_date)

    monkeypatch.setattr(invoice_services, "_bill_debt", slow)
    first = asyncio.create_task(_run(tenant_id))
    await asyncio.wait_for(inside.wait(), timeout=5)

    with pytest.raises(run_lock.InvoiceRunBusy):
        await _run(tenant_id)  # the second run does nothing

    release.set()
    result = await first
    assert result["issued"] == 1
    assert len(await _invoices(tenant_id)) == 1
    again = await _run(tenant_id)  # the lock is free again, nothing is repeated
    assert (again["issued"], len(await _invoices(tenant_id))) == (0, 1)


@pytest.mark.asyncio
async def test_the_lock_is_released_when_a_run_fails(tenant_id: str) -> None:
    await _borrow(tenant_id, f"user-{uuid4()}", "2")

    async def boom(*_args: object, **_kwargs: object) -> None:  # ruff: ignore[unused-async] -- stands in for an async function
        raise RuntimeError("crash in the run")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(invoice_services, "_bill_debt", boom)
        with pytest.raises(RuntimeError, match="crash in the run"):
            await _run(tenant_id)

    assert await run_lock.collection().count_documents({}) == 0
    assert (await _run(tenant_id))["skipped"] == 1  # recovery completes the invoice


@pytest.mark.asyncio
async def test_a_lock_left_by_a_dead_process_blocks_until_it_expires(
    tenant_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    await _borrow(tenant_id, f"user-{uuid4()}", "2")
    await _plant_lock("dead-process", timedelta(seconds=60))

    with pytest.raises(run_lock.InvoiceRunBusy):
        await _run(tenant_id)

    await run_lock.collection().update_one(
        {"_id": run_lock.KEY},
        {"$set": {"expires_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(1)}},
    )
    with caplog.at_level(logging.WARNING, logger=run_lock.logger.name):
        assert (await _run(tenant_id))["issued"] == 1  # taken over
    assert "taken over" in caplog.text
    assert await run_lock.collection().count_documents({}) == 0


@pytest.mark.asyncio
async def test_a_run_that_loses_its_lock_stops_issuing(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(3):
        await _borrow(tenant_id, f"user-{uuid4()}", "1")
    original = invoice_services._bill_debt
    calls = {"n": 0}

    async def steal_after_first(ids: list[str], invoice_id: str, due: datetime) -> None:
        await original(ids, invoice_id, due)
        calls["n"] += 1
        if calls["n"] == 1:  # the lease expired and another process took the lock
            await run_lock.collection().update_one(
                {"_id": run_lock.KEY}, {"$set": {"token": "someone-else"}}
            )

    monkeypatch.setattr(invoice_services, "_bill_debt", steal_after_first)

    with pytest.raises(run_lock.InvoiceRunLockLost):
        await _run(tenant_id)

    assert len(await _invoices(tenant_id)) == 1  # stopped at the next scope
    lock = await run_lock.collection().find_one({"_id": run_lock.KEY})
    assert lock["token"] == "someone-else"  # not released: it is not ours


@pytest.mark.asyncio
async def test_the_lease_is_renewed_between_scopes(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(3):
        await _borrow(tenant_id, f"user-{uuid4()}", "1")
    monkeypatch.setattr(run_lock, "LEASE", timedelta(seconds=1))
    seen: list[datetime] = []
    original = invoice_services._bill_debt

    async def watch(ids: list[str], invoice_id: str, due: datetime) -> None:
        lock = await run_lock.collection().find_one({"_id": run_lock.KEY})
        seen.append(lock["expires_at"])
        await asyncio.sleep(0.4)  # three scopes take longer than one lease
        await original(ids, invoice_id, due)

    monkeypatch.setattr(invoice_services, "_bill_debt", watch)

    result = await _run(tenant_id)

    assert result["issued"] == 3  # the run was never cut off by its own lease
    assert seen == sorted(seen) and len(set(seen)) == 3  # moved forward each time


@pytest.mark.asyncio
async def test_a_non_issuing_day_does_not_take_the_lock(tenant_id: str) -> None:
    await _plant_lock("someone", timedelta(seconds=60))

    result = await issue_monthly_invoices(
        reference=REFERENCE + timedelta(days=3), tenant_id=tenant_id
    )

    assert result["issued"] == 0  # returned before the lock, no error


@pytest.mark.asyncio
async def test_the_manual_issue_route_takes_the_same_lock(
    authenticated_client: object, constants: object
) -> None:
    await _plant_lock("scheduled-run", timedelta(seconds=60))

    response = await authenticated_client.post("/invoices/issue")

    assert response.status_code == 409
    assert "invoice_run_in_progress" in response.text, response.text


@pytest.mark.asyncio
async def test_the_scheduled_run_skips_quietly_when_another_run_holds_the_lock(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def on_the_first_of_the_month(*, force: bool) -> dict:
        return await issue_monthly_invoices(reference=REFERENCE, force=force)

    monkeypatch.setattr(scheduler, "issue_monthly_invoices", on_the_first_of_the_month)
    await run_lock.collection().delete_many({})
    await _plant_lock("manual-run", timedelta(seconds=60))
    try:
        await scheduler.run_invoice_issuer()  # must not raise
    finally:
        await run_lock.collection().delete_many({})

    assert "invoice.issue.busy" in caplog.text
    assert "invoice.issue.complete" not in caplog.text
