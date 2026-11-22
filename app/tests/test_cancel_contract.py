"""
The stable cancel contract (additive, versioned): refund_contract == 1.

The success body keeps every existing field and adds ``refund_contract``,
``returned_coins``, ``manual_credit_coins``, ``usable``, ``outcome`` (and, on a
replay, ``replay_of``). Every outcome is produced by the real cancel code.
"""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from apps.billing.invoice_services import issue_monthly_invoices
from apps.usage.models import Usage
from tests.test_cancel_restores_balance import (
    USER,
    _charge,
    _pack,
    _settle,
)
from tests.test_cancel_restores_balance import tenant as tenant_fixture
from tests.test_refund_rules import _expire, billing_rows  # ruff: ignore[unused-import]

tenant = tenant_fixture

FIELDS = {
    "refund_contract",
    "returned_coins",
    "manual_credit_coins",
    "unusable_coins",
    "usable",
    "outcome",
}


async def _cancel(client: httpx.AsyncClient, usage: Usage) -> dict:
    response = await client.post(f"/usages/{usage.uid}/cancel")
    assert response.status_code == 200, response.text
    return response.json()


def _contract(body: dict) -> tuple[str, str, str, str, bool]:
    """(outcome, returned, manual credit, unusable, usable) with the types checked."""
    assert set(body) >= FIELDS, body
    assert body["refund_contract"] == 1
    assert isinstance(body["usable"], bool)
    strings = ("returned_coins", "manual_credit_coins", "unusable_coins")
    assert all(isinstance(body[k], str) for k in strings)
    assert body["usable"] == (body["unusable_coins"] == "0")
    return (
        body["outcome"],
        body["returned_coins"],
        body["manual_credit_coins"],
        body["unusable_coins"],
        body["usable"],
    )


