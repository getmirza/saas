from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

import pytz
from pymongo.errors import DuplicateKeyError
from persiantools.jdatetime import JalaliDateTime

from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import debt_by_enrollment
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType

from .invoice_models import CreditNote, Invoice
from .invoice_schemas import CreditNoteApplication, CreditNoteStatus, InvoiceStatus
from .settlement import _settle

TEHRAN: Final = pytz.timezone("Asia/Tehran")
DEFAULT_COIN_UNIT_PRICE_IRR: Final = Decimal("1000")
DEFAULT_INVOICE_DUE_DAYS: Final = 10


@dataclass(frozen=True, slots=True)
class _DebtScope:
    tenant_id: str
    user_id: str
    workspace_id: str | None


def as_tehran(reference: datetime | None = None) -> datetime:
    value = reference or datetime.now(TEHRAN)
    if value.tzinfo is None:
        return TEHRAN.localize(value)
    return value.astimezone(TEHRAN)


def jalali_period(reference: datetime) -> tuple[str, int]:
    jalali = JalaliDateTime.to_jalali(as_tehran(reference))
    return f"{jalali.year:04d}/{jalali.month:02d}", jalali.day


def _scope_query(scope: _DebtScope) -> dict[str, object]:
    query: dict[str, object] = {
        "tenant_id": scope.tenant_id,
        "is_deleted": False,
        "acquisition_type": AcquisitionType.borrowed,
        "paid_at": {"$in": [None, False]},
        "bundles.asset": "coin",
    }
    if scope.workspace_id:
        query["workspace_id"] = scope.workspace_id
    else:
        query["user_id"] = scope.user_id
    return query


async def _debt_scopes(tenant_id: str | None) -> list[_DebtScope]:
    query: dict[str, object] = {
        "is_deleted": False,
        "acquisition_type": AcquisitionType.borrowed,
        "paid_at": {"$in": [None, False]},
        "bundles.asset": "coin",
    }
    if tenant_id:
        query["tenant_id"] = tenant_id

    enrollments = await Enrollment.find(query).sort([("created_at", 1)]).to_list()
    scopes: dict[tuple[str, str], _DebtScope] = {}
    for enrollment in enrollments:
        scope_key = (
            enrollment.tenant_id,
            enrollment.workspace_id or enrollment.user_id,
        )
        scopes.setdefault(
            scope_key,
            _DebtScope(
                tenant_id=enrollment.tenant_id,
                user_id=enrollment.user_id,
                workspace_id=enrollment.workspace_id,
            ),
        )
    return list(scopes.values())


def _invoice_scope_query(scope: _DebtScope) -> dict[str, object]:
    return {
        "tenant_id": scope.tenant_id,
        "user_id": scope.user_id,
        "workspace_id": scope.workspace_id,
        "asset": "coin",
        "is_deleted": False,
    }


async def _open_invoices(scope: _DebtScope) -> list[Invoice]:
    return (
        await Invoice.find({
            **_invoice_scope_query(scope),
            "status": InvoiceStatus.pending,
        })
        .sort([("created_at", -1)])
        .to_list()
    )


def _note_scope_query(scope: _DebtScope) -> dict[str, object]:
    """Notes of one billing scope, as invoices are scoped (a team, or a user)."""
    query: dict[str, object] = {
        "tenant_id": scope.tenant_id,
        "asset": "coin",
        "is_deleted": False,
    }
    if scope.workspace_id:
        query["workspace_id"] = scope.workspace_id
    else:
        query |= {"user_id": scope.user_id, "workspace_id": None}
    return query


async def record_credit_note(
    *,
    tenant_id: str,
    invoice_id: str,
    amount: Decimal,
    key: str,
    user_id: str,
    workspace_id: str | None,
    meta_data: dict | None = None,
) -> CreditNote:
    """
    Record a refund of a charge on an issued invoice, once per ``key``.

    The invoice and the debt are not touched. The note is filed under the
    invoice's own user and workspace, so it meets the next invoice of the same
    scope. Call it under the scope's usage lock.
    """
    invoice = await Invoice.find_one({"uid": invoice_id})
    note = CreditNote(
        tenant_id=tenant_id,
        user_id=invoice.user_id if invoice else user_id,
        workspace_id=invoice.workspace_id if invoice else workspace_id,
        invoice_id=invoice_id,
        coin_amount=amount,
        remaining=amount,
        idempotency_key=f"credit-note:{key}",
        meta_data={**(meta_data or {}), "charge_user_id": user_id},
    )
    try:
        return await note.save()
    except DuplicateKeyError:
        existing = await CreditNote.find_one({
            "tenant_id": tenant_id,
            "idempotency_key": note.idempotency_key,
        })
        if existing is None:
            raise
        return existing


