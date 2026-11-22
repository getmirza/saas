"""
The owner's three rules for refunds that cannot simply restore a debt (saas PR #11).

1. A charge already on an issued invoice: the invoice and the debt stay as they
   are; it is recorded and flagged for a manual credit (credit notes come in
   a later PR).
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
from apps.enrollment.schemas import AcquisitionType, Bundle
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
    # A repeat cancel changes nothing.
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


# ------------------------------------------------------- final review probes


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_a_partly_paid_then_invoiced_charge_splits_before_it_flags(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """Pay 1 of 4.5, invoice the other 3.5: 1 to the wallet, 3.5 flagged."""
    usage = await _charge(tenant, "4.5", 99801)
    await _settle(tenant, "1")
    await issue_monthly_invoices(tenant_id=tenant, force=True)
    entry, invoice = await _invoice_of(usage)

    result = await _cancel(authenticated_client, usage)

    kept = result["meta_data"]["refund_not_given_back"][entry.uid]
    assert (kept["amount"], kept["reason"], kept["invoice_id"]) == (
        "3.5",
        "invoiced",
        invoice.uid,
    )
    assert kept["manual_credit_needed"] == "true"
    assert Decimal(kept["wallet_amount"]) == Decimal(1)
    assert result["meta_data"]["manual_credit_needed"] is True
    wallets = await _wallet_packs(tenant)
    assert sum((p.bundles[0].quota for p in wallets), Decimal(0)) == Decimal(1)
    _, same = await _invoice_of(usage)
    assert same.coin_amount == Decimal("3.5")  # as issued: debt after the payment
    assert (await _snapshot(tenant))[1] == Decimal("3.5")  # debt unchanged


@pytest.mark.asyncio
async def test_redirected_coins_on_a_pack_are_not_treated_as_paid(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A 5-coin pack gets 2 redirected coins and all 7 are spent. Cancelling that
    usage must give all 7 back, no 2-coin wallet. After a crash before the
    reversal is saved and an expiry, the retry must not create value twice.
    """
    old = await _pack(tenant, "2")
    first = await _charge(tenant, "2", 99802)
    await _expire(old)
    target = await _pack(tenant, "5")
    await _cancel(authenticated_client, first)  # 2 coins redirected onto target
    second = await _charge(tenant, "7", 99803)
    original = Usage.save

    async def crash(self: Usage, *args: object, **kwargs: object) -> object:
        if self.idempotency_key == f"cancel:{second.uid}":
            raise RuntimeError("injected before the reversal is saved")
        return await original(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Usage, "save", crash)
        with pytest.raises(RuntimeError):
            await _cancel(authenticated_client, second)
    wallets = [
        p
        for p in await _wallet_packs(tenant)
        if (p.meta_data or {}).get("wallet_refund")
    ]
    assert wallets == []  # nothing was invented
    await _expire(target)
    await _pack(tenant, "1")

    await _cancel(authenticated_client, second)

    assert (await _snapshot(tenant))[0] == Decimal(8)  # 1 + the 7 refunded, once


