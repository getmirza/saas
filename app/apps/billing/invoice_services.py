from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

import pytz
from persiantools.jdatetime import JalaliDateTime

from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import debt_by_enrollment
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType

from .invoice_models import Invoice
from .invoice_schemas import InvoiceStatus

TEHRAN: Final = pytz.timezone("Asia/Tehran")
DEFAULT_COIN_UNIT_PRICE_IRR: Final = Decimal("1000")
DEFAULT_INVOICE_DUE_DAYS: Final = 10
# An invoice keeps the ids of the debt rows its amount was built from, saved in
# the same write, so a run that stopped before tagging can be completed exactly.
COVERED_IDS_KEY: Final = "enrollment_ids"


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


def _scope_workspace(enrollment: Enrollment) -> str | None:
    """
    The workspace that decides which invoice scope bills ``enrollment``.

    Empty and the user's own workspace (``workspace_id == user_id``) are the
    personal workspace, as in ``resolve_billing_scope``: they return None.
    Only a real team workspace is returned.
    """
    workspace_id = enrollment.workspace_id
    if not workspace_id or workspace_id == enrollment.user_id:
        return None
    return workspace_id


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
        # Same classification as _scope_workspace: a user's own workspace is
        # that user's personal debt, never part of the team's.
        query["user_id"] = {"$ne": scope.workspace_id}
    else:
        # Personal debt only: a member's team debt belongs to the team's scope.
        query["user_id"] = scope.user_id
        query["workspace_id"] = {"$in": [None, "", scope.user_id]}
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
    scopes: dict[tuple[str, str, str], _DebtScope] = {}
    for enrollment in enrollments:
        # Empty and own-workspace ids are personal. The key names the kind, so
        # a team id can never collide with a user id.
        workspace_id = _scope_workspace(enrollment)
        scope_key = (
            (enrollment.tenant_id, "workspace", workspace_id)
            if workspace_id
            else (enrollment.tenant_id, "user", enrollment.user_id)
        )
        scopes.setdefault(
            scope_key,
            _DebtScope(
                tenant_id=enrollment.tenant_id,
                user_id=enrollment.user_id,
                workspace_id=workspace_id,
            ),
        )
    return list(scopes.values())


