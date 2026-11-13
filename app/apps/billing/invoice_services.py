import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

import pytz
from persiantools.jdatetime import JalaliDateTime
from pymongo.errors import DuplicateKeyError

from apps.billing.settlement import enrollment_debt
from apps.config.models import Configuration
from apps.enrollment.billing_snapshot import debt_by_enrollment
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle

from .invoice_models import Invoice
from .invoice_schemas import (
    ADJUSTMENTS_KEY,
    COVERED_COINS_KEY,
    COVERED_IDS_KEY,
    MANUAL_CREDIT_ROWS_KEY,
    InvoiceStatus,
)

TEHRAN: Final = pytz.timezone("Asia/Tehran")
DEFAULT_COIN_UNIT_PRICE_IRR: Final = Decimal("1000")
DEFAULT_INVOICE_DUE_DAYS: Final = 10
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _DebtScope:
    tenant_id: str
    user_id: str
    workspace_id: str | None


def as_tehran(reference: datetime | None = None) -> datetime:
    value = reference or datetime.now(TEHRAN)
    if value.tzinfo is None:
        return TEHRAN.localize(value)
    return value.astimezone(TEHRAN)


def jalali_period(reference: datetime) -> tuple[str, int]:
    jalali = JalaliDateTime.to_jalali(as_tehran(reference))
    return f"{jalali.year:04d}/{jalali.month:02d}", jalali.day


def _scope_workspace(enrollment: Enrollment) -> str | None:
    """
    The workspace that decides which invoice scope bills ``enrollment``.

    Empty and the user's own workspace (``workspace_id == user_id``) are the
    personal workspace, as in ``resolve_billing_scope``: they return None.
    Only a real team workspace is returned.
    """
    workspace_id = enrollment.workspace_id
    if not workspace_id or workspace_id == enrollment.user_id:
        return None
    return workspace_id


def _scope_query(scope: _DebtScope) -> dict[str, object]:
    query: dict[str, object] = {
        "tenant_id": scope.tenant_id,
        "is_deleted": False,
        "acquisition_type": AcquisitionType.borrowed,
        "paid_at": {"$in": [None, False]},
        "bundles.asset": "coin",
    }
    if scope.workspace_id:
        query["workspace_id"] = scope.workspace_id
        # Same classification as _scope_workspace: a user's own workspace is
        # that user's personal debt, never part of the team's.
        query["user_id"] = {"$ne": scope.workspace_id}
    else:
        # Personal debt only: a member's team debt belongs to the team's scope.
        query["user_id"] = scope.user_id
        query["workspace_id"] = {"$in": [None, "", scope.user_id]}
    return query


async def _debt_scopes(tenant_id: str | None) -> list[_DebtScope]:
    query: dict[str, object] = {
        "is_deleted": False,
        "acquisition_type": AcquisitionType.borrowed,
        "paid_at": {"$in": [None, False]},
        "bundles.asset": "coin",
    }
    if tenant_id:
        query["tenant_id"] = tenant_id

    enrollments = await Enrollment.find(query).sort([("created_at", 1)]).to_list()
    scopes: dict[tuple[str, str, str], _DebtScope] = {}
    for enrollment in enrollments:
        # Empty and own-workspace ids are personal. The key names the kind, so
        # a team id can never collide with a user id.
        workspace_id = _scope_workspace(enrollment)
        scope_key = (
            (enrollment.tenant_id, "workspace", workspace_id)
            if workspace_id
            else (enrollment.tenant_id, "user", enrollment.user_id)
        )
        scopes.setdefault(
            scope_key,
            _DebtScope(
                tenant_id=enrollment.tenant_id,
                user_id=enrollment.user_id,
                workspace_id=workspace_id,
            ),
        )
    return list(scopes.values())


def _invoice_scope_query(scope: _DebtScope) -> dict[str, object]:
    if scope.workspace_id:
        # A team's invoice is found by the team, not by the member it is filed
        # under: that member (the oldest unpaid row's user) can change or leave.
        return {
            "tenant_id": scope.tenant_id,
            "workspace_id": scope.workspace_id,
            # A personal invoice filed under the user's own workspace id has the
            # same workspace value as a team named after that user: not ours.
            "user_id": {"$ne": scope.workspace_id},
            "asset": "coin",
            "is_deleted": False,
        }
    return {
        "tenant_id": scope.tenant_id,
        "user_id": scope.user_id,
        # Invoices issued with an empty workspace id, or under the user's own
        # workspace id, are personal ones too.
        "workspace_id": {"$in": [None, "", scope.user_id]},
        "asset": "coin",
        "is_deleted": False,
    }


