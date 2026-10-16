from decimal import Decimal

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.constants import StaticData


@pytest.mark.asyncio
async def test_transcribe_uses_one_time_trial_before_postpaid_credit(
    constants: StaticData,
) -> None:
    user_id = "trial-user-1"
    config = Configuration(
        tenant_id=constants.tenant_id_1,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
    )
    await config.save()

    try:
        usage = await create_usage(
            tenant_id=constants.tenant_id_1,
            user_id=user_id,
            asset="coin",
            amount=Decimal("24"),
            meta_data={
                "service": "transcribe",
                "audio_duration_seconds": 15 * 60,
            },
            borrow=True,
            idempotency_key="trial-usage-1",
        )
        await usage.save()

        trial = await Enrollment.find_one({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
            "acquisition_type": "trial",
        })

        assert trial is not None
        assert sum(item.amount for item in usage.consumptions) == Decimal("24")
        assert any(
            item.enrollment_id == trial.uid and item.amount == Decimal("20")
            for item in usage.consumptions
        )
        assert sum(
            bundle.quota
            for bundle in next(
                item.leftover_bundles
                for item in usage.consumptions
                if item.enrollment_id == trial.uid
            )
        ) == Decimal("0")
        assert any(item.amount == Decimal("4") for item in usage.consumptions)

        second_usage = await create_usage(
            tenant_id=constants.tenant_id_1,
            user_id=user_id,
            asset="coin",
            amount=Decimal("1"),
            meta_data={
                "service": "transcribe",
                "audio_duration_seconds": 60,
            },
            borrow=True,
            idempotency_key="trial-usage-3",
        )
        await second_usage.save()
        assert all(
            item.enrollment_id != trial.uid for item in second_usage.consumptions
        )

        with pytest.raises(BaseHTTPException) as error:
            await create_usage(
                tenant_id=constants.tenant_id_1,
                user_id=user_id,
                asset="image",
                amount=Decimal("1"),
                meta_data={"service": "image"},
                borrow=False,
                idempotency_key="trial-usage-2",
            )
        assert error.value.error_code == "insufficient_enrollment"
    finally:
        for row in await Usage.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()
        for row in await Enrollment.find({
            "tenant_id": constants.tenant_id_1,
            "user_id": user_id,
        }).to_list():
            await row.delete()
        await config.delete()
