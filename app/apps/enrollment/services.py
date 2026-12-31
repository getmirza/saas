from datetime import datetime, timedelta
from decimal import Decimal

from apps.config.models import Configuration
from apps.enrollment.balance_row import BalanceRow
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.enrollment.variant_matching import (
    enrollment_matches_consumption,
    variant_specificity,
)


async def get_active_enrollments(
    tenant_id: str,
    asset: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    variant: str | None = None,
    enrollment_id: str | None = None,
) -> list[BalanceRow]:
    base_query = Enrollment.get_active_enrollments_base_query(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        asset=asset,
        variant=variant,
        enrollment_id=enrollment_id,
    )

    active_enrollments = await Enrollment.balance_rows(base_query)

    if variant is None or variant == "":
        active_enrollments = [
            e for e in active_enrollments if e.variant is None or e.variant == ""
        ]
    else:
        active_enrollments = [
            e
            for e in active_enrollments
            if enrollment_matches_consumption(e.variant, variant)
        ]

    def _sort_key(enrollment: BalanceRow) -> tuple[int, int, datetime]:
        expiry = enrollment.expire_at or datetime(9999, 12, 31)
        tier, tie = variant_specificity(enrollment.variant)
        return tier, tie, expiry

    # Equal keys (two wildcards of one length): the variant decides, Z to A.
    active_enrollments.sort(key=lambda e: e.variant or "", reverse=True)
    active_enrollments.sort(key=_sort_key)

    return active_enrollments


async def borrow_enrollment(
    tenant_id: str,
    user_id: str,
    asset: str,
    amount: Decimal,
    variant: str | None = None,
    workspace_id: str | None = None,
) -> Enrollment:
    now = datetime.now() - timedelta(minutes=1)
    config = (await Configuration.get_config(tenant_id)) or Configuration(
        tenant_id=tenant_id
    )
    borrowed_enrollment = Enrollment(
        user_id=user_id,
        workspace_id=workspace_id,
        tenant_id=tenant_id,
        acquisition_type=AcquisitionType.borrowed,
        status="active",
        start_at=now,
        expire_at=now + timedelta(minutes=30),
        bundles=[Bundle(asset=asset, quota=amount)],
        variant=variant,
        due_date=now
        + timedelta(days=config.default_borrow_period)
        + timedelta(minutes=30),
        paid_at=False,
    )
    await borrowed_enrollment.save()
    return borrowed_enrollment
