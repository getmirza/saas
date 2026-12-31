"""
The few fields of an enrollment a balance decision reads.

Why: a postpaid user past their coins gets one credit entry per usage, so an
account that calls the API in bulk has thousands of unpaid entries, and every
usage reads all of them under the usage lock. Building a full ``Enrollment``
for each took most of that time (GlitchTip 624/693, 2026-12-31: 1,800 entries,
about 0.5 s of CPU per usage; waiting usages timed out). These rows are read
from the same database with the same queries; only the validation is skipped.

Read only: code that changes an enrollment loads the ``Enrollment`` document.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Self

from fastapi_mongo_base.utils.bsontools import decimal_amount

from .schemas import Bundle


@dataclass(slots=True)
class BalanceRow:
    uid: str
    stored_bundles: list[dict]
    acquisition_type: str
    user_id: str | None = None
    variant: str | None = None
    expire_at: datetime | None = None
    is_deleted: bool = False
    idempotency_key: str | None = None
    meta_data: dict | None = None

    @property
    def bundles(self) -> list[Bundle]:
        """
        What the enrollment was created with, as new objects on every read.

        Built on demand: a used-up entry is judged by its latest usage, so most
        rows never need them.
        """
        return [
            Bundle.model_construct(**{**b, "quota": decimal_amount(b["quota"])})
            for b in self.stored_bundles
        ]

    @classmethod
    def projection(cls) -> dict[str, int]:
        names = [n for n in cls.__dataclass_fields__ if n != "stored_bundles"]
        return {"_id": 0, "bundles": 1, **dict.fromkeys(names, 1)}

    @classmethod
    def from_document(cls, document: dict) -> Self:
        return cls(stored_bundles=document.pop("bundles"), **document)
