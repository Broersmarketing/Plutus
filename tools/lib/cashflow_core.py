"""Shared logic for transaction cleaning and cash flow (categorize, match_transfers, cashflow).

The one place that decides what a transaction IS for cash-flow purposes, so that the summary,
the uncategorised list, recurring detection and runway can never disagree with each other.

Buckets (see classify):
  skip                    opening balances: not a flow
  spending / income       categorised with an expense / income category (a refund in an expense
                          category lowers spending instead of counting as income)
  uncategorised           no category yet; counted by sign and always reported as its own line
  internal                a leg of a matched transfer between two non-investment accounts
  to_investment_leg       the bank leg of a matched transfer to/from an investment account
                          (counted once, on the investment side, as inv_flow)
  inv_flow                deposit / withdrawal / transfer booked on an investment account
  inv_activity            everything else on an investment account (buy, sell, dividend, fee, tax ...)
  investment_by_category  bank transaction categorised with an 'investment' category (broker not in ledger)
  transfer_by_category    bank transaction categorised with a 'transfer' category
  unmatched_transfer      kind transfer/deposit/withdrawal that has no partner and no category
"""
from __future__ import annotations

import argparse
import calendar
import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal

from . import db, valuation
from .valuation import ZERO, D, q2

INVESTMENT_ACCOUNT_KINDS = {"brokerage", "crypto", "pension"}
TRANSFER_KINDS = {"transfer", "deposit", "withdrawal"}
TRADE_KINDS = {"buy", "sell", "split"}
NO_RULE_KINDS = {"opening_balance", "buy", "sell", "split"}  # categories make no sense on these
UNCATEGORISED = "(uncategorised)"
RATE4 = Decimal("0.0001")


# ---------- CLI helpers ----------

def add_common(sp: argparse.ArgumentParser, as_of: bool = True) -> None:
    """Let --db (and --as-of) be given after the subcommand as well as before it."""
    sp.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger")
    if as_of:
        sp.add_argument("--as-of", default=db.today(), help="date the answer is for (default: today)")


def parse_date(text: str, what: str = "date") -> str:
    try:
        return date.fromisoformat(text).isoformat()
    except (TypeError, ValueError):
        db.fail(f"{what} must be YYYY-MM-DD, got {text!r}")


def parse_month(text: str, what: str = "month") -> str:
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", text or ""):
        db.fail(f"{what} must be YYYY-MM, got {text!r}")
    return text


# ---------- text ----------

def normalise(text: str | None) -> str:
    """Lower-case, drop punctuation and every token containing a digit (card numbers, dates, refs).

    'SUPERMARKT DEMO 1234 pas012 03-01' -> 'supermarkt demo'. Falls back to the plain lower-cased
    text when nothing is left, so a purely numeric description still groups with itself.
    """
    if not text:
        return ""
    tokens = [t for t in re.split(r"[\W_]+", text.casefold()) if t and not any(c.isdigit() for c in t)]
    return " ".join(tokens) or " ".join(text.casefold().split())


def norm_ref(ref: str | None) -> str:
    return re.sub(r"\s+", "", ref or "").casefold()


# ---------- months ----------

def month_of(d: str) -> str:
    return d[:7]


