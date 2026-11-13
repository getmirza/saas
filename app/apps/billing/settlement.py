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
        leftover_bundles = await enrollment.get_leftover_bundles(fresh=True)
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
    invoice_id: str | None = None,
) -> Decimal:
    """
    Apply ``amount`` to unpaid borrowed enrollments (FIFO by due_date).

    A payment for an invoice pays that invoice's own debt first, so the
    invoice marked paid really has no debt left; the rest goes oldest first.

    Supports partial settlement: unpaid debt is reduced by the payment capacity
    even when it does not cover the full borrowed enrollment.

    Runs under the usage lock of the scope: a usage whose borrowed debt is
    saved but whose usage is not yet saved reads as debt 0, and must not be
    marked paid in between.

    Returns the amount actually applied to debt.
    """
    if amount <= 0:
        return Decimal(0)

    from apps.usage import usage_lock  # usage imports billing; avoid a cycle

    keys = {f"{tenant_id}:user:{user_id}"}
    if workspace_id:
        keys.add(f"{tenant_id}:workspace:{workspace_id}")
    async with usage_lock.hold(keys):
        return await _settle(
            tenant_id=tenant_id,
            user_id=user_id,
            asset=asset,
            amount=amount,
            workspace_id=workspace_id,
            variant=variant,
            invoice_id=invoice_id,
        )


async def _settle(
    *,
    tenant_id: str,
    user_id: str,
    asset: str,
    amount: Decimal,
    workspace_id: str | None,
    variant: str | None,
    invoice_id: str | None,
) -> Decimal:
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
    if invoice_id:
        # Stable sort: this invoice's debt first, each group still oldest first.
        borrowed.sort(key=lambda enrollment: enrollment.invoice_id != invoice_id)

    remaining = amount
    settled = Decimal(0)
    now = datetime.now()

    leftovers = await Enrollment.get_leftover_bundles_map(borrowed, fresh=True)
    for enrollment in borrowed:
        if remaining <= 0:
            break
        debt = await enrollment_debt(
            enrollment, asset=asset, leftover_bundles=leftovers[enrollment.uid]
        )
        # Only the settlement fields are written, so a concurrent invoice run's
        # invoice_id and due_date are never overwritten with stale values.
        if debt <= 0:
            await enrollment.set({"paid_at": now})
            continue

        applied = min(remaining, debt)
        meta = {
            **(enrollment.meta_data or {}),
            "settled_debt": str(_settled_debt(enrollment) + applied),
        }
        remaining -= applied
        settled += applied

        changes: dict[str, object] = {"meta_data": meta}
        if applied >= debt:
            changes["paid_at"] = now
        await enrollment.set(changes)

    return settled
