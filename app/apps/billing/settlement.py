"""Postpaid debt settlement against borrowed enrollments."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle


def _variant_clause(variant: str | None) -> dict[str, object]:
    if variant is None:
        return {}
    return {"variant": variant}


def _settled_debt(enrollment: Enrollment) -> Decimal:
    meta = enrollment.meta_data or {}
    raw = meta.get("settled_debt", "0")
    return Decimal(str(raw))


async def enrollment_debt(
    enrollment: Enrollment,
    *,
    asset: str,
    leftover_bundles: list[Bundle] | None = None,
) -> Decimal:
    if leftover_bundles is None:
        leftover_bundles = await enrollment.get_leftover_bundles()
    initial = sum(
        bundle.quota for bundle in enrollment.bundles if bundle.asset == asset
    )
    current = sum(
        bundle.quota
        for bundle in leftover_bundles
        if bundle.asset == asset
    )
    return max(Decimal(0), initial - current - _settled_debt(enrollment))


async def settle_borrowed_debt(
    *,
    tenant_id: str,
    user_id: str,
    asset: str,
    amount: Decimal,
    workspace_id: str | None = None,
    variant: str | None = None,
) -> Decimal:
    """
    Apply ``amount`` to unpaid borrowed enrollments (FIFO by due_date).

    Supports partial settlement: unpaid debt is reduced by the payment capacity
    even when it does not cover the full borrowed enrollment.

    Returns the amount actually applied to debt.
    """
    if amount <= 0:
        return Decimal(0)

    scope: dict[str, object] = {"tenant_id": tenant_id, "is_deleted": False}
    if workspace_id:
        scope["workspace_id"] = workspace_id
    else:
        scope["user_id"] = user_id

    query: dict[str, object] = {
        **scope,
        "acquisition_type": AcquisitionType.borrowed,
        "paid_at": {"$in": [None, False]},
        "bundles.asset": asset,
        **_variant_clause(variant),
    }
    borrowed = await Enrollment.find(query).sort([("due_date", 1)]).to_list()

    remaining = amount
    settled = Decimal(0)
    now = datetime.now()

    leftovers = await Enrollment.get_leftover_bundles_map(borrowed)
    for enrollment in borrowed:
        if remaining <= 0:
            break
        debt = await enrollment_debt(
            enrollment, asset=asset, leftover_bundles=leftovers[enrollment.uid]
        )
        if debt <= 0:
            enrollment.paid_at = now
            await enrollment.save()
            continue

        applied = min(remaining, debt)
        meta = {**(enrollment.meta_data or {}), "settled_debt": str(_settled_debt(enrollment) + applied)}
        enrollment.meta_data = meta
        remaining -= applied
        settled += applied

        if applied >= debt:
            enrollment.paid_at = now
        await enrollment.save()

    return settled
