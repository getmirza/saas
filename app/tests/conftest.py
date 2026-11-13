import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from beanie import init_beanie
from fastapi_mongo_base import models as base_mongo_models
from fastapi_mongo_base.utils import usso_routes
from fastapi_mongo_base.utils.basic import get_all_subclasses
from usso import UserData

from apps.enrollment.models import Enrollment
from server.config import Settings
from server.server import app as fastapi_app
from tests.constants import StaticData


@pytest.fixture(scope="session", autouse=True)
def setup_debugpy() -> None:
    if os.getenv("DEBUGPY", "False").lower() in ("true", "1", "yes"):
        import debugpy  # ruff: ignore[debugger]

        debugpy.listen(("127.0.0.1", 3020))  # ruff: ignore[debugger]
        logging.info("Waiting for debugpy client")
        debugpy.wait_for_client()  # ruff: ignore[debugger]


def _patch_mongomock_aggregate_to_be_awaitable() -> None:
    """
    Make mongomock_motor's aggregate() awaitable, matching beanie 2.1+.

    mongomock_motor.AsyncMongoMockCollection.aggregate() returns an async
    *iterable* cursor synchronously (old motor-style API), but beanie's
    AggregationQuery.get_cursor() does
    ``return await ...get_pymongo_collection().aggregate(...)`` -- it
    expects aggregate() itself to be a coroutine (pymongo's newer async
    driver semantics). Real MongoDB supports this already; only the mock
    doesn't. Wrap it so `await collection.aggregate(...)` returns the same
    cursor mongomock_motor already builds, without changing how the cursor
    is iterated afterwards.
    """
    from mongomock_motor import AsyncMongoMockCollection

    original_aggregate = AsyncMongoMockCollection.aggregate

    async def aggregate(  # ruff: ignore[unused-async] -- must be a coroutine, see docstring above
        self: object, *args: object, **kwargs: object
    ) -> object:
        return original_aggregate(self, *args, **kwargs)

    AsyncMongoMockCollection.aggregate = aggregate


def _patch_mongomock_partial_indexes() -> None:
    """
    Keep ``partialFilterExpression`` when mongomock creates indexes.

    mongomock's ``create_indexes`` drops the option (its ``create_index`` and
    unique check support it), so a partial unique index would wrongly reject
    documents outside the filter, e.g. enrollments without an idempotency key.
    """
    from mongomock.collection import Collection

    def create_indexes(
        self: Collection, indexes: list, session: object = None
    ) -> list[str]:
        return [
            self.create_index(
                index.document["key"].items(),
                session=session,
                expireAfterSeconds=index.document.get("expireAfterSeconds"),
                unique=index.document.get("unique", False),
                sparse=index.document.get("sparse", False),
                name=index.document.get("name"),
                partialFilterExpression=index.document.get("partialFilterExpression"),
            )
            for index in indexes
        ]

    Collection.create_indexes = create_indexes


def _real_mongo_uri() -> str | None:
    """
    A throwaway MongoDB to run tests against instead of mongomock.

    Run with ``-o asyncio_default_test_loop_scope=session``: the client is
    bound to the event loop it was created on.
    """
    if os.getenv("SAAS_TEST_REAL_MONGO", "").lower() in {"1", "true", "yes"}:
        return os.getenv("MONGO_TEST_URI")
    return None


@pytest.fixture(scope="session")
def mongo_client() -> AsyncGenerator[object]:
    real_uri = _real_mongo_uri()
    if real_uri:
        from pymongo import AsyncMongoClient

        yield AsyncMongoClient(real_uri)
        return
    from mongomock_motor import AsyncMongoMockClient

    _patch_mongomock_aggregate_to_be_awaitable()
    _patch_mongomock_partial_indexes()
    yield AsyncMongoMockClient()


# Async setup function to initialize the database with Beanie
async def init_db(mongo_client: object) -> None:
    if _real_mongo_uri():
        name = f"saas_test_{os.getpid()}"
        await mongo_client.drop_database(name)
        await init_beanie(
            database=mongo_client.get_database(name),
            document_models=get_all_subclasses(base_mongo_models.BaseEntity),
        )
        return
    database = mongo_client.get_database("test_db")

    original_list_collection_names = database.list_collection_names

    async def list_collection_names(
        session: object | None = None,
        comment: object | None = None,
        **kwargs: object,
    ) -> list[str]:
        """Compatibility wrapper for older mongomock_motor versions."""
        del comment  # mongomock_motor does not accept this kwarg
        filter_value = kwargs.pop("filter", None)
        filter_data = (
            {key: value for key, value in filter_value.items() if isinstance(key, str)}
            if isinstance(filter_value, Mapping)
            else None
        )
        kwargs.pop("authorizedCollections", None)
        kwargs.pop("nameOnly", None)
        call_kwargs: dict[str, object] = {}
        if session is not None:
            call_kwargs["session"] = session
        if filter_data is not None:
            call_kwargs["filter"] = filter_data
        return await original_list_collection_names(**call_kwargs)

    database.list_collection_names: Callable[..., Awaitable[list[str]]] = (
        list_collection_names
    )

    await init_beanie(
        database=database,
        document_models=get_all_subclasses(base_mongo_models.BaseEntity),
    )


