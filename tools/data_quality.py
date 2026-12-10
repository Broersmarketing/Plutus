#!/usr/bin/env python3
"""Data quality report: how fresh and how complete the ledger is on a date, and how to fix each gap.

Usage: python tools/data_quality.py [--as-of YYYY-MM-DD] [--min-severity low|medium|high] [--db PATH]

Checks (severity in brackets):
  account_no_data [high]            open account with no balance and no positions: not in net worth
  account_stale [medium/high]       newest balance/position snapshot older than the account's stale_after_days
                                    (high when more than three times older)
  balance_behind_transactions [medium]  transactions exist after the last balance of a cash account
  price_missing [high]              held position without any price
  price_stale [medium/high]         last price older than 7 days (high: older than 30)
  fx_missing [high]                 no ECB rate for a currency that is held
  fx_stale [medium]                 latest rate for a held currency older than 7 days
  cost_basis_missing [low]          position without cost basis (no gain/loss can be shown)
  lookthrough_missing [medium]      held ETF/fund without constituents
  lookthrough_stale [low]           constituents older than 45 days
  transaction_gap [medium]          calendar month without any transaction on an open current account
  valuation_missing [high]          manual asset or liability without a value
  valuation_stale [medium]          latest REAL manual value older than a year (an index estimate does not count)
  valuation_index_estimate [low]    the current value is an estimate from a price index, not a valuation
  uncategorised [low/medium]        spending/income transactions without a category (medium above 20%)
Output: JSON with per-account freshness, the issue list (worst first; each has severity, what, the date of
the data behind it and a plain "how_to_fix"), counts per severity and an overall status
(ok / attention / problems). Only data dated on or before --as-of is considered.
issue_summary gives the same issues per kind, without a single name: how many, the worst severity among them
and the oldest date of the data behind them. It is what a notice above an answer is built from, at any scope.
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

PRICE_STALE_DAYS = 7        # same threshold valuation.holdings uses
PRICE_VERY_STALE_DAYS = 30
FX_STALE_DAYS = 7
LOOKTHROUGH_STALE_DAYS = 45
VALUATION_STALE_DAYS = 365  # same threshold valuation.holdings uses
INDEX_ESTIMATE = "index_adjusted"   # tools/house_index.py: an estimate, never a valuation
UNCATEGORISED_SHARE = Decimal("0.20")
CATEGORISABLE_KINDS = ("cash", "other")
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
CASH_KINDS = ("checking", "savings", "credit_card")


def issue(code: str, severity: str, subject: str, detail: str, how_to_fix: str,
          data_date: str | None = None, **extra) -> dict:
    return {"code": code, "severity": severity, "subject": subject, "detail": detail,
            "data_date": data_date, "how_to_fix": how_to_fix, **extra}


def summarise(issues: list[dict]) -> list[dict]:
    """The issues per code, worst first: count, worst severity, oldest data date. No subject, so no names."""
    by: dict[str, dict] = {}
    for i in issues:
        row = by.setdefault(i["code"], {"code": i["code"], "severity": i["severity"], "count": 0,
                                        "oldest_data_date": None})
        row["count"] += 1
        if SEVERITY_ORDER[i["severity"]] < SEVERITY_ORDER[row["severity"]]:
            row["severity"] = i["severity"]
        if i.get("data_date") and (row["oldest_data_date"] is None or i["data_date"] < row["oldest_data_date"]):
            row["oldest_data_date"] = i["data_date"]
    return sorted(by.values(), key=lambda r: (SEVERITY_ORDER[r["severity"]], r["code"]))


def account_freshness(conn, as_of: str) -> tuple[list[dict], list[dict]]:
    out, issues = [], []
    rows = conn.execute(
        "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
        "WHERE a.closed_at IS NULL OR a.closed_at > ? ORDER BY i.name, a.name", (as_of,)).fetchall()
    for a in rows:
        one = lambda sql: conn.execute(sql, (a["id"], as_of)).fetchone()["d"]  # noqa: E731
        bal = one("SELECT MAX(as_of) AS d FROM balances WHERE account_id = ? AND as_of <= ?")
        pos = one("SELECT MAX(as_of) AS d FROM positions WHERE account_id = ? AND as_of <= ?")
        txn = one("SELECT MAX(booked_date) AS d FROM transactions WHERE account_id = ? AND booked_date <= ?")
        state = max([d for d in (bal, pos) if d], default=None)
        days = ru.days_between(state, as_of) if state else None
        name = f"{a['institution']} / {a['name']}"
        stale = days is not None and days > a["stale_after_days"]
        out.append({"account_id": a["id"], "account": name, "kind": a["kind"], "sync_method": a["sync_method"],
                    "account_ref": db.mask_ref(a["ext_ref"]), "last_balance_date": bal,
                    "last_position_date": pos, "last_transaction_date": txn, "days_old": days,
                    "stale_after_days": a["stale_after_days"], "stale": stale})
        refresh = {"file": "download a new export from the institution and import it",
                   "api": "run the sync for this account; if it fails, renew the connection consent",
                   "manual": "enter the current balance by hand"}[a["sync_method"]]
        if state is None:
            issues.append(issue("account_no_data", "high", name,
                                "no balance and no positions on or before this date, so the account is "
                                "missing from net worth", f"{refresh}; or close the account if it no longer exists",
                                txn))
        elif stale:
            sev = "high" if days > 3 * a["stale_after_days"] else "medium"
            issues.append(issue("account_stale", sev, name,
                                f"last updated {state}, {days} days before {as_of} "
                                f"(limit {a['stale_after_days']} days)", refresh, state, days_old=days))
        if a["kind"] in CASH_KINDS and bal and txn and txn > bal:
            issues.append(issue("balance_behind_transactions", "medium", name,
                                f"transactions run to {txn} but the last balance is from {bal}",
                                "import the statement that contains the closing balance, so the balance "
                                "and the transactions cover the same period", bal))
    return out, issues


def holding_issues(conn, lines: list[dict], as_of: str) -> list[dict]:
    issues = []
    seen_price, seen_fx = set(), set()
    for ln in lines:
        where = f"{ln['institution']} / {ln['account']}"
        for m in ln["missing"]:
            if m.startswith("fx rate ") and m not in seen_fx:
                seen_fx.add(m)
                ccy = m.split()[-1]
                issues.append(issue("fx_missing", "high", ccy,
                                    f"no ECB rate for {ccy} on or before {as_of}; everything in {ccy} is "
                                    "left out of net worth", "run tools/fetch_fx.py (add --full when the "
                                    "date is more than 90 days back)"))
        if ln["type"] != "position":
            continue
        label = ln["label"]
        if "price" in ln["missing"]:
            if ln["instrument_id"] not in seen_price:
                seen_price.add(ln["instrument_id"])
                issues.append(issue("price_missing", "high", label,
                                    f"no price on or before {as_of}; the position in {where} is left out "
                                    "of net worth", "run tools/fetch_prices.py, or enter one with "
                                    "tools/fetch_prices.py set --instrument ... --date ... --close ...",
                                    instrument_id=ln["instrument_id"]))
        elif ln["instrument_id"] not in seen_price:
            age = ru.days_between(ln["price_date"], as_of)
            if age > PRICE_STALE_DAYS:
                seen_price.add(ln["instrument_id"])
                sev = "high" if age > PRICE_VERY_STALE_DAYS else "medium"
                issues.append(issue("price_stale", sev, label, f"last price is from {ln['price_date']}, "
                                    f"{age} days before {as_of}", "run tools/fetch_prices.py; if the "
                                    "source no longer covers it, set the price by hand", ln["price_date"],
                                    instrument_id=ln["instrument_id"], days_old=age))
        if "cost basis" in ln["missing"]:
            issues.append(issue("cost_basis_missing", "low", f"{label} in {where}",
                                "no cost basis, so gain/loss and tax estimates leave this position out",
                                "import the broker's transaction history (buys), or a positions export "
                                "that includes cost", ln["data_date"], instrument_id=ln["instrument_id"]))
    currencies = {ln["currency"] for ln in lines} | {db.base_currency(conn)}
    for ccy in sorted(currencies - {"EUR"}):
        fx = valuation.fx_rate(conn, ccy, as_of)
        if fx and ru.days_between(fx[1], as_of) > FX_STALE_DAYS:
            issues.append(issue("fx_stale", "medium", ccy, f"latest {ccy} rate is from {fx[1]}, "
                                f"{ru.days_between(fx[1], as_of)} days before {as_of}",
                                "run tools/fetch_fx.py", fx[1]))
    return issues


def lookthrough_issues(conn, lines: list[dict], as_of: str) -> list[dict]:
    issues = []
    funds = {ln["instrument_id"]: ln for ln in lines
             if ln["type"] == "position" and ln["asset_class"] in ("etf", "fund")}
    for iid, ln in sorted(funds.items()):
        last = conn.execute("SELECT MAX(as_of) AS d FROM fund_holdings WHERE fund_instrument_id = ? AND as_of <= ?",
                            (iid, as_of)).fetchone()["d"]
        fix = ("run tools/fetch_fund_holdings.py (State Street and Vanguard funds); for another issuer, download "
               "the holdings file from its site and run tools/import_fund_holdings.py --fund ... --file ... --as-of ...")
        if last is None:
            issues.append(issue("lookthrough_missing", "medium", ln["label"],
                                "no constituents stored, so allocation by country and sector treats this "
                                "fund as one block", fix, instrument_id=iid))
        elif ru.days_between(last, as_of) > LOOKTHROUGH_STALE_DAYS:
            issues.append(issue("lookthrough_stale", "low", ln["label"],
                                f"constituents are from {last}, {ru.days_between(last, as_of)} days before "
                                f"{as_of} (limit {LOOKTHROUGH_STALE_DAYS})", fix, last, instrument_id=iid))
    return issues


def complete_months(first: str, as_of: str) -> list[str]:
    """'YYYY-MM' of every month from `first`'s month up to the last month that has fully ended by as_of."""
    end = date.fromisoformat(as_of)
    if (end + timedelta(days=1)).month == end.month:  # as_of is not a month end: its month is still running
        end = end.replace(day=1) - timedelta(days=1)
    out, d = [], date.fromisoformat(first).replace(day=1)
    while d <= end:
        out.append(d.strftime("%Y-%m"))
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def gap_issues(conn, as_of: str) -> list[dict]:
    issues = []
    rows = conn.execute(
        "SELECT a.id, a.name, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
        "WHERE a.kind = 'checking' AND (a.closed_at IS NULL OR a.closed_at > ?)", (as_of,)).fetchall()
    for a in rows:
        months = {r["m"] for r in conn.execute(
            "SELECT DISTINCT substr(booked_date, 1, 7) AS m FROM transactions WHERE account_id = ? "
            "AND booked_date <= ?", (a["id"], as_of))}
        if not months:
            continue
        missing = [m for m in complete_months(min(months) + "-01", as_of) if m not in months]
        if missing:
            issues.append(issue("transaction_gap", "medium", f"{a['institution']} / {a['name']}",
                                f"no transactions in {len(missing)} month(s): {', '.join(missing[:12])}"
                                + (" ..." if len(missing) > 12 else ""),
                                "download the statement for those months and import it; spending and "
                                "savings figures for the period are understated until then",
                                months=missing))
    return issues


