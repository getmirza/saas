import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

from fastapi import Query, Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.schemas import PaginatedResponse
from fastapi_mongo_base.utils import usso_routes
from pymongo.errors import DuplicateKeyError

from apps.billing import (
    PaymentRecord,  # ruff: ignore[unused-import] — register document model
)
from apps.billing.enrollment_side_effects import apply_enrollment_side_effects
from server.config import Settings
from utils.access import require_own_or_scope, require_scope
from utils.not_found import NotFoundIs404Mixin

from .billing_scope import resolve_billing_scope
from .billing_snapshot import build_billing_snapshot
from .models import Enrollment
from .schemas import (
    AcquisitionType,
    Bundle,
    EnrollmentCreateSchema,
    EnrollmentDetailSchema,
    EnrollmentSchema,
    EnrollmentUpdateSchema,
    QuotasResponseSchema,
    TrialCreateSchema,
)

# A claim younger than this is treated as a request still applying the side
# effects; an older "applying" claim was interrupted.
SIDE_EFFECTS_LEASE = timedelta(minutes=5)


def request_fingerprint(data: EnrollmentCreateSchema) -> str:
    """
    Hash of what the caller asked for, stored when the enrollment is created.

    Side effects later rewrite fields such as ``bundles`` (postpaid debt
    settlement), so a replay is compared with this, never with the stored
    document. ``start_at`` (and ``expire_at`` derived from ``duration``)
    default to "now" and differ between retries, so they are left out.
    """
    exclude = {"start_at", "idempotency_key"}
    if data.duration:
        exclude.add("expire_at")
    payload = data.model_dump(mode="json", exclude=exclude)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def apply_side_effects_once(enrollment: Enrollment, *, tenant_id: str) -> None:
    """
    Apply a keyed enrollment's side effects exactly once, or fail loudly.

    The state moves None -> "applying" -> "applied" (or "failed") through an
    atomic claim. Side effects settle borrowed debt across several
    enrollments, record a payment and mark an invoice paid; a run that raised
    or stopped midway may have done part of that, and re-running it could
    settle the debt twice. So an enrollment whose side effects are not
    "applied" is never answered with success: the caller gets 503 and keeps
    the delivery pending (Shop retries and flags it for a human).
    """
    collection = Enrollment.get_pymongo_collection()
    claimed_at = datetime.now(UTC)
    claimed = await collection.find_one_and_update(
        {"_id": enrollment.id, "side_effects_state": None},
        {
            "$set": {
                "side_effects_state": "applying",
                "side_effects_claimed_at": claimed_at,
            }
        },
    )
    if claimed is None:
        current = await collection.find_one(
            {"_id": enrollment.id},
            {"side_effects_state": 1, "side_effects_claimed_at": 1},
        )
        state = (current or {}).get("side_effects_state")
        enrollment.side_effects_state = state
        if state != "applied":
            _raise_side_effects_unfinished(enrollment, current or {})
        return
    # Side effects save the whole document: keep the in-memory copy in step.
    enrollment.side_effects_state = "applying"
    enrollment.side_effects_claimed_at = claimed_at
    try:
        await apply_enrollment_side_effects(enrollment, tenant_id=tenant_id)
    except Exception as error:
        await collection.update_one(
            {"_id": enrollment.id},
            {
                "$set": {
                    "side_effects_state": "failed",
                    "side_effects_error": f"{type(error).__name__}: {error}"[:500],
                }
            },
        )
        logging.exception(
            "enrollment side effects failed, needs review enrollment=%s",
            enrollment.uid,
        )
        raise
    enrollment.side_effects_state = "applied"
    await collection.update_one(
        {"_id": enrollment.id}, {"$set": {"side_effects_state": "applied"}}
    )


def _raise_side_effects_unfinished(
    enrollment: Enrollment, current: dict[str, object]
) -> None:
    state = current.get("side_effects_state")
    claimed_at = current.get("side_effects_claimed_at")
    if isinstance(claimed_at, datetime) and claimed_at.tzinfo is None:
        claimed_at = claimed_at.replace(tzinfo=UTC)
    in_progress = (
        state == "applying"
        and isinstance(claimed_at, datetime)
        and datetime.now(UTC) - claimed_at < SIDE_EFFECTS_LEASE
    )
    if in_progress:
        raise BaseHTTPException(
            503,
            "enrollment_side_effects_in_progress",
            "The enrollment is being applied; retry shortly",
        )
    logging.error(
        "enrollment side effects unfinished, needs review enrollment=%s state=%s",
        enrollment.uid,
        state,
    )
    raise BaseHTTPException(
        503,
        "enrollment_side_effects_failed",
        "The enrollment's billing side effects did not complete; needs review",
    )


