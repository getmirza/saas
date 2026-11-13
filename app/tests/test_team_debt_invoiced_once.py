"""A member's team (workspace) debt is billed once, on the team's invoice."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio

from apps.billing.invoice_models import Invoice
from apps.billing.invoice_schemas import InvoiceStatus
from apps.billing.invoice_services import issue_monthly_invoices, mark_invoice_paid
from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage

REFERENCE = datetime(2026, 3, 21, 0, 5, tzinfo=UTC)  # 1405/01/01
NEXT_MONTH = datetime(2026, 4, 21, 0, 5, tzinfo=UTC)  # 1405/02/01


@pytest_asyncio.fixture
async def tenant_id() -> AsyncGenerator[str]:
    tenant = f"tenant-{uuid4()}"
    config = await Configuration(
        tenant_id=tenant,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
        coin_unit_price_irr=Decimal("1000"),
        invoice_due_days=7,
    ).save()
    yield tenant
    for model in (Usage, Enrollment, Invoice):
        for item in await model.find({"tenant_id": tenant}).to_list():
            await item.delete()
    await config.delete()


async def _borrow(
    tenant: str, user: str, amount: str, workspace: str | None = None
) -> None:
    usage = await create_usage(
        tenant_id=tenant,
        user_id=user,
        workspace_id=workspace,
        asset="coin",
        amount=Decimal(amount),
        borrow=True,
        idempotency_key=str(uuid4()),
    )
    await usage.save()


async def _invoices(tenant: str) -> list[Invoice]:
    return await Invoice.find({"tenant_id": tenant}).to_list()


def _billed(invoices: list[Invoice]) -> dict[str | None, Decimal]:
    """Coins billed per scope (workspace id, or None for personal)."""
    billed: dict[str | None, Decimal] = {}
    for invoice in invoices:
        billed[invoice.workspace_id] = (
            billed.get(invoice.workspace_id, Decimal(0)) + invoice.coin_amount
        )
    return billed


@pytest.mark.asyncio
async def test_member_with_team_and_personal_debt_bills_team_debt_once(
    tenant_id: str,
) -> None:
    user, team = f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, user, "4", workspace=team)
    await _borrow(tenant_id, user, "1")

    result = await issue_monthly_invoices(
        reference=REFERENCE, tenant_id=tenant_id, force=True
    )

    invoices = await _invoices(tenant_id)
    assert result["issued"] == 2
    assert _billed(invoices) == {team: Decimal(4), None: Decimal(1)}
    assert sum(i.coin_amount for i in invoices) == Decimal(5)


@pytest.mark.asyncio
async def test_only_team_debt_is_billed_once_on_the_team(tenant_id: str) -> None:
    user, team = f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, user, "4", workspace=team)

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)

    assert _billed(await _invoices(tenant_id)) == {team: Decimal(4)}


@pytest.mark.asyncio
async def test_only_personal_debt_is_billed_once_on_the_member(
    tenant_id: str,
) -> None:
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "1")

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)

    invoices = await _invoices(tenant_id)
    assert _billed(invoices) == {None: Decimal(1)}
    assert invoices[0].user_id == user


@pytest.mark.asyncio
async def test_two_members_of_one_team_are_billed_one_team_invoice(
    tenant_id: str,
) -> None:
    first, second, team = f"user-{uuid4()}", f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, first, "4", workspace=team)
    await _borrow(tenant_id, second, "2", workspace=team)
    await _borrow(tenant_id, first, "1")

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)

    invoices = await _invoices(tenant_id)
    assert _billed(invoices) == {team: Decimal(6), None: Decimal(1)}
    assert len(invoices) == 2


@pytest.mark.asyncio
async def test_running_the_invoice_run_twice_adds_nothing(tenant_id: str) -> None:
    user, team = f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, user, "4", workspace=team)
    await _borrow(tenant_id, user, "1")

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)
    again = await issue_monthly_invoices(
        reference=REFERENCE, tenant_id=tenant_id, force=True
    )

    assert again["issued"] == 0
    assert _billed(await _invoices(tenant_id)) == {team: Decimal(4), None: Decimal(1)}


@pytest.mark.asyncio
async def test_next_month_does_not_bill_open_team_debt_again(tenant_id: str) -> None:
    user, team = f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, user, "4", workspace=team)
    await _borrow(tenant_id, user, "1")
    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)

    later = await issue_monthly_invoices(
        reference=NEXT_MONTH, tenant_id=tenant_id, force=True
    )

    assert later["issued"] == 0
    assert _billed(await _invoices(tenant_id)) == {team: Decimal(4), None: Decimal(1)}


@pytest.mark.asyncio
async def test_an_invoice_already_issued_is_left_untouched(tenant_id: str) -> None:
    user, team = f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, user, "4", workspace=team)
    await _borrow(tenant_id, user, "1")
    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)
    team_invoice = next(i for i in await _invoices(tenant_id) if i.workspace_id == team)
    await mark_invoice_paid(invoice_id=team_invoice.uid)
    # A real payment also settles the debt it covered.
    await Enrollment.find({"tenant_id": tenant_id, "workspace_id": team}).update_many({
        "$set": {"paid_at": datetime.now()}
    })
    before = {
        i.uid: (i.workspace_id, i.coin_amount, i.irr_amount, i.status)
        for i in await _invoices(tenant_id)
    }

    await issue_monthly_invoices(reference=NEXT_MONTH, tenant_id=tenant_id, force=True)

    after = {
        i.uid: (i.workspace_id, i.coin_amount, i.irr_amount, i.status)
        for i in await _invoices(tenant_id)
    }
    assert after == before
    assert after[team_invoice.uid][3] == InvoiceStatus.paid


@pytest.mark.asyncio
async def test_debt_with_an_empty_workspace_id_is_billed_as_personal(
    tenant_id: str,
) -> None:
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "1", workspace="")

    result = await issue_monthly_invoices(
        reference=REFERENCE, tenant_id=tenant_id, force=True
    )

    assert result["issued"] == 1
    invoices = await _invoices(tenant_id)
    assert _billed(invoices) == {None: Decimal(1)}
    assert invoices[0].user_id == user


@pytest.mark.asyncio
async def test_own_workspace_debt_stays_on_the_personal_invoice(
    tenant_id: str,
) -> None:
    # billing_scope.py: workspace_id == user_id is the personal workspace.
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "1")
    await _borrow(tenant_id, user, "4", workspace=user)

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)
    again = await issue_monthly_invoices(
        reference=NEXT_MONTH, tenant_id=tenant_id, force=True
    )

    assert again["issued"] == 0
    assert _billed(await _invoices(tenant_id)) == {None: Decimal(5)}


@pytest.mark.asyncio
async def test_own_workspace_debt_first_is_one_personal_invoice(
    tenant_id: str,
) -> None:
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "4", workspace=user)
    await _borrow(tenant_id, user, "1")

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)

    assert _billed(await _invoices(tenant_id)) == {None: Decimal(5)}


@pytest.mark.asyncio
async def test_team_own_workspace_and_personal_debt_make_two_invoices(
    tenant_id: str,
) -> None:
    user, team = f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, user, "3", workspace=team)
    await _borrow(tenant_id, user, "4", workspace=user)
    await _borrow(tenant_id, user, "1")
    await _borrow(tenant_id, user, "2", workspace="")

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)
    await issue_monthly_invoices(reference=NEXT_MONTH, tenant_id=tenant_id, force=True)

    assert _billed(await _invoices(tenant_id)) == {team: Decimal(3), None: Decimal(7)}


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", [None, ""])
@pytest.mark.parametrize("amounts", [["1"], ["2.5", "1"], ["3", "0.5", "7"]])
async def test_personal_only_debt_is_billed_in_full_as_before(
    tenant_id: str, workspace: str | None, amounts: list[str]
) -> None:
    # Before the fix a personal-only member was billed all of the debt.
    user = f"user-{uuid4()}"
    for amount in amounts:
        await _borrow(tenant_id, user, amount, workspace=workspace)

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)

    invoices = await _invoices(tenant_id)
    assert len(invoices) == 1
    assert invoices[0].coin_amount == sum((Decimal(a) for a in amounts), Decimal(0))
    assert invoices[0].irr_amount == invoices[0].coin_amount * 1000


async def _open_personal_invoice_covering_both(
    tenant: str, user: str, invoice_workspace: str | None, *, tagged: bool = True
) -> Invoice:
    """An invoice issued before the scopes were split: 1 personal + 4 own-workspace."""
    await _borrow(tenant, user, "1")
    await _borrow(tenant, user, "4", workspace=user)
    invoice = await Invoice(
        tenant_id=tenant,
        user_id=user,
        workspace_id=invoice_workspace,
        period_jalali="1405/01",
        coin_amount=Decimal(5),
        irr_amount=Decimal(5000),
        due_date=datetime(2026, 4, 1),
    ).save()
    if tagged:
        await Enrollment.find({"tenant_id": tenant, "user_id": user}).update_many({
            "$set": {"invoice_id": invoice.uid}
        })
    return invoice


@pytest.mark.asyncio
@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize("invoice_workspace", [None, ""])
async def test_debt_on_an_open_invoice_of_another_scope_is_not_billed_again(
    tenant_id: str, invoice_workspace: str | None, tagged: bool
) -> None:
    user = f"user-{uuid4()}"
    old = await _open_personal_invoice_covering_both(
        tenant_id, user, invoice_workspace, tagged=tagged
    )

    result = await issue_monthly_invoices(
        reference=NEXT_MONTH, tenant_id=tenant_id, force=True
    )

    assert result["issued"] == 0
    invoices = await _invoices(tenant_id)
    assert [(i.uid, i.coin_amount) for i in invoices] == [(old.uid, Decimal(5))]


@pytest.mark.asyncio
@pytest.mark.parametrize("invoice_workspace", [None, ""])
async def test_debt_settled_by_a_paid_invoice_is_not_billed_again(
    tenant_id: str, invoice_workspace: str | None
) -> None:
    user = f"user-{uuid4()}"
    old = await _open_personal_invoice_covering_both(tenant_id, user, invoice_workspace)
    await mark_invoice_paid(invoice_id=old.uid)
    # A real payment also settles the debt it covered.
    await Enrollment.find({"tenant_id": tenant_id, "user_id": user}).update_many({
        "$set": {"paid_at": datetime.now()}
    })

    result = await issue_monthly_invoices(
        reference=NEXT_MONTH, tenant_id=tenant_id, force=True
    )

    assert result["issued"] == 0
    assert [i.uid for i in await _invoices(tenant_id)] == [old.uid]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [InvoiceStatus.void, InvoiceStatus.paid])
async def test_unsettled_debt_on_a_closed_invoice_is_billed_anew(
    tenant_id: str, status: InvoiceStatus
) -> None:
    # Unchanged rule: debt tagged with an invoice that is no longer open but is
    # still unpaid goes on a new invoice, so it never stays without one.
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "2")
    closed = await Invoice(
        tenant_id=tenant_id,
        user_id=user,
        period_jalali="1405/01",
        coin_amount=Decimal(2),
        irr_amount=Decimal(2000),
        due_date=datetime(2026, 4, 1),
        status=status,
    ).save()
    await Enrollment.find({"tenant_id": tenant_id}).update_many({
        "$set": {"invoice_id": closed.uid}
    })

    result = await issue_monthly_invoices(
        reference=NEXT_MONTH, tenant_id=tenant_id, force=True
    )

    assert result["issued"] == 1
    assert sorted(i.coin_amount for i in await _invoices(tenant_id)) == [2, 2]


def _interrupt_first_tagging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the run stop after an invoice is saved but before its debt is tagged."""
    from apps.billing import invoice_services

    async def stop(  # ruff: ignore[unused-async] -- stands in for an async function
        *_args: object, **_kwargs: object
    ) -> None:
        monkeypatch.undo()  # only the first run is interrupted
        raise RuntimeError("interrupted")

    monkeypatch.setattr(invoice_services, "_bill_debt", stop)


