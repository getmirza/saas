from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

import pytz
from persiantools.jdatetime import JalaliDateTime

from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import outstanding_debt
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType

from .invoice_models import Invoice
from .invoice_schemas import InvoiceStatus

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


async def _align_due_dates(scope: _DebtScope, due_date: datetime) -> None:
    for enrollment in await Enrollment.find(_scope_query(scope)).to_list():
        enrollment.due_date = due_date
        await enrollment.save()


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
        business_key = {
            "tenant_id": scope.tenant_id,
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "period_jalali": period,
            "asset": "coin",
            "is_deleted": False,
        }
        if await Invoice.find_one(business_key) is not None:
            result["skipped"] += 1
            continue

        debt = await outstanding_debt(
            tenant_id=scope.tenant_id,
            user_id=None if scope.workspace_id else scope.user_id,
            workspace_id=scope.workspace_id,
            asset="coin",
        )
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
        await Invoice(
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            workspace_id=scope.workspace_id,
            period_jalali=period,
            coin_amount=debt,
            irr_amount=(debt * rate).quantize(Decimal("1")),
            due_date=due_date,
        ).save()
        await _align_due_dates(scope, due_date)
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
