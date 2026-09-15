from fastapi import Query, Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.schemas import PaginatedResponse
from fastapi_mongo_base.utils import usso_routes

from server.config import Settings

from .invoice_models import Invoice
from .invoice_schemas import (
    InvoiceIssueResponse,
    InvoiceResponseSchema,
    InvoiceStatus,
)
from .invoice_services import issue_monthly_invoices


class InvoiceRouter(usso_routes.AbstractTenantUSSORouter):
    model = Invoice
    schema = InvoiceResponseSchema

    def config_routes(self, **kwargs: object) -> None:
        self.router.add_api_route(
            "",
            self.list_items,
            methods=["GET"],
            response_model=PaginatedResponse[InvoiceResponseSchema],
        )
        self.router.add_api_route(
            "/issue",
            self.issue,
            methods=["POST"],
            response_model=InvoiceIssueResponse,
        )
        self.router.add_api_route(
            "/{uid:str}",
            self.retrieve_item,
            methods=["GET"],
            response_model=InvoiceResponseSchema,
        )

    async def list_items(
        self,
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(10, ge=1, le=Settings.page_max_limit),
        status: InvoiceStatus | None = None,
    ) -> PaginatedResponse[InvoiceResponseSchema]:
        user = await self.get_user(request)
        query: dict[str, object] = {
            "tenant_id": user.tenant_id,
            "is_deleted": False,
        }
        workspace_id = getattr(user, "workspace_id", None)
        query["$or"] = [
            {"user_id": user.user_id},
            *([{"workspace_id": workspace_id}] if workspace_id else []),
        ]
        if status is not None:
            query["status"] = status

        items_query = self.model.find(query).sort([("created_at", -1)])
        total = await items_query.count()
        items = await items_query.skip(offset).limit(limit).to_list()
        return PaginatedResponse(
            items=items,
            total=total,
            offset=offset,
            limit=limit,
        )

    async def retrieve_item(
        self,
        request: Request,
        uid: str,
    ) -> InvoiceResponseSchema:
        user = await self.get_user(request)
        item = await self.model.get_by_uid(uid)
        if item is None or item.tenant_id != user.tenant_id:
            raise BaseHTTPException(404, "invoice_not_found", "Invoice not found")

        workspace_id = getattr(user, "workspace_id", None)
        owns_invoice = item.user_id == user.user_id
        shares_workspace = bool(
            item.workspace_id and item.workspace_id == workspace_id
        )
        if not request.headers.get("x-api-key") and not (
            owns_invoice or shares_workspace
        ):
            raise BaseHTTPException(403, "forbidden", "Invoice access denied")
        return InvoiceResponseSchema.model_validate(item.model_dump())

    async def issue(
        self,
        request: Request,
        tenant_id: str | None = None,
    ) -> InvoiceIssueResponse:
        user = await self.get_user(request)
        if not request.headers.get("x-api-key"):
            await self.authorize(action="admin", user=user, filter_data=None)
        result = await issue_monthly_invoices(
            tenant_id=tenant_id or user.tenant_id,
            force=True,
        )
        return InvoiceIssueResponse.model_validate(result)


router = InvoiceRouter().router
