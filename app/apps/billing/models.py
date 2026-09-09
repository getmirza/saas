from datetime import datetime

from fastapi_mongo_base.models import TenantUserEntity

from .schemas import PaymentRecordSchema


class PaymentRecord(PaymentRecordSchema, TenantUserEntity):
    """Ledger row for paid amounts (credit-limit formula + audit)."""

    class Settings:
        indexes = [
            *TenantUserEntity.Settings.indexes,
        ]
