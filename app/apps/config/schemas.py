from decimal import Decimal
from typing import Literal

from fastapi_mongo_base.schemas import TenantScopedEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import field_validator


class Config(TenantScopedEntitySchema):
    wallet_id: str | None = None
    income_wallet_id: str | None = None

    billing_mode: Literal["prepaid", "postpaid"] = "postpaid"
    default_credit_limit: Decimal = Decimal("100")
    default_borrow_period: int = 30

    @field_validator("default_credit_limit", mode="before")
    @classmethod
    def validate_default_credit_limit(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)
