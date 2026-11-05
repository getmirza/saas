"""
Who may touch whose coins.

A person may spend and read only their own coins. Charging or reading another
user, cancelling a usage someone else recorded, and creating or changing
enrollments need a finance scope (service keys carry ``manage:finance/*/*``).
Each test sends a request as a given caller, so a library upgrade that widens
access makes these fail.
"""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.billing.invoice_models import Invoice
from apps.enrollment.models import Enrollment
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.constants import StaticData

TENANT = StaticData.tenant_id_1
SERVICE_SCOPES = ["manage:finance/*/*"]
# A partner key: may call the AI toolkit, has no finance scope.
PARTNER_SCOPES = ["create:ai/ai-toolkit/*"]


def person(user_id: str, workspace_id: str | None = None) -> UserData:
    """
    A signed-in person as USSO issues them.

    Their workspace role gives ``read:finance/*/*?workspace_id=<their
    workspace>``, with the placeholder already filled in; with no team the
    workspace is their personal one (their own id).
    """
    workspace_id = workspace_id or user_id
    return UserData(
        sub=user_id,
        tenant_id=TENANT,
        workspace_id=workspace_id,
        amr=["password"],
        scopes=[f"read:finance/*/*?workspace_id={workspace_id}"],
    )


def api_key(scopes: list[str]) -> UserData:
    return UserData(
        sub=f"key-{uuid4()}",
        tenant_id=TENANT,
        amr=["api_key"],
        sub_type="api_key",
        scopes=scopes,
    )


@pytest.fixture
def act_as(monkeypatch: pytest.MonkeyPatch) -> Callable[[UserData], None]:
    def use(caller: UserData) -> None:
        async def get_user(  # ruff: ignore[unused-async] -- replaces an async method
            self: usso_routes.AbstractUSSORouterBase,
            request: object,
            **kwargs: object,
        ) -> UserData:
            return caller

        monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", get_user)

    return use


@pytest.fixture(autouse=True)
async def remove_test_coins() -> AsyncIterator[None]:
    """Spending creates debt enrollments; drop them so other tests' counts hold."""
    yield
    owners = {"user_id": {"$regex": "^(alice|bob)-"}}
    for model in (Enrollment, Usage, Invoice):
        await model.find(owners).delete()


@pytest.fixture
def alice() -> str:
    return f"alice-{uuid4()}"


@pytest.fixture
def bob() -> str:
    return f"bob-{uuid4()}"


@pytest.fixture
async def team(bob: str) -> AsyncIterator[str]:
    """A team workspace with a 10-coin pool that Bob bought."""
    team_id = f"team-{uuid4()}"
    pool = Enrollment(
        tenant_id=TENANT,
        user_id=bob,
        workspace_id=team_id,
        status="active",
        price=0,
        bundles=[{"asset": "coin", "quota": 10}],
    )
    await pool.save()
    yield team_id
    await pool.delete()


@pytest.fixture
async def bob_enrollment(bob: str) -> AsyncIterator[Enrollment]:
    item = Enrollment(
        tenant_id=TENANT,
        user_id=bob,
        status="active",
        price=0,
        bundles=[{"asset": "coin", "quota": 10}],
    )
    await item.save()
    yield item
    await item.delete()


async def record_usage(user_id: str, *, actor: UserData) -> Usage:
    item = await create_usage(
        tenant_id=TENANT,
        user_id=user_id,
        asset="coin",
        amount=Decimal(5),
        borrow=True,
        actor_type="api_key" if "api_key" in (actor.amr or []) else "user",
        actor_id=actor.sub,
    )
    await item.save()
    return item


# --- recording usage -------------------------------------------------------


async def test_a_person_can_spend_their_own_coins(
    client: httpx.AsyncClient, act_as: Callable, alice: str
) -> None:
    act_as(person(alice))

    response = await client.post(
        "/usages", json={"asset": "coin", "amount": 3, "user_id": alice}
    )

    assert response.status_code == 201, response.text
    assert response.json()["user_id"] == alice


async def test_a_person_cannot_charge_another_user(
    client: httpx.AsyncClient, act_as: Callable, alice: str, bob: str
) -> None:
    act_as(person(alice))

    response = await client.post(
        "/usages", json={"asset": "coin", "amount": 3, "user_id": bob}
    )

    assert response.status_code == 403, response.text
    assert await Usage.find({"user_id": bob}).count() == 0


async def test_a_team_member_can_spend_from_the_team_pool(
    client: httpx.AsyncClient, act_as: Callable, alice: str, team: str
) -> None:
    act_as(person(alice, workspace_id=team))

    response = await client.post(
        "/usages",
        json={"asset": "coin", "amount": 3, "user_id": alice, "workspace_id": team},
    )

    assert response.status_code == 201, response.text


async def test_a_person_cannot_spend_from_a_team_they_are_not_signed_into(
    client: httpx.AsyncClient, act_as: Callable, alice: str, team: str
) -> None:
    act_as(person(alice))

    response = await client.post(
        "/usages",
        json={"asset": "coin", "amount": 3, "user_id": alice, "workspace_id": team},
    )

    assert response.status_code == 403, response.text


