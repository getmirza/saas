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


def test_counts_old_untagged_invoice_merging_own_workspace_and_another_users_debt() -> (
    None
):
    db = mongomock.MongoClient()["saas"]
    old = _invoice("w", "w", "5", "pending")  # workspace id == a user's own id
    old["uid"] = "inv-old"
    tagged = _invoice("x", "x", "5", "pending")
    tagged["uid"] = "inv-tagged"
    with_ids = _invoice("y", "y", "5", "pending")
    with_ids["uid"] = "inv-ids"
    with_ids["meta_data"] = {"enrollment_ids": ["a"]}
    paid = _invoice("z", "z", "5", "paid")
    paid["uid"] = "inv-paid"
    team = _invoice("t1", "team-7", "5", "pending")  # a real team, not a user id
    team["uid"] = "inv-team"
    db["invoice"].insert_many([old, tagged, with_ids, paid, team])
    rows = [
        _enrollment("w", "w", "1"),  # the owner's own-workspace debt
        _enrollment("v", "w", "4"),  # another user's debt in that workspace
        _enrollment("x", "x", "1"),
        _enrollment("xv", "x", "4"),
        _enrollment("y", "y", "1"),
        _enrollment("yv", "y", "4"),
        _enrollment("z", "z", "1"),
        _enrollment("zv", "z", "4"),
        _enrollment("t1", "team-7", "1"),
        _enrollment("t2", "team-7", "4"),
    ]
    rows[2]["invoice_id"] = "inv-tagged"
    db["enrollment"].insert_many(rows)
    before = {n: list(db[n].find()) for n in ("enrollment", "invoice")}

    result = count_double_billed(db)

    assert result["untagged_merged_own_workspace_invoices"] == 1
    assert result["untagged_merged_own_workspace_users"] == 1
    assert result["untagged_merged_own_workspace_coins_upper_bound"] == Decimal(4)
    result.pop("_candidates")
    assert not any(name in str(result) for name in ("'w'", "'v'", "inv-old"))
    assert {n: list(db[n].find()) for n in before} == before


def test_merged_own_workspace_invoice_is_counted_whoever_owns_it() -> None:
    # Reviewer's reproduction: U owes 2 and V owes 3, both in workspace U; the
    # old untagged open invoice (5 coins) is owned by V.
    db = mongomock.MongoClient()["saas"]
    old = _invoice("v", "u", "5", "pending")
    old["uid"] = "inv-owned-by-v"
    db["invoice"].insert_one(old)
    db["enrollment"].insert_many([
        _enrollment("u", "u", "2"),
        _enrollment("v", "u", "3"),
    ])
    before = {n: list(db[n].find()) for n in ("enrollment", "invoice")}

    result = count_double_billed(db)

    assert result["untagged_merged_own_workspace_invoices"] == 1
    assert result["untagged_merged_own_workspace_users"] == 1
    # at most the larger of the two parts: either could be billed again
    assert result["untagged_merged_own_workspace_coins_upper_bound"] == Decimal(3)
    result.pop("_candidates")
    assert not any(name in str(result) for name in ("'u'", "'v'", "inv-owned"))
    assert {n: list(db[n].find()) for n in before} == before


def test_reports_the_most_rows_any_invoice_has_to_size_the_row_lists() -> None:
    db = mongomock.MongoClient()["saas"]
    for index in range(3):
        row = _enrollment(f"u{index}", None, "1")
        row["invoice_id"] = "big"
        db["enrollment"].insert_one(row)
    other = _enrollment("x", None, "1")
    other["invoice_id"] = "small"
    db["enrollment"].insert_one(other)

    result = count_double_billed(db)

    assert result["max_tagged_rows_per_invoice"] == 3


def test_reports_row_counts_of_the_largest_open_invoice_and_uninvoiced_scope() -> None:
    db = mongomock.MongoClient()["saas"]
    open_invoice = _invoice("a", None, "3", "pending")
    open_invoice["uid"] = "open-1"
    open_invoice["meta_data"] = {"enrollment_ids": ["r1", "r2", "r3"]}
    paid_invoice = _invoice("b", None, "9", "paid")
    paid_invoice["uid"] = "paid-1"
    db["invoice"].insert_many([open_invoice, paid_invoice])
    rows = [_enrollment("a", None, "1") for _ in range(3)]  # tagged below
    for row in rows:
        row["invoice_id"] = "open-1"
    team_rows = [_enrollment(f"m{i}", "team-1", "1") for i in range(5)]  # uninvoiced
    personal_rows = [_enrollment("p", None, "1") for _ in range(2)]  # uninvoiced
    own_workspace = [_enrollment("o", "o", "1")]  # personal: joins its user's scope
    db["enrollment"].insert_many(rows + team_rows + personal_rows + own_workspace)

    result = count_double_billed(db)

    assert result["max_open_invoice_rows"] == 3  # the paid invoice is not open
    assert result["max_uninvoiced_rows_per_scope"] == 5  # the team scope
    assert result["row_list_check"].startswith("ok")
    by_tenant = result["row_counts_by_tenant"]
    assert len(by_tenant) == 1 and set(by_tenant[0]) == {
        "tenant",
        "max_open_invoice_rows",
        "max_uninvoiced_rows_per_scope",
    }
    assert by_tenant[0]["tenant"] != "t"  # hashed, never the raw id
    result.pop("_candidates")
    assert "'t'" not in str(result)


def test_the_row_list_check_says_stop_at_ten_thousand_rows() -> None:
    db = mongomock.MongoClient()["saas"]
    db["enrollment"].insert_many([_enrollment("u", None, "1") for _ in range(10_000)])

    result = count_double_billed(db)

    assert result["max_uninvoiced_rows_per_scope"] == 10_000
    assert result["row_list_check"].startswith("STOP")
