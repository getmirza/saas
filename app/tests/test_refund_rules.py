"""
The owner's three rules for refunds that cannot simply restore a debt (saas PR #11).

1. A charge already on an issued invoice: the invoice and the debt stay as they
   are. A credit note reduces the NEXT invoice of that user, once.
2. A charge the user already paid: the coins go to the user's wallet as
   available coins (no money moves).
3. A pack that expired: the active pack of the user gets the coins; with no
   active pack the original pack is credited and a warning is logged.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from apps.billing import invoice_services
from apps.billing.invoice_models import CreditNote, Invoice
from apps.billing.invoice_services import issue_monthly_invoices
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType
from apps.usage import refunds
from apps.usage.models import Usage
from tests.test_cancel_restores_balance import (
    USER,
    _cancel,
    _charge,
    _invoice_of,
    _pack,
    _settle,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture

tenant = tenant_fixture

MONTH_2 = timedelta(days=35)
MONTH_3 = timedelta(days=70)


@pytest.fixture
async def billing_rows(tenant: str) -> AsyncGenerator[None]:
    async def wipe() -> None:
        for model in (Invoice, CreditNote):
            query = {"tenant_id": tenant, "user_id": USER}
            for row in await model.find(query).to_list():
                await row.delete()

    await wipe()
    yield
    await wipe()


async def _notes(tenant_id: str) -> list[CreditNote]:
    return (
        await CreditNote
        .find({"tenant_id": tenant_id, "user_id": USER})
        .sort([("created_at", 1)])
        .to_list()
    )


async def _invoice_for(tenant_id: str, reference: datetime) -> Invoice | None:
    period, _ = invoice_services.jalali_period(reference)
    return await Invoice.find_one({
        "tenant_id": tenant_id,
        "user_id": USER,
        "period_jalali": period,
    })


async def _issue(tenant_id: str, later: timedelta = timedelta(0)) -> datetime:
    reference = invoice_services.as_tehran() + later
    await issue_monthly_invoices(tenant_id=tenant_id, force=True, reference=reference)
    return reference


async def _invoiced_and_refunded(
    client: httpx.AsyncClient, tenant_id: str, amount: str, key: int
) -> tuple[Usage, Invoice]:
    usage = await _charge(tenant_id, amount, key)
    await _issue(tenant_id)
    _, invoice = await _invoice_of(usage)
    await _cancel(client, usage)
    return usage, invoice


# ---------------------------------------------------------------- rule 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_refund_of_an_invoiced_charge_makes_a_credit_note_only(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage, invoice = await _invoiced_and_refunded(
        authenticated_client, tenant, "4.5", 96001
    )

    (note,) = await _notes(tenant)
    assert (note.invoice_id, note.user_id) == (invoice.uid, USER)
    assert (note.coin_amount, note.remaining) == (Decimal("4.5"), Decimal("4.5"))
    assert note.status == "open"
    _, same = await _invoice_of(usage)
    assert (same.coin_amount, same.status) == (Decimal("4.5"), "pending")
    assert (await _snapshot(tenant))[1] == Decimal("4.5")  # debt unchanged


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_repeated_cancel_makes_one_credit_note(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage, _ = await _invoiced_and_refunded(authenticated_client, tenant, "4.5", 96002)

    await _cancel(authenticated_client, usage)
    await _cancel(authenticated_client, usage)

    assert len(await _notes(tenant)) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_next_invoice_is_reduced_once(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    await _invoiced_and_refunded(authenticated_client, tenant, "4.5", 96003)
    await _charge(tenant, "10", 96004)

    later = await _issue(tenant, MONTH_2)

    second = await _invoice_for(tenant, later)
    assert (second.coin_amount, second.status) == (Decimal("5.5"), "pending")
    assert second.irr_amount == Decimal("5500")
    (note,) = await _notes(tenant)
    assert (note.remaining, note.status) == (Decimal(0), "applied")
    # Debt still equals what the two invoices ask for: the credited coins are
    # settled, so nobody stays overdue on coins the invoice no longer asks for.
    assert (await _snapshot(tenant))[1] == Decimal("4.5") + Decimal("5.5")

    await _issue(tenant, MONTH_2)  # the same run again
    await _charge(tenant, "2", 96005)
    third = await _issue(tenant, MONTH_3)
    assert (await _invoice_for(tenant, third)).coin_amount == Decimal(2)
    assert (await _notes(tenant))[0].remaining == Decimal(0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_a_credit_note_never_makes_an_invoice_negative(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    await _invoiced_and_refunded(authenticated_client, tenant, "4.5", 96006)
    await _charge(tenant, "3", 96007)

    later = await _issue(tenant, MONTH_2)

    second = await _invoice_for(tenant, later)
    assert second.coin_amount == Decimal(0)
    assert second.status == "paid"  # nothing to pay
    (note,) = await _notes(tenant)
    assert (note.remaining, note.status) == (Decimal("1.5"), "open")
    assert (await _snapshot(tenant))[1] == Decimal("4.5")  # only the first invoice

    await _charge(tenant, "2", 96008)
    third = await _issue(tenant, MONTH_3)

    assert (await _invoice_for(tenant, third)).coin_amount == Decimal("0.5")
    assert (await _notes(tenant))[0].remaining == Decimal(0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_two_notes_are_used_oldest_first(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    small = await _charge(tenant, "1", 96009)
    big = await _charge(tenant, "2", 96010)
    await _issue(tenant)
    await _cancel(authenticated_client, small)
    await _cancel(authenticated_client, big)
    assert [n.coin_amount for n in await _notes(tenant)] == [Decimal(1), Decimal(2)]
    await _charge(tenant, "2", 96011)

    later = await _issue(tenant, MONTH_2)

    assert (await _invoice_for(tenant, later)).coin_amount == Decimal(0)
    assert [(n.remaining, n.status) for n in await _notes(tenant)] == [
        (Decimal(0), "applied"),
        (Decimal(1), "open"),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_a_refund_during_an_invoice_run_is_applied_by_the_next_run_only(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = await _charge(tenant, "4.5", 96012)
    await _issue(tenant)
    await _charge(tenant, "10", 96013)
    reading, resume = asyncio.Event(), asyncio.Event()
    original = invoice_services.debt_by_enrollment

    async def paused(**kwargs: object) -> list:
        debts = await original(**kwargs)
        reading.set()
        await resume.wait()
        return debts

    monkeypatch.setattr(invoice_services, "debt_by_enrollment", paused)
    issuing = asyncio.create_task(_issue(tenant, MONTH_2))
    await asyncio.wait_for(reading.wait(), 2)
    cancel = asyncio.create_task(_cancel(authenticated_client, usage))
    await asyncio.sleep(0.3)
    assert not cancel.done()  # the refund waits for the invoice run

    resume.set()
    later = await issuing
    await cancel

    assert (await _invoice_for(tenant, later)).coin_amount == Decimal(10)
    (note,) = await _notes(tenant)
    assert (note.remaining, note.status) == (Decimal("4.5"), "open")
    monkeypatch.setattr(invoice_services, "debt_by_enrollment", original)
    await _charge(tenant, "1", 96014)
    third = await _issue(tenant, MONTH_3)
    assert (await _invoice_for(tenant, third)).coin_amount == Decimal(0)
    assert (await _notes(tenant))[0].remaining == Decimal("3.5")


# ---------------------------------------------------------------- rule 2


async def _wallet_packs(tenant_id: str) -> list[Enrollment]:
    return await Enrollment.find({
        "tenant_id": tenant_id,
        "user_id": USER,
        "acquisition_type": AcquisitionType.gifted,
        "is_deleted": False,
    }).to_list()


@pytest.mark.asyncio
async def test_refund_of_a_paid_charge_goes_to_the_wallet(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 96101)
    await _settle(tenant, "4.5")

    await _cancel(authenticated_client, usage)
    await _cancel(authenticated_client, usage)  # repeat: nothing more

    (wallet,) = await _wallet_packs(tenant)
    assert wallet.bundles[0].quota == Decimal("4.5")
    assert wallet.price == 0
    assert await _snapshot(tenant) == (Decimal("4.5"), Decimal(0), Decimal("104.5"))
    # The coins are plain available coins: a new charge uses them, no debt.
    again = await _charge(tenant, "4.5", 96102)
    assert again.consumptions[0].enrollment_id == wallet.uid
    assert await _snapshot(tenant) == (Decimal(0), Decimal(0), Decimal(100))


@pytest.mark.asyncio
async def test_refund_of_a_partly_paid_charge_clears_debt_and_pays_the_rest_to_wallet(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 96103)
    await _settle(tenant, "1")

    await _cancel(authenticated_client, usage)

    (wallet,) = await _wallet_packs(tenant)
    assert wallet.bundles[0].quota == Decimal(1)
    assert await _snapshot(tenant) == (Decimal(1), Decimal(0), Decimal(101))


# ---------------------------------------------------------------- rule 3


async def _expire(pack: Enrollment) -> None:
    await pack.set({"expire_at": datetime.now() - timedelta(minutes=1)})


async def _cancel_raw(client: httpx.AsyncClient, usage: Usage) -> httpx.Response:
    response = await client.post(f"/usages/{usage.uid}/cancel")
    assert response.status_code == 200, response.text
    return response


async def _leftover(pack: Enrollment) -> Decimal:
    fresh = await Enrollment.find_one({"uid": pack.uid})
    return sum((b.quota for b in await fresh.get_leftover_bundles()), Decimal(0))


@pytest.mark.asyncio
async def test_refund_on_an_expired_pack_goes_to_the_active_pack(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96201)
    await _expire(old)
    active = await _pack(tenant, "5", expire_at=datetime.now() + timedelta(days=3))

    reversal = await _cancel(authenticated_client, usage)

    assert await _leftover(active) == Decimal(7)
    assert await _leftover(old) == Decimal(0)  # not credited
    assert [c["enrollment_id"] for c in reversal["consumptions"]] == [active.uid]
    assert (await _snapshot(tenant))[0] == Decimal(7)
    await _cancel(authenticated_client, usage)
    assert await _leftover(active) == Decimal(7)  # repeat cancel: once


@pytest.mark.asyncio
async def test_with_several_active_packs_the_one_expiring_soonest_gets_it(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96202)
    await _expire(old)
    never = await _pack(tenant, "1")
    later = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=30))
    soon = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=2))

    await _cancel(authenticated_client, usage)

    assert [await _leftover(p) for p in (never, later, soon)] == [
        Decimal(1),
        Decimal(1),
        Decimal(3),
    ]


@pytest.mark.asyncio
async def test_with_no_active_pack_the_original_is_credited_and_a_warning_is_logged(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96203)
    await _expire(old)

    with caplog.at_level(logging.WARNING, logger=refunds.__name__):
        response = await _cancel_raw(authenticated_client, usage)

    assert await _leftover(old) == Decimal(2)  # current behaviour
    trace_id = response.headers["X-Trace-ID"]
    messages = [r.getMessage() for r in caplog.records]
    warnings = [m for m in messages if "no_active_pack" in m]
    assert len(warnings) == 1
    assert trace_id in warnings[0]
    assert usage.uid in warnings[0]


@pytest.mark.asyncio
async def test_an_unexpired_pack_is_still_credited_directly(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    pack = await _pack(tenant, "5", expire_at=datetime.now() + timedelta(days=1))
    other = await _pack(tenant, "5", expire_at=datetime.now() + timedelta(hours=2))
    usage = await _charge(tenant, "2", 96204)
    drawn = usage.consumptions[0].enrollment_id

    await _cancel(authenticated_client, usage)

    assert await _leftover(pack) == Decimal(5)
    assert await _leftover(other) == Decimal(5)
    assert drawn in {pack.uid, other.uid}


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_two_cancels_at_once_make_one_credit_note_and_one_wallet_pack(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    paid = await _charge(tenant, "2", 96302)
    await _settle(tenant, "2")  # the oldest debt is paid first
    invoiced = await _charge(tenant, "4.5", 96301)
    await _issue(tenant)

    await asyncio.gather(
        *(
            _cancel(authenticated_client, usage)
            for usage in (invoiced, invoiced, paid, paid)
        )
    )

    assert len(await _notes(tenant)) == 1
    assert len(await _wallet_packs(tenant)) == 1
