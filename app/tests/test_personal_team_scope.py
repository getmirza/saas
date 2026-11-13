"""One personal/team rule: a charge belongs to the workspace it happened in.

Personal = no workspace, an empty one, or the user's own id. Team = any other
workspace. The owner's personal debt and credit never mix with the team's.
"""

from __future__ import annotations

import pytest

from apps.enrollment.billing_scope import lock_keys, scope_query, scope_workspace


@pytest.mark.parametrize(
    ("workspace_id", "user_id", "expected"),
    [
        (None, "u", None),
        ("", "u", None),
        ("u", "u", None),  # the user's own workspace is personal
        ("team", "u", "team"),
        ("team", None, "team"),  # asking by workspace alone
        ("u", None, "u"),  # no user to compare with: the workspace stands
    ],
)
def test_scope_workspace(
    workspace_id: str | None, user_id: str | None, expected: str | None
) -> None:
    assert scope_workspace(workspace_id, user_id) == expected


def test_personal_query_takes_only_personal_rows_of_that_user() -> None:
    assert scope_query("u", None) == {
        "user_id": "u",
        "workspace_id": {"$in": [None, "", "u"]},
    }
    assert scope_query("u", "u") == scope_query("u", None)  # own workspace
    assert scope_query("u", "") == scope_query("u", None)


def test_team_query_excludes_the_owners_own_workspace_rows() -> None:
    # Workspace "w" is also the user id "w": its owner's rows are personal.
    assert scope_query(None, "w") == {"workspace_id": "w", "user_id": {"$ne": "w"}}
    assert scope_query("member", "w") == scope_query(None, "w")


def test_no_user_and_no_workspace_is_unscoped() -> None:
    assert scope_query(None, None) == {}


def test_lock_keys_follow_the_same_rule() -> None:
    assert lock_keys("t", "u", None) == {"t:user:u"}
    assert lock_keys("t", "u", "u") == {"t:user:u"}  # own workspace: personal
    assert lock_keys("t", "m", "w") == {"t:user:m", "t:workspace:w"}
    assert lock_keys("t", None, "w") == {"t:workspace:w"}


# --- Reads: debt summary, overdue list, prepaid balance, credit-limit history ---

from collections.abc import AsyncGenerator  # ruff: ignore[module-import-not-at-top-of-file]
from datetime import datetime, timedelta  # ruff: ignore[module-import-not-at-top-of-file]
from decimal import Decimal  # ruff: ignore[module-import-not-at-top-of-file]
from uuid import uuid4  # ruff: ignore[module-import-not-at-top-of-file]

import pytest_asyncio  # ruff: ignore[module-import-not-at-top-of-file]

from apps.billing import payment_history  # ruff: ignore[module-import-not-at-top-of-file]
from apps.config.models import Configuration  # ruff: ignore[module-import-not-at-top-of-file]
from apps.enrollment.billing_snapshot import (  # ruff: ignore[module-import-not-at-top-of-file]
    build_billing_snapshot,
    outstanding_debt,
    prepaid_leftover,
)
from apps.enrollment.models import Enrollment  # ruff: ignore[module-import-not-at-top-of-file]
from apps.enrollment.schemas import AcquisitionType, Bundle  # ruff: ignore[module-import-not-at-top-of-file]
from apps.usage.models import Usage  # ruff: ignore[module-import-not-at-top-of-file]
from apps.usage.services import create_usage  # ruff: ignore[module-import-not-at-top-of-file]


@pytest_asyncio.fixture
async def tenant() -> AsyncGenerator[str]:
    tenant_id = f"tenant-{uuid4()}"
    config = await Configuration(
        tenant_id=tenant_id,
        billing_mode="postpaid",
        default_credit_limit=Decimal(100),
    ).save()
    yield tenant_id
    for model in (Usage, Enrollment):
        for item in await model.find({"tenant_id": tenant_id}).to_list():
            await item.delete()
    await config.delete()


async def _debt(tenant_id: str, user: str, amount: str, workspace: str | None) -> None:
    usage = await create_usage(
        tenant_id=tenant_id,
        user_id=user,
        workspace_id=workspace,
        asset="coin",
        amount=Decimal(amount),
        borrow=True,
        idempotency_key=str(uuid4()),
    )
    await usage.save()


async def _pack(tenant_id: str, user: str, coins: str, workspace: str | None) -> None:
    await Enrollment(
        tenant_id=tenant_id,
        user_id=user,
        workspace_id=workspace,
        acquisition_type=AcquisitionType.purchased,
        status="active",
        bundles=[Bundle(asset="coin", quota=Decimal(coins))],
        start_at=datetime.now() - timedelta(days=1),
    ).save()