def _check_idempotent_replay(existing: Enrollment, requested: Enrollment) -> None:
    """
    Reject a key reused for a different enrollment.

    Only fields side effects never change are compared, plus the fingerprint
    of the original request (enrollments stored before fingerprints existed
    are compared on the immutable fields alone).
    """
    if (
        existing.user_id != requested.user_id
        or existing.purchase_id != requested.purchase_id
        or existing.invoice_id != requested.invoice_id
        or (
            existing.idempotency_fingerprint is not None
            and existing.idempotency_fingerprint != requested.idempotency_fingerprint
        )
    ):
        raise BaseHTTPException(
            409,
            "idempotency_key_conflict",
            "Idempotency key was already used for a different enrollment",
        )


class EnrollmentRouter(NotFoundIs404Mixin, usso_routes.AbstractTenantUSSORouter):
    model = Enrollment
    schema = EnrollmentDetailSchema

    def config_schemas(self, schema: type, **kwargs: object) -> None:
        super().config_schemas(schema, **kwargs)
        self.delete_response_schema = EnrollmentSchema
        self.quotas_response_schema = QuotasResponseSchema

    def config_routes(self, **kwargs: object) -> None:
        self.router.add_api_route(
            "/quotas",
            self.quotas,
            methods=["GET"],
            response_model=self.quotas_response_schema,
            status_code=200,
        )
        self.router.add_api_route(
            "/trial",
            self.create_trial,
            methods=["POST"],
            response_model=self.schema,
            status_code=200,
        )
        super().config_routes(**kwargs)

    async def quotas(
        self,
        request: Request,
        asset: str,
        user_id: str | None = None,
        workspace_id: str | None = None,
        variant: str | None = None,
    ) -> QuotasResponseSchema:
        """
        Retrieve the total quotas of an asset for a user or a workspace
        """
        user = await self.get_user(request)
        # Toolkit historically sent variant="" ; treat blank as unrestricted.
        variant = variant or None
        scoped_user_id, scoped_workspace_id = resolve_billing_scope(
            authenticated_user_id=user.uid,
            user_id=user_id,
            workspace_id=workspace_id or getattr(user, "workspace_id", None),
        )
        # Judge the balance actually read (after personal-workspace mapping):
        # a person reads their own; anyone else's needs a read scope.
        require_own_or_scope(
            user,
            self.resource_path,
            "read",
            user_id=scoped_user_id,
            workspace_id=scoped_workspace_id,
        )

        snapshot = await build_billing_snapshot(
            tenant_id=user.tenant_id,
            asset=asset,
            user_id=scoped_user_id,
            workspace_id=scoped_workspace_id,
            variant=variant,
            cached=True,  # display and pre-check; a spend decides from MongoDB
        )

        logging.info(
            "billing_snapshot user=%s asset=%s mode=%s leftover=%s debt=%s headroom=%s",
            user.uid,
            asset,
            snapshot.billing_mode,
            snapshot.leftover,
            snapshot.outstanding_debt,
            snapshot.remaining_headroom,
        )

        return snapshot.model_copy(update={"user_id": user.uid})

    async def list_items(
        self,
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(10, ge=0, le=Settings.page_max_limit),
        user_id: str | None = None,
        asset: str | None = None,
        variant: str | None = None,
        is_valid: bool = True,
        created_at_from: datetime | None = None,
        created_at_to: datetime | None = None,
        start_at_from: datetime | None = None,
        start_at_to: datetime | None = None,
        expire_at_from: datetime | None = None,
        expire_at_to: datetime | None = None,
        due_date_from: datetime | None = None,
        due_date_to: datetime | None = None,
        paid_at_from: datetime | None = None,
        paid_at_to: datetime | None = None,
    ) -> PaginatedResponse[EnrollmentDetailSchema]:
        """
        Retrieve a list of enrollments with pagination.

        Args:

            offset (int, optional): The offset value for pagination. Defaults to 0.
            limit (int, optional): The maximum number of items to retrieve.
                Defaults to 10.

        Returns:

            PaginatedResponse: The paginated response containing the items,
                offset, limit, and total count.
        """
        return await self._list_items(
            request=request,
            offset=offset,
            limit=limit,
            user_id=user_id,
            asset=asset,
            variant=variant,
            is_valid=is_valid,
            created_at_from=created_at_from,
            created_at_to=created_at_to,
            start_at_from=start_at_from,
            start_at_to=start_at_to,
            expire_at_from=expire_at_from,
            expire_at_to=expire_at_to,
            due_date_from=due_date_from,
            due_date_to=due_date_to,
            paid_at_from=paid_at_from,
            paid_at_to=paid_at_to,
        )

    async def _list_items(
        self,
        request: Request,
        offset: int = 0,
        limit: int = 10,
        **kwargs: object,
    ) -> PaginatedResponse[EnrollmentDetailSchema]:
        user = await self.get_user(request)
        limit = max(1, min(limit, Settings.page_max_limit))

        filters = self.get_list_filter_queries(user=user)
        if filters.get("__deny__"):
            return PaginatedResponse(
                items=[],
                total=0,
                offset=offset,
                limit=limit,
            )

        items, total = await self.model.list_total_combined(
            offset=offset,
            limit=limit,
            tenant_id=user.tenant_id,
            **(kwargs | filters),
        )
        leftovers = await self.model.get_leftover_bundles_map(items)
        items_in_schema = [
            self.list_item_schema(
                **item.model_dump(), leftover_bundles=leftovers[item.uid]
            )
            for item in items
        ]

        return PaginatedResponse(
            items=items_in_schema,
            total=total,
            offset=offset,
            limit=limit,
        )

    async def retrieve_item(self, request: Request, uid: str) -> EnrollmentDetailSchema:
        """
        Retrieve an enrollment with the given UID.

        Args:

            uid: The UID of the item to retrieve.

        Returns:

            Enrolment: The retrieved enrollment with the leftover bundles.
        """
        item: Enrollment = await super().retrieve_item(request, uid)
        return self.retrieve_response_schema(
            **item.model_dump(), leftover_bundles=await item.get_leftover_bundles()
        )

    async def create_item(
        self, request: Request, data: EnrollmentCreateSchema
    ) -> EnrollmentDetailSchema:
        """

        Create an enrollment item.

        Args:

            - user_id: str, owner of the enrollment
            - price: Decimal, price of the enrollment
            - invoice_id: str | None, invoice id of the enrollment if any
            - start_at: datetime, start date of the enrollment,
                        default set now if not provided
            - expire_at: datetime | None, expiration date of the enrollment
                         for the selected bundles, default None
            - duration: int | None, duration of the enrollment in days, default None
            - status: "active" | "inactive", the status of the enrollment,
                      default "active"
            - bundles: list[Bundle], list of bundles that are included in the enrollment
                       Each bundle should have a asset, quota, and unit.
                asset: str, the asset name (For example, "Storage" in storage service,
                       "Tokens" in LLM API service, ...)
                quota: Decimal, the quota of the asset
                unit: str | None, the unit of the quota
                      (
                        For example, "GB" in storage service,
                        "Tokens" in LLM API service, ...
                      ) if any
            - variant: str | None, the variant limitation of the enrollment.
                    For example, "car" category in a classified advertisements service.
                    For normal enrollment, it would be None and it is not to be provided
            - meta_data: dict | None = None, additional metadata for the enrollment
                    that will be stored as a dictionary.

        Returns:

            dict: The created enrollment item.

        Raises:

            - AuthorizationException:
                If the user is not authorized to create an enrollment.
        """
        user = await self.get_user(request)
        # Coins are granted only by a service (shop, rewards), never by the
        # person who receives them.
        require_scope(
            user,
            self.resource_path,
            "create",
            user_id=data.user_id,
            workspace_id=data.workspace_id,
        )

        item = self.model(
            tenant_id=user.tenant_id,
            user_id=data.user_id or user.uid,
            **data.model_dump(exclude=["user_id"]),
        )
        if data.idempotency_key:
            item.idempotency_fingerprint = request_fingerprint(data)
            existing = await self.model.get_by_idempotency_key(
                user.tenant_id, data.idempotency_key
            )
            if existing is None:
                try:
                    await item.save()
                except DuplicateKeyError:
                    # A concurrent request with the same key won the insert.
                    existing = await self.model.get_by_idempotency_key(
                        user.tenant_id, data.idempotency_key
                    )
                    if existing is None:
                        raise
            if existing is not None:
                _check_idempotent_replay(existing, item)
                logging.info(
                    "enrollment replay key=%s enrollment=%s",
                    data.idempotency_key,
                    existing.uid,
                )
                # A crash between the insert and the side effects left them
                # unapplied: apply them now (once).
                await apply_side_effects_once(existing, tenant_id=user.tenant_id)
                return self.schema(
                    **existing.model_dump(),
                    leftover_bundles=await existing.get_leftover_bundles(),
                )
            await apply_side_effects_once(item, tenant_id=user.tenant_id)
            return self.schema(
                **item.model_dump(), leftover_bundles=await item.get_leftover_bundles()
            )
        await item.save()
        await apply_enrollment_side_effects(item, tenant_id=user.tenant_id)
        return self.schema(
            **item.model_dump(), leftover_bundles=await item.get_leftover_bundles()
        )

    async def create_trial(
        self, request: Request, data: TrialCreateSchema
    ) -> EnrollmentDetailSchema:
        """
        Grant a user's free trial of an asset, once.

        A ``promotion`` enrollment of ``quota`` units for ``days`` days under
        the idempotency key ``trial:<asset>:<user_id>``. A user gets one
        trial per asset for all time: a repeated call (also with another
        quota, or after the trial ended) returns the first one and grants
        nothing. For services only, like every enrollment.
        """
        user = await self.get_user(request)
        require_scope(user, self.resource_path, "create", user_id=data.user_id)
        key = f"trial:{data.asset}:{data.user_id}"
        existing = await self.model.get_by_idempotency_key(user.tenant_id, key)
        if existing is None:
            create = EnrollmentCreateSchema(
                user_id=data.user_id,
                bundles=[Bundle(asset=data.asset, quota=data.quota, unit=data.unit)],
                duration=data.days,
                acquisition_type=AcquisitionType.promotion,
                meta_data={**(data.meta_data or {}), "trial": True},
                idempotency_key=key,
            )
            item = self.model(tenant_id=user.tenant_id, **create.model_dump())
            item.idempotency_fingerprint = request_fingerprint(create)
            try:
                await item.save()
                existing = item
                logging.info(
                    "enrollment trial granted user=%s asset=%s quota=%s days=%s",
                    data.user_id,
                    data.asset,
                    data.quota,
                    data.days,
                )
            except DuplicateKeyError:
                # A concurrent request with the same key won the insert.
                existing = await self.model.get_by_idempotency_key(user.tenant_id, key)
                if existing is None:
                    raise
        await apply_side_effects_once(existing, tenant_id=user.tenant_id)
        return self.schema(
            **existing.model_dump(),
            leftover_bundles=await existing.get_leftover_bundles(),
        )

    async def _require_change_scope(
        self, request: Request, uid: str, action: str
    ) -> None:
        """Changing an enrollment (status, paid_at, debt) is for services only."""
        user = await self.get_user(request)
        item: Enrollment = await self.get_item(uid=uid, tenant_id=user.tenant_id)
        require_scope(
            user,
            self.resource_path,
            action,
            user_id=item.user_id,
            workspace_id=item.workspace_id,
        )

    async def update_item(
        self, request: Request, uid: str, data: EnrollmentUpdateSchema
    ) -> EnrollmentDetailSchema:
        await self._require_change_scope(request, uid, "update")
        item: Enrollment = await super().update_item(
            request, uid, data.model_dump(exclude_unset=True)
        )
        return self.retrieve_response_schema(
            **item.model_dump(), leftover_bundles=await item.get_leftover_bundles()
        )

    async def delete_item(self, request: Request, uid: str) -> EnrollmentDetailSchema:
        await self._require_change_scope(request, uid, "delete")
        return await super().delete_item(request, uid)


router = EnrollmentRouter().router
