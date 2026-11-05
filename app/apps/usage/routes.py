from datetime import datetime

from fastapi import Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.schemas import PaginatedResponse
from fastapi_mongo_base.utils import usso_routes
from pymongo.errors import DuplicateKeyError
from usso import UserData

from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from utils.access import is_own, own_ids, require_scope

from .actor import usage_actor
from .models import Usage
from .schemas import UsageConsumption, UsageCreateSchema, UsageSchema
from .services import create_usage


class UsageRouter(usso_routes.AbstractTenantUSSORouter):
    """
    Router for handling usage-related operations.

    Inherits from AbstractAuthRouter class and provides implementation for
    listing, retrieving, and creating usage items.

    Attributes:
        model (Type[Usage]): The model class for usage items.
        schema (Type[UsageSchema]): The schema class for usage items.

    Methods:
        config_schemas: Configures the schemas for the router.
        config_routes: Configures the routes for the router.
        list_items: Retrieves a list of usage items with pagination.
        retrieve_item: Retrieves a specific usage item.
        create_item: Creates a new usage item.
    """

    model = Usage
    schema = UsageSchema

    def config_routes(self) -> None:
        """
        Configures the routes for the router.

        Returns:
            None
        """
        super().config_routes(update_route=False, delete_route=False)
        self.router.add_api_route(
            "/{uid:str}/cancel",
            self.cancel_item,
            methods=["POST"],
            response_model=self.retrieve_response_schema,
        )

    async def list_items(
        self,
        request: Request,
        offset: int = 0,
        limit: int = 10,
        user_id: str | None = None,
        asset: str | None = None,
        variant: str | None = None,
        created_at_from: datetime | None = None,
        created_at_to: datetime | None = None,
        actor_type: str | None = None,
        actor_id: str | None = None,
    ) -> PaginatedResponse[UsageSchema]:
        """
        List usages with pagination.

        Args:

            offset (int, optional): The offset for pagination. Defaults to 0.
            limit (int, optional): The limit for pagination. Defaults to 10.

        Returns:

            The list of usages.
        """
        return await self._list_items(
            request=request,
            offset=offset,
            limit=limit,
            user_id=user_id,
            asset=asset,
            variant=variant,
            created_at_from=created_at_from,
            created_at_to=created_at_to,
            actor_type=actor_type,
            actor_id=actor_id,
        )
        user = await self.get_user(request)
        user_id = user_id or user.uid
        items, total = await self.model.list_total_combined(
            user_id=user_id,
            tenant_id=user.tenant_id,
            offset=offset,
            limit=limit,
            asset=asset,
            variant=variant,
            created_at_from=created_at_from,
            created_at_to=created_at_to,
        )

        items_in_schema = [self.list_item_schema(**item.model_dump()) for item in items]

        return PaginatedResponse(
            items=items_in_schema, offset=offset, limit=limit, total=total
        )

    async def retrieve_item(self, request: Request, uid: str) -> UsageSchema:
        user = await self.get_user(request)
        item = await self.get_item(uid=uid, user_id=None, tenant_id=user.tenant_id)
        await self.authorize(
            action="read",
            user=user,
            filter_data=item.model_dump(),
        )
        return item

    async def create_item(
        self, request: Request, data: UsageCreateSchema, borrow: bool = False
    ) -> Usage:
        """
        Create an usage item and calculate the leftover bundles.

        Args:

            enrollment_id: str | None, the enrollment that the usage
            is associated with. If not provided, the usage will be associated to
            the best matching enrollment.
            asset: str, the asset name that the usage is associated with.
            amount: Decimal, the amount of the asset that is used. Defaults to 1.
            variant: str | None, the variant of the asset that is used
            if the usage could be passed in variant limitation. In normal use cases,
            this does not need to be provided.
            meta_data: dict | None, the metadata of the usage.

        Note:

            If not provided, the usage will be associated with
            the best matching enrollment. The best matching is determined
            by the following order:
            1. The enrollment that has the same enrollment_id.
            2. The enrollment that has the same asset and variant.
            3. The enrollment expired the earliest.

            The system will use the enrollments one by one until the amount is used up.

        Returns:

            list[dict]: The list of created usage items. Each related to an enrollment.

        Raises:
            AuthorizationException:
                If the user is not authorized to create an enrollment.
        """
        user = await self.get_user(request)
        # A person spends their own coins; charging anyone else needs a scope.
        if not is_own(user, user_id=data.user_id, workspace_id=data.workspace_id):
            require_scope(
                user,
                self.resource_path,
                "create",
                {"user_id": data.user_id, "workspace_id": data.workspace_id},
            )
        actor_type, actor_id = usage_actor(user)
        user_id = data.user_id or user.uid
        workspace_id = data.workspace_id or getattr(user, "workspace_id", None)
        postpaid = await Configuration.is_postpaid(user.tenant_id)
        variant = data.variant or None

        item = await create_usage(
            tenant_id=user.tenant_id,
            user_id=user_id,
            asset=data.asset,
            amount=data.amount,
            variant=variant,
            enrollment_id=data.enrollment_id,
            meta_data=data.meta_data,
            borrow=borrow or postpaid,
            workspace_id=workspace_id,
            idempotency_key=data.idempotency_key,
            actor_type=actor_type,
            actor_id=actor_id,
        )
        await item.save()
        return item

    def _require_cancel_permission(self, user: UserData, item: Usage) -> None:
        """
        A person may cancel only a usage they recorded themselves (a hold).

        Refunding what a service charged them, or touching another user's
        usage, needs a scope.
        """
        recorded_it = (item.actor_type, item.actor_id) == usage_actor(user)
        if not (recorded_it and item.user_id in own_ids(user)):
            require_scope(
                user,
                self.resource_path,
                "update",
                {"user_id": item.user_id, "workspace_id": item.workspace_id},
            )

    async def cancel_item(self, request: Request, uid: str) -> Usage:
        """
        Cancel a usage item.

        Args:

            uid: The uid of the usage.

        Returns:

            The canceled usage.
        """
        user = await self.get_user(request)
        cancelled_by = usage_actor(user)

        # A partner cancels a usage it created for one of its users, so the
        # lookup is by tenant and uid, not by the owner of the usage.
        item: Usage = await self.model.get_item(
            uid, tenant_id=user.tenant_id, ignore_user_id=True
        )

        if not item:
            raise BaseHTTPException(
                status_code=404,
                error_code="item_not_found",
                message=f"{self.model.__name__.capitalize()} not found",
            )

        self._require_cancel_permission(user, item)

        if any(c.amount < 0 for c in item.consumptions):
            raise BaseHTTPException(
                status_code=409,
                error_code="usage_is_reversal",
                message="A reversal cannot be cancelled again",
            )

        # One usage has at most one reversal: a repeated cancel (retry, double
        # click, concurrent partner) returns it instead of crediting again. The
        # unique (tenant_id, idempotency_key) index also settles races.
        cancel_key = f"cancel:{item.uid}"
        existing = await Usage.find_one({
            "tenant_id": user.tenant_id,
            "idempotency_key": cancel_key,
            "is_deleted": False,
        })
        if existing:
            return existing

        cancel_consumptions = []
        enrollment_ids = [c.enrollment_id for c in item.consumptions]
        enrollments = await Enrollment.find({
            "uid": {"$in": enrollment_ids},
            "is_deleted": False,
        }).to_list()
        enrollments_by_id = {e.uid: e for e in enrollments}

        for consumption in item.consumptions:
            enrollment = enrollments_by_id.get(consumption.enrollment_id)
            if not enrollment:
                continue
            leftover_bundles = await enrollment.get_leftover_bundles()
            for bundle in leftover_bundles:
                if bundle.asset == item.asset:
                    bundle.quota += consumption.amount
            new_consumption = UsageConsumption(
                enrollment_id=enrollment.uid,
                amount=-consumption.amount,
                leftover_bundles=leftover_bundles,
                # TODO check if the leftover bundles are correct
            )
            cancel_consumptions.append(new_consumption)

        cancel_item = Usage(
            tenant_id=user.tenant_id,
            user_id=item.user_id,
            workspace_id=item.workspace_id,
            asset=item.asset,
            amount=item.amount,
            variant=item.variant,
            meta_data=item.meta_data,
            # The cancellation is recorded under whoever cancelled, not under
            # whoever sent the original usage.
            actor_type=cancelled_by[0],
            actor_id=cancelled_by[1],
            consumptions=cancel_consumptions,
            idempotency_key=cancel_key,
        )
        try:
            await cancel_item.save()
        except DuplicateKeyError:
            existing = await Usage.find_one({
                "tenant_id": user.tenant_id,
                "idempotency_key": cancel_key,
                "is_deleted": False,
            })
            if existing:
                return existing
            raise
        return cancel_item


router = UsageRouter().router
