"""Helpers of the metered-session tests: a tenant, users with units and coins."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.session import services
from apps.session.models import MeteredSession
from apps.session.schemas import Fallback, SessionCreateSchema
from apps.usage.models import Usage

TENANT = "tenant-metered-sessions"
SECONDS = "dictation_seconds"
COIN = "coin"
# The caller's price of one second in coins.
PRICE = Decimal("0.02")


async def tenant(*, billing_mode: str = "prepaid", **rules: object) -> Configuration:
    """Set the test tenant: prepaid, 2 sessions and a 5 s minimum for seconds."""
    config = await Configuration.get_config(TENANT) or Configuration(tenant_id=TENANT)
    config.billing_mode = billing_mode
    config.metered_assets = {
        SECONDS: {"max_sessions": 2, "min_cap_units": 5, **rules},
    }
    await config.save()
    return config


def a_user(workspace_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(uid=f"user-{uuid4()}", workspace_id=workspace_id)


async def give(
    owner: str,
    asset: str,
    amount: float,
    *,
    workspace_id: str | None = None,
    tenant_id: str = TENANT,
    **fields: object,
) -> Enrollment:
    """Give a user (or, with ``workspace_id``, a workspace) units of an asset."""
    enrollment = Enrollment(
        tenant_id=tenant_id,
        user_id=owner,
        workspace_id=workspace_id,
        status="active",
        price=0,
        start_at=datetime.now() - timedelta(minutes=5),
        bundles=[{"asset": asset, "quota": Decimal(str(amount))}],
        **fields,
    )
    await enrollment.save()
    return enrollment


async def left(owner: str, asset: str, *, workspace_id: str | None = None) -> float:
    query = Enrollment.get_active_enrollments_base_query(
        tenant_id=TENANT,
        asset=asset,
        **({"workspace_id": workspace_id} if workspace_id else {"user_id": owner}),
    )
    enrollments = await Enrollment.find(query).to_list()
    if not workspace_id:
        enrollments = [e for e in enrollments if not e.workspace_id]
    leftovers = await Enrollment.get_leftover_bundles_map(enrollments, fresh=True)
    return float(
        sum(b.quota for e in enrollments for b in leftovers[e.uid] if b.asset == asset)
    )


async def usages(user_id: str, asset: str) -> list[Usage]:
    return (
        await Usage
        .find({"tenant_id": TENANT, "user_id": user_id, "asset": asset})
        .sort("created_at")
        .to_list()
    )


async def spent(user_id: str, asset: str) -> float:
    return float(sum(u.amount for u in await usages(user_id, asset)))


async def open_session(
    user: SimpleNamespace,
    *,
    asset: str = SECONDS,
    operation: str | None = None,
    fallback: bool = True,
    precheck_units: float = 60,
    meta_data: dict | None = None,
) -> MeteredSession:
    """Open a session the way a service does (fallback: coins at PRICE)."""
    return await services.open_session(
        tenant_id=TENANT,
        user_id=user.uid,
        workspace_id=user.workspace_id,
        data=SessionCreateSchema(
            asset=asset,
            operation_key=operation,
            fallback=(
                Fallback(asset=COIN, unit_price=PRICE, precheck_units=precheck_units)
                if fallback
                else None
            ),
            meta_data=meta_data,
        ),
        actor=("api_key", "test-key"),
    )


async def run(
    user: SimpleNamespace, units: float, *, key: str | None = None, **options: object
) -> MeteredSession:
    """Open a session, use ``units``, finish it; return it as it was settled."""
    session = await open_session(user, **options)
    return await services.finish(session, units, key or f"finish-{uuid4()}")


def coins_for(units: float) -> float:
    return float(Decimal(str(units)) * PRICE)


def enable_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings.config_logger (dictConfig) disables loggers imported before it."""
    import logging

    for name in (
        "apps.session.services",
        "apps.session.operations",
        "apps.session.reconciler",
        "apps.usage.usage_parts",
    ):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