async def _tags(tenant: str) -> dict[str, str | None]:
    return {
        e.user_id + ":" + str(e.workspace_id): e.invoice_id
        for e in await Enrollment.find({"tenant_id": tenant}).to_list()
    }


@pytest.mark.asyncio
async def test_interrupted_team_run_does_not_tag_the_owners_personal_debt(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Member M owes 4 in team U; user U owes 7 in the personal workspace U.
    member, owner = f"member-{uuid4()}", f"owner-{uuid4()}"
    await _borrow(tenant_id, member, "4", workspace=owner)
    await _borrow(tenant_id, owner, "7", workspace=owner)
    _interrupt_first_tagging(monkeypatch)
    with pytest.raises(RuntimeError, match="interrupted"):
        await issue_monthly_invoices(
            reference=REFERENCE, tenant_id=tenant_id, force=True
        )

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)
    again = await issue_monthly_invoices(
        reference=NEXT_MONTH, tenant_id=tenant_id, force=True
    )

    assert again["issued"] == 0
    invoices = await _invoices(tenant_id)
    assert _billed(invoices) == {owner: Decimal(4), None: Decimal(7)}
    team = next(i for i in invoices if i.workspace_id == owner)
    tags = await _tags(tenant_id)
    assert tags[f"{member}:{owner}"] == team.uid
    assert tags[f"{owner}:{owner}"] != team.uid


