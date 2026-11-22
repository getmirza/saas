"""Received package history for credit-limit calculation."""

from __future__ import annotations

from calendar import monthrange
from datetime import datetime
from decimal import Decimal

from apps.billing.models import PaymentRecord
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType
from apps.enrollment.variant_matching import (
    enrollment_matches_consumption,
    mongo_variant_hint,
)


def _month_bounds(reference: datetime, months_ago: int) -> tuple[datetime, datetime]:
    """Bounds for a closed calendar month; month zero is intentionally omitted."""
    month_index = reference.year * 12 + reference.month - 1 - months_ago
    year, month_zero_based = divmod(month_index, 12)
    month = month_zero_based + 1
    last_day = monthrange(year, month)[1]
    return datetime(year, month, 1), datetime(year, month, last_day, 23, 59, 59, 999999)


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


def _as_naive(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo else value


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
    """Record the cash payment separately from the quota received."""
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


def _received_quota(enrollment: Enrollment, *, asset: str) -> Decimal:
    """Original granted quota, including quota already used to settle debt."""
    metadata = enrollment.meta_data or {}
    settlement_asset = metadata.get("settlement_asset")
    matching_bundles = [
        bundle for bundle in enrollment.bundles if bundle.asset == asset
    ]
    if metadata.get("settlement_capacity") is not None and (
        settlement_asset == asset or (settlement_asset is None and matching_bundles)
    ):
        return Decimal(str(metadata["settlement_capacity"]))
    return sum((bundle.quota for bundle in matching_bundles), Decimal(0))


async def _sum_received_in_range(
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
        "acquisition_type": {"$in": AcquisitionType.normal_types()},
        "created_at": {"$gte": start, "$lte": end},
        "bundles.asset": asset,
        "$and": [mongo_variant_hint(variant)],
    }
    enrollments = await Enrollment.find(query).to_list()
    return sum(
        (
            _received_quota(enrollment, asset=asset)
            for enrollment in enrollments
            if enrollment_matches_consumption(enrollment.variant, variant)
            # A refund's wallet pack is the user's own coins coming back, not
            # a purchase: it must not raise the credit limit.
            and not (enrollment.meta_data or {}).get("wallet_refund")
        ),
        Decimal(0),
    )


async def _has_unsettled_or_late_borrowing(
    *,
    tenant_id: str,
    asset: str,
    variant: str | None,
    user_id: str | None,
    workspace_id: str | None,
    start: datetime,
    end: datetime,
) -> bool:
    """Check whether overdue borrowing overlaps the period."""
    query: dict[str, object] = {
        **_scope_filter(
            tenant_id=tenant_id, user_id=user_id, workspace_id=workspace_id
        ),
        "acquisition_type": AcquisitionType.borrowed,
        "bundles.asset": asset,
        "$and": [
            mongo_variant_hint(variant),
            {
                "$or": [
                    {
                        "due_date": {"$lte": end},
                        "$or": [
                            {"paid_at": {"$in": [None, False]}},
                            {"paid_at": {"$gte": start}},
                        ],
                    },
                ]
            },
        ],
    }
    enrollments = await Enrollment.find(query).to_list()
    for enrollment in enrollments:
        if not enrollment_matches_consumption(enrollment.variant, variant):
            continue
        due_date = enrollment.due_date
        paid_at = enrollment.paid_at
        if due_date is None:
            continue
        due_date = _as_naive(due_date)
        is_paid = isinstance(paid_at, datetime)
        if is_paid:
            paid_at = _as_naive(paid_at)
            # Keep every period crossed by the overdue interval ineligible,
            # including periods before a later payment was finally recorded.
            if paid_at > due_date and due_date <= end and paid_at >= start:
                return True
        elif due_date <= end:
            return True
    return False


async def monthly_received_quota_totals(
    *,
    tenant_id: str,
    asset: str,
    variant: str | None,
    user_id: str | None,
    workspace_id: str | None,
    reference: datetime,
) -> tuple[Decimal, Decimal, Decimal, int]:
    """Return received quota for the last three closed months and history length.

    Gifts, promotions, trials, and purchased packages count in their asset units.
    Overdue borrowing invalidates every closed period crossed by its overdue
    interval, through the month in which late payment is recorded. Unexpired
    borrowing does not count as delinquency.
    The current partial month is excluded. ``history_months`` accelerates the
    initial average by dividing only by the number of completed months since
    the first received package, up to three.
    """
    reference = _as_naive(reference)
    first_query: dict[str, object] = {
        **_scope_filter(
            tenant_id=tenant_id, user_id=user_id, workspace_id=workspace_id
        ),
        "acquisition_type": {"$in": AcquisitionType.normal_types()},
        "bundles.asset": asset,
        "$and": [mongo_variant_hint(variant)],
    }
    first_enrollment = None
    async for enrollment in Enrollment.find(first_query).sort([("created_at", 1)]):
        if enrollment_matches_consumption(enrollment.variant, variant):
            first_enrollment = enrollment
            break
    if first_enrollment is None:
        return Decimal(0), Decimal(0), Decimal(0), 0

    latest_closed_month = reference.year * 12 + reference.month - 2
    first_month = _as_naive(first_enrollment.created_at)
    first_month_index = first_month.year * 12 + first_month.month - 1
    history_months = min(3, max(0, latest_closed_month - first_month_index + 1))

    totals: list[Decimal] = []
    for months_ago in (1, 2, 3):
        start, end = _month_bounds(reference, months_ago)
        total = await _sum_received_in_range(
            tenant_id=tenant_id,
            asset=asset,
            variant=variant,
            user_id=user_id,
            workspace_id=workspace_id,
            start=start,
            end=end,
        )
        if await _has_unsettled_or_late_borrowing(
            tenant_id=tenant_id,
            asset=asset,
            variant=variant,
            user_id=user_id,
            workspace_id=workspace_id,
            start=start,
            end=end,
        ):
            total = Decimal(0)
        totals.append(total)

    return totals[0], totals[1], totals[2], history_months
