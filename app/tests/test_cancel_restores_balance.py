"""
Cancelling a usage gives the coins back, also when the entry it drew from is empty.

Before (saas 0.1.19): the reversal added the amount only to a bundle that was
still in the enrollment's leftover. An entry the usage emptied has no such
bundle: a per-usage credit (borrowed) entry stores ``[]``, and a pack drained
below the amount is dropped. The reversal was saved, but the balance and the
debt stayed the same (Trello card 58, refund of 0.022 coins on 2026-11-13).
"""

import asyncio
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.conftest import uid
from tests.constants import StaticData

USER = uid(95001)


async def _clean(tenant_id: str) -> None:
    from apps.billing.invoice_models import Invoice

    for invoice in await Invoice.find({
        "tenant_id": tenant_id,
        "user_id": USER,
    }).to_list():
        await invoice.delete()
    for usage in await Usage.find({"tenant_id": tenant_id, "user_id": USER}).to_list():
        await usage.delete()
    for item in await Enrollment.find({
        "tenant_id": tenant_id,
        "user_id": USER,
    }).to_list():
        await item.delete()


@pytest.fixture
async def tenant(constants: StaticData) -> AsyncGenerator[str]:
    tenant_id = constants.tenant_id_1
    config = await Configuration.get_config(tenant_id) or Configuration(
        tenant_id=tenant_id
    )
    config.billing_mode = "postpaid"
    config.default_credit_limit = Decimal(100)
    config.default_borrow_period = 30
    await config.save()
    await _clean(tenant_id)
    yield tenant_id
    await _clean(tenant_id)


async def _pack(
    tenant_id: str,
    quota: str,
    kind: AcquisitionType = AcquisitionType.gifted,
    bundles: list[Bundle] | None = None,
    **fields: object,
) -> Enrollment:
    pack = Enrollment(
        tenant_id=tenant_id,
        user_id=USER,
        status="active",
        acquisition_type=kind,
        price=Decimal(0),
        start_at=datetime.now() - timedelta(minutes=5),
        bundles=bundles or [Bundle(asset="coin", quota=Decimal(quota))],
        **fields,
    )
    await pack.save()
    return pack


async def _charge(tenant_id: str, amount: str, key: int, **kwargs: object) -> Usage:
    usage = await create_usage(
        tenant_id=tenant_id,
        user_id=USER,
        asset="coin",
        amount=Decimal(amount),
        borrow=True,
        idempotency_key=uid(key),
        **kwargs,
    )
    await usage.save()
    return usage


async def _snapshot(tenant_id: str) -> tuple[Decimal, Decimal, Decimal]:
    """(prepaid leftover, outstanding debt, available) as the product reads it."""
    snap = await build_billing_snapshot(tenant_id=tenant_id, asset="coin", user_id=USER)
    return snap.leftover, snap.outstanding_debt, snap.available


