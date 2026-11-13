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


def test_counts_real_team_debt_inside_an_open_personal_invoice() -> None:
    db = mongomock.MongoClient()["saas"]
    tagged_invoice = _invoice("u1", None, "5", "pending")
    tagged_invoice["uid"] = "inv-open"
    legacy_invoice = _invoice("u2", None, "5", "pending")
    legacy_invoice["uid"] = "inv-legacy"
    paid_invoice = _invoice("u3", None, "5", "paid")
    paid_invoice["uid"] = "inv-paid"
    db["invoice"].insert_many([tagged_invoice, legacy_invoice, paid_invoice])
    tagged = _enrollment("u1", "teamA", "4")  # real team, tagged with the invoice
    tagged["invoice_id"] = "inv-open"
    legacy = _enrollment("u2", "teamB", "3")  # real team, untagged, older invoice
    own = _enrollment("u4", "u4", "9")  # own workspace is personal: not counted
    settled = _enrollment("u1", "teamA", "6")
    settled["invoice_id"] = "inv-open"
    settled["paid_at"] = datetime(2026, 3, 25)
    on_paid = _enrollment("u3", "teamC", "4")
    on_paid["invoice_id"] = "inv-paid"
    db["enrollment"].insert_many([tagged, legacy, own, settled, on_paid])
    before = {n: list(db[n].find()) for n in ("enrollment", "invoice")}

    result = count_double_billed(db)

    assert result["team_debt_in_open_personal_invoices"] == 2
    assert result["team_debt_in_open_personal_invoices_users"] == 2
    assert result["team_debt_coins_upper_bound"] == Decimal(7)
    result.pop("_candidates")  # internal; main() prints only the counts
    assert not any(user in str(result) for user in ("u1", "u2", "u3", "u4"))
    assert {n: list(db[n].find()) for n in before} == before


def test_personal_only_debt_is_not_a_team_candidate() -> None:
    # None, "" and the user's own id all mean personal: no real team exists.
    db = mongomock.MongoClient()["saas"]
    db["enrollment"].insert_many([
        _enrollment("u", None, "1"),
        _enrollment("u", "u", "4"),
        _enrollment("u", "", "2"),
    ])
    db["invoice"].insert_many([
        _invoice("u", None, "1", "paid"),
        _invoice("u", "u", "4", "paid"),
        _invoice("u", "", "2", "pending"),
    ])

    result = count_double_billed(db)

    assert result["candidate_invoices"] == 0
    assert result["coins_upper_bound_total"] == Decimal(0)
    assert result["team_debt_in_open_personal_invoices"] == 0
    assert result["team_debt_coins_upper_bound"] == Decimal(0)