async def _make_overdue(tenant_id: str, user: str, workspace: str | None) -> None:
    rows = await Enrollment.find({
        "tenant_id": tenant_id,
        "user_id": user,
        "workspace_id": workspace,
        "acquisition_type": "borrowed",
    }).to_list()
    for row in rows:
        await row.set({"due_date": datetime.now() - timedelta(days=2)})


async def _team_view(tenant_id: str, workspace: str):  # ruff: ignore[missing-return-type-private-function]
    return await build_billing_snapshot(
        tenant_id=tenant_id, asset="coin", user_id=None, workspace_id=workspace
    )


async def _personal_view(tenant_id: str, user: str):  # ruff: ignore[missing-return-type-private-function]
    return await build_billing_snapshot(
        tenant_id=tenant_id, asset="coin", user_id=user, workspace_id=None
    )


@pytest.mark.asyncio
async def test_debt_summary_card_example_team_4_personal_7(tenant: str) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _debt(tenant, member, "4", owner)  # the member's debt in the team
    await _debt(tenant, owner, "7", owner)  # the owner's own-workspace debt

    assert (await _team_view(tenant, owner)).outstanding_debt == Decimal(4)
    assert (await _personal_view(tenant, owner)).outstanding_debt == Decimal(7)
    assert await outstanding_debt(
        tenant_id=tenant, asset="coin", workspace_id=owner
    ) == Decimal(4)


@pytest.mark.asyncio
async def test_debt_summary_reverse_a_members_team_debt_is_not_personal(
    tenant: str,
) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _debt(tenant, member, "2", None)  # personal
    await _debt(tenant, member, "3", owner)  # in the team

    assert (await _personal_view(tenant, member)).outstanding_debt == Decimal(2)
    assert (await _team_view(tenant, owner)).outstanding_debt == Decimal(3)


@pytest.mark.asyncio
async def test_an_owners_overdue_debt_does_not_block_a_member(tenant: str) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _debt(tenant, owner, "7", owner)
    await _make_overdue(tenant, owner, owner)
    await _debt(tenant, member, "4", owner)  # not overdue

    assert (await _personal_view(tenant, owner)).overdue is True
    assert (await _team_view(tenant, owner)).overdue is False
    overdue_in_team = await Enrollment.overdue_enrollments(
        tenant, None, workspace_id=owner
    )
    assert overdue_in_team == []
    # The member can still spend in the team.
    await _debt(tenant, member, "1", owner)


@pytest.mark.asyncio
async def test_a_members_overdue_team_debt_does_not_block_their_personal_use(
    tenant: str,
) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _debt(tenant, member, "4", owner)
    await _make_overdue(tenant, member, owner)
    await _debt(tenant, member, "1", None)

    assert (await _team_view(tenant, owner)).overdue is True
    assert (await _personal_view(tenant, member)).overdue is False
    assert await Enrollment.overdue_enrollments(tenant, member) == []
    await _debt(tenant, member, "1", None)  # personal use still works


@pytest.mark.asyncio
async def test_prepaid_balance_card_example_owners_credit_stays_personal(
    tenant: str,
) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _pack(tenant, owner, "10", owner)  # the owner's personal credit
    await _pack(tenant, member, "6", owner)  # credit bought for the team

    team = await prepaid_leftover(tenant_id=tenant, asset="coin", workspace_id=owner)
    personal = await prepaid_leftover(tenant_id=tenant, asset="coin", user_id=owner)
    assert (team, personal) == (Decimal(6), Decimal(10))


@pytest.mark.asyncio
async def test_prepaid_balance_reverse_a_members_team_pack_is_not_personal(
    tenant: str,
) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _pack(tenant, member, "5", None)  # personal
    await _pack(tenant, member, "6", owner)  # bought for the team

    assert await prepaid_leftover(
        tenant_id=tenant, asset="coin", user_id=member
    ) == Decimal(5)
    assert await prepaid_leftover(
        tenant_id=tenant, asset="coin", workspace_id=owner
    ) == Decimal(6)


async def _received(tenant_id: str, user: str | None, workspace: str | None) -> Decimal:
    now = datetime.now()
    return await payment_history._sum_received_in_range(
        tenant_id=tenant_id,
        asset="coin",
        variant=None,
        user_id=user,
        workspace_id=workspace,
        start=now - timedelta(days=1),
        end=now + timedelta(days=1),
    )


@pytest.mark.asyncio
async def test_credit_limit_history_card_example_and_reverse(tenant: str) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _pack(tenant, owner, "10", owner)  # owner's personal packages
    await _pack(tenant, member, "6", owner)  # packages bought for the team
    await _pack(tenant, member, "5", None)  # the member's personal packages

    assert await _received(tenant, None, owner) == Decimal(6)  # team history
    assert await _received(tenant, owner, None) == Decimal(10)
    assert await _received(tenant, member, None) == Decimal(5)  # not 11
