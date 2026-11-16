"""
One user operation is charged once, at its largest part.

A client names every request of one operation with the same ``operation_key``
(a keyboard dictation: its live links, which replay the same audio, and its
file fallback). The parts measure the same thing, so the operation costs what
its largest part costs, once, whatever the parts were paid with:

- a *session* part that draws the asset (subscription seconds) draws only the
  units no earlier part has claimed, and not units the fallback asset paid;
- a part paid on the *fallback* asset (a session's overflow, a fallback
  session, another usage that names the operation) pays only the units that
  neither confirmed asset draws nor earlier fallback charges cover.

Record (collection ``metered_operations``, one document per tenant, user,
asset and key, removed by a TTL index after ``WINDOW``)::

    {_id: "<tenant>:<user>:<asset>:<key>", tenant_id, user_id, asset,
     operation_key,
     created_at, expires_at, version,
     claims:  [{key, session_id, upto, at, drawn}],
     charges: [{key, kind: "session"|"usage", units, at, released}]}

``claims`` is in arrival order; a claim is added with one atomic ``$push``
that also checks the part limit. A claim's size is the units above the
largest earlier ``upto``, so two parts that end together can never both draw
the same units. ``drawn`` is what a recorded usage confirms. While it is
missing the claim is *open*: other session parts count it as covered (never
drawn twice); fallback and usage parts do not (never free).

``charges`` are added under a compare-and-set on ``version``, so two fallback
parts can never both pay the same units. A part is kept under its own key: a
repeated request gets its first answer.

An operation takes a limited number of parts within ``WINDOW``; a part above
that is not this operation and is charged on its own, in full. So a key used
again and again is never free.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo.errors import DuplicateKeyError

from apps.enrollment.models import Enrollment

logger = logging.getLogger(__name__)

COLLECTION = "metered_operations"
# An operation is one user action and its retries; a week covers a client
# that keeps unsent work for 7 days and then sends it under the same key.
WINDOW = timedelta(days=7, hours=1)
# Most parts of each kind one operation takes when the tenant sets no limit.
DEFAULT_MAX_SESSION_PARTS = 4
DEFAULT_MAX_USAGE_PARTS = 2
_PRECISION = 3
_MAX_TRIES = 20


class OperationBusyError(RuntimeError):
    """Too many parts of one operation changed it at the same time."""


@dataclass(frozen=True)
class Claim:
    """The units one session part may draw; ``drawn`` set when settled before."""

    units: float
    drawn: float | None


@dataclass(frozen=True)
class Charge:
    """The units one part pays on the fallback asset (0: already covered)."""

    units: float
    covered: float
    new: bool


def _collection() -> object:
    return Enrollment.get_pymongo_collection().database[COLLECTION]


def _now() -> datetime:
    # Naive UTC: what MongoDB hands back, so comparisons stay like for like.
    return datetime.now(UTC).replace(tzinfo=None)


def doc_id(tenant_id: str, user_id: str, asset: str, operation_key: str) -> str:
    # Scoped by tenant, user and asset: a key from one account never touches
    # another, and a session of one asset never covers another asset's units.
    return f"{tenant_id}:{user_id}:{asset}:{operation_key}"


def _sized(doc: dict[str, Any] | None) -> list[tuple[dict[str, Any], float]]:
    """Return each claim with its size: the units above every earlier claim."""
    sized: list[tuple[dict[str, Any], float]] = []
    largest = 0.0
    for claim in (doc or {}).get("claims") or []:
        upto = float(claim.get("upto") or 0.0)
        sized.append((claim, max(0.0, upto - largest)))
        largest = max(largest, upto)
    return sized


def covered_units(
    doc: dict[str, Any] | None,
    *,
    except_key: str | None = None,
    confirmed_only: bool = False,
) -> float:
    """Return the units the asset pays: confirmed draws, and open claims or not."""
    total = 0.0
    for claim, size in _sized(doc):
        if except_key is not None and claim.get("key") == except_key:
            continue
        drawn = claim.get("drawn")
        if drawn is None:
            total += 0.0 if confirmed_only else size
        else:
            total += min(size, float(drawn))
    return total


def pending_units(doc: dict[str, Any] | None) -> float:
    return sum(size for claim, size in _sized(doc) if claim.get("drawn") is None)


def fallback_units(
    doc: dict[str, Any] | None, *, except_key: str | None = None
) -> float:
    """Return the units the operation's fallback charges have paid."""
    return sum(
        float(charge.get("units") or 0.0)
        for charge in (doc or {}).get("charges") or []
        if not charge.get("released") and charge.get("key") != except_key
    )


