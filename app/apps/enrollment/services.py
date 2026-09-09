from datetime import datetime, timedelta
from decimal import Decimal

from pymongo import ASCENDING, DESCENDING

from apps.config.models import Configuration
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
) -> list[Enrollment]:
    base_query = Enrollment.get_active_enrollments_base_query(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        asset=asset,
        variant=variant,
        enrollment_id=enrollment_id,
    )

    pipeline = [
        {"$match": base_query},
        {
            "$addFields": {
                "expiry_sort": {"$ifNull": ["$expire_at", datetime(9999, 12, 31)]}
            }
        },
        {"$sort": {"variant": DESCENDING, "expiry_sort": ASCENDING}},
        # {
        #     "$addFields": {
        #         "expire_at_null": {
        #             "$cond": {
        #                 "if": {"$eq": ["$expire_at", None]},
        #                 "then": 1,
        #                 "else": 0,
        #             }
        #         }
        #     }
        # },
        # {
        #     "$sort": {
        #         "variant": DESCENDING,  # Sort by variant
        #         # Sort nulls last (1 for null, 0 for non-null)
        #         "expire_at_null": ASCENDING,
        #         "expire_at": ASCENDING,  # Sort by expire_at for non-null values
        #     }
        # },
    ]

    import logging

    logging.info(pipeline)

    # pipeline_result: list[dict] = await Enrollment.aggregate(pipeline).to_list()
    active_enrollments = [
        Enrollment(**record) async for record in Enrollment.aggregate(pipeline)
    ]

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

    def _sort_key(enrollment: Enrollment) -> tuple[int, int, datetime]:
        expiry = enrollment.expire_at or datetime(9999, 12, 31)
        tier, tie = variant_specificity(enrollment.variant)
        return tier, tie, expiry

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
