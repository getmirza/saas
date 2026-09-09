"""Payment history for credit-limit calculation."""

from __future__ import annotations

from calendar import monthrange
from datetime import datetime
from decimal import Decimal

from apps.billing.models import PaymentRecord
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType


def _month_bounds(reference: datetime, months_ago: int) -> tuple[datetime, datetime]:
    year = reference.year
    month = reference.month - months_ago
    while month <= 0:
        month += 12
        year -= 1
    start = datetime(year, month, 1)
    last_day = monthrange(year, month)[1]
    end = datetime(year, month, last_day, 23, 59, 59, 999999)
    return start, end


def _scope_filter(
    *,
    tenant_id: str,
    user_id: str | None,
    workspace_id: str | None,
) -> dict[str, object]:
    scope: dict[str, object] = {"tenant_id": tenant_id, "is_deleted": False}
    if workspace_id:
        scope["workspace_id"] = workspace_id
    elif user_id:
        scope["user_id"] = user_id
    return scope


def _variant_filter(variant: str | None) -> dict[str, object]:
    if variant is None:
        return {}
    return {"variant": variant}


async def record_payment(
    *,
    tenant_id: str,
    user_id: str,
    asset: str,
    amount: Decimal,
    workspace_id: str | None = None,
    variant: str | None = None,
    settled_debt: Decimal = Decimal(0),
    enrollment_id: str | None = None,
    invoice_id: str | None = None,
    paid_at: datetime | None = None,
) -> PaymentRecord:
    item = PaymentRecord(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        asset=asset,
        variant=variant,
        amount=amount,
        settled_debt=settled_debt,
        enrollment_id=enrollment_id,
        invoice_id=invoice_id,
        paid_at=paid_at or datetime.now(),
    )
    await item.save()
    return item


async def _sum_payments_in_range(
    *,
    tenant_id: str,
    asset: str,
    variant: str | None,
    user_id: str | None,
    workspace_id: str | None,
    start: datetime,
    end: datetime,
) -> Decimal:
    query: dict[str, object] = {
        **_scope_filter(
            tenant_id=tenant_id, user_id=user_id, workspace_id=workspace_id
        ),
        "asset": asset,
        "paid_at": {"$gte": start, "$lte": end},
        **_variant_filter(variant),
    }
    rows = await PaymentRecord.find(query).to_list()
    return sum((row.amount for row in rows), Decimal(0))


async def _sum_legacy_enrollment_payments(
    *,
    tenant_id: str,
    asset: str,
    variant: str | None,
    user_id: str | None,
    workspace_id: str | None,
    start: datetime,
    end: datetime,
) -> Decimal:
    """Enrollments created before PaymentRecord existed (price > 0 purchases)."""
    query: dict[str, object] = {
        **_scope_filter(
            tenant_id=tenant_id, user_id=user_id, workspace_id=workspace_id
        ),
        "acquisition_type": {"$in": [AcquisitionType.purchased, AcquisitionType.promotion]},
        "created_at": {"$gte": start, "$lte": end},
        "bundles.asset": asset,
        **_variant_filter(variant),
    }
    enrollments = await Enrollment.find(query).to_list()
    total = Decimal(0)
    for enrollment in enrollments:
        if enrollment.meta_data and enrollment.meta_data.get("settlement_only"):
            continue
        if enrollment.price <= 0:
            continue
        total += enrollment.price
    return total


async def monthly_payment_totals(
    *,
    tenant_id: str,
    asset: str,
    variant: str | None,
    user_id: str | None,
    workspace_id: str | None,
    reference: datetime,
) -> tuple[Decimal, Decimal, Decimal]:
    totals: list[Decimal] = []
    for months_ago in (0, 1, 2):
        start, end = _month_bounds(reference, months_ago)
        ledger = await _sum_payments_in_range(
            tenant_id=tenant_id,
            asset=asset,
            variant=variant,
            user_id=user_id,
            workspace_id=workspace_id,
            start=start,
            end=end,
        )
        legacy = await _sum_legacy_enrollment_payments(
            tenant_id=tenant_id,
            asset=asset,
            variant=variant,
            user_id=user_id,
            workspace_id=workspace_id,
            start=start,
            end=end,
        )
        totals.append(ledger + legacy)
    return totals[0], totals[1], totals[2]
