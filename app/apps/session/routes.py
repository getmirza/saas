"""HTTP routes of metered sessions and operation coverage (service-key calls)."""

from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.usage.actor import usage_actor
from utils.access import require_own_or_scope, require_scope
from utils.not_found import NotFoundIs404Mixin

from . import operations, services
from .models import MeteredSession
from .schemas import (
    AssetSummarySchema,
    CoverageSchema,
    FinishResponseSchema,
    FinishSchema,
    HeartbeatResponseSchema,
    HeartbeatSchema,
    MeteredSessionSchema,
    SessionCreateSchema,
    SessionOpenedSchema,
)


def _units(value: float | None) -> Decimal:
    return Decimal(str(round(float(value or 0.0), 6)))


def _finish_response(session: MeteredSession) -> FinishResponseSchema:
    return FinishResponseSchema(
        session_id=session.uid,
        status=session.status,
        settled=session.status in {"finished", "refused"},
        units_used=_units(session.finish_units or session.units_used),
        asset_units_drawn=_units(session.asset_units_drawn),
        covered_units=_units(session.covered_units),
        fallback_units=_units(session.fallback_units),
        fallback_amount=_units(session.fallback_amount),
        fallback_unpaid=_units(session.fallback_unpaid),
        usages=list(session.usage_ids),
    )


class SessionRouter(NotFoundIs404Mixin, usso_routes.AbstractTenantUSSORouter):
    """
    Metered sessions: open, heartbeat, finish.

    A person may run a session on their own units; a service that runs one
    for a user needs a scope (the finance service keys carry it), as for
    usages.
    """

    model = MeteredSession
    schema = MeteredSessionSchema

    def config_routes(self, **kwargs: object) -> None:
        # No generic routes: a session holds billing state, so reading it is
        # for services, and nobody edits or deletes one.
        super().config_routes(
            list_route=False,
            retrieve_route=False,
            create_route=False,
            update_route=False,
            delete_route=False,
        )
        # Before "/{uid}", so that "summary" is not read as a session id.
        self.router.add_api_route(
            "/summary",
            self.summary,
            methods=["GET"],
            response_model=AssetSummarySchema,
        )
        self.router.add_api_route(
            "/{uid:str}",
            self.read_session,
            methods=["GET"],
            response_model=MeteredSessionSchema,
        )
        self.router.add_api_route(
            "",
            self.open_session,
            methods=["POST"],
            response_model=SessionOpenedSchema,
            status_code=201,
        )
        self.router.add_api_route(
            "/{uid:str}/heartbeat",
            self.heartbeat,
            methods=["POST"],
            response_model=HeartbeatResponseSchema,
        )
        self.router.add_api_route(
            "/{uid:str}/finish",
            self.finish,
            methods=["POST"],
            response_model=FinishResponseSchema,
        )

    async def open_session(
        self, request: Request, data: SessionCreateSchema
    ) -> SessionOpenedSchema:
        """
        Open a session and learn how it is paid.

        ``billing`` is ``subscription`` (the user's units of the asset pay,
        the rest goes to the fallback), ``fallback`` (the fallback asset pays
        all of it; ``reason`` says why: ``no_units`` or ``session_limit``) or
        ``refused`` (nothing can pay). With ``cap_units`` set the caller must
        end the session at that many units: nothing pays above them.
        """
        user = await self.get_user(request)
        require_own_or_scope(
            user,
            self.resource_path,
            "create",
            user_id=data.user_id,
            workspace_id=data.workspace_id,
        )
        if data.operation_key:
            # An operation ties this session's charge to other requests: only
            # a service may say which requests are one operation. A person
            # could name a real operation and make its parts free.
            require_scope(
                user,
                self.resource_path,
                "create",
                user_id=data.user_id or user.uid,
                workspace_id=data.workspace_id,
            )
        session = await services.open_session(
            tenant_id=user.tenant_id,
            user_id=data.user_id or user.uid,
            workspace_id=data.workspace_id or getattr(user, "workspace_id", None),
            data=data,
            actor=usage_actor(user),
        )
        return SessionOpenedSchema(
            session_id=session.uid,
            billing=session.billing,
            units_available=_units(session.units_available),
            cap_units=None if session.cap_units is None else _units(session.cap_units),
            reason=session.reason,
            lease_seconds=services.LEASE_SECONDS,
        )

    async def summary(
        self,
        request: Request,
        asset: str,
        user_id: str | None = None,
        workspace_id: str | None = None,
        variant: str | None = None,
    ) -> AssetSummarySchema:
        """
        Return the units left of an asset, their end, and the live sessions.

        A person reads their own; anyone else's needs a read scope.
        """
        user = await self.get_user(request)
        user_id = user_id or user.uid
        workspace_id = workspace_id or getattr(user, "workspace_id", None)
        require_own_or_scope(
            user,
            self.resource_path,
            "read",
            user_id=user_id,
            workspace_id=workspace_id,
        )
        return await services.asset_summary(
            user.tenant_id,
            user_id,
            asset,
            workspace_id=workspace_id,
            variant=variant or None,
        )

    async def _driven_by(self, user: UserData, uid: str) -> MeteredSession:
        """
        Return the session when the caller may send its heartbeats and finish.

        That is the caller that opened it (the same person, the same key), or
        a service with a scope. Not the user a service runs it for: they could
        end their own dictation with 0 units.
        """
        session = await self.get_item(uid=uid, tenant_id=user.tenant_id)
        opened_it = (session.actor_type, session.actor_id) == usage_actor(user)
        if not opened_it:
            require_scope(
                user,
                self.resource_path,
                "update",
                user_id=session.user_id,
                workspace_id=session.workspace_id,
            )
        return session

    async def read_session(self, request: Request, uid: str) -> MeteredSessionSchema:
        """Read one session (support and services; needs a scope)."""
        user = await self.get_user(request)
        session = await self.get_item(uid=uid, tenant_id=user.tenant_id)
        require_scope(
            user,
            self.resource_path,
            "read",
            user_id=session.user_id,
            workspace_id=session.workspace_id,
        )
        return session

    async def heartbeat(
        self, request: Request, uid: str, data: HeartbeatSchema
    ) -> HeartbeatResponseSchema:
        """
        Renew the lease (send one every 30 s) and report the units so far.

        A ``status`` other than ``open`` means the session is over on the
        server (its lease ran out and it was settled): stop it.
        """
        user = await self.get_user(request)
        session = await self._driven_by(user, uid)
        session = await services.heartbeat(session, float(data.units_used))
        return HeartbeatResponseSchema(
            session_id=session.uid,
            status=session.status,
            billing=session.billing,
            cap_units=None if session.cap_units is None else _units(session.cap_units),
            lease_seconds=services.LEASE_SECONDS,
        )

    async def finish(
        self, request: Request, uid: str, data: FinishSchema
    ) -> FinishResponseSchema:
        """
        End the session and charge it.

        Safe to repeat: the first finish decides, a repeated one gets its
        outcome. ``settled`` false means a charge has no outcome yet; saas
        settles it later (or on the next repeat) and charges nothing twice.
        """
        user = await self.get_user(request)
        session = await self._driven_by(user, uid)
        if session.status == "refused":
            raise BaseHTTPException(
                409, "session_refused", "A refused session has nothing to finish"
            )
        session = await services.finish(
            session, float(data.units_used), data.idempotency_key, data.meta_data
        )
        return _finish_response(session)


