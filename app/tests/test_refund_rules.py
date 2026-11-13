"""
The owner's three rules for refunds that cannot simply restore a debt (saas PR #11).

1. A charge already on an issued invoice: the invoice and the debt stay as they
   are. A credit note reduces the NEXT invoice of that user, once.
2. A charge the user already paid: the coins go to the user's wallet as
   available coins (no money moves).
3. A pack that expired: the active pack of the user gets the coins; with no
   active pack the original pack is credited and a warning is logged.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from apps.billing.invoice_models import Invoice
from apps.billing.invoice_services import issue_monthly_invoices
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType
from apps.usage import refunds
from apps.usage.models import Usage
from tests.conftest import uid
from tests.test_cancel_restores_balance import (
    USER,
    _cancel,
    _charge,
    _invoice_of,
    _pack,
    _settle,
    _snapshot,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture

tenant = tenant_fixture


@pytest.fixture
async def billing_rows(tenant: str) -> AsyncGenerator[None]:
    async def wipe() -> None:
        for model in (Invoice,):
            query = {"tenant_id": tenant, "user_id": USER}
            for row in await model.find(query).to_list():
                await row.delete()

    await wipe()
    yield
    await wipe()


# ---------------------------------------------------------------- rule 1
# Credit notes are not in this PR (they need a durable refund plan and lock
# fencing first). An invoiced charge is recorded and flagged for manual credit.


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_refund_of_an_invoiced_charge_is_recorded_and_flagged(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    usage = await _charge(tenant, "4.5", 96001)
    await issue_monthly_invoices(tenant_id=tenant, force=True)
    entry, invoice = await _invoice_of(usage)

    with caplog.at_level(logging.WARNING, logger=refunds.__name__):
        response = await _cancel_raw(authenticated_client, usage)
    reversal = response.json()

    kept = reversal["meta_data"]["refund_not_given_back"][entry.uid]
    assert (kept["amount"], kept["reason"], kept["invoice_id"]) == (
        "4.5",
        "invoiced",
        invoice.uid,
    )
    assert reversal["meta_data"]["manual_credit_needed"] is True
    _, same = await _invoice_of(usage)
    assert (same.coin_amount, same.status) == (Decimal("4.5"), "pending")
    assert (await _snapshot(tenant))[1] == Decimal("4.5")  # debt unchanged
    messages = [r.getMessage() for r in caplog.records]
    [warning] = [m for m in messages if "usage.cancel_manual_credit_needed" in m]
    assert response.headers["X-Trace-ID"] in warning
    assert invoice.uid in warning
    # No credit-note collection, no invoice change on a repeat cancel.
    await _cancel(authenticated_client, usage)
    assert (await _snapshot(tenant))[1] == Decimal("4.5")


# ---------------------------------------------------------------- rule 2


async def _wallet_packs(tenant_id: str) -> list[Enrollment]:
    return await Enrollment.find({
        "tenant_id": tenant_id,
        "user_id": USER,
        "acquisition_type": AcquisitionType.gifted,
        "is_deleted": False,
    }).to_list()


@pytest.mark.asyncio
async def test_refund_of_a_paid_charge_goes_to_the_wallet(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 96101)
    await _settle(tenant, "4.5")

    await _cancel(authenticated_client, usage)
    await _cancel(authenticated_client, usage)  # repeat: nothing more

    (wallet,) = await _wallet_packs(tenant)
    assert wallet.bundles[0].quota == Decimal("4.5")
    assert wallet.price == 0
    assert await _snapshot(tenant) == (Decimal("4.5"), Decimal(0), Decimal("104.5"))
    # The coins are plain available coins: a new charge uses them, no debt.
    again = await _charge(tenant, "4.5", 96102)
    assert again.consumptions[0].enrollment_id == wallet.uid
    assert await _snapshot(tenant) == (Decimal(0), Decimal(0), Decimal(100))


@pytest.mark.asyncio
async def test_refund_of_a_partly_paid_charge_clears_debt_and_pays_the_rest_to_wallet(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 96103)
    await _settle(tenant, "1")

    await _cancel(authenticated_client, usage)

    (wallet,) = await _wallet_packs(tenant)
    assert wallet.bundles[0].quota == Decimal(1)
    assert await _snapshot(tenant) == (Decimal(1), Decimal(0), Decimal(101))


# ---------------------------------------------------------------- rule 3


async def _expire(pack: Enrollment) -> None:
    await pack.set({"expire_at": datetime.now() - timedelta(minutes=1)})


async def _cancel_raw(client: httpx.AsyncClient, usage: Usage) -> httpx.Response:
    response = await client.post(f"/usages/{usage.uid}/cancel")
    assert response.status_code == 200, response.text
    return response


async def _leftover(pack: Enrollment) -> Decimal:
    fresh = await Enrollment.find_one({"uid": pack.uid})
    return sum((b.quota for b in await fresh.get_leftover_bundles()), Decimal(0))


@pytest.mark.asyncio
async def test_refund_on_an_expired_pack_goes_to_the_active_pack(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96201)
    await _expire(old)
    active = await _pack(tenant, "5", expire_at=datetime.now() + timedelta(days=3))

    reversal = await _cancel(authenticated_client, usage)

    assert await _leftover(active) == Decimal(7)
    assert await _leftover(old) == Decimal(0)  # not credited
    assert [c["enrollment_id"] for c in reversal["consumptions"]] == [active.uid]
    assert (await _snapshot(tenant))[0] == Decimal(7)
    await _cancel(authenticated_client, usage)
    assert await _leftover(active) == Decimal(7)  # repeat cancel: once


@pytest.mark.asyncio
async def test_with_several_active_packs_the_one_expiring_soonest_gets_it(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96202)
    await _expire(old)
    never = await _pack(tenant, "1")
    later = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=30))
    soon = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=2))

    await _cancel(authenticated_client, usage)

    assert [await _leftover(p) for p in (never, later, soon)] == [
        Decimal(1),
        Decimal(1),
        Decimal(3),
    ]


@pytest.mark.asyncio
async def test_with_no_active_pack_the_original_is_credited_and_a_warning_is_logged(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96203)
    await _expire(old)

    with caplog.at_level(logging.WARNING, logger=refunds.__name__):
        response = await _cancel_raw(authenticated_client, usage)

    assert await _leftover(old) == Decimal(2)  # current behaviour
    trace_id = response.headers["X-Trace-ID"]
    messages = [r.getMessage() for r in caplog.records]
    warnings = [m for m in messages if "no_active_pack" in m]
    assert len(warnings) == 1
    assert trace_id in warnings[0]
    assert usage.uid in warnings[0]


@pytest.mark.asyncio
async def test_an_unexpired_pack_is_still_credited_directly(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    pack = await _pack(tenant, "5", expire_at=datetime.now() + timedelta(days=1))
    other = await _pack(tenant, "5", expire_at=datetime.now() + timedelta(hours=2))
    usage = await _charge(tenant, "2", 96204)
    drawn = usage.consumptions[0].enrollment_id

    await _cancel(authenticated_client, usage)

    assert await _leftover(pack) == Decimal(5)
    assert await _leftover(other) == Decimal(5)
    assert drawn in {pack.uid, other.uid}


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_two_cancels_at_once_make_one_wallet_pack(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    paid = await _charge(tenant, "2", 96302)
    await _settle(tenant, "2")
    invoiced = await _charge(tenant, "4.5", 96301)
    await issue_monthly_invoices(tenant_id=tenant, force=True)

    await asyncio.gather(
        *(
            _cancel(authenticated_client, usage)
            for usage in (invoiced, invoiced, paid, paid)
        )
    )

    assert len(await _wallet_packs(tenant)) == 1
    assert (await _snapshot(tenant))[1] == Decimal("4.5")


@pytest.mark.asyncio
async def test_a_retry_after_a_crash_tops_up_the_wallet_to_the_full_paid_amount(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    Charge 4.5, pay 1, the refund made a 1-coin wallet pack and crashed before
    the reversal was saved. Then the user pays the other 3.5 and the cancel is
    retried: the wallet must end with all 4.5 paid coins.
    """
    usage = await _charge(tenant, "4.5", 96401)
    entry = usage.consumptions[0].enrollment_id
    await _settle(tenant, "1")
    await refunds.grant_wallet_coins(
        tenant_id=tenant,
        user_id=USER,
        workspace_id=None,
        asset="coin",
        amount=Decimal(1),
        variant=None,
        key=f"refund-paid:cancel:{usage.uid}:{entry}",
    )
    await _settle(tenant, "3.5")

    await _cancel(authenticated_client, usage)
    await _cancel(authenticated_client, usage)

    packs = await _wallet_packs(tenant)
    assert sum(p.bundles[0].quota for p in packs) == Decimal("4.5")
    assert (await _snapshot(tenant))[:2] == (Decimal("4.5"), Decimal(0))


