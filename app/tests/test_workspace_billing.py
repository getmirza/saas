from collections.abc import AsyncGenerator

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.enrollment.models import Enrollment
from apps.usage.services import create_usage, select_enrollment
from tests.constants import StaticData

from .conftest import uid

WORKSPACE_1 = "workspace-0000-0000-0000-000000000001"


@pytest.fixture
async def workspace_enrollment(
    constants: StaticData,
) -> AsyncGenerator[Enrollment]:
    """An enrollment owned by a workspace rather than any single member."""
    enrollment = Enrollment(
        uid=uid(900),
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_1,
        workspace_id=WORKSPACE_1,
        status="active",
        price=0,
        bundles=[{"asset": "image", "quota": 10}],
    )
    await enrollment.save()
    yield enrollment
    await enrollment.delete()


def test_base_query_prefers_workspace_over_user(
    constants: StaticData,
) -> None:
    query = Enrollment.get_active_enrollments_base_query(
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_1,
        workspace_id=WORKSPACE_1,
    )
    assert query["workspace_id"] == WORKSPACE_1
    assert "user_id" not in query


def test_base_query_falls_back_to_user_id_when_no_workspace(
    constants: StaticData,
) -> None:
    """Existing per-user behavior must stay unchanged when workspace_id is absent."""
    query = Enrollment.get_active_enrollments_base_query(
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_1,
    )
    assert query["user_id"] == constants.user_id_1_1
    assert "workspace_id" not in query


@pytest.mark.asyncio
async def test_quotas_by_workspace_ignores_requesters_personal_user_id(
    constants: StaticData,
    workspace_enrollment: Enrollment,
) -> None:
    # A member with a *different* personal user_id can still draw from the
    # workspace's pooled quota, because lookup is keyed by workspace_id.
    quota = await Enrollment.quotas(
        tenant_id=constants.tenant_id_1,
        asset="image",
        user_id=constants.user_id_1_2,
        workspace_id=WORKSPACE_1,
    )
    assert quota == 10

    # Without workspace_id, the same personal user_id sees nothing -- the
    # enrollment is workspace-owned, not owned by user_id_1_2.
    quota_without_workspace = await Enrollment.quotas(
        tenant_id=constants.tenant_id_1,
        asset="image",
        user_id=constants.user_id_1_2,
    )
    assert quota_without_workspace == 0


@pytest.mark.asyncio
async def test_select_enrollment_draws_from_workspace_pool(
    constants: StaticData,
    workspace_enrollment: Enrollment,
) -> None:
    enrollment_quotas, residual = await select_enrollment(
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_2,
        asset="image",
        amount=4,
        workspace_id=WORKSPACE_1,
    )
    assert residual == 0
    assert len(enrollment_quotas) == 1
    assert enrollment_quotas[0][0].uid == workspace_enrollment.uid


@pytest.mark.asyncio
async def test_create_usage_stamps_acting_user_and_workspace(
    constants: StaticData,
    workspace_enrollment: Enrollment,
) -> None:
    usage = await create_usage(
        tenant_id=constants.tenant_id_1,
        user_id=constants.user_id_1_2,
        asset="image",
        amount=3,
        workspace_id=WORKSPACE_1,
    )
    assert usage.workspace_id == WORKSPACE_1
    # Traceability: the usage still records who actually incurred it, even
    # though the quota was drawn from the workspace's shared pool.
    assert usage.user_id == constants.user_id_1_2


@pytest.mark.asyncio
async def test_create_usage_is_idempotent_for_same_task_key(
    constants: StaticData,
    workspace_enrollment: Enrollment,
) -> None:
    kwargs = {
        "tenant_id": constants.tenant_id_1,
        "user_id": constants.user_id_1_2,
        "asset": "image",
        "amount": 3,
        "workspace_id": WORKSPACE_1,
        "idempotency_key": "ai-toolkit:image:task-1",
    }
    first = await create_usage(**kwargs)
    await first.save()
    second = await create_usage(**kwargs)

    assert second.uid == first.uid


@pytest.mark.asyncio
async def test_create_usage_without_workspace_id_is_unaffected(
    constants: StaticData,
    workspace_enrollment: Enrollment,
) -> None:
    """Regression: omitting workspace_id must not touch the workspace pool."""
    with pytest.raises(BaseHTTPException) as exc_info:
        await create_usage(
            tenant_id=constants.tenant_id_1,
            user_id=constants.user_id_1_2,
            asset="image",
            amount=1,
        )
    assert exc_info.value.error_code == "insufficient_enrollment"
