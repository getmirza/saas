from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from apps.billing.invoice_models import Invoice
from apps.billing.invoice_schemas import InvoiceStatus
from apps.billing.invoice_services import (
    as_tehran,
    issue_monthly_invoices,
    mark_invoice_paid,
)
from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage


@pytest.mark.asyncio
async def test_issue_monthly_invoices_snapshots_debt_and_is_idempotent() -> None:
    # Given: outstanding coin debt and tenant-specific invoice pricing.
    tenant_id = f"tenant-{uuid4()}"
    user_id = f"user-{uuid4()}"
    config = await Configuration(
        tenant_id=tenant_id,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
        coin_unit_price_irr=Decimal("1500"),
        invoice_due_days=7,
    ).save()
    usage = await create_usage(
        tenant_id=tenant_id,
        user_id=user_id,
        asset="coin",
        amount=Decimal("2.5"),
        borrow=True,
        idempotency_key=str(uuid4()),
    )
    await usage.save()
    borrowed_id = usage.consumptions[0].enrollment_id
    reference = datetime(2026, 3, 21, 0, 5, tzinfo=timezone.utc)

    try:
        # When: the issuer runs twice for the same Jalali period.
        first = await issue_monthly_invoices(
            reference=reference,
            tenant_id=tenant_id,
            force=True,
        )
        second = await issue_monthly_invoices(
            reference=reference,
            tenant_id=tenant_id,
            force=True,
        )

        # Then: one payable invoice snapshots debt and aligns borrowed due dates.
        invoice = await Invoice.find_one({"tenant_id": tenant_id})
        borrowed = await Enrollment.get_by_uid(borrowed_id)
        assert first == {"issued": 1, "skipped": 0, "period_jalali": "1405/01"}
        assert second == {"issued": 0, "skipped": 1, "period_jalali": "1405/01"}
        assert invoice is not None
        assert invoice.status == InvoiceStatus.pending
        assert invoice.coin_amount == Decimal("2.5")
        assert invoice.irr_amount == Decimal("3750")
        expected_due = as_tehran(reference).replace(tzinfo=None) + timedelta(days=7)
        assert invoice.due_date == expected_due
        assert borrowed is not None
        assert borrowed.due_date == invoice.due_date
    finally:
        await usage.delete()
        for enrollment in await Enrollment.find({"tenant_id": tenant_id}).to_list():
            await enrollment.delete()
        for invoice in await Invoice.find({"tenant_id": tenant_id}).to_list():
            await invoice.delete()
        await config.delete()


@pytest.mark.asyncio
async def test_issue_monthly_invoices_skips_non_first_jalali_day() -> None:
    # Given: a reference date after the first day of its Jalali month.
    reference = datetime(2026, 3, 22, 0, 5, tzinfo=timezone.utc)

    # When: the scheduled (non-forced) issuer runs.
    result = await issue_monthly_invoices(reference=reference)

    # Then: no invoices are issued.
    assert result == {"issued": 0, "skipped": 0, "period_jalali": "1405/01"}


@pytest.mark.asyncio
async def test_mark_invoice_paid_records_links_idempotently() -> None:
    # Given: a pending invoice.
    invoice = await Invoice(
        tenant_id=f"tenant-{uuid4()}",
        user_id=f"user-{uuid4()}",
        period_jalali="1405/01",
        coin_amount=Decimal("3"),
        irr_amount=Decimal("3000"),
        due_date=datetime.now(timezone.utc) + timedelta(days=10),
    ).save()

    try:
        # When: settlement completion is reported more than once.
        await mark_invoice_paid(
            invoice_id=invoice.uid,
            enrollment_id="enrollment-1",
            purchase_id="purchase-1",
        )
        first = await Invoice.get_by_uid(invoice.uid)
        assert first is not None
        paid_at = first.paid_at
        await mark_invoice_paid(
            invoice_id=invoice.uid,
            enrollment_id="enrollment-2",
            purchase_id="purchase-2",
        )

        # Then: the first successful settlement wins and is not rewritten.
        refreshed = await Invoice.get_by_uid(invoice.uid)
        assert refreshed is not None
        assert refreshed.status == InvoiceStatus.paid
        assert refreshed.paid_at == paid_at
        assert refreshed.enrollment_id == "enrollment-1"
        assert refreshed.purchase_id == "purchase-1"
    finally:
        await invoice.delete()