@pytest.mark.asyncio
async def test_interrupted_personal_run_does_not_tag_team_debt(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, team = f"user-{uuid4()}", f"ws-{uuid4()}"
    await _borrow(tenant_id, user, "7")
    await _borrow(tenant_id, user, "4", workspace=team)
    _interrupt_first_tagging(monkeypatch)
    with pytest.raises(RuntimeError, match="interrupted"):
        await issue_monthly_invoices(
            reference=REFERENCE, tenant_id=tenant_id, force=True
        )

    await issue_monthly_invoices(reference=REFERENCE, tenant_id=tenant_id, force=True)
    again = await issue_monthly_invoices(
        reference=NEXT_MONTH, tenant_id=tenant_id, force=True
    )

    assert again["issued"] == 0
    invoices = await _invoices(tenant_id)
    assert _billed(invoices) == {None: Decimal(7), team: Decimal(4)}
    personal = next(i for i in invoices if i.workspace_id is None)
    assert (await _tags(tenant_id))[f"{user}:{team}"] != personal.uid


# --- Recovery after an interrupted run (invoice saved, debt not fully tagged) ---

THIRD_MONTH = datetime(2026, 5, 21, 0, 5, tzinfo=UTC)  # 1405/03/01


def _interrupt_tagging(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """The next tagging stops: 'before' tags nothing, 'partial' tags the first row."""
    from apps.billing import invoice_services

    original = invoice_services._bill_debt

    async def stop(ids: list[str], invoice_id: str, due_date: datetime) -> None:
        if mode == "partial":
            await original(ids[:1], invoice_id, due_date)
        monkeypatch.undo()  # only this run is interrupted
        raise RuntimeError("interrupted")

    monkeypatch.setattr(invoice_services, "_bill_debt", stop)


async def _run(tenant: str, reference: datetime) -> dict:
    return await issue_monthly_invoices(
        reference=reference, tenant_id=tenant, force=True
    )


async def _interrupted_run(
    tenant: str, monkeypatch: pytest.MonkeyPatch, mode: str, reference: datetime
) -> None:
    _interrupt_tagging(monkeypatch, mode)
    with pytest.raises(RuntimeError, match="interrupted"):
        await _run(tenant, reference)


async def _assert_one_invoice_holds_all_debt(tenant: str, coins: str) -> None:
    pending = [i for i in await _invoices(tenant) if i.status == InvoiceStatus.pending]
    assert [i.coin_amount for i in pending] == [Decimal(coins)]
    rows = await Enrollment.find({"tenant_id": tenant}).to_list()
    assert {row.invoice_id for row in rows} == {pending[0].uid}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["before", "partial"])
async def test_interrupted_run_is_completed_not_repeated_next_month(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Fresh debt, no earlier invoice at all (reviewer fixtures 63, 83).
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "3")
    await _borrow(tenant_id, user, "1", workspace="")
    await _interrupted_run(tenant_id, monkeypatch, mode, REFERENCE)

    same = await _run(tenant_id, REFERENCE)
    later = await _run(tenant_id, NEXT_MONTH)
    last = await _run(tenant_id, THIRD_MONTH)

    assert (same["issued"], later["issued"], last["issued"]) == (0, 0, 0)
    await _assert_one_invoice_holds_all_debt(tenant_id, "4")


@pytest.mark.asyncio
async def test_two_interrupted_runs_in_a_row_bill_each_row_once(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    team, first, second = f"ws-{uuid4()}", f"user-{uuid4()}", f"user-{uuid4()}"
    await _borrow(tenant_id, first, "3", workspace=team)
    await _borrow(tenant_id, second, "1", workspace=team)
    await _interrupted_run(tenant_id, monkeypatch, "before", REFERENCE)
    await _borrow(tenant_id, first, "2", workspace=team)  # new debt next month
    await _interrupted_run(tenant_id, monkeypatch, "partial", NEXT_MONTH)

    await _run(tenant_id, THIRD_MONTH)
    await _run(tenant_id, THIRD_MONTH)

    pending = [i for i in await _invoices(tenant_id) if i.status == "pending"]
    assert sorted(i.coin_amount for i in pending) == [Decimal(2), Decimal(4)]
    rows = await Enrollment.find({"tenant_id": tenant_id}).to_list()
    by_invoice = {i.uid: i.coin_amount for i in pending}
    assert sorted(by_invoice[r.invoice_id] for r in rows) == [2, 4, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("old_status", [InvoiceStatus.void, InvoiceStatus.paid])
@pytest.mark.parametrize("mode", ["before", "partial"])
async def test_interrupted_replacement_of_a_closed_invoice_is_completed(
    tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    old_status: InvoiceStatus,
) -> None:
    # Unsettled debt tagged with a void or paid invoice is billed anew; if that
    # run is interrupted, the replacement must take the rows over on recovery.
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "3")
    await _borrow(tenant_id, user, "1")
    closed = await Invoice(
        tenant_id=tenant_id,
        user_id=user,
        period_jalali="1404/12",
        coin_amount=Decimal(4),
        irr_amount=Decimal(4000),
        due_date=datetime(2026, 3, 1),
        status=old_status,
        created_at=datetime(2026, 2, 1),
    ).save()
    await Enrollment.find({"tenant_id": tenant_id}).update_many({
        "$set": {"invoice_id": closed.uid}
    })
    await _interrupted_run(tenant_id, monkeypatch, mode, REFERENCE)

    await _run(tenant_id, REFERENCE)
    await _run(tenant_id, NEXT_MONTH)

    pending = [i for i in await _invoices(tenant_id) if i.status == "pending"]
    assert [i.coin_amount for i in pending] == [Decimal(4)]
    rows = await Enrollment.find({"tenant_id": tenant_id}).to_list()
    assert {row.invoice_id for row in rows} == {pending[0].uid}


@pytest.mark.asyncio
async def test_recovery_never_takes_a_row_that_a_newer_invoice_holds(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "3")
    await _borrow(tenant_id, user, "1")
    await _interrupted_run(tenant_id, monkeypatch, "before", REFERENCE)
    saved = (await _invoices(tenant_id))[0]
    newer = await Invoice(
        tenant_id=tenant_id,
        user_id=user,
        period_jalali="1405/03",
        coin_amount=Decimal(1),
        irr_amount=Decimal(1000),
        due_date=datetime(2026, 6, 1),
        status=InvoiceStatus.paid,
        created_at=datetime(2099, 1, 1),
    ).save()
    one = (await Enrollment.find({"tenant_id": tenant_id}).to_list())[0]
    await one.set({"invoice_id": newer.uid})

    await _run(tenant_id, REFERENCE)

    rows = {
        r.uid: r.invoice_id
        for r in await Enrollment.find({"tenant_id": tenant_id}).to_list()
    }
    assert rows[one.uid] == newer.uid
    assert list(rows.values()).count(saved.uid) == 1