@pytest.mark.asyncio
async def test_a_wallet_pack_larger_than_the_plan_fails_loudly(tenant: str) -> None:
    key = "refund-paid:cancel:x:y"
    kwargs = {
        "tenant_id": tenant,
        "user_id": USER,
        "workspace_id": None,
        "asset": "coin",
        "variant": None,
        "key": key,
    }
    await refunds.grant_wallet_coins(amount=Decimal(5), **kwargs)

    with pytest.raises(refunds.RefundConflictError):
        await refunds.grant_wallet_coins(amount=Decimal(4), **kwargs)
    again = await refunds.grant_wallet_coins(amount=Decimal(5), **kwargs)  # same plan
    assert [p.bundles[0].quota for p in again] == [Decimal(5)]
    assert len(await _wallet_packs(tenant)) == 1


# ---------------------------------------------------------- billing owner


@pytest.mark.asyncio
async def test_a_personal_refund_never_goes_to_a_team_pack_of_the_user(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96501)
    await _expire(old)
    team = await _pack(
        tenant,
        "1",
        workspace_id=uid(96590),
        expire_at=datetime.now() + timedelta(days=1),
    )
    personal = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=9))

    await _cancel(authenticated_client, usage)

    assert await _leftover(team) == Decimal(1)
    assert await _leftover(personal) == Decimal(3)