async def test_a_person_cannot_charge_another_user_inside_their_own_workspace(
    client: httpx.AsyncClient, act_as: Callable, alice: str, bob: str
) -> None:
    act_as(person(alice))

    response = await client.post(
        "/usages",
        json={"asset": "coin", "amount": 3, "user_id": bob, "workspace_id": alice},
    )

    assert response.status_code == 403, response.text
    assert await Usage.find({"user_id": bob}).count() == 0


async def test_a_partner_key_cannot_charge_a_user(
    client: httpx.AsyncClient, act_as: Callable, bob: str
) -> None:
    act_as(api_key(PARTNER_SCOPES))

    response = await client.post(
        "/usages", json={"asset": "coin", "amount": 3, "user_id": bob}
    )

    assert response.status_code == 403, response.text


async def test_the_finance_service_can_charge_any_user(
    client: httpx.AsyncClient, act_as: Callable, bob: str
) -> None:
    act_as(api_key(SERVICE_SCOPES))

    response = await client.post(
        "/usages", json={"asset": "coin", "amount": 3, "user_id": bob}
    )

    assert response.status_code == 201, response.text
    assert response.json()["user_id"] == bob


# --- cancelling usage ------------------------------------------------------


async def test_a_person_cannot_refund_a_usage_the_service_recorded(
    client: httpx.AsyncClient, act_as: Callable, alice: str
) -> None:
    usage = await record_usage(alice, actor=api_key(SERVICE_SCOPES))
    act_as(person(alice))

    response = await client.post(f"/usages/{usage.uid}/cancel")

    assert response.status_code == 403, response.text
    assert await Usage.find({"idempotency_key": f"cancel:{usage.uid}"}).count() == 0


async def test_a_person_can_cancel_a_hold_they_recorded(
    client: httpx.AsyncClient, act_as: Callable, alice: str
) -> None:
    caller = person(alice)
    usage = await record_usage(alice, actor=caller)
    act_as(caller)

    response = await client.post(f"/usages/{usage.uid}/cancel")

    assert response.status_code == 200, response.text


async def test_a_person_cannot_cancel_another_users_usage(
    client: httpx.AsyncClient, act_as: Callable, alice: str, bob: str
) -> None:
    usage = await record_usage(bob, actor=person(bob))
    act_as(person(alice))

    response = await client.post(f"/usages/{usage.uid}/cancel")

    assert response.status_code == 403, response.text


async def test_the_finance_service_can_cancel_any_usage(
    client: httpx.AsyncClient, act_as: Callable, bob: str
) -> None:
    usage = await record_usage(bob, actor=person(bob))
    act_as(api_key(SERVICE_SCOPES))

    response = await client.post(f"/usages/{usage.uid}/cancel")

    assert response.status_code == 200, response.text


# --- reading balances ------------------------------------------------------


async def test_a_person_can_read_their_own_balance(
    client: httpx.AsyncClient, act_as: Callable, alice: str
) -> None:
    act_as(person(alice))

    response = await client.get("/enrollments/quotas", params={"asset": "coin"})

    assert response.status_code == 200, response.text


async def test_a_person_cannot_read_another_users_balance(
    client: httpx.AsyncClient,
    act_as: Callable,
    alice: str,
    bob: str,
    bob_enrollment: Enrollment,
) -> None:
    act_as(person(alice))

    response = await client.get(
        "/enrollments/quotas", params={"asset": "coin", "user_id": bob}
    )

    assert response.status_code == 403, response.text


async def test_naming_your_own_workspace_does_not_open_another_users_balance(
    client: httpx.AsyncClient,
    act_as: Callable,
    alice: str,
    bob: str,
    bob_enrollment: Enrollment,
) -> None:
    # Alice's scope matches workspace_id=alice; asking for Bob's user_id
    # next to it must not borrow that match.
    act_as(person(alice))

    response = await client.get(
        "/enrollments/quotas",
        params={"asset": "coin", "user_id": bob, "workspace_id": alice},
    )

    assert response.status_code == 403, response.text


async def test_a_team_member_can_read_the_team_balance(
    client: httpx.AsyncClient, act_as: Callable, alice: str, team: str
) -> None:
    act_as(person(alice, workspace_id=team))

    response = await client.get(
        "/enrollments/quotas", params={"asset": "coin", "workspace_id": team}
    )

    assert response.status_code == 200, response.text
    assert Decimal(str(response.json()["available"])) >= Decimal(10)


async def test_a_person_cannot_read_a_team_they_are_not_signed_into(
    client: httpx.AsyncClient, act_as: Callable, alice: str, team: str
) -> None:
    act_as(person(alice))

    response = await client.get(
        "/enrollments/quotas", params={"asset": "coin", "workspace_id": team}
    )

    assert response.status_code == 403, response.text


async def test_a_partner_key_cannot_read_a_users_balance(
    client: httpx.AsyncClient, act_as: Callable, bob: str, bob_enrollment: Enrollment
) -> None:
    act_as(api_key(PARTNER_SCOPES))

    response = await client.get(
        "/enrollments/quotas", params={"asset": "coin", "user_id": bob}
    )

    assert response.status_code == 403, response.text


