"""Schemas of metered sessions: usage that runs over time (see ``services``)."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi_mongo_base.schemas import TenantUserEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BaseModel, Field, field_validator

Billing = Literal["subscription", "fallback", "refused"]
Status = Literal["open", "settling", "finished", "failed", "refused"]


class Fallback(BaseModel):
    """
    What pays the units the asset does not cover.

    ``unit_price`` is the caller's price of one unit in ``asset`` (the price
    list lives with the caller). The fallback "can pay" when the user can
    spend ``unit_price * precheck_units`` of it at the start.
    """

    asset: str = "coin"
    # A free fallback would let its units count as paid: not accepted.
    unit_price: Decimal = Field(gt=0)
    precheck_units: Decimal = Field(default=Decimal(1), ge=0)

    @field_validator("unit_price", "precheck_units", mode="before")
    @classmethod
    def validate_decimal_values(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)


class SessionCreateSchema(BaseModel):
    """Open a session for ``asset`` (for example ``dictation_seconds``)."""

    user_id: str | None = None
    workspace_id: str | None = None
    asset: str
    variant: str | None = None
    # Every request of one user operation (its live links, its file) names the
    # same key: the operation is charged once, at its largest part.
    operation_key: str | None = Field(default=None, min_length=1, max_length=200)
    fallback: Fallback | None = None
    meta_data: dict | None = None


class SessionOpenedSchema(BaseModel):
    """How the session is paid; ``cap_units`` set means: stop there."""

    session_id: str
    billing: Billing
    units_available: Decimal
    cap_units: Decimal | None = None
    reason: str | None = None
    lease_seconds: float


class HeartbeatSchema(BaseModel):
    units_used: Decimal = Field(ge=0)


class HeartbeatResponseSchema(BaseModel):
    session_id: str
    status: Status
    billing: Billing
    cap_units: Decimal | None = None
    lease_seconds: float


class FinishSchema(BaseModel):
    units_used: Decimal = Field(ge=0)
    idempotency_key: str = Field(min_length=8, max_length=255)
    meta_data: dict | None = None


class FinishResponseSchema(BaseModel):
    """
    What the session was charged.

    ``settled`` False: a draw has no outcome yet; the reconciler settles it,
    and the same finish may be sent again.
    """

    session_id: str
    status: Status
    settled: bool
    units_used: Decimal
    asset_units_drawn: Decimal
    covered_units: Decimal
    fallback_units: Decimal
    fallback_amount: Decimal
    fallback_unpaid: Decimal = Decimal(0)
    usages: list[str] = []


class CoverageSchema(BaseModel):
    """
    What an operation's parts have paid so far.

    ``covered_units`` counts only asset units a recorded usage confirms;
    ``pending_units`` are claimed by a draw without an outcome yet.
    """

    operation_key: str
    asset: str
    exists: bool
    covered_units: Decimal = Decimal(0)
    pending_units: Decimal = Decimal(0)
    fallback_units: Decimal = Decimal(0)
    parts: int = 0


class MeteredSessionSchema(TenantUserEntitySchema):
    workspace_id: str | None = None
    asset: str
    variant: str | None = None
    operation_key: str | None = None
    fallback: Fallback | None = None

    # Who opened the session (as for usages); only that caller, or a service
    # with a scope, may send its heartbeats and its finish.
    actor_type: str | None = None
    actor_id: str | None = None

    billing: Billing = "refused"
    reason: str | None = None
    status: Status = "open"
    units_available: float = 0.0
    cap_units: float | None = None
    # Set when a subscription session lost its slot and went on on the
    # fallback: the units it had used by then are still drawn from the asset.
    subscription_units: float | None = None
    # Units nothing else pays (a capped session): other sessions of the user
    # get only what is not reserved. Counted until ``hold_until``.
    reserved_units: float = 0.0
    hold_until: datetime | None = None
    slot: str | None = None
    lease_until: datetime | None = None
    heartbeat_at: datetime | None = None
    units_used: float = 0.0

    # Set by the first finish (or by the reconciler for a session that never
    # finished); the rest is the outcome of settling it.
    finish_key: str | None = None
    finish_units: float | None = None
    finished_by: Literal["client", "reconciler"] | None = None
    # The amount about to be drawn, stored BEFORE the usage is recorded: a
    # replay draws exactly this under the same key, whatever is left by then.
    asked: float | None = None
    # Whether the session is a part of its operation (False: the operation
    # took no more parts, so it was drawn on its own).
    in_operation: bool | None = None
    asset_units_drawn: float | None = None
    covered_units: float | None = None
    fallback_units: float | None = None
    fallback_amount: float | None = None
    fallback_unpaid: float | None = None
    usage_ids: list[str] = Field(default_factory=list)
    settled_at: datetime | None = None
    due_at: datetime | None = None
    tries: int = 0


class AssetSummarySchema(BaseModel):
    """What a user has of a metered asset (``GET /sessions/summary``)."""

    asset: str
    units_left: Decimal
    # When the last enrollment with units left ends; None: no units, or one
    # of them never ends.
    expire_at: datetime | None = None
    # Sessions that hold a slot now, and the most that may (None: no limit).
    live_sessions: int = 0
    max_sessions: int | None = None
    # The one-per-user trial (key "trial:<asset>:<user>") still holds units.
    trial: bool = False