class OperationRouter(usso_routes.AbstractTenantUSSORouter):
    """Read what an operation's parts have paid (``operations``)."""

    model = MeteredSession
    schema = MeteredSessionSchema

    def config_routes(self, **kwargs: object) -> None:
        self.router.add_api_route(
            "/{operation_key:str}/coverage",
            self.coverage,
            methods=["GET"],
            response_model=CoverageSchema,
        )

    async def coverage(
        self,
        request: Request,
        operation_key: str,
        asset: str,
        user_id: str | None = None,
    ) -> CoverageSchema:
        """
        Return the units an operation's confirmed draws cover.

        A usage that names the operation (``POST /usages`` with
        ``operation_key``, ``operation_asset`` and ``units``) is reduced by
        them automatically; this is for a service that wants to know before.
        Needs a scope, like everything about operations.
        """
        user = await self.get_user(request)
        user_id = user_id or user.uid
        require_scope(user, self.resource_path, "read", user_id=user_id)
        record = await operations.find(user.tenant_id, user_id, asset, operation_key)
        if record is None:
            return CoverageSchema(
                operation_key=operation_key, asset=asset, exists=False
            )
        return CoverageSchema(
            operation_key=operation_key,
            asset=asset,
            exists=True,
            covered_units=_units(operations.covered_units(record, confirmed_only=True)),
            pending_units=_units(operations.pending_units(record)),
            fallback_units=_units(operations.fallback_units(record)),
            parts=len(record.get("claims") or []) + len(record.get("charges") or []),
        )


router = APIRouter()
router.include_router(SessionRouter(prefix="/sessions", tags=["sessions"]).router)
router.include_router(OperationRouter(prefix="/operations", tags=["operations"]).router)
