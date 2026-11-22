from decimal import Decimal
from typing import Self

from fastapi_mongo_base.models import TenantScopedEntity

from .schemas import Config


class Configuration(Config, TenantScopedEntity):
    @classmethod
    def default_credit_limit_value(cls) -> Decimal:
        return Decimal("100")

    @classmethod
    async def get_config(cls, tenant_id: str) -> Self | None:
        return await cls.find_one({"tenant_id": tenant_id})

    @classmethod
    async def borrowable(cls, tenant_id: str) -> list[str]:
        """Assets the tenant lends (coins only when nothing is configured)."""
        config = await cls.get_config(tenant_id)
        if config is None:
            return ["coin"]
        return list(config.borrowable_assets)

    @classmethod
    async def is_postpaid(cls, tenant_id: str) -> bool:
        """True when the tenant bills postpaid (default when config is missing)."""
        config = await cls.get_config(tenant_id)
        if config is None:
            return True
        mode = getattr(config, "billing_mode", None) or "postpaid"
        return mode == "postpaid"
