"""One personal/team rule: a charge belongs to the workspace it happened in.

Personal = no workspace, an empty one, or the user's own id. Team = any other
workspace. The owner's personal debt and credit never mix with the team's.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio

from apps.billing import payment_history
from apps.billing.enrollment_side_effects import apply_purchase_side_effects
from apps.billing.invoice_models import Invoice
from apps.billing.invoice_schemas import InvoiceStatus
from apps.billing.invoice_services import issue_monthly_invoices
from apps.billing.settlement import settle_borrowed_debt
from apps.config.models import Configuration
from apps.enrollment.billing_scope import lock_keys, scope_query, scope_workspace
from apps.enrollment.billing_snapshot import (
    build_billing_snapshot,
    outstanding_debt,
    prepaid_leftover,
)
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle, QuotasResponseSchema
from apps.usage.models import Usage
from apps.usage.services import create_usage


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


async def _team_view(tenant_id: str, workspace: str) -> QuotasResponseSchema:
    return await build_billing_snapshot(
        tenant_id=tenant_id, asset="coin", user_id=None, workspace_id=workspace
    )


async def _personal_view(tenant_id: str, user: str) -> QuotasResponseSchema:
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


# --- Writes: settlement, purchase side effects (an invoice is paid at zero debt) ---


FIRST_OF_MONTH = datetime(2026, 3, 21, 0, 5, tzinfo=UTC)  # 1405/01/01


async def _settle(
    tenant_id: str, user: str, workspace: str | None, amount: str
) -> Decimal:
    return await settle_borrowed_debt(
        tenant_id=tenant_id,
        user_id=user,
        workspace_id=workspace,
        asset="coin",
        amount=Decimal(amount),
    )


@pytest.mark.asyncio
async def test_a_payment_with_the_users_own_workspace_settles_all_personal_debt(
    tenant: str,
) -> None:
    # The review's case: 1 coin with no workspace + 4 coins with workspace u.
    user = f"user-{uuid4()}"
    await _debt(tenant, user, "1", None)
    await _debt(tenant, user, "4", user)

    applied = await _settle(tenant, user, user, "5")

    assert applied == Decimal(5)
    assert (await _personal_view(tenant, user)).outstanding_debt == Decimal(0)


@pytest.mark.asyncio
async def test_a_personal_top_up_never_settles_team_debt(tenant: str) -> None:
    user, team = f"user-{uuid4()}", f"team-{uuid4()}"
    await _debt(tenant, user, "1", None)
    await _debt(tenant, user, "4", team)  # older/other: team debt of the same user

    applied = await _settle(tenant, user, None, "5")

    assert applied == Decimal(1)  # only the personal coin
    assert (await _team_view(tenant, team)).outstanding_debt == Decimal(4)


@pytest.mark.asyncio
async def test_a_team_payment_never_settles_the_owners_personal_debt(
    tenant: str,
) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _debt(tenant, member, "4", owner)  # team
    await _debt(tenant, owner, "7", owner)  # the owner's personal

    applied = await _settle(tenant, member, owner, "20")

    assert applied == Decimal(4)
    assert (await _personal_view(tenant, owner)).outstanding_debt == Decimal(7)


async def _purchase(
    tenant_id: str, user: str, workspace: str | None, coins: str, invoice_id: str
) -> None:
    enrollment = await Enrollment(
        tenant_id=tenant_id,
        user_id=user,
        workspace_id=workspace,
        acquisition_type=AcquisitionType.purchased,
        status="active",
        price=Decimal(1000),
        invoice_id=invoice_id,
        purchase_id=f"purchase-{uuid4()}",
        bundles=[Bundle(asset="coin", quota=Decimal(coins))],
    ).save()
    await apply_purchase_side_effects(enrollment, tenant_id=tenant_id)


async def _only_invoice(tenant_id: str) -> Invoice:
    (invoice,) = await Invoice.find({"tenant_id": tenant_id}).to_list()
    return invoice


@pytest.mark.asyncio
async def test_a_purchase_with_the_users_own_workspace_pays_the_whole_invoice(
    tenant: str,
) -> None:
    user = f"user-{uuid4()}"
    await _debt(tenant, user, "1", None)
    await _debt(tenant, user, "4", user)
    await issue_monthly_invoices(reference=FIRST_OF_MONTH, tenant_id=tenant, force=True)
    invoice = await _only_invoice(tenant)
    assert invoice.coin_amount == Decimal(5)

    await _purchase(tenant, user, user, "5", invoice.uid)

    assert (await _only_invoice(tenant)).status == InvoiceStatus.paid
    assert (await _personal_view(tenant, user)).outstanding_debt == Decimal(0)


@pytest.mark.asyncio
async def test_an_invoice_stays_open_while_any_of_its_debt_remains(
    tenant: str,
) -> None:
    user = f"user-{uuid4()}"
    await _debt(tenant, user, "1", None)
    await _debt(tenant, user, "4", user)
    await issue_monthly_invoices(reference=FIRST_OF_MONTH, tenant_id=tenant, force=True)
    invoice = await _only_invoice(tenant)

    await _purchase(tenant, user, None, "3", invoice.uid)  # covers only 3 of 5

    assert (await _only_invoice(tenant)).status == InvoiceStatus.pending
    assert (await _personal_view(tenant, user)).outstanding_debt == Decimal(2)

    await _purchase(tenant, user, None, "2", invoice.uid)  # the rest

    assert (await _only_invoice(tenant)).status == InvoiceStatus.paid


@pytest.mark.asyncio
async def test_a_team_invoice_is_not_paid_by_a_personal_purchase(tenant: str) -> None:
    owner, member = f"owner-{uuid4()}", f"member-{uuid4()}"
    await _debt(tenant, member, "4", owner)
    await issue_monthly_invoices(reference=FIRST_OF_MONTH, tenant_id=tenant, force=True)
    invoice = await _only_invoice(tenant)

    await _purchase(tenant, member, None, "4", invoice.uid)  # personal, wrong scope

    assert (await _only_invoice(tenant)).status == InvoiceStatus.pending
    assert (await _team_view(tenant, owner)).outstanding_debt == Decimal(4)
