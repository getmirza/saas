from decimal import Decimal
from typing import Self

from fastapi_mongo_base.schemas import TenantUserEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BaseModel, Field, field_validator, model_validator

from apps.enrollment.schemas import Bundle


class UsageConsumption(BaseModel):
    enrollment_id: str
    amount: Decimal
    leftover_bundles: list[Bundle] = []

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)


class UsageCreateSchema(BaseModel):
    user_id: str | None = None
    workspace_id: str | None = None
    enrollment_id: str | None = None
    asset: str
    amount: Decimal = Decimal(1)
    variant: str | None = None
    meta_data: dict | None = None
    idempotency_key: str | None = None
    # A usage that is a part of an operation (``apps.session.operations``):
    # with ``units`` (how much of the operation it measures, for example the
    # seconds of a file) it pays only the units no confirmed draw and no
    # earlier fallback charge of the operation covers. ``units_amount`` is
    # the part of ``amount`` that is for those units (default: all of it);
    # the rest, for example a translation, is charged in full.
    # ``operation_asset`` is the asset the operation's sessions meter (for
    # example ``dictation_seconds``; the usage itself is in ``asset``). A part
    # of an operation needs its own ``idempotency_key``: its place in the
    # operation is kept under it, so a retry is the same part. Only a service
    # may name an operation.
    operation_key: str | None = Field(default=None, min_length=1, max_length=200)
    operation_asset: str | None = Field(default=None, min_length=1, max_length=200)
    units: Decimal | None = Field(default=None, gt=0)
    units_amount: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_operation_part(self) -> Self:
        fields = (self.operation_key, self.operation_asset, self.units)
        if not any(fields) and self.units_amount is None:
            return self
        if not all(fields) or not self.idempotency_key:
            raise ValueError(
                "operation_key, operation_asset, units and idempotency_key "
                "must be given together"
            )
        return self

    @model_validator(mode="after")
    def validate_enrollment_id(self) -> Self:
        if not self.user_id and not self.enrollment_id:
            raise ValueError("Either user_id or enrollment_id must be provided")
        return self

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("Amount must be greater than 0")
        return value


class UsageSchema(TenantUserEntitySchema):
    # enrollment_id: str
    # asset: str
    # amount: Decimal

    consumptions: list[UsageConsumption]
    asset: str
    amount: Decimal
    variant: str | None = None
    workspace_id: str | None = None
    idempotency_key: str | None = None
    # Who sent this usage: "user", "api_key" or "agent", and that caller's own
    # id (the key's or agent's id, not the user it acts for). Empty on usages
    # recorded before this was tracked.
    actor_type: str | None = None
    actor_id: str | None = None

    # @classmethod
    # def search_field_set(cls) -> list[str]:
    #     return list(set(super().search_field_set() + ["asset", "variant"]))

    @classmethod
    def search_exclude_set(cls) -> list[str]:
        return list({*super().search_field_set(), "consumptions"})

    @field_validator("consumptions")
    @classmethod
    def validate_consumptions(cls, value: str) -> str:
        if not value:
            raise ValueError("enrollments_id must not be empty")
        return value

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)


class UsageCancelResponse(UsageSchema):
    """
    The success body of ``POST /usages/{uid}/cancel``: the reversal (every
    existing field) plus the refund contract, version 1 (additive, versioned).

    Null on a reversal saved before the contract existed: a consumer must then
    treat the refund as not confirmed. ``replay_of`` is set only when
    ``outcome`` is ``replay``.
    """

    refund_contract: int | None = None
    returned_coins: str | None = None
    manual_credit_coins: str | None = None
    unusable_coins: str | None = None
    usable: bool | None = None
    outcome: str | None = None
    replay_of: str | None = None