@pytest.mark.asyncio
async def test_a_stray_wallet_from_an_earlier_attempt_fails_loudly(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """A wallet from an attempt that no longer matches the plan is not ignored."""
    usage = await _charge(tenant, "4.5", 99806)  # unpaid: the plan has no wallet
    entry = usage.consumptions[0].enrollment_id
    await refunds.grant_wallet_coins(
        tenant_id=tenant,
        user_id=USER,
        workspace_id=None,
        asset="coin",
        amount=Decimal(1),
        variant=None,
        key=f"refund-paid:cancel:{usage.uid}:{entry}",
    )

    response = await authenticated_client.post(f"/usages/{usage.uid}/cancel")

    assert response.status_code == 409
    assert (await _snapshot(tenant))[1] == Decimal("4.5")  # nothing was refunded


@pytest.mark.asyncio
async def test_a_pack_whose_workspace_is_the_users_own_id_is_personal(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """workspace_id == user_id is the personal workspace (as in PR #12)."""
    old = await _pack(tenant, "2", workspace_id=USER)
    usage = await _charge(tenant, "2", 99804)
    await _expire(old)
    active = await _pack(tenant, "1")  # personal, no workspace id

    await _cancel(authenticated_client, usage)

    assert await _leftover(active) == Decimal(3)


@pytest.mark.asyncio
async def test_a_crash_after_the_reversal_is_saved_is_repaired_by_the_retry(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reversal saved, cache update crashed: the retry publishes the leftover."""
    from apps.enrollment import leftover_cache

    usage = await _charge(tenant, "4.5", 99805)
    entry = usage.consumptions[0].enrollment_id
    original = leftover_cache.set_many

    async def crash(entries: dict) -> None:
        # The usage's own write-through is skipped once, like a Redis outage.
        if entry in entries and entries[entry][1] == [] and not crashed:
            return await original(entries)
        if entry in entries and entries[entry][1]:
            crashed.append(1)
            raise RuntimeError("injected after the reversal DB save, before the cache")
        return await original(entries)

    crashed: list[int] = []
    with monkeypatch.context() as m:
        m.setattr(leftover_cache, "set_many", crash)
        with pytest.raises(RuntimeError):
            await _cancel(authenticated_client, usage)
    assert crashed

    await _cancel(authenticated_client, usage)

    assert (await _snapshot(tenant))[1] == Decimal(0)


# --------------------------------------------------- sixth review: cache, scope


async def _left_db(pack_uid: str) -> Decimal:
    """Leftover from MongoDB only (latest usage), ignoring the Redis cache."""
    latest = await Usage.get_latest_leftovers([pack_uid])
    if pack_uid in latest:
        return sum((b.quota for b in latest[pack_uid][1]), Decimal(0))
    fresh = await Enrollment.find_one({"uid": pack_uid})
    return sum((b.quota for b in fresh.bundles), Decimal(0))


@pytest.mark.asyncio
async def test_a_crash_before_the_cache_write_cannot_make_a_new_spend_stale(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pack 10, spend 4, cancel dies after the DB write, spend 1, retry: 9."""
    from apps.enrollment import leftover_cache
    from apps.usage.services import create_usage

    pack = await _pack(tenant, "10")
    spent = await _charge(tenant, "4", 98201)
    await _leftover(pack)  # warm the cache with the lower balance (6)
    original = leftover_cache.set_many

    async def crash(entries: dict) -> bool:
        bundles = entries.get(pack.uid, (0, None))[1]
        if bundles and bundles[0].quota == Decimal(10):
            raise RuntimeError("died before the cache write")
        return await original(entries)

    with monkeypatch.context() as m:
        m.setattr(leftover_cache, "set_many", crash)
        with pytest.raises(RuntimeError):
            await _cancel(authenticated_client, spent)
    assert await _left_db(pack.uid) == Decimal(10)  # the reversal is in MongoDB

    again = await create_usage(
        tenant_id=tenant,
        user_id=USER,
        asset="coin",
        amount=Decimal(1),
        borrow=False,
        idempotency_key=uid(98202),
    )
    await again.save()
    await _cancel(authenticated_client, spent)  # the retry

    assert await _left_db(pack.uid) == Decimal(9)
    assert await _leftover(pack) == Decimal(9)  # and the cache agrees


@pytest.mark.asyncio
async def test_a_redis_error_on_the_reversal_write_is_not_swallowed(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    leftover_redis: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One Redis timeout on the write-through: the payment must see debt 0."""
    from apps.billing.settlement import settle_borrowed_debt

    usage = await _charge(tenant, "2", 98601)  # all on credit
    await _leftover(
        await Enrollment.find_one({"uid": usage.consumptions[0].enrollment_id})
    )
    real_pipeline = leftover_redis.pipeline
    state = {"fail": False}

    def flaky(*args: object, **kwargs: object) -> object:
        if state["fail"]:
            state["fail"] = False
            raise ConnectionError("redis timeout")
        return real_pipeline(*args, **kwargs)

    monkeypatch.setattr(leftover_redis, "pipeline", flaky)
    original_save = Usage.save

    async def arm(self: Usage, *args: object, **kwargs: object) -> object:
        if self.idempotency_key == f"cancel:{usage.uid}":
            state["fail"] = True
        return await original_save(self, *args, **kwargs)

    monkeypatch.setattr(Usage, "save", arm)

    response = await authenticated_client.post(f"/usages/{usage.uid}/cancel")

    # The single Redis error hits the write-through (swallowed there); the
    # cancel then clears the entries itself, so the request succeeds.
    assert response.status_code == 200
    applied = await settle_borrowed_debt(
        tenant_id=tenant, user_id=USER, asset="coin", amount=Decimal(2)
    )
    assert applied == Decimal(0)  # the refund already cleared the debt


@pytest.mark.asyncio
async def test_a_cancel_fails_retryably_when_the_cache_cannot_be_cleared(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.enrollment import leftover_cache

    usage = await _charge(tenant, "2", 98602)

    async def down(*args: object, **kwargs: object) -> bool:
        await asyncio.sleep(0)
        return False

    with monkeypatch.context() as m:
        m.setattr(leftover_cache, "invalidate", down)
        before = await authenticated_client.post(f"/usages/{usage.uid}/cancel")
    assert before.status_code == 503
    assert before.headers["retry-after"] == "5"  # the client is told when to retry
    assert before.json()["error_code"] == "cache_unavailable"
    assert await Usage.find_one({"idempotency_key": f"cancel:{usage.uid}"}) is None

    with monkeypatch.context() as m:  # written, then Redis breaks completely
        m.setattr(leftover_cache, "set_many", down)
        m.setattr(leftover_cache, "invalidate", down)
        original = leftover_cache.invalidate
        calls = {"n": 0}

        async def second_fails(ids: list[str]) -> bool:
            await asyncio.sleep(0)
            calls["n"] += 1
            return calls["n"] == 1

        m.setattr(leftover_cache, "invalidate", second_fails)
        after = await authenticated_client.post(f"/usages/{usage.uid}/cancel")
        del original
    assert after.status_code == 503  # saved, but not published: ask to retry
    assert await Usage.find_one({"idempotency_key": f"cancel:{usage.uid}"})

    retry = await authenticated_client.post(f"/usages/{usage.uid}/cancel")
    assert retry.status_code == 200
    assert (await _snapshot(tenant))[1] == Decimal(0)


@pytest.mark.asyncio
async def test_a_refund_never_lands_on_the_transcribe_only_trial_pack(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 98301)
    await _expire(old)
    trial = await _pack(tenant, "5", kind=AcquisitionType.trial)

    with caplog.at_level(logging.WARNING, logger=refunds.__name__):
        await _cancel(authenticated_client, usage)

    assert await _leftover(trial) == Decimal(5)  # untouched
    assert await _leftover(old) == Decimal(2)  # fallback: the original pack
    assert any("no_active_pack" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_refund_goes_to_a_general_pack_not_the_trial(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 98302)
    await _expire(old)
    trial = await _pack(
        tenant,
        "5",
        kind=AcquisitionType.trial,
        expire_at=datetime.now() + timedelta(hours=2),
    )
    general = await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=9))

    await _cancel(authenticated_client, usage)

    assert await _leftover(trial) == Decimal(5)
    assert await _leftover(general) == Decimal(3)


@pytest.mark.asyncio
async def test_a_team_pack_target_is_locked_against_a_concurrent_spend(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """
    A personal usage drew from a team pack the user bought; on expiry the
    refund goes to another member's team pack. A spend on that pack at the same
    time must wait for the cancel, so neither change is lost.
    """
    from apps.usage.services import record_usage

    team, member = uid(98477), uid(98478)
    old = await _pack(
        tenant, "2", workspace_id=team, expire_at=datetime.now() + timedelta(hours=1)
    )
    usage = await _charge(tenant, "2", 98401)  # personal context
    assert usage.consumptions[0].enrollment_id == old.uid
    await _expire(old)
    target = Enrollment(
        tenant_id=tenant,
        user_id=member,
        workspace_id=team,
        status="active",
        acquisition_type=AcquisitionType.gifted,
        price=Decimal(0),
        start_at=datetime.now() - timedelta(minutes=5),
        expire_at=datetime.now() + timedelta(days=2),
        bundles=[Bundle(asset="coin", quota=Decimal(5))],
    )
    await target.save()
    started = asyncio.Event()
    original = Usage.save

    async def slow_reversal(self: Usage, *args: object, **kwargs: object) -> object:
        if self.idempotency_key == f"cancel:{usage.uid}":
            started.set()
            await asyncio.sleep(0.4)  # the member's spend arrives meanwhile
        return await original(self, *args, **kwargs)

    async def member_spend() -> None:
        await started.wait()
        await record_usage(
            tenant_id=tenant,
            user_id=member,
            asset="coin",
            workspace_id=team,
            amount=Decimal(3),
            borrow=False,
            idempotency_key=uid(98402),
        )

    with pytest.MonkeyPatch.context() as m:
        m.setattr(Usage, "save", slow_reversal)
        spend = asyncio.create_task(member_spend())
        await _cancel(authenticated_client, usage)
        await spend

    assert await _left_db(target.uid) == Decimal(4)  # 5 + 2 refunded - 3 spent
    await Enrollment.find({"tenant_id": tenant, "workspace_id": team}).delete()


@pytest.mark.asyncio
async def test_wallet_packs_do_not_raise_the_received_quota(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    from apps.billing.payment_history import _sum_received_in_range

    async def received() -> Decimal:
        return await _sum_received_in_range(
            tenant_id=tenant,
            asset="coin",
            variant=None,
            user_id=USER,
            workspace_id=None,
            start=datetime.now() - timedelta(days=1),
            end=datetime.now() + timedelta(days=1),
        )

    usage = await _charge(tenant, "4", 98501)
    await _settle(tenant, "4")
    before = await received()

    await _cancel(authenticated_client, usage)

    assert await received() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["inactive", "deleted"])
async def test_an_inactive_or_deleted_pack_is_treated_like_an_expired_one(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    old = await _pack(tenant, "2")
    usage = await _charge(tenant, "2", 98701)
    await old.set({"status": "inactive"} if how == "inactive" else {"is_deleted": True})
    active = await _pack(tenant, "1")

    await _cancel(authenticated_client, usage)

    assert await _leftover(active) == Decimal(3)  # redirected, nothing hidden
    await old.set({"is_deleted": False, "status": "active"})


@pytest.mark.asyncio
async def test_a_deleted_pack_with_no_other_pack_warns(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old = await _pack(tenant, "2")
    usage = await _charge(tenant, "2", 98702)
    await old.set({"is_deleted": True})

    with caplog.at_level(logging.WARNING, logger=refunds.__name__):
        response = await authenticated_client.post(f"/usages/{usage.uid}/cancel")

    assert response.status_code == 200
    meta = response.json()["meta_data"] or {}
    assert old.uid in (meta.get("refund_no_active_pack") or [])
    assert any("no_active_pack" in r.getMessage() for r in caplog.records)
    await old.set({"is_deleted": False})


# ------------------------------------------- seventh review: replay and window


async def _spend_direct(tenant_id: str, amount: str, key: int) -> Usage:
    from apps.usage.services import record_usage

    return await record_usage(
        tenant_id=tenant_id,
        user_id=USER,
        asset="coin",
        amount=Decimal(amount),
        borrow=False,
        idempotency_key=uid(key),
    )


@pytest.mark.asyncio
async def test_a_replayed_cancel_never_writes_a_balance_to_the_cache(
    authenticated_client: httpx.AsyncClient, tenant: str, leftover_redis: object
) -> None:
    """
    Pack 10, charge 4, cancel (10), spend 7 (3). The cache entry ages out; the
    same cancel is sent again. It must not put the old 10 back into Redis.
    """
    from apps.enrollment import leftover_cache

    pack = await _pack(tenant, "10", expire_at=datetime.now() + timedelta(days=5))
    charge = await _charge(tenant, "4", 96001)
    first = await authenticated_client.post(f"/usages/{charge.uid}/cancel")
    assert first.status_code == 200
    await _spend_direct(tenant, "7", 96002)
    assert await _left_db(pack.uid) == Decimal(3)
    await leftover_redis.delete(leftover_cache.KEY_PREFIX + pack.uid)  # expiry

    replay = await authenticated_client.post(f"/usages/{charge.uid}/cancel")

    assert replay.status_code == 200
    assert await _leftover(pack) == Decimal(3)  # the cache shows the DB value
    with pytest.raises(Exception) as refused:  # 8 > 3 left: must be refused
        await _spend_direct(tenant, "8", 96003)
    assert getattr(refused.value, "status_code", None) == 402
    assert await _left_db(pack.uid) == Decimal(3)


@pytest.mark.asyncio
async def test_a_spend_inside_the_cache_window_cannot_lose_a_refund(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    leftover_redis: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A reader refills Redis with the old balance right after the clear, the
    cache update after the DB write fails, the process dies, a spend arrives
    before the retry. The spend must be computed from the database (10, not
    the stale 6): pack 10 - 3 = 7 after the retry.
    """
    from apps.enrollment import leftover_cache

    pack = await _pack(tenant, "10", expire_at=datetime.now() + timedelta(days=5))
    charge = await _charge(tenant, "4", 96011)
    assert await _leftover(pack) == Decimal(6)  # cache warm with the old value
    real_invalidate, real_set = leftover_cache.invalidate, leftover_cache.set_many
    state = {"armed": True, "fail_set": False}

    async def invalidate(ids: list[str]) -> bool:
        ok = await real_invalidate(ids)
        if state["armed"]:
            # A balance read that saw MongoDB before the reversal refills Redis.
            await Enrollment.get_leftover_bundles_map([
                await Enrollment.find_one({"uid": pack.uid})
            ])
            state["fail_set"] = True
        return ok

    async def set_many(entries: dict) -> bool:
        return False if state["fail_set"] else await real_set(entries)

    original_save = Usage.save

    async def die_after_save(self: Usage, *args: object, **kwargs: object) -> object:
        result = await original_save(self, *args, **kwargs)
        if self.idempotency_key == f"cancel:{charge.uid}" and state["armed"]:
            state["armed"] = False
            raise RuntimeError("the process died after the reversal was saved")
        return result

    with monkeypatch.context() as m:
        m.setattr(leftover_cache, "invalidate", invalidate)
        m.setattr(leftover_cache, "set_many", set_many)
        m.setattr(Usage, "save", die_after_save)
        with pytest.raises(RuntimeError):
            await authenticated_client.post(f"/usages/{charge.uid}/cancel")
    state["fail_set"] = False

    await _spend_direct(tenant, "3", 96012)  # inside the window
    retry = await authenticated_client.post(f"/usages/{charge.uid}/cancel")

    assert retry.status_code == 200
    assert await _left_db(pack.uid) == Decimal(7)  # refund kept, spend counted
    assert await _leftover(pack) == Decimal(7)


@pytest.mark.asyncio
async def test_a_settlement_reads_the_debt_from_the_database(
    tenant: str, leftover_redis: object
) -> None:
    """A stale cached leftover must not shape how a payment is applied."""
    from apps.billing.settlement import settle_borrowed_debt
    from apps.enrollment import leftover_cache

    usage = await _charge(tenant, "2", 96021)  # all on credit
    entry = await Enrollment.find_one({"uid": usage.consumptions[0].enrollment_id})
    # The cache says the entry is untouched; the database has the true state.
    await leftover_cache.set_many({
        entry.uid: (9_999_999_999_999, [Bundle(asset="coin", quota=Decimal(2))])
    })

    applied = await settle_borrowed_debt(
        tenant_id=tenant, user_id=USER, asset="coin", amount=Decimal(5)
    )

    assert applied == Decimal(2)  # the true debt, not the 0 the stale cache shows
