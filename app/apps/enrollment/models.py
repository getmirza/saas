from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import ClassVar, Self

from beanie.odm.queries.find import FindMany
from fastapi_mongo_base.models import TenantUserEntity
from pymongo import ASCENDING, IndexModel

from . import leftover_cache
from .balance_row import BalanceRow
from .billing_scope import scope_query
from .schemas import AcquisitionType, Bundle, EnrollmentSchema

IDEMPOTENCY_INDEX_NAME = "tenant_idempotency_key_unique"


class Enrollment(EnrollmentSchema, TenantUserEntity):
    class Settings:
        """Adds the unique index that makes keyed enrollment creation idempotent."""

        indexes: ClassVar[list[IndexModel]] = [
            *TenantUserEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("idempotency_key", ASCENDING)],
                name=IDEMPOTENCY_INDEX_NAME,
                unique=True,
                # Only keyed enrollments: existing and unkeyed ones store null.
                partialFilterExpression={"idempotency_key": {"$type": "string"}},
            ),
        ]

    @classmethod
    async def get_by_idempotency_key(cls, tenant_id: str, key: str) -> Self | None:
        return await cls.find_one({"tenant_id": tenant_id, "idempotency_key": key})

    @classmethod
    def get_query(
        cls,
        user_id: str | None = None,
        tenant_id: str | None = None,
        is_deleted: bool = False,
        uid: str | None = None,
        asset: str | None = None,
        variant: str | None = None,
        is_valid: bool = True,
        **kwargs: object,
    ) -> FindMany:
        if is_valid and not uid:
            return cls.find(
                cls.get_active_enrollments_base_query(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    asset=asset,
                    variant=variant,
                    is_deleted=is_deleted,
                    **kwargs,
                )
            )

        query = super().get_query(
            user_id=user_id,
            tenant_id=tenant_id,
            is_deleted=is_deleted,
            uid=uid,
            **kwargs,
        )
        if asset:
            query.find({"bundles.asset": asset})

        return query

    @classmethod
    async def balance_rows(cls, query: dict) -> list[BalanceRow]:
        """The enrollments of ``query`` as light read-only rows (see balance_row)."""
        cursor = cls.get_pymongo_collection().find(query, BalanceRow.projection())
        return [BalanceRow.from_document(row) for row in await cursor.to_list(None)]

    async def get_leftover_bundles(self, *, fresh: bool = False) -> list[Bundle]:
        return (await self.get_leftover_bundles_map([self], fresh=fresh))[self.uid]

    @classmethod
    async def get_leftover_bundles_map(
        cls, enrollments: Sequence[Self | BalanceRow], *, fresh: bool = False
    ) -> dict[str, list[Bundle]]:
        """
        Leftover bundles for many enrollments without per-enrollment queries.

        ``fresh=True`` reads MongoDB only (one aggregation) and neither reads
        nor writes Redis. Anything that WRITES a balance (a spend, a payment, an
        invoice run) must use it: the cache is for display and pre-checks, and
        a stale entry (a refill from before a reversal, a failed publish) must
        never shape a saved leftover.

        Redis first (one round trip); misses are resolved with ONE aggregation
        over usages and written back. Enrollments with no usage use their own
        bundles. Each call returns fresh Bundle objects safe to mutate.
        """
        from apps.usage.models import Usage

        ids = [e.uid for e in enrollments]
        if fresh:
            latest = await Usage.get_latest_leftovers(ids)
            return {
                e.uid: latest[e.uid][1] if e.uid in latest else e.bundles
                for e in enrollments
            }
        cached = await leftover_cache.get_many(ids)
        misses = [uid for uid in ids if uid not in cached]
        if misses:
            latest = await Usage.get_latest_leftovers(misses)
            await leftover_cache.set_many({
                uid: (
                    (leftover_cache.usage_ts(latest[uid][0]), latest[uid][1])
                    if uid in latest
                    else (0, None)
                )
                for uid in misses
            })
            cached |= {uid: latest[uid][1] if uid in latest else None for uid in misses}
        return {
            e.uid: e.bundles if cached[e.uid] is None else cached[e.uid]
            for e in enrollments
        }

    @classmethod
    def get_active_enrollments_base_query(
        cls,
        tenant_id: str,
        user_id: str | None = None,
        workspace_id: str | None = None,
        asset: str | None = None,
        variant: str | None = None,
        enrollment_id: str | None = None,
        is_deleted: bool = False,
        **kwargs: object,
    ) -> dict:
        now = datetime.now()

        base_query = {
            "tenant_id": tenant_id,
            "is_deleted": is_deleted,
            "start_at": {"$lte": now},
            "status": "active",
            "$and": [
                {
                    "$or": [
                        {"acquisition_type": {"$in": AcquisitionType.normal_types()}},
                        {
                            "acquisition_type": "borrowed",
                            "due_date": {"$gt": now},
                            "paid_at": {"$ne": None},
                        },
                    ]
                },
                {
                    "$or": [
                        {"expire_at": {"$gt": now}},
                        {"expire_at": None},
                    ]
                },
            ],
        }
        if enrollment_id:
            base_query["uid"] = enrollment_id

        if workspace_id:
            # A workspace enrollment is a shared pool -- match by workspace,
            # not by which member happens to be asking.
            base_query["workspace_id"] = workspace_id
        elif user_id:
            base_query["user_id"] = user_id

        if asset:
            base_query["bundles.asset"] = asset

        return base_query

    @classmethod
    async def overdue_enrollments(
        cls,
        tenant_id: str,
        user_id: str | None = None,
        workspace_id: str | None = None,
    ) -> list[BalanceRow]:
        now = datetime.now()
        query = {
            "tenant_id": tenant_id,
            "acquisition_type": "borrowed",
            # "status": "active",
            "due_date": {"$lt": now},
            # unpaid: None or False sentinel (see EnrollmentSchema.validate_due_date)
            "paid_at": {"$in": [None, False]},
        }
        query.update(scope_query(user_id, workspace_id))
        return await cls.balance_rows(query)

    @classmethod
    async def quotas(
        cls,
        tenant_id: str,
        asset: str,
        user_id: str | None = None,
        workspace_id: str | None = None,
        variant: str | None = None,
    ) -> Decimal:
        """
        Retrieve the total quotas of an asset for a user or a workspace
        """
        base_query = cls.get_active_enrollments_base_query(
            tenant_id=tenant_id,
            user_id=user_id,
            workspace_id=workspace_id,
            asset=asset,
            variant=variant,
        )

        # enrollments = [
        #     Enrollment(**record) async for record in Enrollment.aggregate(pipeline)
        # ]

        enrollments = await cls.find(base_query).to_list()
        leftovers = await cls.get_leftover_bundles_map(enrollments)
        return sum(
            bundle.quota
            for enrollment in enrollments
            for bundle in leftovers[enrollment.uid]
            if bundle.asset == asset
        )
