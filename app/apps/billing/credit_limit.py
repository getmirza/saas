"""Per asset/variant credit ceiling from weighted payment history."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from apps.billing.payment_history import monthly_payment_totals
from apps.config.models import Configuration


def default_credit_limit_for(
    config: Configuration | None,
    *,
    asset: str,
    variant: str | None,
) -> Decimal:
    """Tenant floor ``default_quota`` — global or per asset[:variant] in meta_data."""
    if config is not None and config.meta_data:
        defaults = config.meta_data.get("credit_limit_defaults") or {}
        if variant:
            keyed = f"{asset}:{variant}"
            if keyed in defaults:
                return Decimal(str(defaults[keyed]))
        if asset in defaults:
            return Decimal(str(defaults[asset]))
    if config is not None:
        return config.default_credit_limit
    return Configuration.default_credit_limit_value()


def compute_credit_limit_from_payments(
    *,
    last_month: Decimal,
    previous_month: Decimal,
    previous_previous_month: Decimal,
    default_quota: Decimal,
) -> Decimal:
    """
    Weighted average of the last three calendar months × 1.5, floored at default.

    Weights (most recent first): 3, 2, 1 — divided by 6 for the average.
    """
    weighted_sum = (
        Decimal(3) * last_month
        + Decimal(2) * previous_month
        + Decimal(1) * previous_previous_month
    )
    weighted_avg = weighted_sum / Decimal(6)
    return max(weighted_avg * Decimal("1.5"), default_quota)


async def resolve_credit_limit(
    tenant_id: str,
    *,
    asset: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    variant: str | None = None,
) -> Decimal:
    config = await Configuration.get_config(tenant_id)
    default_quota = default_credit_limit_for(config, asset=asset, variant=variant)
    last_m, prev_m, prev2_m = await monthly_payment_totals(
        tenant_id=tenant_id,
        asset=asset,
        variant=variant,
        user_id=user_id,
        workspace_id=workspace_id,
        reference=datetime.now(),
    )
    return compute_credit_limit_from_payments(
        last_month=last_m,
        previous_month=prev_m,
        previous_previous_month=prev2_m,
        default_quota=default_quota,
    )