async def _open_invoices(scope: _DebtScope) -> list[Invoice]:
    return (
        await Invoice.find({
            **_invoice_scope_query(scope),
            "status": InvoiceStatus.pending,
        })
        .sort([("created_at", -1)])
        .to_list()
    )


async def _open_invoice_ids_of(tenant_id: str, invoice_ids: list[str]) -> set[str]:
    """The ids among ``invoice_ids`` of this tenant's invoices that are still open."""
    if not invoice_ids:
        return set()
    invoices = await Invoice.find({
        "tenant_id": tenant_id,
        "uid": {"$in": list(set(invoice_ids))},
        "asset": "coin",
        "status": InvoiceStatus.pending,
        "is_deleted": False,
    }).to_list()
    return {invoice.uid for invoice in invoices}


async def _attach_untagged_debt(scope: _DebtScope, latest_open: Invoice) -> None:
    """
    Link debt that predates invoice tagging to the open invoice it is on.

    Before tagging, every run billed all unpaid debt of the scope and moved
    its due date to the invoice's. So unpaid debt created before the latest
    open invoice is on that invoice. The same rule heals a run that stopped
    between saving its invoice and tagging the debt.

    An invoice that already has tagged debt was issued under tagging, so any
    untagged debt is not on it (e.g. it read as 0 at issue time); that debt
    stays untagged and goes on the next invoice.
    """
    tagged = await Enrollment.find_one({
        "tenant_id": scope.tenant_id,
        "acquisition_type": AcquisitionType.borrowed,
        "invoice_id": latest_open.uid,
    })
    if tagged is not None:
        return
    await Enrollment.find({
        **_scope_query(scope),
        "invoice_id": None,
        "created_at": {"$lte": latest_open.created_at},
    }).update_many({"$set": {"invoice_id": latest_open.uid}})


def _covered_ids(invoice: Invoice) -> list[str] | None:
    """The debt rows the invoice was built from; None if it has no such list.

    No list means the invoice was issued before lists existed (old attach
    rule). An empty list is a list: the invoice covers nothing.
    """
    stored = (invoice.meta_data or {}).get(COVERED_IDS_KEY)
    return None if stored is None else list(stored)


def _covered_coins(invoice: Invoice) -> dict[str, Decimal]:
    stored = (invoice.meta_data or {}).get(COVERED_COINS_KEY) or {}
    return {uid: Decimal(str(coins)) for uid, coins in stored.items()}


async def _fresh_leftovers(rows: list[Enrollment]) -> dict[str, list[Bundle]]:
    """
    Leftover bundles read from the database only, never from the Redis cache.

    Recovery tags debt and records money to credit, so "does this row still
    owe" must not come from a cached entry that a refill or a failed publish
    left stale. TODO(PR #11): replace with
    ``Enrollment.get_leftover_bundles_map(rows, fresh=True)`` once it is merged.
    """
    from apps.usage.models import Usage

    if not rows:
        return {}
    latest = await Usage.get_latest_leftovers([row.uid for row in rows])
    return {
        row.uid: latest[row.uid][1] if row.uid in latest else row.bundles
        for row in rows
    }


async def _complete_interrupted_tagging(invoice: Invoice) -> None:
    """
    Tag exactly the debt rows an open invoice was built from that still owe.

    A run saves the invoice, then tags its debt, in two writes. If the run
    stopped between them, some or all rows are untagged. Those rows belong to
    this invoice, so they are tagged now and the next run cannot bill them
    again. A row that is tagged already is left alone. A row tagged with a
    void, missing, or older paid invoice is the debt this invoice replaced, so
    it is taken over; one tagged with an open or newer paid invoice moved on.

    A row that no longer owes (cancelled, refunded, paid, deleted) is not
    tagged. Its coins are still in the invoice amount. The invoice is never
    changed (it may be in a payment already); the coins are recorded for a
    manual credit instead, see ``_flag_vanished_debt``.
    """
    ids = _covered_ids(invoice)
    if not ids:
        return
    coins = _covered_coins(invoice)
    rows = {
        row.uid: row
        for row in await Enrollment.find({
            "tenant_id": invoice.tenant_id,
            "uid": {"$in": ids},
        }).to_list()
    }
    holders = {
        row.invoice_id
        for row in rows.values()
        if row.invoice_id and row.invoice_id != invoice.uid
    }
    others = (
        {
            other.uid: other
            for other in await Invoice.find({
                "tenant_id": invoice.tenant_id,
                "uid": {"$in": list(holders)},
            }).to_list()
        }
        if holders
        else {}
    )

    def takeable(row: Enrollment) -> bool:
        tag = row.invoice_id
        if not tag:
            return True
        other = others.get(tag)
        if other is None or other.is_deleted or other.status == InvoiceStatus.void:
            return True
        return (
            other.status == InvoiceStatus.paid
            and other.created_at <= invoice.created_at
        )

    candidates = [
        row
        for row in rows.values()
        if row.invoice_id != invoice.uid and not row.is_deleted and not row.paid_at
    ]
    leftovers = await _fresh_leftovers(candidates)
    take: list[Enrollment] = []
    lost: dict[str, Decimal] = {}
    for uid in ids:
        row = rows.get(uid)
        issued = coins.get(uid, Decimal(0))
        if row is not None and row.invoice_id == invoice.uid:
            continue
        debt = Decimal(0)
        if row is not None and not row.is_deleted and not row.paid_at:
            debt = await enrollment_debt(
                row, asset="coin", leftover_bundles=leftovers[row.uid]
            )
        if debt <= 0 or not takeable(row):
            lost[uid] = issued
            continue
        take.append(row)
        if issued > debt:
            lost[uid] = issued - debt

    await _flag_vanished_debt(invoice, lost)
    await _tag_rows(invoice, take)


