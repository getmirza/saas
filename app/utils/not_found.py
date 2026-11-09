"""
Return a real 404 for a missing item.

fastapi-mongo-base 1.3.6 raises its 404 with ``error=`` instead of the required
``error_code=``, so every lookup of an unknown uid crashed with a TypeError and
answered 500 (Sentry saas #299-#301). Newer releases fix it; until saas moves
off 1.3.6, routers mix this in ahead of ``AbstractTenantUSSORouter``.
"""

from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.models import BaseEntity


class NotFoundIs404Mixin:
    """Override the library ``get_item`` with the same lookup and a valid 404."""

    async def get_item(
        self,
        uid: str,
        tenant_id: str | None = None,
        is_deleted: bool = False,
        **kwargs: object,
    ) -> BaseEntity:
        """Fetch one item by uid; raise 404 if not found."""
        ignore_attr = f"ignore_{self.owner_attr}"
        owner_value = kwargs.pop(self.owner_attr, None)
        ignore_val = kwargs.pop(ignore_attr, True)
        item = await self.model.get_item(
            uid=uid,
            tenant_id=tenant_id,
            is_deleted=is_deleted,
            **{self.owner_attr: owner_value, ignore_attr: ignore_val},
            **kwargs,
        )
        if item is None:
            name = self.model.__name__.capitalize()
            raise BaseHTTPException(
                status_code=404,
                error_code="item_not_found",
                detail=f"{name} not found",
                message={"en": f"{name} not found", "fa": "مورد پیدا نشد"},
            )
        return item
