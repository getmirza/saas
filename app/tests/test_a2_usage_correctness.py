"""
Step A-2 of docs/finance/PLAN_2026-10.md (saas rows).

1. One enrollment is never drawn twice in one usage (personal workspace,
   ``workspace_id == user_id``; happened 7 times in production).
2. Two concurrent usages are both fully deducted (no lost update).
3. One debt never appears on two monthly invoices.
4. While debt is overdue the quota snapshot says nothing is available, so a
   caller's pre-check refuses the job instead of doing it for free.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from apps.billing.invoice_models import Invoice
from apps.billing.invoice_services import issue_monthly_invoices
from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import build_billing_snapshot, outstanding_debt
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage


@pytest.fixture
async def tenant() -> AsyncGenerator[str]:
    """A fresh postpaid tenant, cleaned up afterwards."""
    tenant_id = f"tenant-{uuid4()}"
    config = await Configuration(
        tenant_id=tenant_id,
        billing_mode="postpaid",
        default_credit_limit=Decimal("100"),
    ).save()
    yield tenant_id
    for model in (Usage, Enrollment, Invoice):
        for item in await model.find({"tenant_id": tenant_id}).to_list():
            await item.delete()
    await config.delete()


async def _coins(tenant_id: str, user_id: str, quota: str, **kwargs: object) -> str:
    enrollment = Enrollment(
        tenant_id=tenant_id,
        user_id=user_id,
        status="active",
        price=0,
        acquisition_type="gifted",
        start_at=datetime.now() - timedelta(minutes=1),
        bundles=[{"asset": "coin", "quota": Decimal(quota)}],
        **kwargs,
    )
    await enrollment.save()
    return enrollment.uid


def _drawn(usage: Usage) -> dict[str, Decimal]:
    drawn: dict[str, Decimal] = {}
    for consumption in usage.consumptions:
        drawn[consumption.enrollment_id] = (
            drawn.get(consumption.enrollment_id, Decimal(0)) + consumption.amount
        )
    return drawn


async def _leftover(enrollment_id: str) -> Decimal:
    enrollment = await Enrollment.get_by_uid(enrollment_id)
    return sum(
        b.quota for b in await enrollment.get_leftover_bundles() if b.asset == "coin"
    )


# 1. Double count ----------------------------------------------------------


async def test_personal_workspace_draws_each_enrollment_once(tenant: str) -> None:
    # Given: 5 coins stored the way mirza-bot's repair stores them,
    # workspace_id == user_id, and an 8-coin usage under that workspace.
    user_id = f"user-{uuid4()}"
    pack = await _coins(tenant, user_id, "5", workspace_id=user_id)

    usage = await create_usage(
        tenant_id=tenant,
        user_id=user_id,
        workspace_id=user_id,
        asset="coin",
        amount=Decimal("8"),
        borrow=True,
    )
    await usage.save()

    # Then: the pack gives its 5 once and the other 3 become debt.
    drawn = _drawn(usage)
    assert drawn[pack] == Decimal("5")
    assert sum(drawn.values()) == Decimal("8")
    assert len(usage.consumptions) == len(drawn)
    debt = await outstanding_debt(tenant_id=tenant, user_id=user_id, asset="coin")
    assert debt == Decimal("3")


async def test_team_workspace_falls_back_to_personal_packs_once(tenant: str) -> None:
    # Given: a team pool of 2 and a personal pack of 4, 5-coin usage.
    user_id = f"user-{uuid4()}"
    team = await _coins(tenant, user_id, "2", workspace_id=f"ws-{uuid4()}")
    personal = await _coins(tenant, user_id, "4")
    team_ws = (await Enrollment.get_by_uid(team)).workspace_id

    usage = await create_usage(
        tenant_id=tenant,
        user_id=user_id,
        workspace_id=team_ws,
        asset="coin",
        amount=Decimal("5"),
        borrow=True,
    )
    await usage.save()

    # Then: 2 from the pool, 3 from the personal pack, nothing twice.
    assert _drawn(usage) == {team: Decimal("2"), personal: Decimal("3")}
    assert await _leftover(personal) == Decimal("1")


# 2. Concurrent usages -----------------------------------------------------


@pytest.fixture
def interleave(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Yield to the event loop right after leftovers are read, so two requests
    in flight both read before either writes (what real traffic does).
    """
    original = Enrollment.get_leftover_bundles_map.__func__

    async def slow(cls: type[Enrollment], enrollments: list, **kwargs: object) -> dict:
        result = await original(cls, enrollments, **kwargs)
        await asyncio.sleep(0.05)
        return result

    monkeypatch.setattr(Enrollment, "get_leftover_bundles_map", classmethod(slow))