async def find(
    tenant_id: str, user_id: str, asset: str, operation_key: str
) -> dict[str, Any] | None:
    """Return the operation's record, or None when no part has named it."""
    doc = await _collection().find_one({
        "_id": doc_id(tenant_id, user_id, asset, operation_key)
    })
    if doc is not None and doc.get("expires_at") and doc["expires_at"] <= _now():
        return None  # its window is over; the TTL index removes it
    return doc


def _new_fields(
    tenant_id: str, user_id: str, asset: str, key: str, now: datetime
) -> dict:
    return {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "asset": asset,
        "operation_key": key,
        "created_at": now,
        "expires_at": now + WINDOW,
        "version": 0,
    }


async def claim(
    tenant_id: str,
    user_id: str,
    asset: str,
    operation_key: str,
    part_key: str,
    upto: float,
    *,
    session_id: str | None = None,
    max_parts: int = DEFAULT_MAX_SESSION_PARTS,
    max_usage_parts: int = DEFAULT_MAX_USAGE_PARTS,
) -> Claim | None:
    """
    Claim the units of a session part up to ``upto``; return what is its own.

    Safe to repeat: a part that already has a claim under ``part_key`` gets
    the same claim again.

    None: the operation takes no more session parts (``max_parts``, or its
    window is over). The caller draws the part on its own, in full.
    """
    collection = _collection()
    record_id = doc_id(tenant_id, user_id, asset, operation_key)
    now = _now()
    absent = {
        "_id": record_id,
        "claims.key": {"$ne": part_key},
        # Fewer than max_parts claims, checked in the same atomic write.
        f"claims.{max(1, max_parts) - 1}": {"$exists": False},
        "expires_at": {"$gt": now},
    }
    part = {"key": part_key, "session_id": session_id, "upto": float(upto), "at": now}
    # Other usages of the operation follow the limit of its asset.
    add = {"$push": {"claims": part}, "$set": {"max_usage_parts": max_usage_parts}}
    try:
        await collection.update_one(
            absent,
            {
                **add,
                "$setOnInsert": {
                    **_new_fields(tenant_id, user_id, asset, operation_key, now),
                    "charges": [],
                },
            },
            upsert=True,
        )
    except DuplicateKeyError:
        # The record exists: this part is in it already, or another part made
        # the record at this moment, or it takes no more parts.
        await collection.update_one(absent, add)
    doc = await collection.find_one({"_id": record_id})
    for item, size in _sized(doc):
        if item.get("key") == part_key:
            drawn = item.get("drawn")
            return Claim(units=size, drawn=None if drawn is None else float(drawn))
    logger.warning(
        "session.operation_closed operation=%s user=%s parts=%d (drawn on its own)",
        operation_key,
        user_id,
        len((doc or {}).get("claims") or []),
    )
    return None


async def set_drawn(
    tenant_id: str,
    user_id: str,
    asset: str,
    operation_key: str,
    part_key: str,
    units: float,
) -> None:
    """Store what a recorded usage confirms for the claim ``part_key``."""
    await _collection().update_one(
        {
            "_id": doc_id(tenant_id, user_id, asset, operation_key),
            "claims.key": part_key,
        },
        {"$set": {"claims.$.drawn": float(units), "claims.$.drawn_at": _now()}},
    )


async def _ensure(tenant_id: str, user_id: str, asset: str, operation_key: str) -> None:
    now = _now()
    try:
        await _collection().update_one(
            {"_id": doc_id(tenant_id, user_id, asset, operation_key)},
            {
                "$setOnInsert": {
                    **_new_fields(tenant_id, user_id, asset, operation_key, now),
                    "claims": [],
                    "charges": [],
                }
            },
            upsert=True,
        )
    except DuplicateKeyError:
        return  # a concurrent part made it


