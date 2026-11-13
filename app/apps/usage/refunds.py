"""
What a cancelled usage gives back to each entry it drew from.

Used by the cancel route and by the one-time repair of past refunds
(``apps.usage.repair_refunds``), so both follow the same rules.

Rules (Trello card 58, saas PR #11):
- The amount goes back to the first bundle of the asset (the one a usage
  draws from). An emptied entry gets a bundle shaped like the granted one.
- Nothing grows past what was granted. On a credit (borrowed) entry the part
  the user already paid (``settled_debt``) is not on the entry to give back
  (debt cannot go below 0); it is money paid, returned as "paid" for the
  owner to refund or credit.
- A credit entry already on an invoice keeps its debt: lowering the debt would
  leave the invoice asking for more than is owed. Whether such a refund lowers
  the invoice or becomes a credit note is an owner decision; until then it is
  only recorded.
- A refunded credit entry is closed, so its coins can never be drawn again.
Whatever is not given back is returned with its reason, for the reversal to
record.
"""

from decimal import Decimal

from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle

PAID = "paid"
INVOICED = "invoiced"


def _is_credit(enrollment: Enrollment) -> bool:
    return enrollment.acquisition_type == AcquisitionType.borrowed


def give_back(
    leftover: list[Bundle], enrollment: Enrollment, asset: str, amount: Decimal
) -> tuple[list[Bundle], Decimal]:
    """Add up to ``amount`` back; return the new leftover and what did not fit."""
    leftover = [bundle.model_copy() for bundle in leftover]
    granted = sum((b.quota for b in enrollment.bundles if b.asset == asset), Decimal(0))
    # On a credit entry ``settled_debt`` is what the user paid of it. A pack
    # bought while in debt also stores ``settled_debt`` (the debt it paid off),
    # but its bundles already hold only the rest, so it is not subtracted.
    settled = (
        Decimal(str((enrollment.meta_data or {}).get("settled_debt", "0")))
        if _is_credit(enrollment)
        else Decimal(0)
    )
    current = sum((b.quota for b in leftover if b.asset == asset), Decimal(0))
    given = min(amount, max(Decimal(0), granted - settled - current))
    if given > 0:
        for bundle in leftover:
            if bundle.asset == asset:
                bundle.quota += given
                break
        else:
            shape = next(
                (b for b in enrollment.bundles if b.asset == asset),
                Bundle(asset=asset, quota=0),
            )
            leftover.append(shape.model_copy(update={"quota": given}))
    return leftover, amount - given


def refund_entry(
    leftover: list[Bundle], enrollment: Enrollment, asset: str, amount: Decimal
) -> tuple[list[Bundle], dict[str, str] | None]:
    """
    The entry's leftover after the refund, and what was not given back.

    The second value is ``None`` when everything was given back, else
    ``{"amount", "reason"[, "invoice_id"]}``.
    """
    if _is_credit(enrollment) and enrollment.invoice_id and not enrollment.paid_at:
        kept = {"amount": str(amount), "reason": INVOICED}
        return [b.model_copy() for b in leftover], {
            **kept,
            "invoice_id": enrollment.invoice_id,
        }
    new_leftover, unreturned = give_back(leftover, enrollment, asset, amount)
    if unreturned > 0:
        return new_leftover, {"amount": str(unreturned), "reason": PAID}
    return new_leftover, None


async def close_credit_entry(enrollment: Enrollment) -> None:
    """
    Make a refunded credit entry unusable for new usages.

    Settlement may later mark it paid (its debt reads 0), and a paid credit
    entry is drawable while it is open (``get_active_enrollments_base_query``);
    drawing from a paid entry creates no debt. An inactive entry is never
    drawn, and debt, settlement and invoices do not filter on status.
    """
    if _is_credit(enrollment) and enrollment.status == "active":
        await enrollment.set({"status": "inactive"})
