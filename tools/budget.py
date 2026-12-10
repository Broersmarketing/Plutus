#!/usr/bin/env python3
"""Budgets: a monthly spending limit per category, and what is left of each this month.

Usage:
  python tools/budget.py set --category Groceries --monthly 400
  python tools/budget.py list
  python tools/budget.py delete --category Groceries
  python tools/budget.py status [--month YYYY-MM] [--as-of YYYY-MM-DD] [--income-months 3]
  (every subcommand also takes --db PATH)

set / delete  store or remove one limit (base currency per calendar month). A limit on a category also
              covers its sub-categories; a sub-category with its own limit is counted in both.
status        per budget: limit, spent, left, share used and whether it is over. For a month that is not
              finished it also says whether spending runs ahead of an even pace (limit x days passed /
              days in the month). Spending is exactly what tools/cashflow.py calls spending: refunds lower
              it, transfers and money moved to investments are not in it.
              safe_to_spend = average monthly income of the last N complete months
                              - the monthly saving you planned (profile value monthly_saving_target, 0 if unset)
                              - everything spent so far this month.
              That is arithmetic on your own past income, not a forecast of this month's income.
Output: JSON. Amounts are in the base currency.
"""
from __future__ import annotations

import argparse
import calendar
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402

SHARE_Q = Decimal("0.0001")
SAVING_KEY = "profile.monthly_saving_target"


def category(conn, name: str):
    row = conn.execute("SELECT * FROM categories WHERE name = ? COLLATE NOCASE", (name.strip(),)).fetchone()
    if row is None:
        db.fail(f"unknown category {name!r}", categories=[r["name"] for r in conn.execute(
            "SELECT name FROM categories WHERE kind = 'expense' ORDER BY name")])
    return row


def budgets(conn) -> list:
    return conn.execute("SELECT b.*, c.name AS category FROM budgets b JOIN categories c ON c.id = b.category_id "
                        "ORDER BY c.name").fetchall()


def view(b) -> dict:
    return {"category": b["category"], "monthly_limit": q2(D(b["monthly_limit"])), "created_at": b["created_at"]}


def covered(conn, category_id: int) -> set[str]:
    """Names of a category and all its sub-categories."""
    rows = conn.execute("SELECT id, name, parent_id FROM categories").fetchall()
    ids, grew = {category_id}, True
    while grew:
        more = {r["id"] for r in rows if r["parent_id"] in ids} - ids
        grew = bool(more)
        ids |= more
    return {r["name"] for r in rows if r["id"] in ids}


def cmd_set(conn, args) -> dict:
    cat = category(conn, args.category)
    if cat["kind"] != "expense":
        db.fail(f"{cat['name']} is a category of kind '{cat['kind']}'; a budget needs an expense category")
    limit = ru.cli_decimal(args.monthly, "--monthly")
    if limit <= ZERO:
        db.fail("--monthly must be greater than 0")
    old = conn.execute("SELECT monthly_limit FROM budgets WHERE category_id = ?", (cat["id"],)).fetchone()
    conn.execute("INSERT INTO budgets(category_id, monthly_limit, created_at) VALUES (?,?,?) "
                 "ON CONFLICT(category_id) DO UPDATE SET monthly_limit = excluded.monthly_limit",
                 (cat["id"], str(q2(limit)), db.now_utc()))
    conn.commit()
    return {"action": "set", "category": cat["name"], "monthly_limit": q2(limit),
            "previous_limit": q2(D(old["monthly_limit"])) if old else None,
            "budgets": [view(b) for b in budgets(conn)]}


def cmd_delete(conn, args) -> dict:
    cat = category(conn, args.category)
    n = conn.execute("DELETE FROM budgets WHERE category_id = ?", (cat["id"],)).rowcount
    conn.commit()
    if not n:
        db.fail(f"no budget for {cat['name']}")
    return {"action": "delete", "category": cat["name"], "budgets": [view(b) for b in budgets(conn)]}


