from typing import ClassVar, Self

from fastapi_mongo_base.models import TenantUserEntity
from pymongo import ASCENDING, DESCENDING, IndexModel

from .schemas import UsageSchema


class Usage(UsageSchema, TenantUserEntity):
    class Settings:
        indexes: ClassVar[list[IndexModel]] = [
            *TenantUserEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("idempotency_key", ASCENDING)],
                unique=True,
                partialFilterExpression={"idempotency_key": {"$type": "string"}},
            ),
            IndexModel(
                [
                    ("tenant_id", ASCENDING),
                    ("actor_type", ASCENDING),
                    ("actor_id", ASCENDING),
                    ("created_at", DESCENDING),
                ]
            ),
        ]

    @classmethod
    async def get_latest_usage(cls, enrollment_id: str) -> Self:
        # Fetch the latest usage for the given enrollment_id,
        # sorted by the creation time in descending order
        usages = (
            await cls.find({"consumptions.enrollment_id": enrollment_id})
            .sort([("created_at", DESCENDING)])
            .to_list(1)  # Limit to the first result
        )
        # Return the first usage if it exists, otherwise return None
        return usages[0] if usages else None
