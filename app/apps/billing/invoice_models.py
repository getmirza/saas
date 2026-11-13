from fastapi_mongo_base.models import TenantUserEntity
from pymongo import ASCENDING, IndexModel

from .invoice_schemas import InvoiceSchema


class Invoice(InvoiceSchema, TenantUserEntity):
    class Settings:
        indexes = [
            *TenantUserEntity.Settings.indexes,
            IndexModel(
                [
                    ("tenant_id", ASCENDING),
                    ("user_id", ASCENDING),
                    ("workspace_id", ASCENDING),
                    ("period_jalali", ASCENDING),
                    ("asset", ASCENDING),
                ],
                unique=True,
                name="invoice_business_key_unique",
            ),
        ]