def _closed(doc: dict[str, Any], kind: str, max_parts: int) -> str | None:
    if doc.get("expires_at") and doc["expires_at"] <= _now():
        return "window"
    same_kind = [
        c
        for c in doc.get("charges") or []
        if c.get("kind") == kind and not c.get("released")
    ]
    if len(same_kind) >= max_parts:
        return "too_many_parts"
    return None


async def reserve_charge(
    tenant_id: str,
    user_id: str,
    asset: str,
    operation_key: str,
    part_key: str,
    units: float,
    *,
    kind: str,
    max_parts: int,
    count_open_claims: bool,
) -> Charge | None:
    """
    Reserve what a part of ``units`` pays on the fallback asset.

    It pays the units above what the asset covers and above what earlier
    fallback charges paid. ``count_open_claims``: a session's own overflow
    counts draws without an outcome as covered (they will be settled, and
    that settle charges the rest); any other part counts only confirmed
    draws, so it is never free for units that were not drawn.

    Safe to repeat: the same ``part_key`` gets its first answer.

    None: the operation takes no more parts of this ``kind`` (or its window
    is over); the caller charges the part on its own, in full.
    """
    await _ensure(tenant_id, user_id, asset, operation_key)
    collection = _collection()
    record_id = doc_id(tenant_id, user_id, asset, operation_key)
    for _ in range(_MAX_TRIES):
        doc = await collection.find_one({"_id": record_id})
        if doc is None:  # pragma: no cover - made just above
            await _ensure(tenant_id, user_id, asset, operation_key)
            continue
        covered = covered_units(doc, confirmed_only=not count_open_claims)
        for charge in doc.get("charges") or []:
            if charge.get("key") == part_key and not charge.get("released"):
                return Charge(
                    units=float(charge.get("units") or 0.0), covered=covered, new=False
                )
        reason = _closed(doc, kind, max_parts)
        if reason:
            logger.warning(
                "session.operation_closed operation=%s user=%s kind=%s reason=%s "
                "(charged on its own)",
                operation_key,
                user_id,
                kind,
                reason,
            )
            return None
        pay = round(max(0.0, units - covered - fallback_units(doc)), _PRECISION)
        result = await collection.update_one(
            {"_id": record_id, "version": doc.get("version", 0)},
            {
                "$inc": {"version": 1},
                "$push": {
                    "charges": {
                        "key": part_key,
                        "kind": kind,
                        "units": pay,
                        "part_units": float(units),
                        "at": _now(),
                    }
                },
            },
        )
        if result.modified_count:
            return Charge(units=pay, covered=covered, new=True)
    raise OperationBusyError(operation_key)


async def release_charge(
    tenant_id: str, user_id: str, asset: str, operation_key: str, part_key: str
) -> None:
    """Give a charge back that was surely not recorded (the fallback refused)."""
    await _collection().update_one(
        {
            "_id": doc_id(tenant_id, user_id, asset, operation_key),
            "charges": {"$elemMatch": {"key": part_key, "released": {"$ne": True}}},
        },
        {"$set": {"charges.$.released": True}, "$inc": {"version": 1}},
    )


async def restore_charge(
    tenant_id: str, user_id: str, asset: str, operation_key: str, part_key: str
) -> None:
    """
    Count a charge again whose usage turned out to be recorded after all.

    Nothing happens when the part has a charge that counts already.
    """
    collection = _collection()
    record_id = doc_id(tenant_id, user_id, asset, operation_key)
    for _ in range(_MAX_TRIES):
        doc = await collection.find_one({"_id": record_id})
        mine = [
            (index, charge)
            for index, charge in enumerate((doc or {}).get("charges") or [])
            if charge.get("key") == part_key
        ]
        if not mine or any(not charge.get("released") for _, charge in mine):
            return
        result = await collection.update_one(
            {"_id": record_id, "version": doc.get("version", 0)},
            {
                "$set": {f"charges.{mine[-1][0]}.released": False},
                "$inc": {"version": 1},
            },
        )
        if result.modified_count:
            return
    raise OperationBusyError(operation_key)


async def init_indexes() -> None:
    """Remove a record when its window is over."""
    await _collection().create_index("expires_at", expireAfterSeconds=0)
