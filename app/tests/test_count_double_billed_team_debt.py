"""The dry-run count script finds the pre-fix duplicate and writes nothing."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import mongomock

from scripts.count_double_billed_team_debt import count_double_billed


def _enrollment(user: str, workspace: str | None, quota: str) -> dict:
    return {
        "tenant_id": "t",
        "user_id": user,
        "workspace_id": workspace,
        "is_deleted": False,
        "acquisition_type": "borrowed",
        "bundles": [{"asset": "coin", "quota": quota}],
        "created_at": datetime(2026, 3, 1),
    }


def _invoice(user: str, workspace: str | None, coins: str, status: str) -> dict:
    return {
        "tenant_id": "t",
        "user_id": user,
        "workspace_id": workspace,
        "is_deleted": False,
        "asset": "coin",
        "period_jalali": "1405/01",
        "coin_amount": coins,
        "status": status,
        "created_at": datetime(2026, 3, 21),
    }


def test_counts_personal_invoice_that_repeats_team_debt_and_never_writes() -> None:
    db = mongomock.MongoClient()["saas"]
    db["enrollment"].insert_many([
        _enrollment("u1", "w1", "4"),
        _enrollment("u1", None, "1"),
        _enrollment("u2", None, "2"),
    ])
    db["invoice"].insert_many([
        _invoice("u1", "w1", "4", "pending"),
        _invoice("u1", None, "5", "paid"),
        _invoice("u2", None, "2", "pending"),
    ])
    before = {n: list(db[n].find()) for n in ("enrollment", "invoice")}

    result = count_double_billed(db)

    assert result["candidate_invoices"] == 1
    assert result["candidate_users"] == 1
    assert result["coins_upper_bound_total"] == Decimal(4)
    assert result["paid_candidate_invoices"] == 1
    assert {n: list(db[n].find()) for n in before} == before


def test_counts_own_workspace_debt_on_open_personal_invoice_without_team_invoice() -> (
    None
):
    db = mongomock.MongoClient()["saas"]
    open_invoice = _invoice("u1", None, "5", "pending")
    open_invoice["uid"] = "inv-open"
    paid_invoice = _invoice("u3", None, "5", "paid")
    paid_invoice["uid"] = "inv-paid"
    db["invoice"].insert_many([open_invoice, paid_invoice])
    own = _enrollment("u1", "u1", "4")  # workspace_id == user_id, unpaid
    own["invoice_id"] = "inv-open"
    settled = _enrollment("u2", "u2", "4")
    settled["invoice_id"] = "inv-open"
    settled["paid_at"] = datetime(2026, 3, 25)
    on_paid = _enrollment("u3", "u3", "4")
    on_paid["invoice_id"] = "inv-paid"
    db["enrollment"].insert_many([own, settled, on_paid, _enrollment("u1", None, "1")])
    before = {n: list(db[n].find()) for n in ("enrollment", "invoice")}

    result = count_double_billed(db)

    assert result["candidate_invoices"] == 0  # no team invoice exists
    assert result["own_workspace_open_invoices"] == 1
    assert result["own_workspace_users"] == 1
    assert result["own_workspace_coins_upper_bound"] == Decimal(4)
    result.pop("_candidates")  # internal; main() prints only the counts
    assert "u1" not in str(result)
    assert {n: list(db[n].find()) for n in before} == before
