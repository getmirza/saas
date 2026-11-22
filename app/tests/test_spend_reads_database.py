"""
Everything that decides under the lock reads MongoDB (eighth review of PR #11).

The credit limit, the debt, the overdue check and the balance are decisions: a
stale Redis entry must never shape them, in either direction. Display
(``cached=True``) may use Redis. Also: two usages that share one BSON
millisecond are still chained in a fixed order.
"""

import asyncio
import inspect
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from apps.billing import invoice_services, settlement
from apps.config.models import Configuration
from apps.enrollment import billing_snapshot, leftover_cache
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from apps.usage import services
from apps.usage.models import Usage
from apps.usage.services import record_usage
from tests.test_cancel_restores_balance import USER, _charge, _pack, _snapshot
from tests.test_cancel_restores_balance import tenant as tenant_fixture

tenant = tenant_fixture


async def _spend(t: str, n: str, key: str, *, borrow: bool = True) -> Usage:
    return await record_usage(
        tenant_id=t,
        user_id=USER,
        asset="coin",
        amount=Decimal(n),
        borrow=borrow,
        idempotency_key=key,
    )


async def _limit(t: str, limit: int) -> None:
    config = await Configuration.get_config(t)
    config.default_credit_limit = Decimal(limit)
    await config.save()


# ------------------------------------------------- credit decisions, both ways


@pytest.mark.asyncio
async def test_a_stale_no_usage_entry_cannot_grant_credit_over_the_limit(
    tenant: str, leftover_redis: object
) -> None:
    await _limit(tenant, 10)
    first = await _spend(tenant, "10", "review-first")  # debt 10 = the limit
    entry = first.consumptions[0].enrollment_id
    await leftover_redis.delete(leftover_cache.KEY_PREFIX + entry)
    # A slow reader that saw the new borrowed entry before its usage was saved
    # refills Redis with "no usage yet", which reads as an untouched entry.
    assert await leftover_cache.set_many({entry: (0, None)})

    with pytest.raises(Exception) as refused:
        await _spend(tenant, "1", "review-over-limit")

    assert getattr(refused.value, "status_code", None) == 402
    latest = await Usage.get_latest_leftovers([entry])
    assert sum((b.quota for b in latest[entry][1]), Decimal(0)) == 0  # debt still 10


@pytest.mark.asyncio
async def test_a_stale_debt_entry_cannot_refuse_a_valid_spend_after_a_refund(
    authenticated_client: httpx.AsyncClient, tenant: str, leftover_redis: object
) -> None:
    await _limit(tenant, 10)
    first = await _spend(tenant, "10", "review-refund-first")
    entry = first.consumptions[0].enrollment_id
    reply = await authenticated_client.post(f"/usages/{first.uid}/cancel")
    assert reply.status_code == 200  # debt is 0 now
    await leftover_cache.set_many({entry: (9_999_999_999_999, [])})  # "debt 10"

    again = await _spend(tenant, "1", "review-refund-next")  # must be allowed

    assert again.amount == 1


