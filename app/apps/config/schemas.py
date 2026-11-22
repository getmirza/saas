from decimal import Decimal
from typing import Literal

from fastapi_mongo_base.schemas import TenantScopedEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BaseModel, Field, field_validator


class MeteredAssetConfig(BaseModel):
    """
    Rules of metered sessions for one asset (``apps.session``).

    They are tenant data, not code: for example ``dictation_seconds`` with
    ``max_sessions=2`` and ``min_cap_units=5``.
    """

    # Most sessions one user may run on the asset at the same time; a session
    # above it runs on its fallback. None: no limit.
    max_sessions: int | None = Field(default=None, ge=1)
    # A session whose fallback cannot pay is cut at the units available. Under
    # this many it is refused.
    min_cap_units: Decimal = Field(default=Decimal(0), ge=0)
    # Most session parts, and most other usages, one operation takes; a part
    # above it is charged on its own.
    max_session_parts: int = Field(default=4, ge=1)
    max_usage_parts: int = Field(default=2, ge=1)

    @field_validator("min_cap_units", mode="before")
    @classmethod
    def validate_decimal_values(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)


class Config(TenantScopedEntitySchema):
    wallet_id: str | None = None
    income_wallet_id: str | None = None

    billing_mode: Literal["prepaid", "postpaid"] = "postpaid"
    default_credit_limit: Decimal = Decimal("100")
    default_borrow_period: int = 30
    coin_unit_price_irr: Decimal = Decimal("1000")
    invoice_due_days: int = 10
    # Assets a postpaid user may go into debt for; every other asset is paid
    # from what the user has (a 402 otherwise). Tenant data: a tenant that
    # sells another asset on credit adds it here.
    borrowable_assets: list[str] = Field(default_factory=lambda: ["coin"])
    # Metered-session rules per asset; an asset without an entry has no
    # session limit and no minimum.
    metered_assets: dict[str, MeteredAssetConfig] = Field(default_factory=dict)

    @field_validator("default_credit_limit", "coin_unit_price_irr", mode="before")
    @classmethod
    def validate_decimal_values(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)