async def _tag_rows(invoice: Invoice, rows: list[Enrollment]) -> None:
    """
    Tag rows with the invoice, each only if still tagged as it was read.

    A partial update with a filter per group of rows that had the same tag, so
    a row another run tagged meanwhile is not taken from it.
    """
    by_tag: dict[str | None, list[str]] = defaultdict(list)
    for row in rows:
        by_tag[row.invoice_id or None].append(row.uid)
    tagged = 0
    for tag, uids in by_tag.items():
        current = {"$in": [None, ""]} if tag is None else tag
        result = await Enrollment.find({
            "tenant_id": invoice.tenant_id,
            "uid": {"$in": uids},
            "invoice_id": current,
        }).update_many({
            "$set": {"invoice_id": invoice.uid, "due_date": invoice.due_date}
        })
        tagged += getattr(result, "modified_count", len(uids))
    if tagged:
        logger.info(
            "invoice.recovery.tagged invoice=%s tenant=%s rows=%d",
            invoice.uid,
            invoice.tenant_id,
            tagged,
        )


async def _flag_vanished_debt(invoice: Invoice, lost: dict[str, Decimal]) -> None:
    """
    Record coins of vanished debt on the invoice for a manual credit.

    One atomic partial update per row (its coins under ``manual_credit_rows``,
    plus an audit entry), filtered on the row not being recorded yet: a rerun
    never counts a row twice, and a payment arriving at the same time is never
    overwritten (the whole invoice is never saved back). The customer pays the
    invoice as issued; the flagged coins are credited by hand.
    """
    flagged = Decimal(0)
    for row_uid, coins in lost.items():
        if coins <= 0:
            continue
        marker = f"meta_data.{MANUAL_CREDIT_ROWS_KEY}.{row_uid}"
        result = await Invoice.find_one({
            "tenant_id": invoice.tenant_id,
            "uid": invoice.uid,
            marker: {"$exists": False},
        }).update({
            "$set": {marker: str(coins)},
            "$push": {
                f"meta_data.{ADJUSTMENTS_KEY}": {
                    "at": datetime.now(TEHRAN).isoformat(),
                    "action": "flagged",
                    "coins": str(coins),
                    "reason": "debt_gone_before_tagging",
                }
            },
        })
        if getattr(result, "modified_count", 0):
            flagged += coins
    if flagged:
        logger.warning(
            "invoice.recovery.adjusted invoice=%s tenant=%s action=flagged "
            "manual_credit_coins=%s invoice_coins=%s",
            invoice.uid,
            invoice.tenant_id,
            flagged,
            invoice.coin_amount,
        )


async def _bill_debt_by_ids(
    enrollment_ids: list[str], invoice_id: str, due_date: datetime
) -> None:
    await Enrollment.find({"uid": {"$in": enrollment_ids}}).update_many({
        "$set": {"invoice_id": invoice_id, "due_date": due_date}
    })


async def _bill_debt(
    enrollment_ids: list[str], invoice_id: str, due_date: datetime
) -> None:
    """Tag the newly billed debt with its invoice and that invoice's due date."""
    await _bill_debt_by_ids(enrollment_ids, invoice_id, due_date)


