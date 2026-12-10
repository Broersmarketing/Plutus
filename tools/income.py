#!/usr/bin/env python3
"""Investment income: dividends and interest received, per year, per holding and per country.

Usage: python tools/income.py [--as-of YYYY-MM-DD] [--year YYYY] [--account ID_OR_NAME ...] [--db PATH]

What is counted: transactions of kind 'dividend' and 'interest' on accounts you own (bank interest
included; interest charged on a card or loan account is a cost and is left out), and every transaction of
kind 'tax' on investment accounts (shown as tax withheld; a refund lowers it). Amounts
are converted to the base currency at the rate of the booking date. --year limits everything to one
calendar year; without it all years up to --as-of are shown.
Output:
  by_year        dividends, interest, tax withheld and the net, per calendar year (the last year may be partial)
  by_holding     per instrument: dividends, tax linked to that instrument, payments, first and last date
  by_country     dividends by the country stored on the instrument ('unknown' when it is not stored)
  trailing_12_months  dividends per holding over the 12 months to --as-of, and yield_on_cost: those dividends
                 divided by the cost basis of the position held now (only where the cost basis is known)
  payment_pattern  per holding with at least three dividends: the usual gap between payments and the date
                 the next one would fall on if the pattern continues, with the last amount received. This is
                 a pattern in past payments. It is NOT a forecast: a company can cut, skip or move a dividend,
                 and the amount is not adjusted for shares bought or sold since.
Tax on a broker account that carries no instrument cannot be tied to a holding and is shown per year only.
This tool reports what was received and withheld. It does not calculate tax due.
"""
from __future__ import annotations

import statistics
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402