def _invoice_scope_query(scope: _DebtScope) -> dict[str, object]:
    return {
        "tenant_id": scope.tenant_id,
        "user_id": scope.user_id,
        # Invoices issued with an empty workspace id, or under the user's own
        # workspace id, are personal ones too.
        "workspace_id": scope.workspace_id or {"$in": [None, "", scope.user_id]},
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


async def _open_invoice_ids_of(tenant_id: str, invoice_ids: list[str]) -> set[str]:
    """The ids among ``invoice_ids`` of this tenant's invoices that are still open."""
    if not invoice_ids:
        return set()
    invoices = await Invoice.find({
        "tenant_id": tenant_id,
        "uid": {"$in": list(set(invoice_ids))},
        "asset": "coin",
        "status": InvoiceStatus.pending,
        "is_deleted": False,
    }).to_list()
    return {invoice.uid for invoice in invoices}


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


def _covered_ids(invoice: Invoice) -> list[str]:
    return list((invoice.meta_data or {}).get(COVERED_IDS_KEY) or [])


async def _complete_interrupted_tagging(invoice: Invoice) -> None:
    """
    Tag exactly the debt rows an open invoice was built from.

    A run saves the invoice, then tags its debt, in two writes. If the run
    stopped between them, some or all rows are untagged. Whatever is tagged
    already, those rows belong to this invoice, so they are tagged now and the
    next run cannot bill them again. A row is left alone when it is tagged with
    an open invoice or with a paid invoice newer than this one: it moved on
    legitimately. A row tagged with a void, missing, or older paid invoice is
    the debt this invoice replaced, so it is taken over.
    """
    ids = _covered_ids(invoice)
    if not ids:
        return
    rows = await Enrollment.find({
        "tenant_id": invoice.tenant_id,
        "uid": {"$in": ids},
        "is_deleted": False,
        "paid_at": {"$in": [None, False]},
    }).to_list()
    holders = {
        r.invoice_id for r in rows if r.invoice_id and r.invoice_id != invoice.uid
    }
    others = (
        {
            other.uid: other
            for other in await Invoice.find({
                "tenant_id": invoice.tenant_id,
                "uid": {"$in": list(holders)},
            }).to_list()
        }
        if holders
        else {}
    )

    def takeable(row: Enrollment) -> bool:
        tag = row.invoice_id
        if not tag:
            return True
        if tag == invoice.uid:
            return False
        other = others.get(tag)
        if other is None or other.is_deleted or other.status == InvoiceStatus.void:
            return True
        return (
            other.status == InvoiceStatus.paid
            and other.created_at <= invoice.created_at
        )

    todo = [row.uid for row in rows if takeable(row)]
    if todo:
        await _bill_debt_by_ids(todo, invoice.uid, invoice.due_date)


async def _bill_debt_by_ids(
    enrollment_ids: list[str], invoice_id: str, due_date: datetime
) -> None:
    await Enrollment.find({"uid": {"$in": enrollment_ids}}).update_many({
        "$set": {"invoice_id": invoice_id, "due_date": due_date}
    })


async def _bill_debt(
    enrollment_ids: list[str], invoice_id: str, due_date: datetime
) -> None:
    """Tag the newly billed debt with its invoice and that invoice's due date."""
    await _bill_debt_by_ids(enrollment_ids, invoice_id, due_date)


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

    configurations: dict[str, Configuration | None] = {}
    for scope in await _debt_scopes(tenant_id):
        open_invoices = await _open_invoices(scope)
        for open_invoice in reversed(open_invoices):  # oldest first
            await _complete_interrupted_tagging(open_invoice)
        if open_invoices and not _covered_ids(open_invoices[0]):
            # Issued before invoices kept their row ids.
            await _attach_untagged_debt(scope, open_invoices[0])

        business_key = {**_invoice_scope_query(scope), "period_jalali": period}
        if await Invoice.find_one(business_key) is not None:
            result["skipped"] += 1
            continue

        # A debt on an open invoice is never billed again. Debt tagged with an
        # invoice that is no longer open but is still unpaid is billed anew,
        # so it never stays overdue without an invoice to pay.
        open_ids = {invoice.uid for invoice in open_invoices}
        scope_debts = await debt_by_enrollment(
            tenant_id=scope.tenant_id,
            user_id=None if scope.workspace_id else scope.user_id,
            workspace_id=scope.workspace_id,
            asset="coin",
        )
        # Debt can sit on an open invoice of another scope (issued before the
        # scopes were split): never bill it again.
        open_ids |= await _open_invoice_ids_of(
            scope.tenant_id, [e.invoice_id for e, _ in scope_debts if e.invoice_id]
        )
        unbilled = [
            (enrollment, debt)
            for enrollment, debt in scope_debts
            if debt > 0
            and enrollment.invoice_id not in open_ids
            # debt_by_enrollment reads a member's whole debt when no workspace
            # is given, team debt included; the team's own scope bills that.
            and _scope_workspace(enrollment) == scope.workspace_id
        ]
        debt = sum((debt for _, debt in unbilled), Decimal(0))
        if debt <= 0:
            result["skipped"] += 1
            continue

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
        invoice = await Invoice(
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            workspace_id=scope.workspace_id,
            period_jalali=period,
            coin_amount=debt,
            irr_amount=(debt * rate).quantize(Decimal("1")),
            due_date=due_date,
            meta_data={COVERED_IDS_KEY: [enrollment.uid for enrollment, _ in unbilled]},
        ).save()
        await _bill_debt(
            [enrollment.uid for enrollment, _ in unbilled], invoice.uid, due_date
        )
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