@pytest_asyncio.fixture(scope="session", autouse=True)
async def db(mongo_client: object) -> AsyncGenerator[None]:
    Settings.config_logger()
    logging.info("Initializing database")
    await init_db(mongo_client)
    logging.info("Database initialized")
    yield
    logging.info("Cleaning up database")


@pytest_asyncio.fixture(autouse=True)
async def leftover_redis() -> AsyncGenerator[object]:
    """Fresh in-memory Redis per test so cache state never leaks between tests."""
    from fakeredis import FakeAsyncRedis

    from apps.enrollment import leftover_cache

    redis = FakeAsyncRedis()
    leftover_cache.set_client(redis)
    yield redis
    leftover_cache.set_client(None)
    await redis.aclose()


@pytest_asyncio.fixture(scope="session")
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    """Fixture to provide an AsyncClient for FastAPI app."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url=f"https://test.uln.me{Settings.base_path}",
    ) as ac:
        yield ac


@pytest_asyncio.fixture(scope="session")
async def authenticated_client(
    client: httpx.AsyncClient,
    constants: StaticData,
) -> AsyncGenerator[httpx.AsyncClient]:
    """Client acting as a tenant business user; USSO is replaced in-process."""
    business = UserData(
        sub=constants.user_id_1_1,
        tenant_id=constants.tenant_id_1,
        scopes=["*:*"],
    )

    async def get_user(
        self: usso_routes.AbstractUSSORouterBase,
        request: object,
        **kwargs: object,
    ) -> UserData:
        return business

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", get_user)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fastapi_app),
            base_url=client.base_url,
            headers={"x-api-key": "test-api-key"},
        ) as ac:
            yield ac


@pytest.fixture(scope="session")
def constants() -> StaticData:
    return StaticData()


@pytest.fixture(scope="module")
def enrollment_dicts() -> list[dict]:
    now = datetime.now()

    enrollment_dicts = []
    enrollment_dicts.append({
        "expire_at": now + timedelta(seconds=2),
        "bundles": [{"asset": "image", "quota": 10}],
    })
    enrollment_dicts.append({
        "expire_at": None,
        "bundles": [{"asset": "image", "quota": 10}],
    })
    enrollment_dicts.append({
        "expire_at": now + timedelta(seconds=11),
        "bundles": [{"asset": "image", "quota": 10}],
        "variant": "variant",
    })
    enrollment_dicts.append({
        "expire_at": now + timedelta(seconds=1),
        "bundles": [{"asset": "image", "quota": 10}, {"asset": "text", "quota": 10}],
    })
    enrollment_dicts.append({
        "expire_at": now + timedelta(seconds=100),
        "bundles": [{"asset": "text", "quota": 10}],
    })
    return enrollment_dicts


def uid(i: int) -> str:
    return f"{i:032}"


@pytest_asyncio.fixture(scope="module")
async def enrollments(
    constants: StaticData, enrollment_dicts: list[dict]
) -> AsyncGenerator[list[Enrollment]]:
    from apps.enrollment.models import Enrollment

    now = datetime.now()

    try:
        enrollments = []
        for i, enrollment_dict in enumerate(enrollment_dicts):
            enrollment = await Enrollment.get_item(
                uid=uid(i + 1),
                tenant_id=constants.tenant_id_1,
                user_id=None,
                ignore_user_id=True,
            )
            if enrollment:
                await enrollment.delete()

            enrollment = Enrollment(
                uid=uid(i + 1),
                created_at=now - timedelta(seconds=2),
                tenant_id=constants.tenant_id_1,
                user_id=constants.user_id_1_1,
                status="active",
                price=0,
                **enrollment_dict,
            )
            await enrollment.save()
            enrollments.append(enrollment)
    except Exception as e:
        import traceback

        traceback_str = "".join(traceback.format_tb(e.__traceback__))

        logging.exception("create base enrollments: \n%s", traceback_str)
    yield enrollments

    for enrollment in enrollments:
        await enrollment.delete()


@pytest_asyncio.fixture(autouse=True)
async def _clean_repair_markers() -> AsyncGenerator[None]:
    """
    Unfinished repair markers are found whatever their date, so a marker left
    by one test must never be seen by the next.
    """
    from apps.usage.models import RefundRepairItem

    await RefundRepairItem.get_pymongo_collection().delete_many({})
    yield
    await RefundRepairItem.get_pymongo_collection().delete_many({})