def manual_issues(conn, lines: list[dict], as_of: str) -> list[dict]:
    """Missing and old manual values. Age is measured from the latest REAL valuation: an index_adjusted
    estimate (tools/house_index.py) keeps the value current but never counts as a revaluation."""
    issues = []
    for ln in lines:
        if ln["type"] != "manual":
            continue
        fix = ("look up a current value (statement, official valuation or your own estimate) and run "
               "tools/manual_asset.py revalue --asset ... --value ... --method ... --note ...")
        if "valuation" in ln["missing"]:
            issues.append(issue("valuation_missing", "high", ln["label"],
                                "no value on or before this date, so it is left out of net worth", fix))
            continue
        if not ln["data_date"]:
            continue
        real = conn.execute("SELECT as_of, method FROM valuations WHERE manual_asset_id = ? AND as_of <= ? "
                            "AND method != ? ORDER BY as_of DESC LIMIT 1",
                            (ln["manual_asset_id"], as_of, INDEX_ESTIMATE)).fetchone()
        estimate = ln["valuation_method"] == INDEX_ESTIMATE
        if estimate:
            base = (f"the latest real valuation is from {real['as_of']} ({real['method']})" if real
                    else "there is no real valuation")
            issues.append(issue("valuation_index_estimate", "low", ln["label"],
                                f"the current value, dated {ln['data_date']}, is an estimate from a published "
                                f"price index, not a valuation; {base}",
                                "record a real valuation (WOZ letter, appraisal, your own estimate) with "
                                "tools/manual_asset.py revalue when you have one", ln["data_date"],
                                real_valuation_date=real["as_of"] if real else None))
        if real is None:
            issues.append(issue("valuation_stale", "medium", ln["label"],
                                "only estimates from a price index, never a real valuation", fix, ln["data_date"],
                                real_valuation_date=None))
        elif ru.days_between(real["as_of"], as_of) > VALUATION_STALE_DAYS:
            age = ru.days_between(real["as_of"], as_of)
            issues.append(issue("valuation_stale", "medium", ln["label"],
                                f"valued on {real['as_of']} ({real['method']}), {age} days before {as_of}"
                                + (f"; the index estimate of {ln['data_date']} does not count" if estimate else ""),
                                fix, real["as_of"], days_old=age, real_valuation_date=real["as_of"]))
    return issues