RATE_Q = Decimal("0.0001")
MIN_PATTERN = 3


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today(), help="count transactions up to this date (default: today)")
    p.add_argument("--year", type=int, help="only this calendar year")
    p.add_argument("--account", action="append", help="account id or name; repeat for several")
    args = p.parse_args()
    as_of = core.parse_date(args.as_of, "--as-of")
    conn = db.connect(args.db)
    base = db.base_currency(conn)
    only = None
    if args.account:
        only = set()
        for ref in args.account:
            hit = pc.resolve_account(conn, ref)
            if isinstance(hit, str):
                db.fail(hit)
            only.add(hit["id"])

    rows = conn.execute(
        "SELECT t.*, a.kind AS account_kind, a.is_liability, n.symbol, n.name AS instrument, n.country, n.isin "
        "FROM transactions t JOIN accounts a ON a.id = t.account_id "
        "LEFT JOIN instruments n ON n.id = t.instrument_id "
        "WHERE t.kind IN ('dividend','interest','tax') AND t.booked_date <= ? ORDER BY t.booked_date, t.id",
        (as_of,)).fetchall()
    years: dict[str, dict] = {}
    holdings: dict[int, dict] = {}
    countries: dict[str, Decimal] = {}
    unconverted, first, last = [], None, None
    year_ago = (date.fromisoformat(as_of) - timedelta(days=365)).isoformat()
    for t in rows:
        if only is not None and t["account_id"] not in only:
            continue
        if args.year and int(t["booked_date"][:4]) != args.year:
            continue
        if t["kind"] == "tax" and t["account_kind"] not in core.INVESTMENT_ACCOUNT_KINDS:
            continue
        if t["is_liability"]:
            continue                      # interest on a debt is what you pay, not what you receive
        conv = valuation.convert(conn, D(t["amount"]), t["currency"], base, t["booked_date"])
        if conv is None:
            unconverted.append({"transaction_id": t["id"], "booked_date": t["booked_date"],
                                "currency": t["currency"], "kind": t["kind"]})
            continue
        amt = conv[0]
        first, last = first or t["booked_date"], t["booked_date"]
        y = years.setdefault(t["booked_date"][:4], {"dividends": ZERO, "interest": ZERO, "tax_withheld": ZERO,
                                                    "payments": 0})
        if t["kind"] == "tax":
            y["tax_withheld"] += -amt
        else:
            y["dividends" if t["kind"] == "dividend" else "interest"] += amt
            y["payments"] += 1
        if t["instrument_id"] is None or t["kind"] == "interest":
            continue
        h = holdings.setdefault(t["instrument_id"], {
            "label": t["symbol"] or t["instrument"], "instrument": t["instrument"], "isin": t["isin"],
            "country": t["country"] or pc.UNKNOWN, "dividends": ZERO, "tax_withheld": ZERO, "trailing": ZERO,
            "dates": [], "per_date": {}})
        if t["kind"] == "tax":
            h["tax_withheld"] += -amt
            continue
        h["dividends"] += amt
        h["dates"].append(t["booked_date"])
        h["per_date"][t["booked_date"]] = h["per_date"].get(t["booked_date"], ZERO) + amt
        if t["booked_date"] > year_ago:
            h["trailing"] += amt
        countries[h["country"]] = countries.get(h["country"], ZERO) + amt

    # cost basis of what is held now, added up over accounts, for yield on cost
    cost: dict[int, Decimal | None] = {}
    held = set()
    for ln in valuation.holdings(conn, as_of):
        if ln["type"] != "position" or (only is not None and ln["account_id"] not in only):
            continue
        i = ln["instrument_id"]
        held.add(i)
        c = ln.get("cost_basis_base")
        cost[i] = None if (c is None or (i in cost and cost[i] is None)) else cost.get(i, ZERO) + c

    by_holding, trailing, pattern = [], [], []
    for i, h in holdings.items():
        dates = sorted(set(h["dates"]))
        if h["dividends"] or h["tax_withheld"]:
            by_holding.append({"label": h["label"], "instrument": h["instrument"], "country": h["country"],
                               "dividends": q2(h["dividends"]), "tax_withheld": q2(h["tax_withheld"]),
                               "net": q2(h["dividends"] - h["tax_withheld"]), "payments": len(h["dates"]),
                               "first_date": dates[0] if dates else None, "last_date": dates[-1] if dates else None,
                               "held_now": i in held})
        if h["trailing"] and not args.year:
            c = cost.get(i)
            trailing.append({"label": h["label"], "dividends_12_months": q2(h["trailing"]), "held_now": i in held,
                             "cost_basis": c if c is not None else "unknown",
                             "yield_on_cost": (h["trailing"] / c).quantize(RATE_Q) if c and c > ZERO else "unknown"})
        if i in held and len(dates) >= MIN_PATTERN and not args.year:
            gaps = [(date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in zip(dates, dates[1:])]
            gap = int(statistics.median(gaps))
            nxt = (date.fromisoformat(dates[-1]) + timedelta(days=gap)).isoformat()
            pattern.append({"label": h["label"], "payments_seen": len(dates), "usual_gap_days": gap,
                            "last_date": dates[-1], "last_amount": q2(h["per_date"][dates[-1]]),
                            "next_if_pattern_continues": nxt, "overdue": nxt < as_of})
    by_holding.sort(key=lambda r: (-r["dividends"], r["label"]))
    trailing.sort(key=lambda r: (-r["dividends_12_months"], r["label"]))
    pattern.sort(key=lambda r: (r["next_if_pattern_continues"], r["label"]))

    by_year = []
    for y in sorted(years):
        v = years[y]
        gross = v["dividends"] + v["interest"]
        by_year.append({"year": y, "dividends": q2(v["dividends"]), "interest": q2(v["interest"]),
                        "gross": q2(gross), "tax_withheld": q2(v["tax_withheld"]),
                        "net": q2(gross - v["tax_withheld"]), "payments": v["payments"],
                        "partial": y == as_of[:4] and as_of < f"{y}-12-31"})
    total_div = sum((v["dividends"] for v in years.values()), ZERO)
    total_int = sum((v["interest"] for v in years.values()), ZERO)
    total_tax = sum((v["tax_withheld"] for v in years.values()), ZERO)
    notes = ["Amounts are what the accounts received, converted at the rate of each booking date.",
             "tax_withheld is tax booked on investment accounts; this tool does not calculate tax due."]
    if unconverted:
        notes.append(f"{len(unconverted)} transaction(s) have no FX rate and are left out.")
    db.emit({
        "as_of": as_of, "year": args.year, "base_currency": base, "first_date": first, "last_date": last,
        "totals": {"dividends": q2(total_div), "interest": q2(total_int), "gross": q2(total_div + total_int),
                   "tax_withheld": q2(total_tax), "net": q2(total_div + total_int - total_tax)},
        "by_year": by_year, "by_holding": by_holding,
        "by_country": [{"country": k, "dividends": q2(v)} for k, v in sorted(countries.items(),
                                                                              key=lambda kv: (-kv[1], kv[0]))],
        "trailing_12_months": {"from": year_ago, "to": as_of, "holdings": trailing,
                               "total": None if args.year else
                               q2(sum((h["trailing"] for h in holdings.values()), ZERO))},
        "payment_pattern": {"holdings": pattern,
                            "label": "pattern in past payment dates, not a forecast; amounts are the last "
                                     "payment received, not adjusted for shares bought or sold since"},
        "unconverted": unconverted, "complete": not unconverted, "notes": notes,
    })


if __name__ == "__main__":
    main()
