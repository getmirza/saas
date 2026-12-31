from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Literal

from apps.billing.credit_limit import resolve_credit_limit
from apps.billing.settlement import enrollment_debt
from apps.config.models import Configuration
from apps.enrollment.balance_row import BalanceRow
from apps.enrollment.billing_scope import scope_query
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, QuotasResponseSchema
from apps.enrollment.variant_matching import (
    enrollment_matches_consumption,
    mongo_variant_hint,
)


def _filter_enrollments_by_variant[T: (Enrollment, BalanceRow)](
    enrollments: Sequence[T],
    variant: str | None,
) -> list[T]:
    if variant is None or variant == "":
        return [
            e
            for e in enrollments
            if e.variant is None or e.variant == ""
        ]
    return [
        e for e in enrollments if enrollment_matches_consumption(e.variant, variant)
    ]


async def prepaid_leftover(
    *,
    tenant_id: str,
    asset: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    variant: str | None = None,
    fresh: bool = True,
) -> Decimal:
    """
    Consumable balance from purchased/gifted/etc.

    ``fresh`` (the default) reads MongoDB: a spend decides from it. Display
    passes ``fresh=False`` to use the cache.

    Supports volume-only (no expire_at), duration-only (expire_at), or both —
    all via active enrollment window + bundle leftover.
    """
    now = datetime.now()
    scope: dict[str, object] = {
        "tenant_id": tenant_id,
        "is_deleted": False,
        **scope_query(user_id, workspace_id),
    }

    expire_clause = {"$or": [{"expire_at": {"$gt": now}}, {"expire_at": None}]}
    query: dict[str, object] = {
        **scope,
        "status": "active",
        "start_at": {"$lte": now},
        "acquisition_type": {"$in": list(AcquisitionType.normal_types())},
        "bundles.asset": asset,
        "$and": [expire_clause, mongo_variant_hint(variant)],
    }

    enrollments = _filter_enrollments_by_variant(
        await Enrollment.balance_rows(query),
        variant,
    )
    enrollments = [
        e
        for e in enrollments
        if not (e.meta_data and e.meta_data.get("settlement_only"))
    ]
    leftovers = await Enrollment.get_leftover_bundles_map(enrollments, fresh=fresh)
    return sum(
        (
            bundle.quota
            for enrollment in enrollments
            for bundle in leftovers[enrollment.uid]
            if bundle.asset == asset
        ),
        Decimal(0),
    )


async def outstanding_debt(
    *,
    tenant_id: str,
    asset: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    variant: str | None = None,
    fresh: bool = True,
) -> Decimal:
    """Unsettled consumption on borrowed enrollments (``fresh``: from MongoDB)."""
    query = _unpaid_debt_query(tenant_id, asset, user_id, workspace_id, variant)
    rows = _filter_enrollments_by_variant(
        await Enrollment.balance_rows(query), variant
    )
    debts = await _debts(rows, asset, fresh=fresh)
    return sum((debt for _, debt in debts), Decimal(0))


def _unpaid_debt_query(
    tenant_id: str,
    asset: str,
    user_id: str | None,
    workspace_id: str | None,
    variant: str | None,
) -> dict[str, object]:
    return {
        "tenant_id": tenant_id,
        "is_deleted": False,
        **scope_query(user_id, workspace_id),
        "acquisition_type": AcquisitionType.borrowed,
        "paid_at": {"$in": [None, False]},
        "bundles.asset": asset,
        "$and": [mongo_variant_hint(variant)],
    }


async def _debts[T: (Enrollment, BalanceRow)](
    rows: Sequence[T], asset: str, *, fresh: bool
) -> list[tuple[T, Decimal]]:
    leftovers = await Enrollment.get_leftover_bundles_map(rows, fresh=fresh)
    return [
        (
            row,
            await enrollment_debt(
                row, asset=asset, leftover_bundles=leftovers[row.uid]
            ),
        )
        for row in rows
    ]


