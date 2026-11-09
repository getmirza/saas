"""A missing item is a 404, never a 500 (Sentry saas #299-#301)."""

import httpx
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/enrollments/balance",
        "/enrollments/01a1c115-0000-7000-8000-000000000000",
        "/usages/01a1c115-0000-7000-8000-000000000000",
    ],
)
async def test_unknown_item_is_404(
    authenticated_client: httpx.AsyncClient, path: str
) -> None:
    response = await authenticated_client.get(path)
    assert response.status_code == 404
    assert response.json().get("error_code") == "item_not_found"
