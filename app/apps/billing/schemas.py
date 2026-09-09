from datetime import datetime
from decimal import Decimal

from fastapi_mongo_base.schemas import TenantUserEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import field_validator


class PaymentRecordSchema(TenantUserEntitySchema):
    user_id: str
    workspace_id: str | None = None
    asset: str
    variant: str | None = None
    amount: Decimal
    settled_debt: Decimal = Decimal(0)
    enrollment_id: str | None = None
    invoice_id: str | None = None
    paid_at: datetime

    @field_validator("amount", "settled_debt", mode="before")
    @classmethod
    def validate_amounts(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)