async def test_concurrent_usages_are_both_deducted(
    tenant: str,
    authenticated_client: httpx.AsyncClient,
    interleave: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The API client acts for tenant_id_1; point this test at our tenant.
    from fastapi_mongo_base.utils import usso_routes
    from usso import UserData

    user_id = f"user-{uuid4()}"
    service = UserData(sub=f"svc-{uuid4()}", tenant_id=tenant, scopes=["*:*"])

    async def get_user(  # ruff: ignore[unused-async] -- replaces an async method
        self: object, request: object, **kwargs: object
    ) -> UserData:
        return service

    monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", get_user)
    pack = await _coins(tenant, user_id, "10")

    # When: two usages of 3 and 4 coins arrive at the same time.
    responses = await asyncio.gather(
        authenticated_client.post(
            "/usages", json={"user_id": user_id, "asset": "coin", "amount": "3"}
        ),
        authenticated_client.post(
            "/usages", json={"user_id": user_id, "asset": "coin", "amount": "4"}
        ),
    )

    # Then: both succeed and 7 coins in total left the pack.
    assert [r.status_code for r in responses] == [201, 201], [
        r.text for r in responses
    ]
    assert await _leftover(pack) == Decimal("3")


async def test_concurrent_borrows_are_both_recorded_as_debt(
    tenant: str,
    authenticated_client: httpx.AsyncClient,
    interleave: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi_mongo_base.utils import usso_routes
    from usso import UserData

    user_id = f"user-{uuid4()}"
    service = UserData(sub=f"svc-{uuid4()}", tenant_id=tenant, scopes=["*:*"])

    async def get_user(  # ruff: ignore[unused-async] -- replaces an async method
        self: object, request: object, **kwargs: object
    ) -> UserData:
        return service

    monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", get_user)
    await _coins(tenant, user_id, "2")

    # When: 3 and 4 coins against a 2-coin pack, concurrently.
    responses = await asyncio.gather(*(
        authenticated_client.post(
            "/usages", json={"user_id": user_id, "asset": "coin", "amount": amount}
        )
        for amount in ("3", "4")
    ))

    # Then: 2 came from the pack and 5 became debt; nothing was free.
    assert [r.status_code for r in responses] == [201, 201]
    debt = await outstanding_debt(tenant_id=tenant, user_id=user_id, asset="coin")
    assert debt == Decimal("5")


async def test_a_borrow_is_not_blocked_by_peers_that_keep_borrowing(
    tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Production, SAAS-D: one postpaid account sent many small charges at once.
    Each charge opens a new credit entry, so a waiting charge saw a new lock
    key on every try and gave up with 503 "keep changing".
    """
    from apps.enrollment.services import borrow_enrollment
    from apps.usage import usage_lock
    from apps.usage.services import record_usage

    user_id = f"user-{uuid4()}"
    original_hold = usage_lock.hold

    @asynccontextmanager
    async def hold_after_a_peer(keys: object) -> AsyncGenerator[None]:
        # A peer charge for the same user finishes just before we get the
        # leases, every time (what a busy account does).
        await borrow_enrollment(tenant, user_id, "coin", Decimal(1))
        async with original_hold(keys):
            yield

    monkeypatch.setattr(usage_lock, "hold", hold_after_a_peer)

    # When: a charge with no coins left is recorded.
    usage = await record_usage(
        tenant_id=tenant, user_id=user_id, asset="coin", amount=Decimal(1), borrow=True
    )

    # Then: it is saved on the first try, as debt.
    assert usage.id is not None
    assert sum(c.amount for c in usage.consumptions) == Decimal(1)


# 3. Invoices --------------------------------------------------------------


async def test_unpaid_debt_is_not_invoiced_again_next_month(tenant: str) -> None:
    user_id = f"user-{uuid4()}"
    now = datetime.now()

    async def borrow(amount: str) -> str:
        usage = await create_usage(
            tenant_id=tenant,
            user_id=user_id,
            asset="coin",
            amount=Decimal(amount),
            borrow=True,
        )
        await usage.save()
        return usage.consumptions[0].enrollment_id

    # Given: month 1 debt of 2.5 is invoiced and stays unpaid.
    first_debt = await borrow("2.5")
    await issue_monthly_invoices(reference=now, tenant_id=tenant, force=True)
    first = await Invoice.find_one({"tenant_id": tenant})
    first_due = (await Enrollment.get_by_uid(first_debt)).due_date

    # When: 1.5 more is borrowed and next month's run happens.
    await borrow("1.5")
    second_run = await issue_monthly_invoices(
        reference=now + timedelta(days=35), tenant_id=tenant, force=True
    )

    # Then: the new invoice covers only the new 1.5; the old debt keeps the
    # old invoice and its due date.
    invoices = await Invoice.find({"tenant_id": tenant}).sort("created_at").to_list()
    assert second_run["issued"] == 1
    assert [i.coin_amount for i in invoices] == [Decimal("2.5"), Decimal("1.5")]
    assert invoices[0].uid == first.uid
    assert (await Enrollment.get_by_uid(first_debt)).due_date == first_due

    # And: with no new debt, the month after issues nothing.
    third_run = await issue_monthly_invoices(
        reference=now + timedelta(days=70), tenant_id=tenant, force=True
    )
    assert third_run["issued"] == 0
    assert await Invoice.find({"tenant_id": tenant}).count() == 2


# 4. Overdue pre-check -----------------------------------------------------


async def test_overdue_snapshot_offers_nothing_even_with_coins_left(
    tenant: str,
) -> None:
    # Given: 10 coins left, and a debt whose due date has passed.
    user_id = f"user-{uuid4()}"
    usage = await create_usage(
        tenant_id=tenant,
        user_id=user_id,
        asset="coin",
        amount=Decimal("2"),
        borrow=True,
    )
    await usage.save()
    borrowed = await Enrollment.get_by_uid(usage.consumptions[0].enrollment_id)
    borrowed.due_date = datetime.now() - timedelta(days=1)
    await borrowed.save()
    # Saved directly, so no settlement side effect pays the debt.
    await _coins(tenant, user_id, "10")

    snapshot = await build_billing_snapshot(
        tenant_id=tenant, asset="coin", user_id=user_id
    )

    # Then: the snapshot agrees with create_usage, which refuses everything.
    assert snapshot.overdue is True
    assert snapshot.available == Decimal(0)
    assert snapshot.quota == Decimal(0)
    with pytest.raises(Exception) as refused:
        await create_usage(
            tenant_id=tenant, user_id=user_id, asset="coin", amount=Decimal("1")
        )
    assert getattr(refused.value, "error_code", None) == "overdue_debt"


# Review findings ----------------------------------------------------------


async def _borrow(tenant_id: str, user_id: str, amount: str) -> str:
    usage = await create_usage(
        tenant_id=tenant_id,
        user_id=user_id,
        asset="coin",
        amount=Decimal(amount),
        borrow=True,
    )
    await usage.save()
    return usage.consumptions[0].enrollment_id


async def test_paying_an_invoice_pays_its_own_debt_first(tenant: str) -> None:
    from apps.billing.settlement import settle_borrowed_debt

    # Given: debt 2.5 on invoice X, then debt 1.5 on invoice Y.
    user_id = f"user-{uuid4()}"
    now = datetime.now()
    old_debt = await _borrow(tenant, user_id, "2.5")
    await issue_monthly_invoices(reference=now, tenant_id=tenant, force=True)
    new_debt = await _borrow(tenant, user_id, "1.5")
    await issue_monthly_invoices(
        reference=now + timedelta(days=35), tenant_id=tenant, force=True
    )
    newest = await Invoice.find_one({
        "tenant_id": tenant, "coin_amount": Decimal("1.5")
    })

    # When: the user pays invoice Y.
    settled = await settle_borrowed_debt(
        tenant_id=tenant,
        user_id=user_id,
        asset="coin",
        amount=Decimal("1.5"),
        invoice_id=newest.uid,
    )

    # Then: Y's debt is paid and X's debt is untouched.
    assert settled == Decimal("1.5")
    assert (await Enrollment.get_by_uid(new_debt)).paid_at not in (None, False)
    assert (await Enrollment.get_by_uid(old_debt)).paid_at in (None, False)
    assert await outstanding_debt(
        tenant_id=tenant, user_id=user_id, asset="coin"
    ) == Decimal("2.5")


async def test_debt_that_reads_zero_at_issue_goes_on_the_next_invoice(
    tenant: str,
) -> None:
    from apps.enrollment.services import borrow_enrollment
    from apps.usage.schemas import UsageConsumption

    user_id = f"user-{uuid4()}"
    now = datetime.now()
    # Given: a borrowed debt saved but its usage not yet saved (reads 0),
    # next to a normal debt of 2, when the monthly run happens.
    await _borrow(tenant, user_id, "2")
    in_flight = await borrow_enrollment(tenant, user_id, "coin", Decimal("3"))
    await issue_monthly_invoices(reference=now, tenant_id=tenant, force=True)

    # When: the usage lands, and next month's run happens.
    await Usage(
        tenant_id=tenant,
        user_id=user_id,
        asset="coin",
        amount=Decimal("3"),
        consumptions=[
            UsageConsumption(
                enrollment_id=in_flight.uid, amount=Decimal("3"), leftover_bundles=[]
            )
        ],
    ).save()
    await issue_monthly_invoices(
        reference=now + timedelta(days=35), tenant_id=tenant, force=True
    )

    # Then: every coin of debt is on exactly one invoice.
    invoices = await Invoice.find({"tenant_id": tenant}).sort("created_at").to_list()
    assert [i.coin_amount for i in invoices] == [Decimal("2"), Decimal("3")]


async def test_settlement_waits_for_a_usage_in_flight(tenant: str) -> None:
    from apps.billing.settlement import settle_borrowed_debt
    from apps.usage import usage_lock

    user_id = f"user-{uuid4()}"
    await _borrow(tenant, user_id, "3")

    # Given: a usage for this user holds its lease.
    async with usage_lock.hold({f"{tenant}:user:{user_id}"}):
        settling = asyncio.create_task(
            settle_borrowed_debt(
                tenant_id=tenant, user_id=user_id, asset="coin", amount=Decimal("3")
            )
        )
        await asyncio.sleep(0.2)
        # Then: the settlement has not read the debt yet.
        assert not settling.done()

    assert await settling == Decimal("3")