@pytest.mark.asyncio
async def test_a_failed_publish_and_a_display_read_cannot_open_extra_credit(
    tenant: str, leftover_redis: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _limit(tenant, 10)
    original_save, original_set = Enrollment.save, leftover_cache.set_many
    armed = {"on": True}

    async def save_and_read(
        self: Enrollment, *args: object, **kwargs: object
    ) -> object:
        result = await original_save(self, *args, **kwargs)
        if armed["on"] and str(self.acquisition_type) == "borrowed":
            await Enrollment.get_leftover_bundles_map([self])  # a display read
        return result

    async def fail_publish(entries: dict) -> bool:
        if armed["on"] and any(ts > 0 for ts, _ in entries.values()):
            return False
        return await original_set(entries)

    with monkeypatch.context() as m:
        m.setattr(Enrollment, "save", save_and_read)
        m.setattr(leftover_cache, "set_many", fail_publish)
        first = await _spend(tenant, "10", "review-injected-first")
    armed["on"] = False
    entry = first.consumptions[0].enrollment_id
    assert await leftover_cache.get_many([entry]) == {entry: None}  # the stale entry

    with pytest.raises(Exception) as refused:
        await _spend(tenant, "1", "review-injected-next")

    assert getattr(refused.value, "status_code", None) == 402


@pytest.mark.asyncio
async def test_a_stale_prepaid_balance_cannot_change_a_spend_either_way(
    tenant: str, leftover_redis: object
) -> None:
    pack = await _pack(tenant, "10")
    await _spend(tenant, "7", "review-prepaid-1", borrow=False)
    for cached_balance in ("0", "100"):
        await leftover_redis.delete(leftover_cache.KEY_PREFIX + pack.uid)
        await leftover_cache.set_many({
            pack.uid: (
                9_999_999_999_999,
                [Bundle(asset="coin", quota=Decimal(cached_balance))],
            )
        })
        with pytest.raises(Exception) as refused:
            await _spend(
                tenant, "4", f"review-prepaid-over-{cached_balance}", borrow=False
            )
        assert refused.value.status_code == 402
    await _spend(tenant, "3", "review-prepaid-final", borrow=False)
    latest = await Usage.get_latest_leftovers([pack.uid])
    assert latest[pack.uid][1][0].quota == 0


# ------------------------------------------------------- guard: no cached read


@pytest.mark.asyncio
async def test_no_deciding_path_reads_redis(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    leftover_redis: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Spends (prepaid, credit, team), a payment, an invoice run and a cancel
    (a refund with a redirect to an active pack): Redis is never READ.
    """

    async def forbidden(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(0)
        raise AssertionError("a deciding path read Redis")

    team, member = "guard-team", "guard-member"  # the member owns the team packs

    async def team_pack(quota: str, days: float) -> None:
        await Enrollment(
            tenant_id=tenant,
            user_id=member,
            workspace_id=team,
            status="active",
            acquisition_type=AcquisitionType.gifted,
            price=Decimal(0),
            start_at=datetime.now() - timedelta(minutes=5),
            expire_at=datetime.now() + timedelta(days=days),
            bundles=[Bundle(asset="coin", quota=Decimal(quota))],
        ).save()

    await _limit(tenant, 100)
    await _pack(tenant, "3")
    await team_pack("2", 0.04)
    await team_pack("5", 9)
    monkeypatch.setattr(leftover_cache, "get_many", forbidden)

    await _spend(tenant, "2", "guard-prepaid", borrow=False)
    credit = await _spend(tenant, "5", "guard-credit")  # 1 from the pack, 4 on credit
    team_spend = await record_usage(  # a team spend, drawn from the team pack
        tenant_id=tenant,
        user_id=member,
        workspace_id=team,
        asset="coin",
        amount=Decimal(2),
        borrow=False,
        idempotency_key="guard-team",
    )
    drawn = next(c for c in team_spend.consumptions if c.amount > 0)
    used = await Enrollment.find_one({"uid": drawn.enrollment_id})
    assert used.workspace_id == team  # drawn from a team pack
    await settlement.settle_borrowed_debt(
        tenant_id=tenant, user_id=USER, asset="coin", amount=Decimal(1)
    )
    await invoice_services.issue_monthly_invoices(tenant_id=tenant, force=True)
    await used.set({"expire_at": datetime.now() - timedelta(minutes=1)})
    assert (  # a cancel: plan, redirect to the active team pack, cache clearing
        await authenticated_client.post(f"/usages/{team_spend.uid}/cancel")
    ).status_code == 200
    assert (
        await authenticated_client.post(f"/usages/{credit.uid}/cancel")
    ).status_code == 200
    for model in (Usage, Enrollment):
        for row in await model.find({"tenant_id": tenant, "user_id": member}).to_list():
            await row.delete()


def test_only_display_code_calls_the_cached_balance_read() -> None:
    """
    Static guard (AST): outside the display modules every call of the balance
    read states ``fresh=``; a one-line or multi-line cached read fails here.
    """
    import ast
    import pathlib

    root = pathlib.Path(services.__file__).parent.parent
    display = {"enrollment/routes.py", "enrollment/models.py"}
    names = {"get_leftover_bundles_map", "get_leftover_bundles"}
    offenders = [
        f"{path.relative_to(root)}:{node.lineno}"
        for path in sorted(root.rglob("*.py"))
        if str(path.relative_to(root)) not in display
        and not str(path.relative_to(root)).startswith((".venv", "tests"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in names
        and not any(k.arg == "fresh" for k in node.keywords)
    ]
    assert not offenders, offenders


def test_the_authorization_path_has_no_cached_read_left() -> None:
    """A change that puts a cached read back into the spend path fails here."""
    source = inspect.getsource(billing_snapshot.build_billing_snapshot)
    assert (
        "cached"
        in inspect.signature(billing_snapshot.build_billing_snapshot).parameters
    )
    assert (
        inspect
        .signature(billing_snapshot.build_billing_snapshot)
        .parameters["cached"]
        .default
        is False
    )
    for name in ("prepaid_leftover", "outstanding_debt", "debt_by_enrollment"):
        assert "fresh" in inspect.signature(getattr(billing_snapshot, name)).parameters
    spend_source = inspect.getsource(services.create_usage) + inspect.getsource(
        services.select_enrollment
    )
    for line in spend_source.splitlines():
        if "get_leftover_bundles" in line and "def " not in line:
            assert "fresh=True" in line or "fresh=" in spend_source.split(line)[1][:200]
    assert source  # silence unused


# ----------------------------------------------- one BSON millisecond, two usages


def _freeze_time(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime.now().replace(microsecond=123000)
    original = Usage.save

    async def same_ms(self: Usage, *args: object, **kwargs: object) -> object:
        self.created_at = fixed
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Usage, "save", same_ms)


@pytest.mark.asyncio
async def test_usages_in_one_millisecond_are_chained_in_creation_order(
    tenant: str, leftover_redis: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _pack(tenant, "10")
    _freeze_time(monkeypatch)
    await _spend(tenant, "4", "ms-1", borrow=False)
    second = await _spend(tenant, "3", "ms-2", borrow=False)
    assert second.consumptions[0].leftover_bundles[0].quota == 3

    with pytest.raises(Exception) as refused:  # 4 > 3 left
        await _spend(tenant, "4", "ms-3", borrow=False)

    assert getattr(refused.value, "status_code", None) == 402


@pytest.mark.asyncio
async def test_cancels_and_refunds_in_one_millisecond_chain_correctly(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    leftover_redis: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _limit(tenant, 100)
    pack = await _pack(tenant, "10")
    _freeze_time(monkeypatch)
    a = await _spend(tenant, "4", "msc-1", borrow=False)  # 6 left
    await _spend(tenant, "3", "msc-2", borrow=False)  # 3 left
    cancelled = await authenticated_client.post(f"/usages/{a.uid}/cancel")
    assert cancelled.status_code == 200  # 7 left

    latest = await Usage.get_latest_leftovers([pack.uid])
    assert latest[pack.uid][1][0].quota == 7
    with pytest.raises(Exception) as refused:  # 8 > 7
        await _spend(tenant, "8", "msc-3", borrow=False)
    assert getattr(refused.value, "status_code", None) == 402
    await _spend(tenant, "7", "msc-4", borrow=False)  # exactly what is left
    assert (await Usage.get_latest_leftovers([pack.uid]))[pack.uid][1][0].quota == 0


@pytest.mark.asyncio
async def test_a_credit_charge_and_its_refund_in_one_millisecond(
    authenticated_client: httpx.AsyncClient,
    tenant: str,
    leftover_redis: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_time(monkeypatch)
    charge = await _charge(tenant, "4.5", 97001)  # all on credit

    reply = await authenticated_client.post(f"/usages/{charge.uid}/cancel")

    assert reply.status_code == 200
    assert "seq" not in reply.json()  # the tie-breaker is not part of the API
    assert (await _snapshot(tenant))[1] == 0  # debt cleared, not left at 4.5


def test_the_lookup_index_covers_the_tie_breaker() -> None:
    keys = [
        [tuple(k) for k in index.document["key"].items()]
        for index in Usage.Settings.indexes
        if "consumptions.enrollment_id" in dict(index.document["key"])
    ]
    assert [
        ("consumptions.enrollment_id", 1),
        ("created_at", -1),
        ("seq", -1),
    ] in keys
