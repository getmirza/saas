import logging
from datetime import datetime

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi_mongo_base.core.exceptions import (
    BaseHTTPException,
    base_http_exception_handler,
)
from fastapi_mongo_base.schemas import PaginatedResponse
from fastapi_mongo_base.utils import usso_routes
from pymongo.errors import DuplicateKeyError
from usso import UserData

from apps.config.models import Configuration
from apps.enrollment import leftover_cache
from apps.enrollment.models import Enrollment
from utils.access import own_ids, require_own_or_scope, require_scope
from utils.not_found import NotFoundIs404Mixin

from . import usage_lock, usage_parts
from .actor import usage_actor
from .models import Usage
from .refunds import RefundConflictError, plan_reversal, refund_logger
from .schemas import UsageCancelResponse, UsageCreateSchema, UsageSchema
from .services import record_usage

logger = logging.getLogger(__name__)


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
            response_model=UsageCancelResponse,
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

        # A part of an operation pays only what the operation's other parts
        # have not paid (see usage_parts).
        if data.operation_key:
            # Only a service may tie a usage to an operation: a person could
            # name a real operation with made-up units and make it free.
            require_scope(
                user,
                self.resource_path,
                "create",
                user_id=user_id,
                workspace_id=workspace_id,
            )
        part = await usage_parts.price(user.tenant_id, user_id, data)
        if part.covered:
            return JSONResponse(part.covered_body(user.tenant_id, user_id, data))
        try:
            item = await record_usage(
                tenant_id=user.tenant_id,
                user_id=user_id,
                asset=data.asset,
                amount=part.amount,
                variant=variant,
                enrollment_id=data.enrollment_id,
                meta_data=part.meta_data,
                borrow=borrow or postpaid,
                workspace_id=workspace_id,
                idempotency_key=data.idempotency_key,
                actor_type=actor_type,
                actor_id=actor_id,
            )
        except BaseException:
            # A charge whose usage is not recorded must not stay in the
            # operation (its units would count as paid). If the usage was
            # saved after all, the retry with the same key counts it again.
            await part.release()
            raise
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

    async def cancel_item(self, request: Request, uid: str) -> UsageCancelResponse:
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
        # The workspace key makes a payment by another member of the team (which
        # holds the workspace key, not this user's) wait too, and so does an
        # invoice run for the scope (invoice_services).
        # The user's active packs are locked too: a refund on an expired pack
        # may go to one of them.
        lock_keys = (
            {f"{user.tenant_id}:user:{item.user_id}"}
            | {
                f"{user.tenant_id}:enrollment:{c.enrollment_id}"
                for c in item.consumptions
            }
            | await usage_lock.keys_for(
                user.tenant_id, item.user_id, item.workspace_id, item.asset
            )
        )
        if item.workspace_id:
            lock_keys.add(f"{user.tenant_id}:workspace:{item.workspace_id}")
        # A usage can draw from a pack of another billing owner (a personal
        # usage from a team pack the user bought). If that pack expired, the
        # refund goes to a pack of THAT owner, so its scope is locked as well.
        sources = await Enrollment.find({
            "uid": {"$in": [c.enrollment_id for c in item.consumptions]}
        }).to_list()
        for source in sources:
            lock_keys |= await usage_lock.keys_for(
                user.tenant_id, source.user_id, source.workspace_id, item.asset
            )
            if source.workspace_id:
                lock_keys.add(f"{user.tenant_id}:workspace:{source.workspace_id}")
        async with usage_lock.hold(lock_keys):
            reversal, replay = await self._reverse(
                user, item, cancel_key, cancelled_by, lock_keys
            )
        return cancel_response(reversal, replay=replay)

    @staticmethod
    async def _reverse(
        user: UserData,
        item: Usage,
        cancel_key: str,
        cancelled_by: tuple[str, str],
        lock_keys: set[str] | None = None,
    ) -> tuple[Usage, bool]:
        existing = await Usage.find_one({
            "tenant_id": user.tenant_id,
            "idempotency_key": cancel_key,
            "is_deleted": False,
        })
        if existing:
            # A crash after the reversal was saved but before the cache was
            # settled is repaired here by clearing (never by writing a value).
            await _clear_or_fail(existing)
            return existing, True

        try:
            plan = await plan_reversal(
                tenant_id=user.tenant_id,
                item=item,
                cancel_key=cancel_key,
                lockable=lock_keys,
            )
        except RefundConflictError as error:
            raise BaseHTTPException(
                status_code=409, error_code="refund_conflict", message=str(error)
            ) from error
        cancel_consumptions = list(plan.lines.values())
        not_given_back = plan.not_given_back

        if not_given_back:
            refund_logger().warning(
                "usage.cancel_not_restored_on_entry usage=%s user=%s entries=%s",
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
            # Coins already paid, or on an invoice, are not restored on their
            # entry; the reversal names where they went (wallet, manual credit flag).
            meta_data=plan.meta_data(item.meta_data),
            # The cancellation is recorded under whoever cancelled, not under
            # whoever sent the original usage.
            actor_type=cancelled_by[0],
            actor_id=cancelled_by[1],
            consumptions=cancel_consumptions,
            idempotency_key=cancel_key,
        )
        # Cleared BEFORE the write: whatever stale value Redis holds for these
        # entries must not outlive the reversal. If Redis cannot be reached
        # nothing has been written yet, so the client simply retries.
        if not await leftover_cache.invalidate(list(plan.lines)):
            raise _cache_unavailable()
        try:
            await cancel_item.save()
        except DuplicateKeyError:
            existing = await Usage.find_one({
                "tenant_id": user.tenant_id,
                "idempotency_key": cancel_key,
                "is_deleted": False,
            })
            if existing:
                await _clear_or_fail(existing)
                return existing, True
            raise
        await _clear_or_fail(cancel_item)
        return cancel_item, False


