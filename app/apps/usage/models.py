import time
from datetime import datetime
from typing import ClassVar, Self

from beanie import Insert, Save, after_event
from fastapi_mongo_base.models import TenantUserEntity
from pydantic import Field
from pymongo import ASCENDING, DESCENDING, IndexModel

from apps.enrollment import leftover_cache
from apps.enrollment.schemas import Bundle

from .schemas import RefundRepairItemSchema, UsageSchema


class Usage(UsageSchema, TenantUserEntity):
    # A creation sequence (nanoseconds). MongoDB keeps datetimes to the
    # millisecond, so two usages created in the same millisecond tie on
    # ``created_at``; this breaks the tie in creation order. Usages are created
    # under the usage lock, so the order is the order the leftover was chained.
    # Older documents have none (they sort before any usage that has one).
    seq: int = Field(default_factory=time.time_ns)

    class Settings:
        indexes: ClassVar[list[IndexModel]] = [
            *TenantUserEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("idempotency_key", ASCENDING)],
                unique=True,
                partialFilterExpression={"idempotency_key": {"$type": "string"}},
            ),
            # Serves the latest-usage-per-enrollment lookup, tie-breaker
            # included: ``$match`` on the enrollment ids, ``$sort`` by
            # (created_at desc, seq desc). The former two-key index is a prefix
            # of this one and can be dropped after the deploy.
            IndexModel(
                [
                    ("consumptions.enrollment_id", ASCENDING),
                    ("created_at", DESCENDING),
                    ("seq", DESCENDING),
                ]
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
            .sort([("created_at", DESCENDING), ("seq", DESCENDING)])
            .to_list(1)  # Limit to the first result
        )
        # Return the first usage if it exists, otherwise return None
        return usages[0] if usages else None

    @classmethod
    async def get_latest_leftovers(
        cls, enrollment_ids: list[str]
    ) -> dict[str, tuple[datetime, list[Bundle]]]:
        """
        Latest usage leftover per enrollment in ONE query (replaces calling
        get_latest_usage per enrollment). Enrollments without usage are absent.
        """
        if not enrollment_ids:
            return {}
        pipeline = [
            {"$match": {"consumptions.enrollment_id": {"$in": enrollment_ids}}},
            {"$sort": {"created_at": DESCENDING, "seq": DESCENDING}},
            {"$unwind": "$consumptions"},
            {"$match": {"consumptions.enrollment_id": {"$in": enrollment_ids}}},
            {
                "$group": {
                    "_id": "$consumptions.enrollment_id",
                    "created_at": {"$first": "$created_at"},
                    "leftover_bundles": {"$first": "$consumptions.leftover_bundles"},
                }
            },
        ]
        rows = await cls.aggregate(pipeline).to_list()
        return {
            row["_id"]: (
                row["created_at"],
                [Bundle.model_validate(_plain(b)) for b in row["leftover_bundles"]],
            )
            for row in rows
        }

    # Must not be underscore-prefixed: Beanie/pydantic then never registers it.
    def leftover_cache_entries(self) -> dict:
        """What this usage publishes: ``{enrollment_id: (usage_ts, bundles)}``."""
        ts = leftover_cache.usage_ts(self.created_at)
        entries: dict = {}
        for consumption in self.consumptions:
            # First consumption wins, as in Enrollment.get_leftover_bundles.
            entries.setdefault(
                consumption.enrollment_id, (ts, consumption.leftover_bundles)
            )
        return entries

    @after_event(Insert, Save)
    async def write_through_leftover_cache(self) -> bool:
        """Publish this usage's leftovers as soon as it is persisted."""
        return await leftover_cache.set_many(self.leftover_cache_entries())


def _plain(bundle: dict) -> dict:
    """Raw aggregate rows hold BSON Decimal128; Bundle expects Decimal."""
    quota = bundle.get("quota")
    if hasattr(quota, "to_decimal"):
        quota = quota.to_decimal()
    return {**bundle, "quota": quota}


class RefundRepairItem(RefundRepairItemSchema, TenantUserEntity):
    class Settings:
        indexes: ClassVar[list[IndexModel]] = [
            *TenantUserEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("key", ASCENDING)],
                unique=True,
                name="refund_repair_item_key_unique",
            ),
        ]
