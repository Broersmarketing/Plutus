#!/usr/bin/env python3
"""Fees and taxes paid per account and calendar year, as amounts and as a share of average account value.

Usage: python tools/fees.py [--as-of YYYY-MM-DD] [--year YYYY] [--account ID_OR_NAME] [--db PATH]

Fees = the fee column of every transaction (trading costs) plus transactions of kind 'fee'.
Taxes = transactions of kind 'tax' (refunds reduce the amount). Amounts are converted to the base currency
with the rate of the booking date. The average account value of a year is the mean of the account's value
at each month end of that year up to --as-of (default today); the number of month ends used is in the
output. Shares are fractions of 1 (0.0025 = 0.25%). Transactions after --as-of are ignored.
Costs charged inside a fund (its ongoing charges) are not transactions and are not included: see
tools/fund_costs.py.
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402

ZERO = Decimal(0)
RATIO_Q = Decimal("0.000001")
q2 = valuation.q2


def month_ends(year: int, as_of: str) -> list[str]:
    """Month ends of `year` on or before as_of; if there is none yet (January), as_of itself."""
    ends = []
    for m in range(1, 13):
        nxt = date(year + 1, 1, 1) if m == 12 else date(year, m + 1, 1)
        d = (nxt - timedelta(days=1)).isoformat()
        if d <= as_of:
            ends.append(d)
    if not ends and as_of[:4] == f"{year:04d}":
        ends.append(as_of)
    return ends


def ratio(amount: Decimal, average: Decimal | None) -> Decimal | None:
    if average is None or average <= ZERO:
        return None
    return (amount / average).quantize(RATIO_Q)


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today(), help="ignore everything after this date (default: today)")
    p.add_argument("--year", type=int, help="only this calendar year")
    p.add_argument("--account", help="only this account (id or name)")
    args = p.parse_args()
    conn = db.connect(args.db)
    base = db.base_currency(conn)
    only = None
    if args.account:
        only = pc.resolve_account(conn, args.account)
        if isinstance(only, str):
            db.fail(only)

    names = {r["id"]: f"{r['institution']} / {r['name']}" for r in conn.execute(
        "SELECT a.id, a.name, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id")}
    cells: dict[tuple[int, int], dict] = {}
    missing_fx: set[str] = set()
    for t in conn.execute("SELECT * FROM transactions WHERE booked_date <= ? AND (kind IN ('fee','tax') OR "
                          "(fee IS NOT NULL AND fee != '')) ORDER BY booked_date, id", (args.as_of,)):
        year = int(t["booked_date"][:4])
        if (args.year and year != args.year) or (only is not None and t["account_id"] != only["id"]):
            continue
        fee = tax = ZERO
        if t["kind"] == "fee":
            fee = -valuation.D(t["amount"])          # a fee transaction: the amount is the fee
        else:
            if t["fee"] not in (None, ""):
                fee = valuation.D(t["fee"])
            if t["kind"] == "tax":
                tax = -valuation.D(t["amount"])
        cell = cells.setdefault((t["account_id"], year), {"fees": ZERO, "taxes": ZERO, "n": 0, "left_out": 0})
        for key, local in (("fees", fee), ("taxes", tax)):
            if local == ZERO:
                continue
            conv = pc.to_base(conn, local, t["currency"], t["booked_date"])
            if conv is None:
                missing_fx.add(f"{t['currency']} on {t['booked_date']}")
                cell["left_out"] += 1
            else:
                cell[key] += conv
        cell["n"] += 1

    holdings_cache: dict[str, list[dict]] = {}

    def account_value(account_id: int, d: str) -> Decimal | None:
        if d not in holdings_cache:
            holdings_cache[d] = valuation.holdings(conn, d)
        lines = [ln for ln in holdings_cache[d] if ln.get("account_id") == account_id]
        if not lines or any(ln["value_base"] is None for ln in lines):
            return None                               # no data yet on that date, or not fully valued
        return sum((ln["value_base"] for ln in lines), ZERO)

    rows = []
    totals: dict[int, dict] = {}
    for (account_id, year), c in sorted(cells.items(), key=lambda kv: (kv[0][1], names[kv[0][0]])):
        points = month_ends(year, args.as_of)
        values = [(d, account_value(account_id, d)) for d in points]
        good = [(d, v) for d, v in values if v is not None]
        avg = sum((v for _, v in good), ZERO) / len(good) if good else None
        total = c["fees"] + c["taxes"]
        rows.append({
            "account_id": account_id, "account": names[account_id], "year": year,
            "fees": q2(c["fees"]), "taxes": q2(c["taxes"]), "total": q2(total), "transactions": c["n"],
            "amounts_left_out_for_missing_fx": c["left_out"], "complete": c["left_out"] == 0,
            "average_value": q2(avg) if avg is not None else None,
            "average_from": {"month_ends_used": len(good), "first": good[0][0] if good else None,
                             "last": good[-1][0] if good else None,
                             "month_ends_without_value": [d for d, v in values if v is None]},
            "fees_share_of_average_value": ratio(c["fees"], avg),
            "taxes_share_of_average_value": ratio(c["taxes"], avg),
            "total_share_of_average_value": ratio(total, avg),
        })
        t = totals.setdefault(year, {"fees": ZERO, "taxes": ZERO, "avg": ZERO, "avg_known": True})
        t["fees"] += c["fees"]
        t["taxes"] += c["taxes"]
        if avg is None or avg <= ZERO:
            t["avg_known"] = False
        else:
            t["avg"] += avg
    by_year = []
    for year, t in sorted(totals.items()):
        avg = t["avg"] if t["avg_known"] else None
        by_year.append({"year": year, "fees": q2(t["fees"]), "taxes": q2(t["taxes"]),
                        "total": q2(t["fees"] + t["taxes"]),
                        "average_value_of_listed_accounts": q2(avg) if avg is not None else None,
                        "total_share_of_average_value": ratio(t["fees"] + t["taxes"], avg)})

    notes = ["Shares are fractions of 1. The average value is the mean of month-end values in that year up to "
             "the as-of date; a year with few month ends gives a rough average. A share for a year that is "
             "not over covers only the months so far and is not annualised.",
             "Only costs booked as transactions are counted. Ongoing charges inside funds and price spreads "
             "are not in the ledger."]
    if missing_fx:
        notes.append(f"No FX rate for: {sorted(missing_fx)}. Those amounts are left out, so the rows marked "
                     "complete=false understate what was paid.")
    if any(r["total_share_of_average_value"] is None for r in rows):
        notes.append("Where the average value is unknown, zero or negative (a debt), no share is given.")
    db.emit({
        "as_of": args.as_of, "base_currency": base,
        "filter": {"year": args.year, "account": names[only["id"]] if only is not None else None},
        "rows": rows, "by_year": by_year,
        "complete": not missing_fx,
        "notes": notes,
    })


if __name__ == "__main__":
    main()