async def issue_monthly_invoices(
    *,
    reference: datetime | None = None,
    tenant_id: str | None = None,
    force: bool = False,
) -> dict:
    issue_time = as_tehran(reference)
    period, jalali_day = jalali_period(issue_time)
    result = {"issued": 0, "skipped": 0, "period_jalali": period}
    if not force and jalali_day != 1:
        return result

    configurations: dict[str, Configuration | None] = {}
    for scope in await _debt_scopes(tenant_id):
        open_invoices = await _open_invoices(scope)
        for open_invoice in reversed(open_invoices):  # oldest first
            await _complete_interrupted_tagging(open_invoice)
        if open_invoices and _covered_ids(open_invoices[0]) is None:
            # Issued before invoices kept their row ids.
            await _attach_untagged_debt(scope, open_invoices[0])

        business_key = {**_invoice_scope_query(scope), "period_jalali": period}
        if await Invoice.find_one(business_key) is not None:
            result["skipped"] += 1
            continue

        # A debt on an open invoice is never billed again. Debt tagged with an
        # invoice that is no longer open but is still unpaid is billed anew,
        # so it never stays overdue without an invoice to pay.
        open_ids = {invoice.uid for invoice in open_invoices}
        scope_debts = await debt_by_enrollment(
            tenant_id=scope.tenant_id,
            user_id=None if scope.workspace_id else scope.user_id,
            workspace_id=scope.workspace_id,
            asset="coin",
        )
        # Debt can sit on an open invoice of another scope (issued before the
        # scopes were split): never bill it again.
        open_ids |= await _open_invoice_ids_of(
            scope.tenant_id, [e.invoice_id for e, _ in scope_debts if e.invoice_id]
        )
        unbilled = [
            (enrollment, debt)
            for enrollment, debt in scope_debts
            if debt > 0
            and enrollment.invoice_id not in open_ids
            # debt_by_enrollment reads a member's whole debt when no workspace
            # is given, team debt included; the team's own scope bills that.
            and _scope_workspace(enrollment) == scope.workspace_id
        ]
        debt = sum((debt for _, debt in unbilled), Decimal(0))
        if debt <= 0:
            result["skipped"] += 1
            continue

        if scope.tenant_id not in configurations:
            configurations[scope.tenant_id] = await Configuration.get_config(
                scope.tenant_id
            )
        configuration = configurations[scope.tenant_id]
        rate = (
            configuration.coin_unit_price_irr
            if configuration is not None
            else DEFAULT_COIN_UNIT_PRICE_IRR
        )
        due_days = (
            configuration.invoice_due_days
            if configuration is not None
            else DEFAULT_INVOICE_DUE_DAYS
        )
        due_date = (issue_time + timedelta(days=due_days)).replace(tzinfo=None)
        try:
            invoice = await Invoice(
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                period_jalali=period,
                coin_amount=debt,
                irr_amount=(debt * rate).quantize(Decimal("1")),
                due_date=due_date,
                meta_data={
                    COVERED_IDS_KEY: [enrollment.uid for enrollment, _ in unbilled],
                    COVERED_COINS_KEY: {
                        enrollment.uid: str(debt) for enrollment, debt in unbilled
                    },
                },
            ).save()
        except DuplicateKeyError:
            # An overlapping run saved this scope's invoice first. Its invoice
            # stands; finish its tagging if that run did not, and go on with
            # the other scopes instead of ending the whole run.
            logger.warning(
                "invoice.issue.duplicate tenant=%s period=%s", scope.tenant_id, period
            )
            existing = await Invoice.find_one({
                "tenant_id": scope.tenant_id,
                "user_id": scope.user_id,
                "workspace_id": scope.workspace_id,
                "period_jalali": period,
                "asset": "coin",
            })
            if existing is not None and existing.status == InvoiceStatus.pending:
                await _complete_interrupted_tagging(existing)
            result["skipped"] += 1
            continue
        await _bill_debt(
            [enrollment.uid for enrollment, _ in unbilled], invoice.uid, due_date
        )
        result["issued"] += 1
    return result


async def list_invoices(
    *,
    tenant_id: str,
    user_id: str,
    workspace_id: str | None = None,
    status: InvoiceStatus | None = None,
) -> list[Invoice]:
    query: dict[str, object] = {
        "tenant_id": tenant_id,
        "is_deleted": False,
        "$or": [
            {"user_id": user_id},
            *([{"workspace_id": workspace_id}] if workspace_id else []),
        ],
    }
    if status is not None:
        query["status"] = status
    return await Invoice.find(query).sort([("created_at", -1)]).to_list()


async def get_invoice(invoice_id: str) -> Invoice | None:
    return await Invoice.get_by_uid(invoice_id)


async def mark_invoice_paid(
    *,
    invoice_id: str,
    enrollment_id: str | None = None,
    purchase_id: str | None = None,
) -> None:
    invoice = await get_invoice(invoice_id)
    if invoice is None or invoice.status == InvoiceStatus.paid:
        return
    invoice.status = InvoiceStatus.paid
    invoice.paid_at = datetime.now()
    invoice.enrollment_id = enrollment_id
    invoice.purchase_id = purchase_id
    await invoice.save()