def month_end(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{ym}-{calendar.monthrange(y, m)[1]:02d}"


def add_months(ym: str, n: int) -> str:
    idx = int(ym[:4]) * 12 + int(ym[5:7]) - 1 + n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def month_range(first: str, last: str) -> list[str]:
    out, cur = [], first
    while cur <= last:
        out.append(cur)
        cur = add_months(cur, 1)
    return out


def last_complete_month(as_of: str) -> str:
    ym = month_of(as_of)
    return ym if as_of >= month_end(ym) else add_months(ym, -1)


# ---------- rules ----------

def rule_matches(rule, tx) -> bool:
    """Deterministic match of one category rule against one transaction. Case-insensitive."""
    value = tx[rule["field"]]
    if value is None or value == "":
        return False
    pattern, kind = rule["pattern"], rule["match_type"]
    if kind == "regex":
        return re.search(pattern, value, re.IGNORECASE) is not None
    if rule["field"] == "counterparty_iban":
        value, pattern = norm_ref(value), norm_ref(pattern)
    else:
        value, pattern = " ".join(value.casefold().split()), " ".join(pattern.casefold().split())
    return pattern in value if kind == "contains" else pattern == value


def load_rules(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT r.*, c.name AS category, c.kind AS category_kind FROM category_rules r "
        "JOIN categories c ON c.id = r.category_id ORDER BY r.priority, r.id"
    ).fetchall()


def winning_rule(rules, tx):
    for r in rules:
        if rule_matches(r, tx):
            return r
    return None


# ---------- classification ----------

def load_transactions(conn: sqlite3.Connection, as_of: str | None = None) -> list[sqlite3.Row]:
    sql = (
        "SELECT t.*, a.kind AS account_kind, a.name AS account_name, a.is_liability, a.ext_ref AS account_ref, "
        "i.name AS institution, c.name AS category, c.kind AS category_kind "
        "FROM transactions t JOIN accounts a ON a.id = t.account_id "
        "JOIN institutions i ON i.id = a.institution_id LEFT JOIN categories c ON c.id = t.category_id "
    )
    if as_of is None:
        return conn.execute(sql + "ORDER BY t.booked_date, t.id").fetchall()
    return conn.execute(sql + "WHERE t.booked_date <= ? ORDER BY t.booked_date, t.id", (as_of,)).fetchall()


def transfer_groups(conn: sqlite3.Connection) -> dict[str, list[tuple[int, str]]]:
    """transfer_group_id -> [(transaction id, account kind)] over the whole ledger (legs can straddle months)."""
    groups: dict[str, list[tuple[int, str]]] = {}
    for r in conn.execute(
        "SELECT t.transfer_group_id AS g, t.id, a.kind FROM transactions t JOIN accounts a ON a.id = t.account_id "
        "WHERE t.transfer_group_id IS NOT NULL"
    ):
        groups.setdefault(r["g"], []).append((r["id"], r["kind"]))
    return groups


def classify(tx, groups: dict) -> str:
    kind = tx["kind"]
    if kind == "opening_balance":
        return "skip"
    if tx["account_kind"] in INVESTMENT_ACCOUNT_KINDS:
        return "inv_flow" if kind in TRANSFER_KINDS else "inv_activity"
    if tx["transfer_group_id"]:
        others = [k for (i, k) in groups.get(tx["transfer_group_id"], []) if i != tx["id"]]
        return "to_investment_leg" if any(k in INVESTMENT_ACCOUNT_KINDS for k in others) else "internal"
    ck = tx["category_kind"]
    if ck == "transfer":
        return "transfer_by_category"
    if ck == "investment":
        return "investment_by_category"
    if ck == "expense":
        return "spending"
    if ck == "income":
        return "income"
    if kind in TRANSFER_KINDS:
        return "unmatched_transfer"
    if kind in TRADE_KINDS:
        return "inv_activity"
    return "uncategorised"


def needs_category(tx, groups: dict) -> bool:
    return classify(tx, groups) == "uncategorised" and D(tx["amount"]) != ZERO


def category_roots(conn: sqlite3.Connection) -> dict[int, str]:
    """category id -> name of its top-level ancestor (for --rollup)."""
    rows = {r["id"]: r for r in conn.execute("SELECT id, name, parent_id FROM categories")}
    out = {}
    for cid, r in rows.items():
        seen = set()
        while r["parent_id"] in rows and r["id"] not in seen:
            seen.add(r["id"])
            r = rows[r["parent_id"]]
        out[cid] = r["name"]
    return out


# ---------- monthly aggregation ----------

def blank(ym: str) -> dict:
    return {
        "month": ym, "income": ZERO, "spending": ZERO,
        "income_by_category": {}, "spending_by_category": {},
        "uncategorised": {"income": ZERO, "spending": ZERO, "count": 0},
        "transfers": {"internal_moved": ZERO, "to_investments": ZERO, "categorised_as_transfer_net": ZERO,
                      "unmatched_in": ZERO, "unmatched_out": ZERO, "unmatched_count": 0},
        "investment_accounts": {},
        "transaction_count": 0,
    }


def _add(d: dict, key: str, amount: Decimal) -> None:
    d[key] = d.get(key, ZERO) + amount


def monthly_flows(conn: sqlite3.Connection, as_of: str, rollup: bool = False) -> dict:
    """Aggregate every transaction up to as_of into per-month cash-flow records (base currency).

    Returns {"months": {ym: record}, "unconverted": [...], "data_through": date|None,
             "first_month": ym|None}. Amounts are unrounded Decimals; callers round with q2.
    """
    base = db.base_currency(conn)
    groups = transfer_groups(conn)
    roots = category_roots(conn) if rollup else {}
    months: dict[str, dict] = {}
    unconverted: list[dict] = []
    data_through = first_month = bank_first = bank_through = None

    for tx in load_transactions(conn, as_of):
        bucket = classify(tx, groups)
        if bucket == "skip":
            continue
        ym = month_of(tx["booked_date"])
        conv = valuation.convert(conn, D(tx["amount"]), tx["currency"], base, tx["booked_date"])
        if conv is None:
            unconverted.append({"transaction_id": tx["id"], "booked_date": tx["booked_date"],
                                "amount": D(tx["amount"]), "currency": tx["currency"],
                                "missing": f"fx rate {tx['currency']}"})
            continue
        amt = conv[0]
        rec = months.setdefault(ym, blank(ym))
        rec["transaction_count"] += 1
        data_through = max(data_through or tx["booked_date"], tx["booked_date"])
        if tx["account_kind"] not in INVESTMENT_ACCOUNT_KINDS:
            first_month = min(first_month or ym, ym)
            bank_first = min(bank_first or tx["booked_date"], tx["booked_date"])
            bank_through = max(bank_through or tx["booked_date"], tx["booked_date"])
        tr = rec["transfers"]

        if bucket in ("spending", "income"):
            label = roots.get(tx["category_id"], tx["category"]) if rollup else tx["category"]
            if bucket == "spending":
                rec["spending"] += -amt
                _add(rec["spending_by_category"], label, -amt)
            else:
                rec["income"] += amt
                _add(rec["income_by_category"], label, amt)
        elif bucket == "uncategorised":
            if amt == ZERO:
                continue
            rec["uncategorised"]["count"] += 1
            if amt < ZERO:
                rec["spending"] += -amt
                rec["uncategorised"]["spending"] += -amt
                _add(rec["spending_by_category"], UNCATEGORISED, -amt)
            else:
                rec["income"] += amt
                rec["uncategorised"]["income"] += amt
                _add(rec["income_by_category"], UNCATEGORISED, amt)
        elif bucket == "internal":
            if amt > ZERO:
                tr["internal_moved"] += amt
        elif bucket == "inv_flow":
            tr["to_investments"] += amt
        elif bucket == "investment_by_category":
            tr["to_investments"] += -amt
        elif bucket == "transfer_by_category":
            tr["categorised_as_transfer_net"] += amt
        elif bucket == "unmatched_transfer":
            tr["unmatched_count"] += 1
            if amt > ZERO:
                tr["unmatched_in"] += amt
            else:
                tr["unmatched_out"] += -amt
        elif bucket == "inv_activity":
            _add(rec["investment_accounts"], tx["kind"], amt)
        # to_investment_leg: counted on the investment side

    return {"months": months, "unconverted": unconverted, "data_through": data_through,
            "first_month": first_month, "bank_first_date": bank_first, "bank_through": bank_through,
            "base_currency": base}


LIQUID_KINDS = ("checking", "savings")   # the accounts every tool counts as cash you can reach
DATA_GRACE_DAYS = 7     # a month counts as covered when the data ends within this many days of its end
FIRST_MONTH_DAY = 5     # a history that starts on or before this day of a month covers that month


def data_effective_date(as_of: str, bank_through: str | None) -> str:
    """The date the bank data really describes: as_of, unless the last bank transaction is older than
    the grace period, in which case later days hold no information (not zero spending)."""
    if not bank_through:
        return as_of
    limit = (date.fromisoformat(bank_through) + timedelta(days=DATA_GRACE_DAYS)).isoformat()
    return min(as_of, limit) if as_of > limit else as_of


def spending_window(conn: sqlite3.Connection, as_of: str, months: int, flows: dict | None = None) -> dict:
    """THE definition of average monthly spending, shared by runway, FI date, stress test and Radars.

    Window: the last `months` complete calendar months for which bank data exists. Months after the
    data ends are left out (they are unknown, not zero), and so is a first month the history only
    partly covers. Spending per month is exactly what monthly_flows() calls spending.
    """
    flows = flows or monthly_flows(conn, as_of)
    notes: list[str] = []
    first, through = flows["bank_first_date"], flows["bank_through"]
    if not first:
        return {"months": [], "per_month": [], "total": ZERO, "average": None, "months_requested": months,
                "data_through": None, "notes": ["No bank transactions in the ledger: spending is unknown."]}
    eff = data_effective_date(as_of, through)
    if eff != as_of:
        notes.append(f"Bank data ends on {through}; later months are left out, not counted as zero spending.")
    if eff < month_end(month_of(eff)) and (date.fromisoformat(month_end(month_of(eff)))
                                           - date.fromisoformat(through)).days <= DATA_GRACE_DAYS and eff != as_of:
        last = month_of(eff)          # the data runs to within a few days of the month end
    else:
        last = last_complete_month(eff)
    first_month = month_of(first)
    if int(first[8:10]) > FIRST_MONTH_DAY:
        first_month = add_months(first_month, 1)
        notes.append(f"The history starts on {first}; that first month is partial and left out.")
    window = [m for m in month_range(add_months(last, -(months - 1)), last) if m >= first_month]
    per_month = [{"month": m, "spending": q2(flows["months"][m]["spending"]) if m in flows["months"] else q2(ZERO)}
                 for m in window]
    total = sum((flows["months"][m]["spending"] for m in window if m in flows["months"]), ZERO)
    if window and len(window) < months:
        notes.append(f"Only {len(window)} complete month(s) of history instead of {months}.")
    if not window:
        notes.append("No complete month of bank data on or before the as-of date: average spending is unknown.")
    return {"months": window, "per_month": per_month, "total": total,
            "average": (total / len(window)) if window else None, "months_requested": months,
            "data_through": through, "effective_date": eff, "notes": notes,
            "uncategorised": sum((flows["months"][m]["uncategorised"]["spending"] for m in window
                                  if m in flows["months"]), ZERO)}


def savings_rate(income: Decimal, spending: Decimal) -> Decimal | None:
    """(income - spending) / income as a fraction with 4 decimals; None when there is no income."""
    if income <= ZERO:
        return None
    return ((income - spending) / income).quantize(RATE4)


def _sorted_money(d: dict) -> dict:
    return {k: q2(v) for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))}