def cmd_status(conn, args) -> dict:
    as_of = core.parse_date(args.as_of, "--as-of")
    month = core.parse_month(args.month, "--month") if args.month else core.month_of(as_of)
    if month > core.month_of(as_of):
        db.fail(f"--month {month} is after --as-of {as_of}")
    upto = min(as_of, core.month_end(month))
    if args.income_months < 1:
        db.fail("--income-months must be at least 1")
    flows = core.monthly_flows(conn, as_of)       # a past month is complete in it; the current one runs to as_of
    rec = flows["months"].get(month) or core.blank(month)
    by_cat = rec["spending_by_category"]
    days_in_month = calendar.monthrange(int(month[:4]), int(month[5:7]))[1]
    partial = upto < core.month_end(month)
    elapsed = Decimal(int(upto[8:10])) / days_in_month if partial else Decimal(1)

    through = flows["bank_through"]
    data_missing = through is None or through < f"{month}-01"
    rows, in_a_budget = [], set()
    all_budgets = budgets(conn)
    cover = {b["category"]: covered(conn, b["category_id"]) for b in all_budgets}
    # a budget inside another budget's category is part of that one: it does not add to the total limit
    nested = {b["category"] for b in all_budgets
              if any(b["category"] in names and other != b["category"] for other, names in cover.items())}
    for b in all_budgets:
        names = cover[b["category"]]
        in_a_budget |= names
        limit = D(b["monthly_limit"])
        spent = sum((v for k, v in by_cat.items() if k in names), ZERO)
        row = {"category": b["category"], "covers": sorted(names), "monthly_limit": q2(limit), "spent": q2(spent),
               "left": q2(limit - spent), "used": (spent / limit).quantize(SHARE_Q),
               "over_budget": spent > limit, "over_by": q2(spent - limit) if spent > limit else q2(ZERO),
               "inside_another_budget": b["category"] in nested}
        if partial:
            row["even_pace_by_now"] = q2(limit * elapsed)
            row["ahead_of_pace"] = spent > limit * elapsed
        rows.append(row)
    rows.sort(key=lambda r: (-r["used"], r["category"]))
    outside = sum((v for k, v in by_cat.items() if k not in in_a_budget), ZERO)

    # the complete months BEFORE the budget month, whichever month is asked for
    before = core.month_end(core.add_months(month, -1))
    window = core.spending_window(conn, before, args.income_months, core.monthly_flows(conn, before))
    months = window["months"]
    all_flows = flows["months"]
    incomes = [all_flows[m]["income"] if m in all_flows else ZERO for m in months]
    avg_income = sum(incomes, ZERO) / len(incomes) if incomes else None
    saving_text = db.get_setting(conn, SAVING_KEY)
    try:
        saving = D(saving_text) if saving_text else ZERO
    except Exception:  # noqa: BLE001 - a profile value typed as text is reported, not guessed
        db.fail(f"profile value monthly_saving_target is not a number: {saving_text!r}")
    safe = {
        "average_income": q2(avg_income) if avg_income is not None else None,
        "income_months_used": months,
        "planned_saving": q2(saving),
        "planned_saving_source": "profile value monthly_saving_target" if saving_text else
                                 "not set (0): set it with goals_targets.py profile set --key monthly_saving_target",
        "spent_so_far": q2(rec["spending"]),
        "safe_to_spend": q2(avg_income - saving - rec["spending"]) if avg_income is not None
        and not data_missing else None,
        "basis": "average income of the months listed, minus planned saving, minus spending so far in "
                 f"{month}. Arithmetic on past income, not a forecast.",
    }
    notes = list(window["notes"])
    if rec["uncategorised"]["spending"] > ZERO:
        notes.append(f"{q2(rec['uncategorised']['spending'])} of spending in {month} has no category yet and "
                     "is counted outside every budget.")
    if data_missing:
        notes.append(f"The bank data ends on {through}, before {month}: spending in this month is unknown, "
                     "not zero.")
    if not rows:
        notes.append("No budgets are stored. Add one with: budget.py set --category NAME --monthly AMOUNT")
    return {
        "month": month, "as_of": upto, "data_through": flows["bank_through"], "month_complete": not partial,
        "share_of_month_passed": elapsed.quantize(SHARE_Q), "base_currency": flows["base_currency"],
        "budgets": rows, "over_budget": [r for r in rows if r["over_budget"]],
        "ahead_of_pace": [r for r in rows if r.get("ahead_of_pace") and not r["over_budget"]],
        "totals": {"limit": q2(sum((r["monthly_limit"] for r in rows if not r["inside_another_budget"]), ZERO)),
                   "spent_in_budgets": q2(sum((v for k, v in by_cat.items() if k in in_a_budget), ZERO)),
                   "spent_outside_budgets": q2(outside), "spent_total": q2(rec["spending"])},
        "safe_to_spend": safe,
        "complete": not flows["unconverted"] and not data_missing,
        "notes": notes,
    }


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set", help="store a monthly limit for a category")
    core.add_common(s, as_of=False)
    s.add_argument("--category", required=True)
    s.add_argument("--monthly", required=True, help="limit per calendar month, base currency")
    s = sub.add_parser("list", help="show the stored limits")
    core.add_common(s, as_of=False)
    s = sub.add_parser("delete", help="remove the limit of a category")
    core.add_common(s, as_of=False)
    s.add_argument("--category", required=True)
    s = sub.add_parser("status", help="spent and left per budget, and safe to spend")
    core.add_common(s)
    s.add_argument("--month", help="YYYY-MM (default: the month of --as-of)")
    s.add_argument("--income-months", type=int, default=3,
                   help="complete months of income to average for safe_to_spend (default 3)")
    args = p.parse_args()
    conn = db.connect(args.db)
    db.init_schema(conn)          # creates the budgets table in a ledger made before this tool existed
    if args.cmd == "list":
        db.emit({"budgets": [view(b) for b in budgets(conn)]})
    else:
        db.emit({"set": cmd_set, "delete": cmd_delete, "status": cmd_status}[args.cmd](conn, args))


if __name__ == "__main__":
    main()