@pytest.mark.asyncio
async def test_a_personal_refund_with_only_a_team_pack_falls_back_with_a_warning(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96502)
    await _expire(old)
    team = await _pack(tenant, "1", workspace_id=uid(96591))

    with caplog.at_level(logging.WARNING, logger=refunds.__name__):
        await _cancel(authenticated_client, usage)

    assert await _leftover(team) == Decimal(1)
    assert await _leftover(old) == Decimal(2)
    assert any("no_active_pack" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_team_refund_stays_in_its_own_team(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    mine, other = uid(96592), uid(96593)
    old = await _pack(
        tenant,
        "2",
        workspace_id=mine,
        expire_at=datetime.now() + timedelta(hours=1),
    )
    usage = await _charge(tenant, "2", 96503, workspace_id=mine)
    await _expire(old)
    personal_sooner = await _pack(
        tenant, "1", expire_at=datetime.now() + timedelta(hours=5)
    )
    other_team_sooner = await _pack(
        tenant,
        "1",
        workspace_id=other,
        expire_at=datetime.now() + timedelta(hours=6),
    )
    my_team = await _pack(
        tenant, "1", workspace_id=mine, expire_at=datetime.now() + timedelta(days=9)
    )

    await _cancel(authenticated_client, usage)

    assert await _leftover(personal_sooner) == Decimal(1)
    assert await _leftover(other_team_sooner) == Decimal(1)
    assert await _leftover(my_team) == Decimal(3)


# ------------------------------------------------- expiry at commit, ties


@pytest.mark.asyncio
async def test_equal_expiry_is_broken_by_pack_id(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96601)
    await _expire(old)
    same = datetime.now() + timedelta(days=3)
    packs = [await _pack(tenant, "1", expire_at=same) for _ in range(3)]

    await _cancel(authenticated_client, usage)

    winner = min(packs, key=lambda p: p.uid)
    assert [await _leftover(p) for p in packs] == [
        Decimal(3) if p.uid == winner.uid else Decimal(1) for p in packs
    ]


@pytest.mark.asyncio
async def test_a_target_that_expires_before_commit_is_replaced(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96602)
    await _expire(old)
    soon = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=1))
    later = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=9))
    original = refunds.find_active_pack
    calls: list[str] = []

    async def expiring(**kwargs: object) -> Enrollment | None:
        found = await original(**kwargs)
        if not calls:  # the first pick ends right after it was chosen
            calls.append(found.uid)
            await found.set({"expire_at": datetime.now() - timedelta(seconds=1)})
        return found

    monkeypatch.setattr(refunds, "find_active_pack", expiring)

    await _cancel(authenticated_client, usage)

    assert calls == [soon.uid]
    assert await _leftover(soon) == Decimal(1)  # expired: not credited
    assert await _leftover(later) == Decimal(3)


@pytest.mark.asyncio
async def test_when_every_target_expires_before_commit_the_original_is_credited(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 96603)
    await _expire(old)
    only = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=1))
    original = refunds.find_active_pack

    async def always_expiring(**kwargs: object) -> Enrollment | None:
        found = await original(**kwargs)
        if found is not None:
            await found.set({"expire_at": datetime.now() - timedelta(seconds=1)})
        return found

    monkeypatch.setattr(refunds, "find_active_pack", always_expiring)

    await _cancel(authenticated_client, usage)

    assert await _leftover(only) == Decimal(1)
    assert await _leftover(old) == Decimal(2)


@pytest.mark.asyncio
async def test_an_empty_workspace_id_counts_as_personal(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """PR #12 treats workspace_id "" and None alike: both are personal."""
    old = await _pack(
        tenant, "2", workspace_id="", expire_at=datetime.now() + timedelta(hours=1)
    )
    usage = await _charge(tenant, "2", 96701)
    await _expire(old)
    team = await _pack(tenant, "1", workspace_id=uid(96594))
    blank = await _pack(tenant, "1", workspace_id="")
    none = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=9))

    await _cancel(authenticated_client, usage)

    assert await _leftover(team) == Decimal(1)
    assert await _leftover(blank) + await _leftover(none) == Decimal(4)