class CacheUnavailableError(BaseHTTPException):
    """503 with ``Retry-After``: the balance cache could not be cleared."""

    retry_after_seconds = 5


def _cache_unavailable() -> CacheUnavailableError:
    return CacheUnavailableError(
        status_code=503,
        error_code="cache_unavailable",
        message="The balance cache could not be updated; retry the same request",
    )


def cache_unavailable_handler(
    request: Request, exc: CacheUnavailableError
) -> JSONResponse:
    """The usual error body, plus ``Retry-After`` (the base handler has none)."""
    response = base_http_exception_handler(request, exc)
    response.headers["Retry-After"] = str(exc.retry_after_seconds)
    return response


async def _clear_or_fail(reversal: Usage) -> None:
    """
    Make sure Redis cannot show a balance older than a saved reversal.

    Only ever CLEARS the reversal's entries, never writes a value: a value
    written now could be older than a later usage whose entry has expired
    since (the cache refuses an older value only while a newer one is stored),
    and a replayed cancel would then show, and let a spend use, coins already
    spent. Readers reload from MongoDB. If Redis cannot be reached the request
    fails with 503 (retry): the reversal is saved, a retry only repeats this.
    """
    if not await leftover_cache.invalidate(list(reversal.leftover_cache_entries())):
        raise _cache_unavailable()


def cancel_response(reversal: Usage, *, replay: bool) -> UsageCancelResponse:
    """
    The cancel success body: the reversal plus the refund contract (version 1).

    The contract is stored on the reversal when it is created, so a replay
    returns the same numbers with ``outcome`` ``replay`` and ``replay_of`` the
    first outcome. A reversal saved before the contract existed has no result:
    the contract fields are null (a consumer keeps such a refund pending).
    """
    body = reversal.model_dump()
    result = (reversal.meta_data or {}).get("refund_result")
    if result:
        contract = dict(result)
        if replay:
            contract |= {"outcome": "replay", "replay_of": result["outcome"]}
        body |= contract
    return UsageCancelResponse.model_validate(body)


router = UsageRouter().router
