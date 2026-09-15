from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from fastapi_mongo_base.schemas import TenantUserEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BaseModel, Field, field_validator


class InvoiceStatus(StrEnum):
    pending = "pending"
    paid = "paid"
    void = "void"


class InvoiceCreateSchema(BaseModel):
    user_id: str
    workspace_id: str | None = None
    asset: str = "coin"
    period_jalali: str = Field(
        description="Current Jalali YYYY/MM snapshot of debt outstanding at month start"
    )
    coin_amount: Decimal
    irr_amount: Decimal
    status: InvoiceStatus = InvoiceStatus.pending
    due_date: datetime
    paid_at: datetime | None = None
    enrollment_id: str | None = None
    purchase_id: str | None = None

    @field_validator("coin_amount", "irr_amount", mode="before")
    @classmethod
    def validate_amounts(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)


class InvoiceSchema(InvoiceCreateSchema, TenantUserEntitySchema):
    pass


class InvoiceResponseSchema(InvoiceSchema):
    pass


class InvoiceIssueResponse(BaseModel):
    issued: int
    skipped: int
    period_jalali: str
