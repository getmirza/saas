"""Per asset/variant credit ceiling from received package history."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from apps.billing.payment_history import monthly_received_quota_totals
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


def compute_credit_limit_from_received(
    *,
    recent_months: tuple[Decimal, Decimal, Decimal],
    default_quota: Decimal,
    history_months: int,
) -> Decimal:
    """Use up to three closed periods, warming up from the user's available history."""
    periods = max(0, min(3, history_months))
    if periods == 0:
        return default_quota
    average_received = sum(recent_months[:periods], Decimal(0)) / Decimal(periods)
    return max(default_quota, average_received * Decimal("1.5"))


def compute_credit_limit_from_payments(
    *,
    last_month: Decimal,
    previous_month: Decimal,
    previous_previous_month: Decimal,
    default_quota: Decimal,
) -> Decimal:
    """Compatibility wrapper; values are package units, never payment currency."""
    return compute_credit_limit_from_received(
        recent_months=(last_month, previous_month, previous_previous_month),
        default_quota=default_quota,
        history_months=3,
    )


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
    (
        last_month,
        previous_month,
        previous_previous_month,
        history_months,
    ) = await monthly_received_quota_totals(
        tenant_id=tenant_id,
        asset=asset,
        variant=variant,
        user_id=user_id,
        workspace_id=workspace_id,
        reference=datetime.now(),
    )
    return compute_credit_limit_from_received(
        recent_months=(last_month, previous_month, previous_previous_month),
        default_quota=default_quota,
        history_months=history_months,
    )
