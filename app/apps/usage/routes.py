import logging
from datetime import datetime
from decimal import Decimal

from fastapi import Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.schemas import PaginatedResponse
from fastapi_mongo_base.utils import usso_routes
from pymongo.errors import DuplicateKeyError
from usso import UserData

from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle
from utils.access import own_ids, require_own_or_scope, require_scope
from utils.not_found import NotFoundIs404Mixin

from . import usage_lock
from .actor import usage_actor
from .models import Usage
from .schemas import UsageConsumption, UsageCreateSchema, UsageSchema
from .services import record_usage

logger = logging.getLogger(__name__)


def give_back(
    leftover: list[Bundle], enrollment: Enrollment, asset: str, amount: Decimal
) -> tuple[list[Bundle], Decimal]:
    """
    Return ``amount`` of ``asset`` to an enrollment's leftover bundles.

    A usage draws from the first bundle of the asset (``use_enrollment_quota``),
    so only that bundle gets the amount back. When the usage emptied the entry,
    the asset has no bundle left: a credit (borrowed) entry stores ``[]``, and a
    bundle drained below the amount is dropped. The bundle is then put back,
    shaped like the granted one; otherwise the reversal is saved but the
    balance and the debt do not change.

    The leftover never grows past what was granted, minus, on a credit entry,
    what the user already paid of it (``settled_debt``). Coins already paid are not
    put back on the entry, where they could be spent again without a new debt;
    they are returned as the second value, for the caller to record.
    """
    leftover = [bundle.model_copy() for bundle in leftover]
    granted = sum((b.quota for b in enrollment.bundles if b.asset == asset), Decimal(0))
    # On a credit entry ``settled_debt`` is what the user paid of it. A pack
    # bought while in debt also stores ``settled_debt`` (the debt it paid off),
    # but its bundles already hold only the rest, so it is not subtracted.
    settled = (
        Decimal(str((enrollment.meta_data or {}).get("settled_debt", "0")))
        if enrollment.acquisition_type == AcquisitionType.borrowed
        else Decimal(0)
    )
    current = sum((b.quota for b in leftover if b.asset == asset), Decimal(0))
    given = min(amount, max(Decimal(0), granted - settled - current))
    if given > 0:
        for bundle in leftover:
            if bundle.asset == asset:
                bundle.quota += given
                break
        else:
            shape = next(
                (b for b in enrollment.bundles if b.asset == asset),
                Bundle(asset=asset, quota=0),
            )
            leftover.append(shape.model_copy(update={"quota": given}))
    return leftover, amount - given


class UsageRouter(NotFoundIs404Mixin, usso_routes.AbstractTenantUSSORouter):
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
        require_own_or_scope(
            user,
            self.resource_path,
            "create",
            user_id=data.user_id,
            workspace_id=data.workspace_id,
        )
        actor_type, actor_id = usage_actor(user)
        user_id = data.user_id or user.uid
        workspace_id = data.workspace_id or getattr(user, "workspace_id", None)
        postpaid = await Configuration.is_postpaid(user.tenant_id)
        variant = data.variant or None

        item = await record_usage(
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
                user_id=item.user_id,
                workspace_id=item.workspace_id,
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
        # A refund rewrites leftovers too, so it waits for usages on the same
        # coins (and they for it) instead of racing them.
        lock_keys = {f"{user.tenant_id}:user:{item.user_id}"} | {
            f"{user.tenant_id}:enrollment:{c.enrollment_id}" for c in item.consumptions
        }
        async with usage_lock.hold(lock_keys):
            return await self._reverse(user, item, cancel_key, cancelled_by)

    @staticmethod
    async def _reverse(
        user: UserData,
        item: Usage,
        cancel_key: str,
        cancelled_by: tuple[str, str],
    ) -> Usage:
        existing = await Usage.find_one({
            "tenant_id": user.tenant_id,
            "idempotency_key": cancel_key,
            "is_deleted": False,
        })
        if existing:
            return existing

        cancel_consumptions = []
        not_given_back: dict[str, str] = {}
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
            leftover_bundles, unreturned = give_back(
                await enrollment.get_leftover_bundles(),
                enrollment,
                item.asset,
                consumption.amount,
            )
            if unreturned > 0:
                not_given_back[enrollment.uid] = str(unreturned)
            new_consumption = UsageConsumption(
                enrollment_id=enrollment.uid,
                amount=-consumption.amount,
                leftover_bundles=leftover_bundles,
            )
            cancel_consumptions.append(new_consumption)

        if not_given_back:
            logger.warning(
                "usage.cancel_paid_part usage=%s user=%s entries=%s",
                item.uid,
                item.user_id[:8],
                not_given_back,
            )

        cancel_item = Usage(
            tenant_id=user.tenant_id,
            user_id=item.user_id,
            workspace_id=item.workspace_id,
            asset=item.asset,
            amount=item.amount,
            variant=item.variant,
            # Coins the user had already paid for are not on any entry; the
            # reversal names them so they can be paid back.
            meta_data=(
                {**(item.meta_data or {}), "refund_not_given_back": not_given_back}
                if not_given_back
                else item.meta_data
            ),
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