async def _cancel(client: httpx.AsyncClient, usage: Usage) -> dict:
    response = await client.post(f"/usages/{usage.uid}/cancel")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_cancel_of_a_credit_charge_clears_its_debt(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """The reported case: 0.022 coins on credit, refunded, debt must go back to 0."""
    before = await _snapshot(tenant)
    usage = await _charge(tenant, "0.022", 95101)
    assert await _snapshot(tenant) == (
        before[0],
        before[1] + Decimal("0.022"),
        before[2] - Decimal("0.022"),
    )

    await _cancel(authenticated_client, usage)

    assert await _snapshot(tenant) == before


@pytest.mark.asyncio
async def test_cancel_gives_back_a_pack_the_usage_emptied(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """A pack drained below the amount is dropped from leftovers; it comes back."""
    await _pack(tenant, "5")
    before = await _snapshot(tenant)
    usage = await _charge(tenant, "8", 95102)  # 5 from the pack, 3 on credit
    assert await _snapshot(tenant) == (Decimal(0), Decimal(3), Decimal(97))

    await _cancel(authenticated_client, usage)

    assert await _snapshot(tenant) == before == (Decimal(5), Decimal(0), Decimal(105))


@pytest.mark.asyncio
async def test_cancel_of_a_partly_used_pack_adds_the_amount_back(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    await _pack(tenant, "53.405338")
    usage = await _charge(tenant, "0.022", 95103)
    assert (await _snapshot(tenant))[0] == Decimal("53.383338")

    await _cancel(authenticated_client, usage)

    assert (await _snapshot(tenant))[0] == Decimal("53.405338")


@pytest.mark.asyncio
async def test_cancel_across_trial_purchased_gifted_and_credit(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """One usage over four entries: each gets back exactly what it gave."""
    await _pack(tenant, "1", AcquisitionType.trial)
    await _pack(tenant, "2", AcquisitionType.purchased)
    await _pack(tenant, "3", AcquisitionType.gifted)
    before = await _snapshot(tenant)
    usage = await _charge(tenant, "10.5", 95104, meta_data={"service": "transcribe"})
    kinds = {
        (await Enrollment.find_one({"uid": c.enrollment_id})).acquisition_type: c.amount
        for c in usage.consumptions
    }
    assert kinds[AcquisitionType.borrowed] == Decimal("4.5")
    assert await _snapshot(tenant) == (Decimal(0), Decimal("4.5"), Decimal("95.5"))

    reversal = await _cancel(authenticated_client, usage)

    assert len(reversal["consumptions"]) == 4
    assert await _snapshot(tenant) == before


@pytest.mark.asyncio
async def test_cancelling_twice_or_at_once_gives_back_only_once(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    await _pack(tenant, "1")
    before = await _snapshot(tenant)
    usage = await _charge(tenant, "1.25", 95105)

    first, second = await asyncio.gather(
        authenticated_client.post(f"/usages/{usage.uid}/cancel"),
        authenticated_client.post(f"/usages/{usage.uid}/cancel"),
    )
    again = await _cancel(authenticated_client, usage)

    assert first.status_code == second.status_code == 200
    assert first.json()["uid"] == second.json()["uid"] == again["uid"]
    assert await Usage.find({"idempotency_key": f"cancel:{usage.uid}"}).count() == 1
    assert await _snapshot(tenant) == before


@pytest.mark.asyncio
async def test_cancel_credits_only_the_bundle_the_usage_drew_from(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """A pack with two coin bundles: a usage draws from the first only."""
    await _pack(
        tenant,
        "0",
        bundles=[
            Bundle(asset="coin", quota=Decimal(4)),
            Bundle(asset="coin", quota=Decimal(6)),
        ],
    )
    usage = await _charge(tenant, "3", 95106)
    assert (await _snapshot(tenant))[0] == Decimal(7)

    reversal = await _cancel(authenticated_client, usage)

    bundles = reversal["consumptions"][0]["leftover_bundles"]
    assert [Decimal(str(b["quota"])) for b in bundles] == [Decimal(4), Decimal(6)]
    assert (await _snapshot(tenant))[0] == Decimal(10)


async def _settle(tenant: str, amount: str) -> None:
    from apps.billing.settlement import settle_borrowed_debt

    await settle_borrowed_debt(
        tenant_id=tenant, user_id=USER, asset="coin", amount=Decimal(amount)
    )


@pytest.mark.asyncio
async def test_cancel_of_a_paid_credit_charge_goes_to_the_wallet_not_the_old_entry(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    The user already paid the debt. Owner rule 2: the coins go to the wallet.

    They are not put back on the paid credit entry: put back, they could be
    spent again with no new debt while the entry is still open.
    """
    usage = await _charge(tenant, "4.5", 95108)
    await _settle(tenant, "4.5")
    assert (await _snapshot(tenant))[1] == Decimal(0)

    reversal = await _cancel(authenticated_client, usage)
    again = await _charge(tenant, "4.5", 95109)

    entry = usage.consumptions[0].enrollment_id
    kept = reversal["meta_data"]["refund_not_given_back"][entry]
    assert (Decimal(kept["amount"]), kept["reason"], kept["given_as"]) == (
        Decimal("4.5"),
        "paid",
        "wallet",
    )
    assert entry not in {c.enrollment_id for c in again.consumptions}
    assert again.consumptions[0].enrollment_id == kept["wallet_entry_id"]
    assert (await _snapshot(tenant))[1] == Decimal(0)  # spent from the wallet


@pytest.mark.asyncio
async def test_cancel_of_a_partly_paid_credit_charge_clears_the_rest(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 95110)
    await _settle(tenant, "1")
    assert (await _snapshot(tenant))[1] == Decimal("3.5")

    reversal = await _cancel(authenticated_client, usage)

    entry = usage.consumptions[0].enrollment_id
    kept = reversal["meta_data"]["refund_not_given_back"][entry]
    assert (Decimal(kept["amount"]), kept["reason"]) == (Decimal(1), "paid")
    assert (await _snapshot(tenant))[1] == Decimal(0)
    # The paid coin is in the wallet; the rest of a new charge is a new debt,
    # never a free draw on the closed entry.
    again = await _charge(tenant, "3.5", 95111)
    assert again.amount == Decimal("3.5")
    assert (await _snapshot(tenant))[1] == Decimal("2.5")


@pytest.mark.asyncio
async def test_cancel_on_a_pack_bought_while_in_debt_gives_the_coins_back(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    A pack bought while in debt pays the debt first and keeps the rest.

    It stores ``settled_debt`` too, but that is the debt it paid off, not a
    payment on the pack: a cancel on it gives everything back.
    """
    from apps.billing.enrollment_side_effects import apply_enrollment_side_effects

    await _charge(tenant, "4", 95113)
    pack = await _pack(tenant, "10", AcquisitionType.purchased)
    pack.price = Decimal(10)
    await apply_enrollment_side_effects(pack, tenant_id=tenant)
    assert (pack.meta_data or {}).get("settled_debt") == "4"
    assert await _snapshot(tenant) == (Decimal(6), Decimal(0), Decimal(106))
    usage = await _charge(tenant, "3", 95114)

    reversal = await _cancel(authenticated_client, usage)

    assert "refund_not_given_back" not in (reversal["meta_data"] or {})
    assert await _snapshot(tenant) == (Decimal(6), Decimal(0), Decimal(106))


@pytest.mark.asyncio
async def test_a_full_refund_leaves_the_reversal_metadata_unchanged(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "0.022", 95112, meta_data={"service": "ocr"})

    reversal = await _cancel(authenticated_client, usage)

    # The original metadata is untouched; the cancel adds only its result.
    assert reversal["meta_data"]["service"] == "ocr"
    assert set(reversal["meta_data"]) == {"service", "refund_result"}


@pytest.mark.asyncio
async def test_cancel_returns_coins_to_the_pack_even_after_it_expired(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    With no active pack to take them (owner rule 3), the coins go back to the
    pack they came from. An expired pack stays unusable.

    The reversal records them, so the refund is visible and auditable.
    """
    pack = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 95107)
    await pack.set({"expire_at": datetime.now() - timedelta(minutes=1)})

    reversal = await _cancel(authenticated_client, usage)

    returned = reversal["consumptions"][0]
    assert returned["enrollment_id"] == pack.uid
    assert [Decimal(str(b["quota"])) for b in returned["leftover_bundles"]] == [
        Decimal(2)
    ]
    assert (await _snapshot(tenant))[0] == Decimal(0)


@pytest.mark.asyncio
async def test_a_refunded_credit_entry_stays_closed_after_a_payment(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    Review P1-A: charge, cancel, then any payment marks the entry paid.

    A paid credit entry is drawable while open, and drawing from a paid entry
    creates no debt. The refund closes the entry, so new usage is new debt.
    """
    usage = await _charge(tenant, "4.5", 95201)
    await _cancel(authenticated_client, usage)
    await _settle(tenant, "1")

    again = await _charge(tenant, "4.5", 95202)

    entry = usage.consumptions[0].enrollment_id
    assert entry not in {c.enrollment_id for c in again.consumptions}
    assert (await _snapshot(tenant))[1] == Decimal("4.5")


@pytest.mark.asyncio
async def test_a_team_payment_waits_for_a_refund_in_progress(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Review P1-B: another member pays the team debt while a refund is running.

    The payment holds the workspace lock, so the refund now takes it too: the
    payment waits, then finds no debt; the refunded coins are never free.
    """
    from apps.billing.settlement import settle_borrowed_debt
    from apps.usage.services import record_usage

    workspace = uid(95299)
    usage = await _charge(tenant, "4.5", 95203, workspace_id=workspace)
    entry = usage.consumptions[0].enrollment_id
    reading = asyncio.Event()
    resume = asyncio.Event()
    from apps.usage import refunds

    original = refunds.leftover_db

    async def paused(enrollment: Enrollment) -> list[Bundle]:
        bundles = await original(enrollment)
        if enrollment.uid == entry and asyncio.current_task().get_name() == "cancel":
            reading.set()
            await resume.wait()
        return bundles

    monkeypatch.setattr(refunds, "leftover_db", paused)
    cancel = asyncio.create_task(_cancel(authenticated_client, usage), name="cancel")
    await asyncio.wait_for(reading.wait(), 2)
    paying = asyncio.create_task(
        settle_borrowed_debt(
            tenant_id=tenant,
            user_id=uid(95298),
            workspace_id=workspace,
            asset="coin",
            amount=Decimal("4.5"),
        )
    )
    await asyncio.sleep(0.3)
    assert not paying.done()  # the payment waits for the refund

    resume.set()
    await cancel
    assert await asyncio.wait_for(paying, 5) == Decimal(0)

    await record_usage(
        tenant_id=tenant,
        user_id=USER,
        workspace_id=workspace,
        asset="coin",
        amount=Decimal("4.5"),
        borrow=True,
        idempotency_key=uid(95204),
    )
    team = await build_billing_snapshot(
        tenant_id=tenant, workspace_id=workspace, asset="coin"
    )
    assert team.outstanding_debt == Decimal("4.5")
    for row in await Enrollment.find({"workspace_id": workspace}).to_list():
        await row.delete()
    for row in await Usage.find({"workspace_id": workspace}).to_list():
        await row.delete()


async def _invoice_of(usage: Usage) -> tuple[Enrollment, object]:
    from apps.billing.invoice_models import Invoice

    entry = await Enrollment.find_one({"uid": usage.consumptions[0].enrollment_id})
    return entry, await Invoice.find_one({"uid": entry.invoice_id})


@pytest.fixture
async def no_invoices(tenant: str) -> AsyncGenerator[None]:
    from apps.billing.invoice_models import Invoice

    for row in await Invoice.find({"tenant_id": tenant, "user_id": USER}).to_list():
        await row.delete()
    yield
    for row in await Invoice.find({"tenant_id": tenant, "user_id": USER}).to_list():
        await row.delete()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_invoices")
async def test_a_refund_of_an_invoiced_charge_keeps_debt_and_invoice_equal(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    Review P1-D: the charge is already on a pending invoice.

    Lowering the debt alone would leave the invoice asking for coins no longer
    owed. The refund changes neither the invoice nor the debt; it is recorded
    and flagged for a manual credit (credit notes come in a later PR).
    """
    from apps.billing.invoice_services import issue_monthly_invoices

    usage = await _charge(tenant, "4.5", 95205)
    await issue_monthly_invoices(tenant_id=tenant, force=True)
    entry, invoice = await _invoice_of(usage)
    assert invoice.coin_amount == Decimal("4.5")

    reversal = await _cancel(authenticated_client, usage)

    kept = reversal["meta_data"]["refund_not_given_back"][entry.uid]
    assert kept["manual_credit_needed"] == "true"  # see test_refund_rules
    assert (kept["amount"], kept["reason"], kept["invoice_id"]) == (
        "4.5",
        "invoiced",
        invoice.uid,
    )
    entry, invoice = await _invoice_of(usage)
    assert invoice.coin_amount == (await _snapshot(tenant))[1] == Decimal("4.5")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_invoices")
async def test_an_invoice_run_and_a_refund_never_interleave(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Review: an invoice run read the debt, then a refund cleared it, then the
    run billed the old debt. The run now holds the scope lock: the refund
    waits, sees the invoice, and keeps debt and invoice equal.
    """
    from apps.billing import invoice_services

    usage = await _charge(tenant, "4.5", 95206)
    reading = asyncio.Event()
    resume = asyncio.Event()
    original = invoice_services.debt_by_enrollment

    async def paused(**kwargs: object) -> list:
        debts = await original(**kwargs)
        reading.set()
        await resume.wait()
        return debts

    monkeypatch.setattr(invoice_services, "debt_by_enrollment", paused)
    issuing = asyncio.create_task(
        invoice_services.issue_monthly_invoices(tenant_id=tenant, force=True)
    )
    await asyncio.wait_for(reading.wait(), 2)
    cancel = asyncio.create_task(_cancel(authenticated_client, usage))
    await asyncio.sleep(0.3)
    assert not cancel.done()  # the refund waits for the invoice run

    resume.set()
    await issuing
    reversal = await cancel

    entry, invoice = await _invoice_of(usage)
    assert invoice.coin_amount == (await _snapshot(tenant))[1] == Decimal("4.5")
    kept = reversal["meta_data"]["refund_not_given_back"][entry.uid]
    assert (kept["reason"], kept["amount"]) == ("invoiced", "4.5")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_invoices")
async def test_a_refund_before_the_invoice_run_is_not_billed(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    from apps.billing.invoice_models import Invoice
    from apps.billing.invoice_services import issue_monthly_invoices

    usage = await _charge(tenant, "4.5", 95207)
    await _cancel(authenticated_client, usage)

    await issue_monthly_invoices(tenant_id=tenant, force=True)

    assert await Invoice.find({"tenant_id": tenant, "user_id": USER}).count() == 0
    assert (await _snapshot(tenant))[1] == Decimal(0)


@pytest.mark.asyncio
async def test_a_refunded_credit_entry_past_its_due_date_does_not_block(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    Third review: a refunded entry owes 0 but stays unpaid. Past its due date
    it must not read as overdue debt while another debt is not yet due.
    """
    refunded = await _charge(tenant, "5", 95208)
    await _cancel(authenticated_client, refunded)
    await _charge(tenant, "2", 95209)
    entry = await Enrollment.find_one({"uid": refunded.consumptions[0].enrollment_id})
    await entry.set({"due_date": datetime.now() - timedelta(days=1)})

    snap = await build_billing_snapshot(tenant_id=tenant, asset="coin", user_id=USER)

    assert (snap.outstanding_debt, snap.overdue) == (Decimal(2), False)


@pytest.mark.asyncio
async def test_an_unpaid_debt_past_its_due_date_still_blocks(tenant: str) -> None:
    usage = await _charge(tenant, "5", 95210)
    entry = await Enrollment.find_one({"uid": usage.consumptions[0].enrollment_id})
    await entry.set({"due_date": datetime.now() - timedelta(days=1)})

    snap = await build_billing_snapshot(tenant_id=tenant, asset="coin", user_id=USER)

    assert snap.overdue is True


@pytest.mark.asyncio
async def test_a_deleted_past_due_entry_does_not_block(tenant: str) -> None:
    deleted = await _charge(tenant, "5", 95211)
    await _charge(tenant, "2", 95212)
    entry = await Enrollment.find_one({"uid": deleted.consumptions[0].enrollment_id})
    await entry.set({
        "due_date": datetime.now() - timedelta(days=1),
        "is_deleted": True,
    })

    snap = await build_billing_snapshot(tenant_id=tenant, asset="coin", user_id=USER)

    assert (snap.outstanding_debt, snap.overdue) == (Decimal(2), False)
