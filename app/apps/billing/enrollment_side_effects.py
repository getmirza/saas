"""Side effects when enrollments are created (gift, purchase, promotion)."""

from __future__ import annotations

import logging
from decimal import Decimal

from apps.billing.invoice_services import mark_invoice_paid
from apps.billing.payment_history import record_payment
from apps.billing.settlement import invoice_debt_remaining, settle_borrowed_debt
from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle

logger = logging.getLogger(__name__)


def _primary_settlement(
    enrollment: Enrollment,
    *,
    asset_hint: str | None = None,
) -> tuple[str, Decimal]:
    asset = asset_hint or "coin"
    amount = Decimal(0)
    for bundle in enrollment.bundles:
        if asset_hint is None or bundle.asset == asset_hint:
            asset = bundle.asset
            amount += bundle.quota
    return asset, amount


async def apply_gift_side_effects(
    enrollment: Enrollment,
    *,
    tenant_id: str,
) -> None:
    """
    Prepaid: gifted bundle stays fully consumable.

    Postpaid: gift quota settles borrowed debt first (like purchase); any unused
    quota remains on an active gifted enrollment for later consumption.
    """
    if enrollment.acquisition_type != AcquisitionType.gifted:
        return

    asset, capacity = _primary_settlement(enrollment)
    if capacity <= 0:
        return

    if not await Configuration.is_postpaid(tenant_id):
        return

    settled = await settle_borrowed_debt(
        tenant_id=tenant_id,
        user_id=enrollment.user_id,
        workspace_id=enrollment.workspace_id,
        asset=asset,
        variant=enrollment.variant,
        amount=capacity,
    )
    remaining = capacity - settled
    meta = {
        **(enrollment.meta_data or {}),
        "settled_debt": str(settled),
        "settlement_capacity": str(capacity),
        "settlement_asset": asset,
        "gift_settlement": True,
    }
    enrollment.meta_data = meta

    if remaining > 0:
        enrollment.bundles = [Bundle(asset=asset, quota=remaining)]
        enrollment.status = "active"
    else:
        enrollment.bundles = [Bundle(asset=asset, quota=Decimal(0))]
        enrollment.status = "inactive"
        enrollment.meta_data = {**meta, "settlement_only": True}
    await enrollment.save()


async def apply_purchase_side_effects(
    enrollment: Enrollment,
    *,
    tenant_id: str,
) -> None:
    if enrollment.price <= 0:
        return
    if enrollment.acquisition_type not in {
        AcquisitionType.purchased,
        AcquisitionType.promotion,
    }:
        return

    postpaid = await Configuration.is_postpaid(tenant_id)
    asset, settle_capacity = _primary_settlement(enrollment)

    if postpaid:
        settled = await settle_borrowed_debt(
            tenant_id=tenant_id,
            user_id=enrollment.user_id,
            workspace_id=enrollment.workspace_id,
            asset=asset,
            variant=enrollment.variant,
            amount=settle_capacity,
            invoice_id=enrollment.invoice_id,
        )
        remaining = settle_capacity - settled
        meta = {
            **(enrollment.meta_data or {}),
            "settled_debt": str(settled),
            "settlement_capacity": str(settle_capacity),
            "settlement_asset": asset,
        }
        if remaining > 0:
            # Debt is paid first; what is left stays as a spendable balance.
            enrollment.bundles = [Bundle(asset=asset, quota=remaining)]
            enrollment.meta_data = meta
        else:
            enrollment.bundles = [Bundle(asset=asset, quota=Decimal(0))]
            enrollment.status = "inactive"
            enrollment.meta_data = {**meta, "settlement_only": True}
        await enrollment.save()
        await record_payment(
            tenant_id=tenant_id,
            user_id=enrollment.user_id,
            workspace_id=enrollment.workspace_id,
            asset=asset,
            variant=enrollment.variant,
            amount=enrollment.price,
            settled_debt=settled,
            enrollment_id=enrollment.uid,
            invoice_id=enrollment.invoice_id,
        )
        if enrollment.invoice_id:
            # An invoice is paid only when its debt is zero (read from the
            # database): a payment that settled less leaves it open.
            owed = await invoice_debt_remaining(
                tenant_id=tenant_id, invoice_id=enrollment.invoice_id
            )
            if owed > 0:
                logger.warning(
                    "invoice.paid_blocked invoice=%s tenant=%s coins_still_owed=%s",
                    enrollment.invoice_id,
                    tenant_id,
                    owed,
                )
            else:
                await mark_invoice_paid(
                    invoice_id=enrollment.invoice_id,
                    enrollment_id=enrollment.uid,
                    purchase_id=enrollment.purchase_id,
                )
    else:
        await record_payment(
            tenant_id=tenant_id,
            user_id=enrollment.user_id,
            workspace_id=enrollment.workspace_id,
            asset=asset,
            variant=enrollment.variant,
            amount=enrollment.price,
            enrollment_id=enrollment.uid,
            invoice_id=enrollment.invoice_id,
        )
        if enrollment.invoice_id:
            await mark_invoice_paid(
                invoice_id=enrollment.invoice_id,
                enrollment_id=enrollment.uid,
                purchase_id=getattr(enrollment, "purchase_id", None),
            )


async def apply_enrollment_side_effects(
    enrollment: Enrollment,
    *,
    tenant_id: str,
) -> None:
    if enrollment.acquisition_type == AcquisitionType.gifted:
        await apply_gift_side_effects(enrollment, tenant_id=tenant_id)
    else:
        await apply_purchase_side_effects(enrollment, tenant_id=tenant_id)
