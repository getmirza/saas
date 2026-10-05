"""Every usage records who sent it: a person, an API key or an agent."""

from decimal import Decimal

import pytest
from usso import UserData

from apps.enrollment.models import Enrollment
from apps.usage.actor import AGENT, API_KEY, USER, usage_actor
from apps.usage.models import Usage
from apps.usage.services import create_usage
from tests.conftest import uid
from tests.constants import StaticData


def _api_key() -> UserData:
    return UserData(
        sub="key-1",
        tenant_id="t",
        amr=["api_key"],
        user_id="owner-1",
        created_by="creator-1",
        sub_type="api_key",
    )


def _agent() -> UserData:
    return UserData(
        sub="agent-1",
        tenant_id="t",
        amr=["agent_jwt"],
        claims={"sub_type": "agent", "user_id": "owner-1", "created_by": "c"},
    )


def _person() -> UserData:
    return UserData(sub="user-1", tenant_id="t", amr=["password"])


def test_api_key_is_identified_by_the_key_not_its_owner() -> None:
    assert usage_actor(_api_key()) == (API_KEY, "key-1")


def test_agent_is_identified_by_the_agent() -> None:
    assert usage_actor(_agent()) == (AGENT, "agent-1")


def test_person_is_identified_as_a_user() -> None:
    assert usage_actor(_person()) == (USER, "user-1")


def test_agent_is_recognised_from_the_auth_method_alone() -> None:
    caller = UserData(sub="agent-2", tenant_id="t", amr=["agent_jwt"])

    assert usage_actor(caller) == (AGENT, "agent-2")


def test_api_key_wins_when_claims_say_agent_but_method_says_key() -> None:
    caller = UserData(
        sub="key-2",
        tenant_id="t",
        amr=["api_key"],
        claims={"sub_type": "agent"},
    )

    assert usage_actor(caller)[0] == API_KEY


@pytest.fixture
async def fresh_user(constants: StaticData) -> tuple[str, str]:
    tenant_id, user_id = constants.tenant_id_1, uid(9301)
    await _clean(tenant_id, user_id)
    yield tenant_id, user_id
    await _clean(tenant_id, user_id)


async def _clean(tenant_id: str, user_id: str) -> None:
    for model in (Usage, Enrollment):
        for row in await model.find({
            "tenant_id": tenant_id,
            "user_id": user_id,
        }).to_list():
            await row.delete()


async def _use(
    tenant_id: str,
    user_id: str,
    key: int,
    *,
    actor: tuple[str, str] | None,
) -> Usage:
    kind, actor_id = actor or (None, None)
    item = await create_usage(
        tenant_id=tenant_id,
        user_id=user_id,
        asset="coin",
        amount=Decimal(1),
        borrow=True,
        idempotency_key=uid(key),
        actor_type=kind,
        actor_id=actor_id,
    )
    await item.save()
    return item


@pytest.mark.asyncio
async def test_usage_keeps_the_actor_that_sent_it(
    fresh_user: tuple[str, str],
) -> None:
    tenant_id, user_id = fresh_user

    item = await _use(tenant_id, user_id, 93011, actor=(API_KEY, "key-1"))

    stored = await Usage.find_one({"uid": item.uid})
    assert stored is not None
    assert (stored.actor_type, stored.actor_id) == (API_KEY, "key-1")
    assert stored.user_id == user_id


@pytest.mark.asyncio
async def test_usage_without_an_actor_is_still_accepted(
    fresh_user: tuple[str, str],
) -> None:
    tenant_id, user_id = fresh_user

    item = await _use(tenant_id, user_id, 93012, actor=None)

    stored = await Usage.find_one({"uid": item.uid})
    assert stored is not None
    assert stored.actor_type is None
    assert stored.actor_id is None


@pytest.mark.asyncio
async def test_usages_can_be_listed_by_api_key_or_agent(
    constants: StaticData, fresh_user: tuple[str, str]
) -> None:
    tenant_id, user_id = fresh_user
    await _use(tenant_id, user_id, 93013, actor=(API_KEY, "key-1"))
    await _use(tenant_id, user_id, 93014, actor=(API_KEY, "key-1"))
    await _use(tenant_id, user_id, 93015, actor=(API_KEY, "key-2"))
    await _use(tenant_id, user_id, 93016, actor=(AGENT, "agent-1"))
    await _use(tenant_id, user_id, 93017, actor=(USER, user_id))

    by_key, by_key_total = await Usage.list_total_combined(
        tenant_id=tenant_id, actor_type=API_KEY, actor_id="key-1", limit=50
    )
    by_agent, _ = await Usage.list_total_combined(
        tenant_id=tenant_id, actor_type=AGENT, limit=50
    )
    every_key, every_key_total = await Usage.list_total_combined(
        tenant_id=tenant_id, user_id=user_id, actor_type=API_KEY, limit=50
    )

    assert by_key_total == 2
    assert {item.actor_id for item in by_key} == {"key-1"}
    assert [item.actor_id for item in by_agent] == ["agent-1"]
    assert every_key_total == 3
    assert {item.actor_id for item in every_key} == {"key-1", "key-2"}


@pytest.mark.asyncio
async def test_same_idempotency_key_returns_the_original_actor(
    fresh_user: tuple[str, str],
) -> None:
    tenant_id, user_id = fresh_user
    first = await _use(tenant_id, user_id, 93018, actor=(API_KEY, "key-1"))

    again = await create_usage(
        tenant_id=tenant_id,
        user_id=user_id,
        asset="coin",
        amount=Decimal(1),
        borrow=True,
        idempotency_key=uid(93018),
        actor_type=AGENT,
        actor_id="agent-9",
    )

    assert again.uid == first.uid
    assert (again.actor_type, again.actor_id) == (API_KEY, "key-1")
