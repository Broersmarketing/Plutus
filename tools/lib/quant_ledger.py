"""Ledger inputs shared by the scenario tools (stress_test, monte_carlo, fi_date).

Two questions are answered here, once, so the three tools cannot disagree:
  * what counts as "invested assets" (the start value of a projection), and
  * what the household spends per month on average.
Both are built on valuation.holdings / the transactions table and return the definition they used.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal

from . import valuation
from .db import base_currency

ZERO = Decimal("0")

# Manual assets that are investments. Property, vehicles, collectibles and cash are not.
INVESTED_MANUAL_CLASSES = ("pension", "private_investment")
INVESTED_DEFINITION = (
    "all priced positions (equity, etf, fund, bond, crypto, option, commodity, other) plus manual "
    "assets of kind pension or private_investment; excludes cash (also cash at a broker), property, "
    "vehicles, collectibles and every liability"
)


def is_invested(line: dict) -> bool:
    if line["is_liability"]:
        return False
    if line["type"] == "position":
        return True
    return line["type"] == "manual" and line["asset_class"] in INVESTED_MANUAL_CLASSES


def start_value(conn: sqlite3.Connection, as_of: str, basis: str) -> dict:
    """Start value for a projection. basis is 'invested' or 'net_worth'."""
    base = base_currency(conn)
    lines = valuation.holdings(conn, as_of)
    summary = valuation.summarize(lines, base, as_of)
    out = {
        "basis": basis,
        "as_of": as_of,
        "base_currency": base,
        "unvalued": summary["unvalued"],
        "stale": summary["stale"],
        "complete": summary["complete"],
    }
    if basis == "net_worth":
        out["value"] = summary["net_worth"]
        out["definition"] = "assets minus liabilities, as tools/net_worth.py reports it"
        out["components"] = summary["by_asset_class"]
        return out
    total = ZERO
    by_class: dict[str, Decimal] = {}
    for ln in lines:
        if not is_invested(ln) or ln["value_base"] is None:
            continue
        total += ln["value_base"]
        by_class[ln["asset_class"]] = by_class.get(ln["asset_class"], ZERO) + ln["value_base"]
    out["value"] = valuation.q2(total)
    out["definition"] = INVESTED_DEFINITION
    out["components"] = dict(sorted(by_class.items(), key=lambda kv: -abs(kv[1])))
    # only unvalued lines that would have counted matter for this basis
    invested_labels = {ln["label"] for ln in lines if is_invested(ln) and ln["value_base"] is None}
    out["unvalued"] = [u for u in summary["unvalued"] if u["label"] in invested_labels]
    out["complete"] = not out["unvalued"]
    return out


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _add_months(d: date, n: int) -> date:
    """First day of the month n months after (or before) the month of d."""
    idx = d.year * 12 + (d.month - 1) + n
    return date(idx // 12, idx % 12 + 1, 1)


def add_months_label(as_of: str, n: int) -> str:
    """'YYYY-MM' of the month n months after as_of."""
    d = _add_months(date.fromisoformat(as_of), n)
    return f"{d.year:04d}-{d.month:02d}"


def average_spending(conn: sqlite3.Connection, as_of: str, months: int = 12) -> dict:
    """Average monthly spending in base currency over the last complete calendar months.

    Spending = transactions of kind 'cash' that are not part of a matched internal transfer and are
    either categorised as an expense (refunds net off) or uncategorised with a negative amount.
    Transactions categorised as income, transfer or investment are left out. The window is the last
    `months` complete calendar months ending on or before as_of, shortened when the ledger starts
    later (a first month that does not begin on day 1 is treated as partial and dropped).
    Returns a dict with ok=False and a reason when no complete month is available.
    """
    from . import cashflow_core as core
    base = base_currency(conn)
    sw = core.spending_window(conn, as_of, months)
    if not sw["months"]:
        return {"ok": False, "reason": " ".join(sw["notes"]) or "no complete month of bank data"}
    monthly = sw["average"]
    warnings = list(sw["notes"])
    if sw["uncategorised"]:
        warnings.append(f"spending includes {valuation.q2(sw['uncategorised'])} of uncategorised outflows")
    return {
        "ok": True,
        "base_currency": base,
        "window_start": sw["months"][0] + "-01",
        "window_end": core.month_end(sw["months"][-1]),
        "months_used": len(sw["months"]),
        "months_requested": months,
        "total": valuation.q2(sw["total"]),
        "monthly": valuation.q2(monthly),
        "annual": valuation.q2(monthly * 12),
        "missing": [],
        "complete": True,
        "warnings": warnings,
        "definition": "the same spending as tools/cashflow.py: expense-categorised transactions (refunds net "
                      "off) and uncategorised outflows on non-investment accounts; transfers between own "
                      "accounts and money moved to investments excluded",
    }
