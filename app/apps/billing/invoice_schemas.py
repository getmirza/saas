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
    # Coins of refund credit notes taken off this invoice, and whether the
    # application (notes consumed, debt settled) is complete.
    credit_coins: Decimal = Decimal(0)
    credit_applied: bool = True

    @field_validator("coin_amount", "irr_amount", "credit_coins", mode="before")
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


class CreditNoteStatus(StrEnum):
    open = "open"
    applied = "applied"


class CreditNoteApplication(BaseModel):
    invoice_id: str
    coins: Decimal

    @field_validator("coins", mode="before")
    @classmethod
    def validate_coins(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)


class CreditNoteSchema(TenantUserEntitySchema):
    """
    A refund of a charge that is already on an issued invoice (saas PR #11).

    The issued invoice and the debt are not changed. The note lowers the next
    invoice of the same scope, never below 0; what does not fit stays in
    ``remaining`` for the one after.
    """

    user_id: str
    workspace_id: str | None = None
    asset: str = "coin"
    invoice_id: str = Field(description="The issued invoice that holds the charge")
    coin_amount: Decimal
    remaining: Decimal
    status: CreditNoteStatus = CreditNoteStatus.open
    applications: list[CreditNoteApplication] = Field(default_factory=list)
    # Unique per tenant: ``credit-note:cancel:<usage>:<entry>`` or the repair key.
    idempotency_key: str
    meta_data: dict | None = None

    @field_validator("coin_amount", "remaining", mode="before")
    @classmethod
    def validate_note_amounts(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)