def render(rec: dict) -> dict:
    """Round an aggregated record (one month or a combined period) for output."""
    return {
        "income": q2(rec["income"]),
        "spending": q2(rec["spending"]),
        "net": q2(rec["income"] - rec["spending"]),
        "savings_rate": savings_rate(rec["income"], rec["spending"]),
        "income_by_category": _sorted_money(rec["income_by_category"]),
        "spending_by_category": _sorted_money(rec["spending_by_category"]),
        "uncategorised": {"income": q2(rec["uncategorised"]["income"]),
                          "spending": q2(rec["uncategorised"]["spending"]),
                          "count": rec["uncategorised"]["count"]},
        "transfers": {k: (v if isinstance(v, int) else q2(v)) for k, v in rec["transfers"].items()},
        "investment_accounts": {k: q2(v) for k, v in sorted(rec["investment_accounts"].items())},
        "transaction_count": rec["transaction_count"],
    }


def render_month(rec: dict, as_of: str) -> dict:
    return {"month": rec["month"], "partial": as_of < month_end(rec["month"]), **render(rec)}


def combine(records: list[dict], label: str) -> dict:
    """Sum several month records into one (same shape as a month record)."""
    total = blank(label)
    for rec in records:
        total["income"] += rec["income"]
        total["spending"] += rec["spending"]
        total["transaction_count"] += rec["transaction_count"]
        for key in ("income_by_category", "spending_by_category", "investment_accounts"):
            for k, v in rec[key].items():
                _add(total[key], k, v)
        for key in ("uncategorised", "transfers"):
            for k, v in rec[key].items():
                total[key][k] += v
    return total