async def debt_by_enrollment(
    *,
    tenant_id: str,
    asset: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    variant: str | None = None,
    fresh: bool = True,
) -> list[tuple[Enrollment, Decimal]]:
    """
    Each unpaid borrowed enrollment in scope with its unsettled debt.

    ``fresh`` (the default) reads the database: a credit decision or an invoice
    run writes from it. Display passes ``fresh=False``.
    """
    query = _unpaid_debt_query(tenant_id, asset, user_id, workspace_id, variant)
    enrollments = _filter_enrollments_by_variant(
        await Enrollment.find(query).to_list(), variant
    )
    return await _debts(enrollments, asset, fresh=fresh)


async def _overdue_debt_exists(
    tenant_id: str,
    user_id: str | None,
    workspace_id: str | None,
    *,
    fresh: bool = True,
) -> bool:
    overdue = [
        enrollment
        for enrollment in await Enrollment.overdue_enrollments(
            tenant_id, user_id, workspace_id=workspace_id
        )
        if not enrollment.is_deleted
    ]
    leftovers = await Enrollment.get_leftover_bundles_map(overdue, fresh=fresh)
    for enrollment in overdue:
        for asset in {bundle.asset for bundle in enrollment.bundles}:
            owed = await enrollment_debt(
                enrollment, asset=asset, leftover_bundles=leftovers[enrollment.uid]
            )
            if owed > 0:
                return True
    return False


async def build_billing_snapshot(
    *,
    tenant_id: str,
    asset: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    variant: str | None = None,
    cached: bool = False,
) -> QuotasResponseSchema:
    """
    The balance, debt and credit headroom of one asset.

    By default every number is read from MongoDB, because a spend authorizes
    against it (credit limit, overdue check, balance) while holding the lock.
    ``cached=True`` is for display only and may use Redis.
    """
    fresh = not cached
    variant = variant or None
    postpaid = await Configuration.is_postpaid(tenant_id)
    billing_mode: Literal["prepaid", "postpaid"] = (
        "postpaid" if postpaid else "prepaid"
    )

    debt = Decimal(0)
    if postpaid:
        debt = await outstanding_debt(
            tenant_id=tenant_id,
            asset=asset,
            user_id=user_id,
            workspace_id=workspace_id,
            variant=variant,
            fresh=fresh,
        )
        debt = max(Decimal(0), debt)

    # Block usage only when a past-due borrow itself still owes something and
    # debt remains unsettled. A refunded credit entry owes 0 but stays unpaid
    # until a payment marks it; past its due date it must not block.
    has_overdue = debt > 0 and await _overdue_debt_exists(
        tenant_id, user_id, workspace_id, fresh=fresh
    )

    leftover = max(
        Decimal(0),
        await prepaid_leftover(
            tenant_id=tenant_id,
            asset=asset,
            user_id=user_id,
            workspace_id=workspace_id,
            variant=variant,
            fresh=fresh,
        ),
    )

    if postpaid:
        # Only the assets the tenant lends (coins by default) have credit
        # headroom; every other asset is paid from what the user has.
        credit_limit = (
            max(
                Decimal(0),
                await resolve_credit_limit(
                    tenant_id,
                    asset=asset,
                    user_id=user_id,
                    workspace_id=workspace_id,
                    variant=variant,
                ),
            )
            if asset in await Configuration.borrowable(tenant_id)
            else Decimal(0)
        )
        remaining_headroom = max(Decimal(0), credit_limit - debt)
        # create_usage refuses every usage while debt is overdue, so nothing
        # is available: a caller's pre-check must refuse the job up front.
        available = Decimal(0) if has_overdue else leftover + remaining_headroom
        consumed_unpaid = debt
    else:
        credit_limit = Decimal(0)
        remaining_headroom = Decimal(0)
        available = Decimal(0) if has_overdue else leftover
        consumed_unpaid = Decimal(0)

    return QuotasResponseSchema(
        asset=asset,
        variant=variant,
        billing_mode=billing_mode,
        leftover=leftover,
        credit_limit=credit_limit,
        outstanding_debt=debt,
        consumed_unpaid=consumed_unpaid,
        remaining_headroom=remaining_headroom,
        available=max(Decimal(0), available),
        quota=max(Decimal(0), available),
        overdue=has_overdue,
        _quota=leftover,
    )
