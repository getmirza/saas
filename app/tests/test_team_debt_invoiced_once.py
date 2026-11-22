"""A member's team (workspace) debt is billed once, on the team's invoice."""

from __future__ import annotations

import logging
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


# --- Team invoice found by workspace; recovery after rows vanished ---


def _interrupt_tagging_of(monkeypatch: pytest.MonkeyPatch, row_uid: str) -> None:
    """Stop the tagging that includes ``row_uid``; other tagging runs normally."""
    from apps.billing import invoice_services

    original = invoice_services._bill_debt

    async def stop(ids: list[str], invoice_id: str, due_date: datetime) -> None:
        if row_uid in ids:
            monkeypatch.undo()
            raise RuntimeError("interrupted")
        await original(ids, invoice_id, due_date)

    monkeypatch.setattr(invoice_services, "_bill_debt", stop)


async def _borrowed_row(tenant: str, user: str, workspace: str | None) -> Enrollment:
    rows = await Enrollment.find({
        "tenant_id": tenant,
        "user_id": user,
        "workspace_id": workspace,
        "acquisition_type": "borrowed",
    }).to_list()
    return rows[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["deleted", "settled"])
async def test_team_invoice_is_found_when_its_oldest_row_stops_counting(
    tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    # Team T: alice owes 2 (older), bob owes 3. The run saves the team invoice
    # (filed under alice) and stops. Alice's row then leaves the debt.
    team, alice, bob = f"ws-{uuid4()}", f"alice-{uuid4()}", f"bob-{uuid4()}"
    await _borrow(tenant_id, alice, "2", workspace=team)
    await _borrow(tenant_id, bob, "3", workspace=team)
    bob_row = await _borrowed_row(tenant_id, bob, team)
    _interrupt_tagging_of(monkeypatch, bob_row.uid)
    with pytest.raises(RuntimeError, match="interrupted"):
        await _run(tenant_id, REFERENCE)
    alice_row = await _borrowed_row(tenant_id, alice, team)
    change = {"is_deleted": True} if how == "deleted" else {"paid_at": datetime.now()}
    await alice_row.set(change)

    await _run(tenant_id, REFERENCE)
    await _run(tenant_id, NEXT_MONTH)

    invoices = await _invoices(tenant_id)
    open_invoices = [i for i in invoices if i.status == InvoiceStatus.pending]
    assert len(invoices) == 1  # never a second invoice for this team and period
    # The invoice is never changed: 5 as issued; alice's 2 coins raise the alert.
    assert [i.coin_amount for i in open_invoices] == [Decimal(5)]
    assert "adjustments" not in (invoices[0].meta_data or {})
    assert (await Enrollment.get_by_uid(bob_row.uid)).invoice_id == invoices[0].uid
    assert {w["coins"] for w in _not_owed_warnings(caplog)} == {"2"}


@pytest.fixture(autouse=True)
def _recovery_logger_captured(caplog: pytest.LogCaptureFixture) -> None:
    # Settings.config_logger() disables and re-routes loggers that already exist:
    # switch this one back on so its records reach the capture handler. Set
    # by hand, not with monkeypatch: the interruption helpers call
    # ``monkeypatch.undo()``, which would revert it.
    from apps.billing import invoice_services

    log = invoice_services.logger
    saved = (log.disabled, log.propagate, log.level)
    log.disabled, log.propagate, log.level = False, True, logging.INFO
    yield
    log.disabled, log.propagate, log.level = saved


def _not_owed_warnings(caplog: pytest.LogCaptureFixture) -> list[dict[str, str]]:
    """Fields of every invoice.recovery.row_not_owed warning, in order."""
    found = []
    for record in caplog.records:
        message = record.getMessage()
        if message.startswith("invoice.recovery.row_not_owed"):
            found.append(dict(part.split("=", 1) for part in message.split()[1:]))
    return found


async def _crash_with_rows(
    tenant: str, monkeypatch: pytest.MonkeyPatch, amounts: list[str]
) -> list[Enrollment]:
    """One user owes ``amounts``; the run saves the invoice and stops before tagging."""
    user = f"user-{uuid4()}"
    for amount in amounts:
        await _borrow(tenant, user, amount)
    rows = sorted(
        await Enrollment.find({"tenant_id": tenant}).to_list(),
        key=lambda r: r.bundles[0].quota,
        reverse=True,
    )
    _interrupt_tagging_of(monkeypatch, rows[0].uid)
    with pytest.raises(RuntimeError, match="interrupted"):
        await _run(tenant, REFERENCE)
    return rows


async def _settle(row: Enrollment) -> None:
    """The end state of a refund: the row's settled amount covers its debt."""
    await row.set({"meta_data": {"settled_debt": str(row.bundles[0].quota)}})


def _unchanged(invoice: Invoice, coins: str) -> None:
    assert (invoice.status, invoice.coin_amount) == (
        InvoiceStatus.pending,
        Decimal(coins),
    )
    assert invoice.irr_amount == Decimal(coins) * 1000
    assert not {"adjustments", "manual_credit_rows", "manual_credit_coins"} & set(
        invoice.meta_data or {}
    )  # recovery writes nothing into the invoice


@pytest.mark.asyncio
async def test_debt_refunded_in_the_crash_gap_raises_an_alert_and_changes_nothing(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The refund of a charge makes its debt 0 while the lock is down. On main
    # the cancel route does not yet reduce a borrowed debt (that is PR #11), so
    # the test gives the row the same end state.
    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await _settle(rows[0])  # the 3-coin charge is refunded

    for reference in (REFERENCE, REFERENCE, NEXT_MONTH):
        await _run(tenant_id, reference)

    (invoice,) = await _invoices(tenant_id)
    _unchanged(invoice, "4")
    assert (await Enrollment.get_by_uid(rows[0].uid)).invoice_id is None
    assert (await Enrollment.get_by_uid(rows[1].uid)).invoice_id == invoice.uid
    warnings = _not_owed_warnings(caplog)
    assert len(warnings) == 3  # every rerun repeats it; nothing makes it stop
    assert {(w["invoice"], w["tenant"], w["rows"], w["coins"]) for w in warnings} == {
        (invoice.uid, tenant_id, "1", "3")
    }
    assert "user" not in caplog.text.lower().replace("user-", "")  # no user content


@pytest.mark.asyncio
async def test_the_alert_follows_the_loss_as_it_grows(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from apps.billing import invoice_services

    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "2"])
    await rows[1].set({"meta_data": {"settled_debt": "2"}})

    async def crash(*_args: object, **_kwargs: object) -> None:  # ruff: ignore[unused-async] -- stands in for an async function
        raise RuntimeError("crash while tagging")

    monkeypatch.setattr(invoice_services, "_tag_rows", crash)
    with pytest.raises(RuntimeError, match="crash while tagging"):
        await _run(tenant_id, REFERENCE)  # alerts 2 coins, tags nothing
    monkeypatch.undo()
    await _settle(rows[0])  # later, the 3-coin row goes too
    await _run(tenant_id, REFERENCE)

    assert [w["coins"] for w in _not_owed_warnings(caplog)] == ["2", "5"]


@pytest.mark.asyncio
async def test_the_alert_is_sent_before_any_state_change(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from apps.billing import invoice_services

    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await _settle(rows[0])

    async def crash(*_args: object, **_kwargs: object) -> None:  # ruff: ignore[unused-async] -- stands in for an async function
        raise RuntimeError("crash while tagging")

    monkeypatch.setattr(invoice_services, "_tag_rows", crash)
    with pytest.raises(RuntimeError, match="crash while tagging"):
        await _run(tenant_id, REFERENCE)

    assert len(_not_owed_warnings(caplog)) == 1  # already out, nothing was tagged


@pytest.mark.asyncio
async def test_the_alert_also_reaches_sentry_when_it_is_active(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sentry_sdk

    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await _settle(rows[0])
    sent: list[str] = []
    monkeypatch.setattr(
        sentry_sdk, "capture_message", lambda message, *a, **k: sent.append(message)
    )

    await _run(tenant_id, REFERENCE)

    assert sent == ["invoice.recovery.row_not_owed"]


@pytest.mark.asyncio
async def test_two_refunds_and_all_refunded_leave_the_invoice_as_issued(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "2", "1"])
    for row in rows:
        await _settle(row)

    await _run(tenant_id, REFERENCE)
    await _run(tenant_id, REFERENCE)

    (invoice,) = await _invoices(tenant_id)
    _unchanged(invoice, "6")
    for row in rows:
        assert (await Enrollment.get_by_uid(row.uid)).invoice_id is None
    assert [w["coins"] for w in _not_owed_warnings(caplog)] == ["6", "6"]


@pytest.mark.asyncio
async def test_a_partly_repaid_row_is_tagged_and_the_excess_is_reported(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await rows[0].set({"meta_data": {"settled_debt": "2"}})  # 1 of 3 still owed

    await _run(tenant_id, REFERENCE)

    (invoice,) = await _invoices(tenant_id)
    _unchanged(invoice, "4")
    assert (await Enrollment.get_by_uid(rows[0].uid)).invoice_id == invoice.uid
    (warning,) = _not_owed_warnings(caplog)
    assert (warning["rows"], warning["coins"], warning["over_debt"]) == ("0", "0", "2")


@pytest.mark.asyncio
async def test_a_payment_arriving_during_recovery_is_not_overwritten(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.billing import invoice_services

    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await _settle(rows[0])
    (invoice,) = await _invoices(tenant_id)
    original = invoice_services._fresh_leftovers

    async def pay_meanwhile(candidates: list) -> dict:
        # The customer's payment lands after recovery read the invoice.
        monkeypatch.setattr(invoice_services, "_fresh_leftovers", original)
        await mark_invoice_paid(invoice_id=invoice.uid, purchase_id="purchase-1")
        return await original(candidates)

    monkeypatch.setattr(invoice_services, "_fresh_leftovers", pay_meanwhile)

    await _run(tenant_id, REFERENCE)

    (after,) = await _invoices(tenant_id)
    assert after.status == InvoiceStatus.paid
    assert after.paid_at is not None
    assert after.purchase_id == "purchase-1"
    assert after.coin_amount == Decimal(4)


@pytest.mark.asyncio
async def test_a_row_list_that_is_missing_is_legacy_one_that_is_empty_is_not(
    tenant_id: str,
) -> None:
    old, new = f"old-{uuid4()}", f"new-{uuid4()}"
    for user in (old, new):
        await _borrow(tenant_id, user, "2")
    for user, meta in ((old, None), (new, {"enrollment_ids": []})):
        await Invoice(
            tenant_id=tenant_id,
            user_id=user,
            period_jalali="1405/01",
            coin_amount=Decimal(2),
            irr_amount=Decimal(2000),
            due_date=datetime(2026, 4, 1),
            meta_data=meta,
        ).save()

    await _run(tenant_id, REFERENCE)

    tags = {
        r.user_id: r.invoice_id
        for r in await Enrollment.find({"tenant_id": tenant_id}).to_list()
    }
    assert tags[old] is not None  # no list: the old attach rule tags it
    assert tags[new] is None  # an empty list covers nothing: attach rule not used


@pytest.mark.asyncio
async def test_a_duplicate_key_in_one_scope_does_not_stop_the_run(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    raced, other = f"raced-{uuid4()}", f"other-{uuid4()}"
    await _borrow(tenant_id, raced, "2")
    await _borrow(tenant_id, other, "5")
    original_save = Invoice.save
    state = {"raced": False}

    async def save(self: Invoice, *args: object, **kwargs: object) -> Invoice:
        if self.user_id == raced and not state["raced"]:
            state["raced"] = True  # another run saves the same invoice first
            await Invoice(
                tenant_id=self.tenant_id,
                user_id=self.user_id,
                period_jalali=self.period_jalali,
                coin_amount=self.coin_amount,
                irr_amount=self.irr_amount,
                due_date=self.due_date,
                meta_data=self.meta_data,
            ).insert()
        return await original_save(self, *args, **kwargs)

    monkeypatch.setattr(Invoice, "save", save)

    result = await _run(tenant_id, REFERENCE)

    invoices = await _invoices(tenant_id)
    assert sorted((i.user_id == raced, i.coin_amount) for i in invoices) == [
        (False, Decimal(5)),
        (True, Decimal(2)),
    ]
    assert result["issued"] == 1  # the other scope was still invoiced
    assert result["skipped"] == 1  # the raced scope: the other run's invoice stands


@pytest.mark.asyncio
async def test_invoice_responses_do_not_expose_debt_row_ids(
    authenticated_client: object, constants: object
) -> None:
    invoice = await Invoice(
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_1,
        period_jalali="1405/09",
        coin_amount=Decimal(2),
        irr_amount=Decimal(2000),
        due_date=datetime(2026, 12, 1),
        meta_data={
            "enrollment_ids": ["row-a", "row-b"],
            "enrollment_coins": ["1", "1"],
            "note": "kept",
        },
    ).save()
    try:
        detail = await authenticated_client.get(f"/invoices/{invoice.uid}")
        listing = await authenticated_client.get("/invoices?limit=50")
    finally:
        await invoice.delete()

    assert detail.status_code == 200, detail.text
    listed = next(i for i in listing.json()["items"] if i["uid"] == invoice.uid)
    for body in (detail.json(), listed):
        assert "row-a" not in str(body)
        assert "enrollment_ids" not in str(body)
        assert "enrollment_coins" not in str(body)
        assert body["meta_data"] == {"note": "kept"}


# --- Recovery decides "does this row still owe" from the database, not Redis ---

FAR_FUTURE_TS = 10**13  # a cache entry no later usage write can replace


async def _stale_cache(row: Enrollment, bundles: list | None) -> None:
    from apps.enrollment import leftover_cache

    await leftover_cache.set_many({row.uid: (FAR_FUTURE_TS, bundles)})


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_says", ["no usage", "untouched"])
async def test_recovery_tags_a_row_that_owes_in_the_database_whatever_the_cache_says(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, cache_says: str
) -> None:
    # In the database the 3 coins are spent (debt 3). A stale cache entry says
    # the row was never used / still holds all its coins, i.e. no debt.
    from apps.enrollment.schemas import Bundle

    (row,) = await _crash_with_rows(tenant_id, monkeypatch, ["3"])
    await _stale_cache(
        row, None if cache_says == "no usage" else [Bundle(asset="coin", quota=3)]
    )

    await _run(tenant_id, REFERENCE)

    (invoice,) = await _invoices(tenant_id)
    assert (await Enrollment.get_by_uid(row.uid)).invoice_id == invoice.uid
    assert invoice.coin_amount == Decimal(3)


@pytest.mark.asyncio
async def test_recovery_alerts_for_a_row_the_database_says_is_paid_back_despite_cache(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # In the database a reversal restored the coins (debt 0). A stale cache
    # entry still says they are spent (debt 3).
    from apps.enrollment.schemas import Bundle
    from apps.usage.models import Usage
    from apps.usage.schemas import UsageConsumption

    (row,) = await _crash_with_rows(tenant_id, monkeypatch, ["3"])
    await Usage(
        tenant_id=tenant_id,
        user_id=row.user_id,
        asset="coin",
        amount=Decimal(3),
        idempotency_key=f"reversal-{uuid4()}",
        consumptions=[
            UsageConsumption(
                enrollment_id=row.uid,
                amount=Decimal(-3),
                leftover_bundles=[Bundle(asset="coin", quota=3)],
            )
        ],
    ).save()
    await _stale_cache(row, [Bundle(asset="coin", quota=0)])

    await _run(tenant_id, REFERENCE)

    (invoice,) = await _invoices(tenant_id)
    assert (await Enrollment.get_by_uid(row.uid)).invoice_id is None
    _unchanged(invoice, "3")
    assert [w["coins"] for w in _not_owed_warnings(caplog)] == ["3"]


@pytest.mark.asyncio
async def test_a_scope_with_a_row_list_too_big_is_skipped_loudly_not_issued(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import sentry_sdk

    from apps.billing import invoice_services

    big, small = f"big-{uuid4()}", f"small-{uuid4()}"
    for _ in range(4):  # ~4 x 53 bytes of ids and coins > the fake 100-byte limit
        await _borrow(tenant_id, big, "1")
    await _borrow(tenant_id, small, "2")  # ~53 bytes: fits
    monkeypatch.setattr(invoice_services, "MAX_ROW_LIST_BYTES", 100)
    sent: list[tuple] = []
    monkeypatch.setattr(
        sentry_sdk, "capture_message", lambda *args, **kwargs: sent.append(args)
    )

    result = await _run(tenant_id, REFERENCE)

    # No invoice for the big scope, no tag, and no fallback rule; the run goes on.
    assert (result["issued"], result["skipped"]) == (1, 1)
    assert [i.user_id for i in await _invoices(tenant_id)] == [small]
    rows = await Enrollment.find({"tenant_id": tenant_id, "user_id": big}).to_list()
    assert {row.invoice_id for row in rows} == {None}
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any(
        "invoice.issue.row_list_too_large" in e.getMessage()
        and tenant_id in e.getMessage()
        and "rows=4" in e.getMessage()
        for e in errors
    )
    assert sent == [("invoice.issue.row_list_too_large", "error")]

    # Next run, with room: the scope is invoiced, once, with its list.
    monkeypatch.setattr(invoice_services, "MAX_ROW_LIST_BYTES", 8_000_000)
    again = await _run(tenant_id, REFERENCE)
    assert again["issued"] == 1
    big_invoice = next(i for i in await _invoices(tenant_id) if i.user_id == big)
    assert big_invoice.coin_amount == Decimal(4)
    assert len(big_invoice.meta_data["enrollment_ids"]) == 4


@pytest.mark.asyncio
async def test_a_failing_alert_blocks_tagging_and_the_scope_is_retried(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import sentry_sdk

    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await _settle(rows[0])  # 3 coins no longer owed
    other = f"other-{uuid4()}"
    await _borrow(tenant_id, other, "5")  # another scope, billed meanwhile

    def broken(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("sentry down")

    monkeypatch.setattr(sentry_sdk, "capture_message", broken)

    result = await _run(tenant_id, REFERENCE)

    assert result["issued"] == 1  # the other scope still gets its invoice
    mine = [i for i in await _invoices(tenant_id) if i.user_id != other]
    assert len(mine) == 1  # no second invoice for the interrupted scope
    for row in rows:  # nothing was tagged: the alert is part of the decision
        assert (await Enrollment.get_by_uid(row.uid)).invoice_id is None
    assert "invoice.recovery.alert_failed" in caplog.text

    monkeypatch.undo()  # Sentry is back
    await _run(tenant_id, REFERENCE)

    assert (await Enrollment.get_by_uid(rows[1].uid)).invoice_id == mine[0].uid
    assert (await Enrollment.get_by_uid(rows[0].uid)).invoice_id is None
    assert [w["coins"] for w in _not_owed_warnings(caplog)][-1] == "3"


@pytest.mark.asyncio
async def test_a_partial_repayment_is_alerted_before_the_row_is_tagged(
    tenant_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import sentry_sdk

    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await rows[0].set({"meta_data": {"settled_debt": "1"}})  # 2 of 3 still owed

    def broken(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("sentry down")

    monkeypatch.setattr(sentry_sdk, "capture_message", broken)
    await _run(tenant_id, REFERENCE)
    assert (await Enrollment.get_by_uid(rows[0].uid)).invoice_id is None  # not tagged

    monkeypatch.undo()
    await _run(tenant_id, REFERENCE)
    await _run(tenant_id, REFERENCE)

    (invoice,) = await _invoices(tenant_id)
    assert (await Enrollment.get_by_uid(rows[0].uid)).invoice_id == invoice.uid
    delivered = [w for w in _not_owed_warnings(caplog) if w["over_debt"] == "1"]
    assert len(delivered) >= 2  # failed attempt, then the delivered one
    # Once tagged the row is not looked at again: no further alerts (documented).
    assert _not_owed_warnings(caplog)[-1]["over_debt"] == "1"


@pytest.mark.asyncio
async def test_row_lists_are_compact_and_aligned(tenant_id: str) -> None:
    user = f"user-{uuid4()}"
    await _borrow(tenant_id, user, "3")
    await _borrow(tenant_id, user, "1.5")

    await _run(tenant_id, REFERENCE)

    (invoice,) = await _invoices(tenant_id)
    ids, coins = (
        invoice.meta_data["enrollment_ids"],
        invoice.meta_data["enrollment_coins"],
    )
    assert isinstance(coins, list)  # parallel list, no per-row dict
    assert len(ids) == len(coins) == 2
    assert sorted(Decimal(c) for c in coins) == [Decimal("1.5"), Decimal(3)]


# --- The log line is the independent signal; the row-list estimate is generous ---


@pytest.mark.asyncio
@pytest.mark.parametrize("sentry", ["raises", "queues_and_drops"])
async def test_the_log_line_is_written_even_when_sentry_delivery_fails(
    tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sentry: str,
) -> None:
    # "raises": the capture fails at once (the alert is retried, nothing tagged).
    # "queues_and_drops": the capture is accepted and the background delivery
    # fails later, which nothing in the process can see.
    import sentry_sdk

    rows = await _crash_with_rows(tenant_id, monkeypatch, ["3", "1"])
    await rows[0].set({"meta_data": {"settled_debt": "1"}})  # 2 of 3 still owed
    queued: list[str] = []

    def capture(message: str, *_args: object, **_kwargs: object) -> None:
        if sentry == "raises":
            raise ConnectionError("transport down")
        queued.append(message)  # accepted; delivery fails in a background thread

    monkeypatch.setattr(sentry_sdk, "capture_message", capture)

    await _run(tenant_id, REFERENCE)

    warnings = _not_owed_warnings(caplog)
    assert len(warnings) == 1  # written synchronously, before the capture
    assert (warnings[0]["over_debt"], warnings[0]["rows"]) == ("1", "0")
    tagged = (await Enrollment.get_by_uid(rows[0].uid)).invoice_id is not None
    assert tagged == (sentry == "queues_and_drops")


def test_the_row_list_estimate_is_an_upper_bound_of_the_real_size() -> None:
    import bson

    from apps.billing import invoice_services

    # The review's measurement: 150,943 UUID-length ids with one-character
    # coins were 9,287,254 bytes of BSON against a plain estimate of 7,999,979.
    covered = [(str(uuid4()), "1") for _ in range(150_943)]
    real = len(
        bson.encode({"ids": [i for i, _ in covered], "coins": [c for _, c in covered]})
    )

    estimate = invoice_services._estimated_bytes(covered)

    assert estimate >= real
    with pytest.raises(invoice_services.RowListTooLarge):
        invoice_services._row_lists(covered)
    assert invoice_services._row_lists(covered[:100_000])