def uncategorised(conn, as_of: str) -> tuple[dict, list[dict]]:
    marks = ",".join("?" * len(CATEGORISABLE_KINDS))
    # activity on investment accounts is never spending or income, the same as in categorize.py and cashflow.py
    scope = (f"FROM transactions t JOIN accounts a ON a.id = t.account_id WHERE t.booked_date <= ? "
             f"AND t.kind IN ({marks}) AND a.kind NOT IN ('brokerage','crypto','pension')")
    total = conn.execute(f"SELECT COUNT(*) AS n {scope}", (as_of, *CATEGORISABLE_KINDS)).fetchone()["n"]
    row = conn.execute(
        f"SELECT COUNT(*) AS n, MIN(t.booked_date) AS first, MAX(t.booked_date) AS last {scope} "
        f"AND t.category_id IS NULL", (as_of, *CATEGORISABLE_KINDS)).fetchone()
    by_kind = {r["kind"]: r["n"] for r in conn.execute(
        "SELECT kind, COUNT(*) AS n FROM transactions WHERE booked_date <= ? AND category_id IS NULL "
        "GROUP BY kind ORDER BY kind", (as_of,))}
    share = (Decimal(row["n"]) / Decimal(total)) if total else Decimal("0")
    info = {"count": row["n"], "of": total, "share_pct": str((share * 100).quantize(Decimal("0.1"))),
            "kinds_counted": list(CATEGORISABLE_KINDS), "first_date": row["first"], "last_date": row["last"],
            "all_kinds_without_category": by_kind}
    issues = []
    if row["n"]:
        sev = "medium" if share > UNCATEGORISED_SHARE else "low"
        issues.append(issue("uncategorised", sev, "transactions",
                            f"{row['n']} of {total} spending/income transactions have no category "
                            f"({info['share_pct']}%), dated {row['first']} to {row['last']}",
                            "run the categorisation tool; add a rule for merchants it does not know",
                            row["last"], count=row["n"]))
    return info, issues


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today(), help="date to judge the data against (default: today)")
    p.add_argument("--min-severity", choices=("low", "medium", "high"), default="low",
                   help="hide issues below this severity (counts still include everything)")
    args = p.parse_args()
    conn = db.connect(args.db)
    as_of = ru.parse_date(args.as_of, "--as-of")

    lines = valuation.holdings(conn, as_of)
    accounts, issues = account_freshness(conn, as_of)
    issues += holding_issues(conn, lines, as_of)
    issues += lookthrough_issues(conn, lines, as_of)
    issues += gap_issues(conn, as_of)
    issues += manual_issues(conn, lines, as_of)
    uncat, more = uncategorised(conn, as_of)
    issues += more
    issues.sort(key=lambda i: (SEVERITY_ORDER[i["severity"]], i["code"], i["subject"]))

    counts = {s: sum(1 for i in issues if i["severity"] == s) for s in SEVERITY_ORDER}
    status = "problems" if counts["high"] else ("attention" if counts["medium"] else "ok")
    shown = [i for i in issues if SEVERITY_ORDER[i["severity"]] <= SEVERITY_ORDER[args.min_severity]]
    summary = valuation.summarize(lines, db.base_currency(conn), as_of)
    last_snapshot = conn.execute("SELECT MAX(as_of) AS d FROM snapshots WHERE as_of <= ?", (as_of,)).fetchone()["d"]
    db.emit({
        "as_of": as_of,
        "status": status,
        "issue_counts": counts,
        "issue_summary": summarise(issues),
        "net_worth_complete": summary["complete"],
        "unvalued_items": len(summary["unvalued"]),
        "accounts": accounts,
        "uncategorised": uncat,
        "last_net_worth_snapshot": last_snapshot,
        "thresholds": {"price_stale_days": PRICE_STALE_DAYS, "fx_stale_days": FX_STALE_DAYS,
                       "lookthrough_stale_days": LOOKTHROUGH_STALE_DAYS,
                       "valuation_stale_days": VALUATION_STALE_DAYS},
        "issues": shown,
        "issues_hidden": len(issues) - len(shown),
    })


if __name__ == "__main__":
    main()
