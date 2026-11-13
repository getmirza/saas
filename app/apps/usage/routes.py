import logging
from datetime import datetime
from decimal import Decimal

from fastapi import Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.schemas import PaginatedResponse
from fastapi_mongo_base.utils import usso_routes
from pymongo.errors import DuplicateKeyError
from usso import UserData

from apps.billing.invoice_services import record_credit_note
from apps.config.models import Configuration
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import Bundle
from utils.access import own_ids, require_own_or_scope, require_scope
from utils.not_found import NotFoundIs404Mixin

from . import usage_lock
from .actor import usage_actor
from .models import Usage
from .refunds import (
    INVOICED,
    PAID,
    add_to_pack,
    close_credit_entry,
    find_active_pack,
    grant_wallet_coins,
    is_expired,
    refund_entry,
    refund_logger,
    warn_no_active_pack,
)
from .schemas import UsageConsumption, UsageCreateSchema, UsageSchema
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

        lines: dict[str, UsageConsumption] = {}
        not_given_back: dict[str, dict[str, str]] = {}
        redirected: dict[str, dict[str, str]] = {}
        enrollment_ids = [c.enrollment_id for c in item.consumptions]
        enrollments = await Enrollment.find({
            "uid": {"$in": enrollment_ids},
            "is_deleted": False,
        }).to_list()
        enrollments_by_id = {e.uid: e for e in enrollments}
        now = datetime.now()

        async def leftover_of(entry: Enrollment) -> list[Bundle]:
            line = lines.get(entry.uid)
            return line.leftover_bundles if line else await entry.get_leftover_bundles()

        def put(entry_id: str, amount: Decimal, leftover: list[Bundle]) -> None:
            line = lines.get(entry_id)
            lines[entry_id] = UsageConsumption(
                enrollment_id=entry_id,
                amount=(line.amount if line else Decimal(0)) + amount,
                leftover_bundles=leftover,
            )

        for consumption in item.consumptions:
            enrollment = enrollments_by_id.get(consumption.enrollment_id)
            if not enrollment:
                continue
            if is_expired(enrollment, now):
                # Rule 3: the coins go to the user's active pack, not to a pack
                # nobody can use. With none, the original pack gets them.
                target = await find_active_pack(
                    tenant_id=user.tenant_id,
                    user_id=item.user_id,
                    workspace_id=item.workspace_id,
                    asset=item.asset,
                    variant=item.variant,
                    exclude={enrollment.uid},
                )
                if target:
                    put(
                        target.uid,
                        -consumption.amount,
                        add_to_pack(
                            await leftover_of(target),
                            target,
                            item.asset,
                            consumption.amount,
                        ),
                    )
                    redirected[enrollment.uid] = {
                        "to": target.uid,
                        "amount": str(consumption.amount),
                    }
                    continue
                warn_no_active_pack(
                    usage_id=item.uid,
                    entry_id=enrollment.uid,
                    amount=consumption.amount,
                )
            leftover_bundles, kept = refund_entry(
                await leftover_of(enrollment),
                enrollment,
                item.asset,
                consumption.amount,
            )
            if kept:
                kept_key = f"{cancel_key}:{enrollment.uid}"
                amount = Decimal(kept["amount"])
                if kept["reason"] == INVOICED:
                    # Rule 1: invoice and debt stay; the next invoice is lowered.
                    note = await record_credit_note(
                        tenant_id=user.tenant_id,
                        invoice_id=kept["invoice_id"],
                        amount=amount,
                        key=kept_key,
                        user_id=item.user_id,
                        workspace_id=item.workspace_id,
                        meta_data={"charge": item.uid, "entry": enrollment.uid},
                    )
                    kept |= {"given_as": "credit_note", "credit_note_id": note.uid}
                elif kept["reason"] == PAID:
                    # Rule 2: already paid, so the coins go to the wallet.
                    wallet = await grant_wallet_coins(
                        tenant_id=user.tenant_id,
                        user_id=item.user_id,
                        workspace_id=item.workspace_id,
                        asset=item.asset,
                        amount=amount,
                        variant=enrollment.variant,
                        key=f"refund-paid:{kept_key}",
                        meta_data={"charge": item.uid, "entry": enrollment.uid},
                    )
                    kept |= {"given_as": "wallet", "wallet_entry_id": wallet.uid}
                not_given_back[enrollment.uid] = kept
            # Closed before the reversal is saved: a crash in between leaves a
            # closed entry (harmless), never refunded coins that can be spent.
            await close_credit_entry(enrollment)
            put(enrollment.uid, -consumption.amount, leftover_bundles)
        cancel_consumptions = list(lines.values())

        if not_given_back:
            refund_logger().warning(
                "usage.cancel_not_given_back usage=%s user=%s entries=%s",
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
            # Coins already paid, or already on an invoice, are not given back
            # here; the reversal names them, with the reason, for the owner.
            meta_data=(
                {
                    **(item.meta_data or {}),
                    **(
                        {"refund_not_given_back": not_given_back}
                        if not_given_back
                        else {}
                    ),
                    **({"refund_redirected": redirected} if redirected else {}),
                }
                if not_given_back or redirected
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