@pytest.mark.asyncio
async def test_a_plain_pack_refund_is_restored(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    await _pack(tenant, "10")
    usage = await _charge(tenant, "4", 99001)

    body = await _cancel(authenticated_client, usage)

    assert _contract(body) == ("restored", "4", "0", "0", True)
    assert {"uid", "consumptions", "asset", "amount"} <= set(body)  # nothing removed


@pytest.mark.asyncio
async def test_an_uninvoiced_borrowed_charge_is_restored_by_clearing_debt(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 99002)

    body = await _cancel(authenticated_client, usage)

    assert _contract(body) == ("restored", "4.5", "0", "0", True)


@pytest.mark.asyncio
async def test_a_paid_charge_goes_to_the_wallet_and_is_restored(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 99003)
    await _settle(tenant, "4.5")

    body = await _cancel(authenticated_client, usage)

    assert _contract(body) == ("restored", "4.5", "0", "0", True)


@pytest.mark.asyncio
async def test_a_partly_paid_charge_is_restored_in_full(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 99004)
    await _settle(tenant, "1")

    body = await _cancel(authenticated_client, usage)

    assert _contract(body) == ("restored", "4.5", "0", "0", True)  # 3.5 debt + 1 wallet


@pytest.mark.asyncio
async def test_a_redirect_to_an_active_pack_is_restored_and_usable(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 99005)
    await _expire(old)
    await _pack(tenant, "1", expire_at=datetime.now() + timedelta(days=3))

    body = await _cancel(authenticated_client, usage)

    assert _contract(body) == ("restored", "2", "0", "0", True)


@pytest.mark.asyncio
async def test_an_expired_pack_with_no_active_pack_is_unusable(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "2", 99006)
    await _expire(old)

    body = await _cancel(authenticated_client, usage)

    # The coins were written to the expired pack but cannot be spent.
    assert _contract(body) == ("unusable_fallback", "0", "0", "2", False)


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_an_invoiced_charge_is_left_for_a_manual_credit(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 99007)
    await issue_monthly_invoices(tenant_id=tenant, force=True)

    body = await _cancel(authenticated_client, usage)

    assert _contract(body) == ("manual_credit", "0", "4.5", "0", True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("billing_rows")
async def test_a_partly_invoiced_charge_is_partial(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 99008)
    await _settle(tenant, "1")
    await issue_monthly_invoices(tenant_id=tenant, force=True)

    body = await _cancel(authenticated_client, usage)

    assert _contract(body) == ("partial", "1", "3.5", "0", True)  # wallet 1, owed 3.5


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["restored", "manual_credit", "unusable_fallback"])
async def test_a_replay_returns_the_first_body_marked_as_a_replay(
    authenticated_client: httpx.AsyncClient, tenant: str, kind: str
) -> None:
    if kind == "restored":
        usage = await _charge(tenant, "4.5", 99009)
    elif kind == "manual_credit":
        usage = await _charge(tenant, "4.5", 99010)
        await issue_monthly_invoices(tenant_id=tenant, force=True)
    else:
        old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
        usage = await _charge(tenant, "2", 99011)
        await _expire(old)
    first = await _cancel(authenticated_client, usage)

    again = await _cancel(authenticated_client, usage)

    assert first["outcome"] == kind
    assert again["outcome"] == "replay"
    assert again["replay_of"] == kind
    for key in (
        "returned_coins",
        "manual_credit_coins",
        "unusable_coins",
        "usable",
        "refund_contract",
    ):
        assert again[key] == first[key]
    assert again["uid"] == first["uid"]  # the same reversal


@pytest.mark.asyncio
async def test_concurrent_cancels_give_one_first_body_and_replays(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 99012)

    bodies = await asyncio.gather(
        *(_cancel(authenticated_client, usage) for _ in range(3))
    )

    outcomes = sorted(b["outcome"] for b in bodies)
    assert outcomes == ["replay", "replay", "restored"]
    assert len({b["returned_coins"] for b in bodies}) == 1


@pytest.mark.asyncio
async def test_a_reversal_saved_before_the_contract_has_no_contract_fields(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """Old reversals carry no result: the fields are null, never invented."""
    usage = await _charge(tenant, "4.5", 99013)
    await _cancel(authenticated_client, usage)
    reversal = await Usage.find_one({"idempotency_key": f"cancel:{usage.uid}"})
    meta = {k: v for k, v in (reversal.meta_data or {}).items() if k != "refund_result"}
    await reversal.set({"meta_data": meta})

    body = await _cancel(authenticated_client, usage)

    assert all(body[k] is None for k in FIELDS)  # such a refund stays pending
    assert body["refund_contract"] != 1 and USER


@pytest.mark.asyncio
async def test_returned_plus_owed_plus_unusable_is_the_refund_amount(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    usage = await _charge(tenant, "4.5", 99014)
    await _settle(tenant, "1")
    await issue_monthly_invoices(tenant_id=tenant, force=True)

    body = await _cancel(authenticated_client, usage)

    total = Decimal(body["returned_coins"]) + Decimal(body["manual_credit_coins"])
    assert total == Decimal(body["amount"]) == Decimal("4.5")


@pytest.mark.asyncio
async def test_a_mixed_refund_is_partial_and_counts_unusable_coins_apart(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    """2 coins from an expiring pack and 3 on credit; the pack expires."""
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "5", 99015)  # 2 from the pack, 3 on credit
    await _expire(old)

    body = await _cancel(authenticated_client, usage)

    # The 3 of debt are really cleared (spendable value); the 2 sit on a pack
    # that cannot be spent and are NOT part of returned_coins.
    assert _contract(body) == ("partial", "3", "0", "2", False)
    total = sum(
        Decimal(body[k])
        for k in ("returned_coins", "manual_credit_coins", "unusable_coins")
    )
    assert total == Decimal(body["amount"]) == Decimal("5")


@pytest.mark.asyncio
async def test_a_mixed_refund_replay_keeps_the_stored_numbers(
    authenticated_client: httpx.AsyncClient, tenant: str
) -> None:
    old = await _pack(tenant, "2", expire_at=datetime.now() + timedelta(hours=1))
    usage = await _charge(tenant, "5", 99016)
    await _expire(old)
    first = await _cancel(authenticated_client, usage)

    again = await _cancel(authenticated_client, usage)

    assert (again["outcome"], again["replay_of"]) == ("replay", "partial")
    assert again["unusable_coins"] == first["unusable_coins"] == "2"
    assert again["returned_coins"] == first["returned_coins"] == "3"
