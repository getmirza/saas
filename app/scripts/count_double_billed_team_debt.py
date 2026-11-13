# ruff: file-ignore[any-type, complex-structure, print]  -- one-off CLI: prints its result, duck-typed db
"""
Dry-run count of issued invoices that carry a member's team debt a second time.

READ ONLY: this script only calls ``find`` on the ``invoice`` and ``enrollment``
collections. It never writes, updates or deletes. Point ``--mongo-uri`` (or the
``MONGO_URI`` variable) at a database user that has the ``read`` role only.

Before the fix, a member with team debt also got a personal invoice
(``workspace_id`` empty) that included the member's team enrollments, while the
team (workspace) invoice carried them too. An issued personal invoice is a
candidate when, for the same period, the member has borrowed coin enrollments
in a workspace that also has an invoice, created before the personal invoice.

The exact duplicated amount cannot be rebuilt from stored data (the debt of
each enrollment at issue time is not kept). So the script reports an upper
bound per invoice: the lower of the invoice's coins and the member's team
borrowed coin quota. Treat totals as "at most".

Three checks (all counts and coin upper bounds): issued personal invoices that
repeat team debt; real-team debt inside an open personal invoice (tagged or
not); and old untagged open invoices that merge a user's own-workspace debt
with another user's debt in that workspace, whoever owns the invoice (run this
one before deploying). It also prints the most rows any invoice has tagged.

Output holds counts and totals only. User ids appear nowhere; ``--show-hashes``
adds a short salted hash per candidate for cross-checking.

Usage:
    MONGO_URI=... uv run python scripts/count_double_billed_team_debt.py \
        --database saas [--tenant-id T] [--show-hashes]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Any


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    return Decimal(str(getattr(value, "to_decimal", lambda: value)()))


def _is_team(doc: dict) -> bool:
    """
    A real team workspace. Same rule as the issuer: empty, missing and the
    user's own id are the personal workspace; any other id is a team.
    """
    workspace = doc.get("workspace_id")
    return bool(workspace) and workspace != doc.get("user_id")


def _team_debt_in_open_personal_invoices(
    db: Any, scope: dict[str, Any], invoices: list[dict]
) -> list[dict[str, Any]]:
    """
    Unpaid real-team debt that sits inside an open personal invoice.

    Real team = a workspace id that is not empty and not the user's own id
    (own workspace is personal debt and is billed on the personal invoice).
    Inside = tagged with that open personal invoice, or untagged and created
    before the member's latest open personal invoice (the old attach rule).
    This is the original double billing, needing no team invoice or period.
    """
    open_personal: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for invoice in invoices:
        if invoice.get("status") == "pending" and not _is_team(invoice):
            open_personal[invoice["tenant_id"], invoice["user_id"]].append(invoice)

    quota: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    owner: dict[tuple[str, str, str], dict] = {}
    for enrollment in db["enrollment"].find({
        **scope,
        "acquisition_type": "borrowed",
        "paid_at": {"$in": [None, False]},
        "bundles.asset": "coin",
    }):
        if not _is_team(enrollment):
            continue
        user = enrollment["user_id"]
        mine = open_personal.get((enrollment["tenant_id"], user), [])
        tag = enrollment.get("invoice_id")
        invoice = next((i for i in mine if tag and i.get("uid") == tag), None)
        if invoice is None and not tag and mine:
            latest = max(mine, key=lambda i: i.get("created_at") or datetime.min)
            created = enrollment.get("created_at")
            if (
                created is None
                or latest.get("created_at") is None
                or (created <= latest["created_at"])
            ):
                invoice = latest
        if invoice is None:
            continue
        key = (enrollment["tenant_id"], user, invoice.get("uid") or "")
        owner[key] = invoice
        quota[key] += sum(
            (
                _dec(b.get("quota"))
                for b in enrollment.get("bundles", [])
                if b.get("asset") == "coin"
            ),
            Decimal(0),
        )
    return [
        {
            "tenant_id": tenant,
            "user_id": user,
            "invoice": (tenant, invoice_uid),
            "coins_upper_bound": min(
                value, _dec(owner[tenant, user, invoice_uid].get("coin_amount"))
            ),
        }
        for (tenant, user, invoice_uid), value in quota.items()
    ]


def _untagged_merged_own_workspace_invoices(
    db: Any, scope: dict[str, Any], invoices: list[dict]
) -> list[dict[str, Any]]:
    """
    Old open invoices that merge one user's own-workspace debt with other
    users' debt in that same workspace, with no row tagged to them.

    Main built one invoice for such a merged workspace (whoever it was filed
    under). Without tags the new code cannot tell which rows are on it, and
    bills one part again: the other users' part if the invoice is the owner's,
    the owner's part if it is filed under another user. So the check does not
    look at the invoice owner. The bound is an upper bound: the larger of the
    two parts, at most the invoice's coins. Counts only; nothing to fix in code.
    """
    tagged = {
        row["invoice_id"]
        for row in db["enrollment"].find(
            {**scope, "invoice_id": {"$nin": [None, ""]}}, {"invoice_id": 1}
        )
    }
    candidates: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for invoice in invoices:
        if (
            invoice.get("status") == "pending"
            and invoice.get("workspace_id")
            and (invoice.get("meta_data") or {}).get("enrollment_ids") is None
            and invoice.get("uid") not in tagged
        ):
            candidates[invoice["tenant_id"], invoice["workspace_id"]].append(invoice)
    own: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    others: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for enrollment in db["enrollment"].find({
        **scope,
        "acquisition_type": "borrowed",
        "paid_at": {"$in": [None, False]},
        "bundles.asset": "coin",
        "workspace_id": {"$nin": [None, ""]},
    }):
        key = (enrollment["tenant_id"], enrollment["workspace_id"])
        if key not in candidates:
            continue
        coins = sum(
            (
                _dec(b.get("quota"))
                for b in enrollment.get("bundles", [])
                if b.get("asset") == "coin"
            ),
            Decimal(0),
        )
        target = own if enrollment["user_id"] == enrollment["workspace_id"] else others
        target[key] += coins
    return [
        {
            "tenant_id": key[0],
            "user_id": key[1],
            "invoice": (key[0], invoice.get("uid")),
            "coins_upper_bound": min(
                max(own[key], others[key]), _dec(invoice.get("coin_amount"))
            ),
        }
        for key, listed in candidates.items()
        if own.get(key, Decimal(0)) > 0 and others.get(key, Decimal(0)) > 0
        for invoice in listed
    ]


def _max_tagged_rows_per_invoice(db: Any, scope: dict[str, Any]) -> int:
    """
    The most debt rows any invoice has tagged: sizes the row lists that new
    invoices store (the limit is MAX_ROW_LIST_BYTES, the order of 100,000 rows).
    """
    per_invoice: dict[str, int] = defaultdict(int)
    for row in db["enrollment"].find(
        {**scope, "invoice_id": {"$nin": [None, ""]}}, {"invoice_id": 1}
    ):
        per_invoice[row["invoice_id"]] += 1
    return max(per_invoice.values(), default=0)


def count_double_billed(db: Any, tenant_id: str | None = None) -> dict[str, Any]:
    scope: dict[str, Any] = {"is_deleted": False}
    if tenant_id:
        scope["tenant_id"] = tenant_id

    invoices = list(db["invoice"].find({**scope, "asset": "coin"}))
    team_invoice_periods = {
        (i["tenant_id"], i["workspace_id"], i["period_jalali"])
        for i in invoices
        if _is_team(i)
    }

    team_quota: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    team_first_seen: dict[tuple[str, str, str], Any] = {}
    enrollments = db["enrollment"].find({
        **scope,
        "acquisition_type": "borrowed",
        "workspace_id": {"$nin": [None, ""]},
        "bundles.asset": "coin",
    })
    for enrollment in enrollments:
        if not _is_team(enrollment):
            continue
        key = (
            enrollment["tenant_id"],
            enrollment["user_id"],
            enrollment["workspace_id"],
        )
        team_quota[key] += sum(
            (
                _dec(b.get("quota"))
                for b in enrollment.get("bundles", [])
                if b.get("asset") == "coin"
            ),
            Decimal(0),
        )
        created = enrollment.get("created_at")
        if key not in team_first_seen or (created and created < team_first_seen[key]):
            team_first_seen[key] = created

    candidates: list[dict[str, Any]] = []
    for invoice in invoices:
        if _is_team(invoice):
            continue
        tenant, user, period = (
            invoice["tenant_id"],
            invoice["user_id"],
            invoice["period_jalali"],
        )
        bound = Decimal(0)
        for (t, u, workspace), quota in team_quota.items():
            if t != tenant or u != user:
                continue
            if (t, workspace, period) not in team_invoice_periods:
                continue
            first = team_first_seen[t, u, workspace]
            if (
                first is not None
                and invoice.get("created_at")
                and first > invoice["created_at"]
            ):
                continue
            bound += quota
        if bound > 0:
            candidates.append({
                "tenant_id": tenant,
                "user_id": user,
                "status": invoice.get("status"),
                "coins_upper_bound": min(bound, _dec(invoice.get("coin_amount"))),
            })

    own = _team_debt_in_open_personal_invoices(db, scope, invoices)
    merged = _untagged_merged_own_workspace_invoices(db, scope, invoices)

    paid = [c for c in candidates if c["status"] == "paid"]
    return {
        "invoices_scanned": len(invoices),
        "candidate_invoices": len(candidates),
        "candidate_users": len({(c["tenant_id"], c["user_id"]) for c in candidates}),
        "coins_upper_bound_total": sum(
            (c["coins_upper_bound"] for c in candidates), Decimal(0)
        ),
        "paid_candidate_invoices": len(paid),
        "paid_coins_upper_bound": sum(
            (c["coins_upper_bound"] for c in paid), Decimal(0)
        ),
        "team_debt_in_open_personal_invoices": len({o["invoice"] for o in own}),
        "team_debt_in_open_personal_invoices_users": len({
            (o["tenant_id"], o["user_id"]) for o in own
        }),
        "team_debt_coins_upper_bound": sum(
            (o["coins_upper_bound"] for o in own), Decimal(0)
        ),
        "max_tagged_rows_per_invoice": _max_tagged_rows_per_invoice(db, scope),
        "untagged_merged_own_workspace_invoices": len(merged),
        "untagged_merged_own_workspace_users": len({
            (m["tenant_id"], m["user_id"]) for m in merged
        }),
        "untagged_merged_own_workspace_coins_upper_bound": sum(
            (m["coins_upper_bound"] for m in merged), Decimal(0)
        ),
        "_candidates": candidates + own + merged,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mongo-uri", default=os.getenv("MONGO_URI"))
    parser.add_argument("--database", required=True)
    parser.add_argument("--tenant-id")
    parser.add_argument("--show-hashes", action="store_true")
    args = parser.parse_args()
    if not args.mongo_uri:
        sys.exit("Set MONGO_URI or pass --mongo-uri (read-only user).")

    from pymongo import MongoClient

    client = MongoClient(args.mongo_uri, readPreference="secondaryPreferred")
    result = count_double_billed(client[args.database], args.tenant_id)
    candidates = result.pop("_candidates")
    for key, value in result.items():
        print(f"{key}: {value}")
    if args.show_hashes:
        salt = os.urandom(8).hex()
        hashes = sorted(
            hashlib.sha256(f"{salt}{c['user_id']}".encode()).hexdigest()[:8]
            for c in candidates
        )
        print("candidate_hashes (per-run salt):", ",".join(hashes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
