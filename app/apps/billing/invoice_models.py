from typing import ClassVar

from fastapi_mongo_base.models import TenantUserEntity
from pymongo import ASCENDING, IndexModel

from .invoice_schemas import CreditNoteSchema, InvoiceSchema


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


class CreditNote(CreditNoteSchema, TenantUserEntity):
    class Settings:
        indexes: ClassVar[list[IndexModel]] = [
            *TenantUserEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("idempotency_key", ASCENDING)],
                unique=True,
                name="credit_note_idempotency_unique",
            ),
            IndexModel([
                ("tenant_id", ASCENDING),
                ("workspace_id", ASCENDING),
                ("user_id", ASCENDING),
                ("status", ASCENDING),
            ]),
        ]
