from typing import ClassVar

from fastapi_mongo_base.models import TenantUserEntity
from pymongo import ASCENDING, IndexModel

from .schemas import MeteredSessionSchema


class MeteredSession(MeteredSessionSchema, TenantUserEntity):
    class Settings:
        """Indexes for the reconciler and for reservations of a user's sessions."""

        indexes: ClassVar[list[IndexModel]] = [
            *TenantUserEntity.Settings.indexes,
            IndexModel([("status", ASCENDING), ("due_at", ASCENDING)]),
            IndexModel([("status", ASCENDING), ("lease_until", ASCENDING)]),
            IndexModel([
                ("tenant_id", ASCENDING),
                ("user_id", ASCENDING),
                ("asset", ASCENDING),
                ("status", ASCENDING),
            ]),
        ]
