"""
A usage that is a part of an operation pays only what is not paid yet.

A caller names the operation (``operation_key``) and how much of it the usage
measures (``units``, for example the seconds of a file that is the fallback
of a live dictation). The operation's record (``apps.session.operations``)
knows what its confirmed asset draws cover and what its earlier fallback
charges paid; this usage pays the units above both, at its own price per
unit. A usage that names no operation is charged exactly as before.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal

from apps.session import operations

from .models import Usage
from .schemas import UsageCreateSchema

logger = logging.getLogger(__name__)
_AMOUNT = Decimal("0.000001")


@dataclass
class PricedPart:
    """What to charge for the usage, and how to undo its place in the operation."""

    amount: Decimal
    meta_data: dict | None
    covered: bool = False
    _release: tuple[str, str, str, str, str] | None = field(default=None, repr=False)

    async def release(self) -> None:
        """Take the part out of its operation: its usage was not recorded."""
        if self._release is not None:
            await operations.release_charge(*self._release)

    def covered_body(
        self, tenant_id: str, user_id: str, data: UsageCreateSchema
    ) -> dict:
        """
        Return the answer for a usage its operation covers in full.

        Nothing is recorded, so there is no usage ``uid``; the operation's
        record shows which parts paid.
        """
        return {
            "uid": None,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": data.workspace_id,
            "asset": data.asset,
            "amount": "0",
            "variant": data.variant,
            "consumptions": [],
            "idempotency_key": data.idempotency_key,
            "meta_data": self.meta_data,
        }


async def price(tenant_id: str, user_id: str, data: UsageCreateSchema) -> PricedPart:
    """Return what the usage pays as a part of its operation, if it names one."""
    if not (data.operation_key and data.operation_asset and data.units):
        return PricedPart(amount=data.amount, meta_data=data.meta_data)
    scope = (tenant_id, user_id, data.operation_asset, data.operation_key)
    part_key = data.idempotency_key or ""  # the schema requires it
    if await Usage.find_one({
        "tenant_id": tenant_id,
        "idempotency_key": part_key,
        "is_deleted": False,
    }):
        # A replay: record_usage returns the usage recorded the first time.
        # Its place in the operation counts (again, when an earlier answer
        # was lost and the place was given back).
        await operations.restore_charge(*scope, part_key)
        return PricedPart(amount=data.amount, meta_data=data.meta_data)
    units = float(data.units)
    # The usage is kept as a part even when it is the operation's first one:
    # a later session of the operation must not draw units this usage paid.
    record = await operations.find(*scope)
    limit = (record or {}).get("max_usage_parts") or operations.DEFAULT_MAX_USAGE_PARTS
    charge = await operations.reserve_charge(
        *scope,
        part_key,
        units,
        kind="usage",
        max_parts=int(limit),
        # Only confirmed draws: a usage is never free for units not drawn.
        count_open_claims=False,
    )
    meta = dict(data.meta_data or {})
    meta["operation_key"] = data.operation_key
    meta["operation_asset"] = data.operation_asset
    if charge is None:
        # Not this operation any more (too many parts, or too old): in full.
        meta["operation_closed"] = True
        return PricedPart(amount=data.amount, meta_data=meta)
    units_amount = min(data.amount, data.units_amount or data.amount)
    share = Decimal(str(charge.units)) / data.units
    amount = (data.amount - units_amount + units_amount * share).quantize(_AMOUNT)
    meta.update({
        "operation_units": units,
        "operation_units_paid": charge.units,
        "operation_units_covered": round(charge.covered, 3),
        "price_before_operation": str(data.amount),
    })
    logger.info(
        "session.usage_part tenant=%s user=%s operation=%s units=%g units_paid=%g "
        "price=%s price_now=%s",
        tenant_id,
        user_id,
        data.operation_key,
        units,
        charge.units,
        data.amount,
        amount,
    )
    return PricedPart(
        amount=amount,
        meta_data=meta,
        covered=amount <= 0,
        _release=(*scope, part_key),
    )