async def _finish_credit(scope: _DebtScope, invoice: Invoice) -> None:
    """
    Take ``invoice.credit_coins`` from the open notes, settle that debt, finish.

    Safe to repeat for the same invoice: coins already taken for it count, so
    a run that stopped half way (or a rerun) never takes a note twice.
    """
    notes = (
        await CreditNote
        .find({
            **_note_scope_query(scope),
            "$or": [
                {"status": CreditNoteStatus.open},
                {"applications.invoice_id": invoice.uid},
            ],
        })
        .sort([("created_at", 1)])
        .to_list()
    )
    taken = sum(
        (a.coins for n in notes for a in n.applications if a.invoice_id == invoice.uid),
        Decimal(0),
    )
    needed = invoice.credit_coins - taken
    for note in notes:
        if needed <= 0:
            break
        if note.status != CreditNoteStatus.open or note.remaining <= 0:
            continue
        take = min(note.remaining, needed)
        note.remaining -= take
        note.applications = [
            *note.applications,
            CreditNoteApplication(invoice_id=invoice.uid, coins=take),
        ]
        if note.remaining <= 0:
            note.status = CreditNoteStatus.applied
        await note.save()
        needed -= take
    # The coins are credited, not paid: their debt is settled, so the reduced
    # invoice, once paid, leaves nothing overdue.
    await _settle(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        asset="coin",
        amount=invoice.credit_coins,
        workspace_id=scope.workspace_id,
        variant=None,
        invoice_id=invoice.uid,
    )
    invoice.credit_applied = True
    if invoice.coin_amount <= 0:
        invoice.status = InvoiceStatus.paid
        invoice.paid_at = datetime.now()
    await invoice.save()


async def _attach_untagged_debt(scope: _DebtScope, latest_open: Invoice) -> None:
    """
    Link debt that predates invoice tagging to the open invoice it is on.

    Before tagging, every run billed all unpaid debt of the scope and moved
    its due date to the invoice's. So unpaid debt created before the latest
    open invoice is on that invoice. The same rule heals a run that stopped
    between saving its invoice and tagging the debt.

    An invoice that already has tagged debt was issued under tagging, so any
    untagged debt is not on it (e.g. it read as 0 at issue time); that debt
    stays untagged and goes on the next invoice.
    """
    tagged = await Enrollment.find_one({
        "tenant_id": scope.tenant_id,
        "acquisition_type": AcquisitionType.borrowed,
        "invoice_id": latest_open.uid,
    })
    if tagged is not None:
        return
    await Enrollment.find({
        **_scope_query(scope),
        "invoice_id": None,
        "created_at": {"$lte": latest_open.created_at},
    }).update_many({"$set": {"invoice_id": latest_open.uid}})


async def _bill_debt(
    enrollment_ids: list[str], invoice_id: str, due_date: datetime
) -> None:
    """Tag the newly billed debt with its invoice and that invoice's due date."""
    await Enrollment.find({"uid": {"$in": enrollment_ids}}).update_many(
        {"$set": {"invoice_id": invoice_id, "due_date": due_date}}
    )


async def issue_monthly_invoices(
    *,
    reference: datetime | None = None,
    tenant_id: str | None = None,
    force: bool = False,
) -> dict:
    issue_time = as_tehran(reference)
    period, jalali_day = jalali_period(issue_time)
    result = {"issued": 0, "skipped": 0, "period_jalali": period}
    if not force and jalali_day != 1:
        return result

    from apps.usage import usage_lock  # usage imports billing; avoid a cycle

    configurations: dict[str, Configuration | None] = {}
    for scope in await _debt_scopes(tenant_id):
        # A refund (usage cancel) of this scope's debt must not run between
        # reading the debt and tagging it with the invoice; otherwise the
        # invoice bills a debt the refund has just cleared.
        async with usage_lock.hold([_scope_lock_key(scope)]):
            await _issue_for_scope(scope, period, issue_time, configurations, result)
    return result