async def test_a_key_with_balance_read_scope_can_read_any_balance(
    client: httpx.AsyncClient, act_as: Callable, bob: str, bob_enrollment: Enrollment
) -> None:
    act_as(api_key(["read:finance/saas/enrollment"]))

    response = await client.get(
        "/enrollments/quotas", params={"asset": "coin", "user_id": bob}
    )

    assert response.status_code == 200, response.text
    assert Decimal(str(response.json()["available"])) >= Decimal(10)


# --- enrollments -----------------------------------------------------------


async def test_a_person_cannot_give_themselves_coins(
    client: httpx.AsyncClient, act_as: Callable, alice: str
) -> None:
    act_as(person(alice))
    gift = {"bundles": [{"asset": "coin", "quota": 1000}], "duration": 30}

    without_owner = await client.post("/enrollments", json=gift)
    for_themselves = await client.post("/enrollments", json=gift | {"user_id": alice})

    assert without_owner.status_code in {403, 422}, without_owner.text
    assert for_themselves.status_code == 403, for_themselves.text
    assert await Enrollment.find({"user_id": alice}).count() == 0


async def test_a_person_cannot_edit_or_delete_their_enrollment(
    client: httpx.AsyncClient,
    act_as: Callable,
    bob: str,
    bob_enrollment: Enrollment,
) -> None:
    act_as(person(bob))

    edit = await client.patch(
        f"/enrollments/{bob_enrollment.uid}",
        json={"status": "inactive", "acquisition_type": "gifted"},
    )
    delete = await client.delete(f"/enrollments/{bob_enrollment.uid}")

    assert edit.status_code == 403, edit.text
    assert delete.status_code == 403, delete.text
    stored = await Enrollment.get_by_uid(bob_enrollment.uid)
    assert stored is not None
    assert not stored.is_deleted
    assert stored.status == "active"
    assert stored.acquisition_type == bob_enrollment.acquisition_type


async def test_a_person_can_still_read_their_enrollments(
    client: httpx.AsyncClient,
    act_as: Callable,
    bob: str,
    bob_enrollment: Enrollment,
) -> None:
    act_as(person(bob))

    listed = await client.get("/enrollments")
    one = await client.get(f"/enrollments/{bob_enrollment.uid}")

    assert listed.status_code == 200, listed.text
    assert one.status_code == 200, one.text
    assert one.json()["uid"] == bob_enrollment.uid


async def test_the_shop_service_can_grant_coins(
    client: httpx.AsyncClient, act_as: Callable, bob: str
) -> None:
    act_as(api_key(["create:finance/saas/enrollment"]))

    response = await client.post(
        "/enrollments",
        json={
            "user_id": bob,
            "bundles": [{"asset": "coin", "quota": 5}],
            "acquisition_type": "gifted",
            "duration": 30,
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["user_id"] == bob
    for item in await Enrollment.find({"user_id": bob}).to_list():
        await item.delete()


# --- invoices --------------------------------------------------------------


@pytest.fixture
async def bob_invoice(bob: str) -> AsyncIterator[Invoice]:
    invoice = await Invoice(
        tenant_id=TENANT,
        user_id=bob,
        period_jalali="1405/08",
        coin_amount=Decimal(3),
        irr_amount=Decimal(3000),
        due_date=datetime.now(UTC) + timedelta(days=10),
    ).save()
    yield invoice
    await invoice.delete()


async def test_any_api_key_cannot_read_someone_elses_invoice(
    client: httpx.AsyncClient, act_as: Callable, bob_invoice: Invoice
) -> None:
    act_as(api_key(PARTNER_SCOPES))

    response = await client.get(
        f"/invoices/{bob_invoice.uid}", headers={"x-api-key": "partner"}
    )

    assert response.status_code == 403, response.text


async def test_a_token_with_invoice_read_scope_can_read_it(
    client: httpx.AsyncClient, act_as: Callable, bob_invoice: Invoice
) -> None:
    act_as(api_key(["read:finance/saas/invoice"]))

    response = await client.get(f"/invoices/{bob_invoice.uid}")

    assert response.status_code == 200, response.text


async def test_the_invoice_owner_can_read_it(
    client: httpx.AsyncClient, act_as: Callable, bob: str, bob_invoice: Invoice
) -> None:
    act_as(person(bob))

    response = await client.get(f"/invoices/{bob_invoice.uid}")

    assert response.status_code == 200, response.text


async def test_any_api_key_cannot_issue_invoices(
    client: httpx.AsyncClient, act_as: Callable
) -> None:
    act_as(api_key(PARTNER_SCOPES))

    response = await client.post(
        "/invoices/issue",
        params={"tenant_id": "another-tenant"},
        headers={"x-api-key": "partner"},
    )

    assert response.status_code == 403, response.text


async def test_an_admin_cannot_issue_invoices_for_another_tenant(
    client: httpx.AsyncClient, act_as: Callable
) -> None:
    act_as(api_key(["admin:finance/saas/invoice"]))

    response = await client.post(
        "/invoices/issue", params={"tenant_id": "another-tenant"}
    )

    assert response.status_code == 403, response.text