def _scope_lock_key(scope: _DebtScope) -> str:
    if scope.workspace_id:
        return f"{scope.tenant_id}:workspace:{scope.workspace_id}"
    return f"{scope.tenant_id}:user:{scope.user_id}"


async def _issue_for_scope(
    scope: _DebtScope,
    period: str,
    issue_time: datetime,
    configurations: dict[str, Configuration | None],
    result: dict,
) -> None:
    open_invoices = await _open_invoices(scope)
    if open_invoices:
        await _attach_untagged_debt(scope, open_invoices[0])
    # A run that stopped before it finished applying credit notes completes now.
    for unfinished in open_invoices:
        if not unfinished.credit_applied:
            await _finish_credit(scope, unfinished)

    business_key = {**_invoice_scope_query(scope), "period_jalali": period}
    if await Invoice.find_one(business_key) is not None:
        result["skipped"] += 1
        return

    # A debt on an open invoice is never billed again. Debt tagged with an
    # invoice that is no longer open but is still unpaid is billed anew,
    # so it never stays overdue without an invoice to pay.
    open_ids = {invoice.uid for invoice in open_invoices}
    unbilled = [
        (enrollment, debt)
        for enrollment, debt in await debt_by_enrollment(
            tenant_id=scope.tenant_id,
            user_id=None if scope.workspace_id else scope.user_id,
            workspace_id=scope.workspace_id,
            asset="coin",
        )
        if debt > 0 and enrollment.invoice_id not in open_ids
    ]
    debt = sum((debt for _, debt in unbilled), Decimal(0))
    if debt <= 0:
        result["skipped"] += 1
        return

    if scope.tenant_id not in configurations:
        configurations[scope.tenant_id] = await Configuration.get_config(
            scope.tenant_id
        )
    configuration = configurations[scope.tenant_id]
    rate = (
        configuration.coin_unit_price_irr
        if configuration is not None
        else DEFAULT_COIN_UNIT_PRICE_IRR
    )
    due_days = (
        configuration.invoice_due_days
        if configuration is not None
        else DEFAULT_INVOICE_DUE_DAYS
    )
    due_date = (issue_time + timedelta(days=due_days)).replace(tzinfo=None)
    # Credit notes (refunds of charges on earlier invoices) lower this invoice,
    # never below 0; the rest stays on the notes for the next one.
    credit = min(
        debt,
        sum(
            (
                note.remaining
                for note in await CreditNote.find({
                    **_note_scope_query(scope),
                    "status": CreditNoteStatus.open,
                }).to_list()
            ),
            Decimal(0),
        ),
    )
    invoice = await Invoice(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        workspace_id=scope.workspace_id,
        period_jalali=period,
        coin_amount=debt - credit,
        irr_amount=((debt - credit) * rate).quantize(Decimal("1")),
        credit_coins=credit,
        credit_applied=credit <= 0,
        due_date=due_date,
    ).save()
    await _bill_debt(
        [enrollment.uid for enrollment, _ in unbilled], invoice.uid, due_date
    )
    if credit > 0:
        await _finish_credit(scope, invoice)
    result["issued"] += 1
    return result


async def list_invoices(
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str | None = None,
    status: InvoiceStatus | None = None,
) -> list[Invoice]:
    query: dict[str, object] = {
        "tenant_id": tenant_id,
        "is_deleted": False,
        "$or": [
            {"user_id": user_id},
            *([{"workspace_id": workspace_id}] if workspace_id else []),
        ],
    }
    if status is not None:
        query["status"] = status
    return await Invoice.find(query).sort([("created_at", -1)]).to_list()


async def get_invoice(invoice_id: str) -> Invoice | None:
    return await Invoice.get_by_uid(invoice_id)


async def mark_invoice_paid(
    *,
    invoice_id: str,
    enrollment_id: str | None = None,
    purchase_id: str | None = None,
) -> None:
    invoice = await get_invoice(invoice_id)
    if invoice is None or invoice.status == InvoiceStatus.paid:
        return
    invoice.status = InvoiceStatus.paid
    invoice.paid_at = datetime.now()
    invoice.enrollment_id = enrollment_id
    invoice.purchase_id = purchase_id
    await invoice.save()
