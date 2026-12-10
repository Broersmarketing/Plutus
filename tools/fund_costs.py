#!/usr/bin/env python3
"""What your funds cost each year: the running cost (TER) that is taken out inside a fund.

Usage:
  python tools/fund_costs.py set --fund WLD --ter 0.20% --source "factsheet 2026-09" [--currency EUR]
                                 [--as-of YYYY-MM-DD] [--confirm]
  python tools/fund_costs.py delete --fund WLD --as-of YYYY-MM-DD [--currency EUR] [--confirm]
  python tools/fund_costs.py list
  python tools/fund_costs.py report [--as-of YYYY-MM-DD] [--years 20 --real-return 0.02,0.04,0.06]
                                    [--compare-ter 0.07%]
  (every subcommand also takes --db PATH)

An ETF's running cost never shows up as a transaction: it comes out of the fund's price, so tools/fees.py cannot
see it. The rate comes from the fund's factsheet and is stored here, with where it came from.
set      shows what would be stored; --confirm stores it. --ter takes '0.20%' or a fraction (0.0020). A rate above
         5% is refused as a typo. A newer date keeps the older rate as history.
report   per fund: value on the date (from the shared valuation), the rate in force and value x rate = the cost of
         a year at today's value. Funds without a rate are named and make complete false: never read as free.
         --compare-ter shows the same year at another rate. --years with --real-return gives, for the funds with
         a rate, what they grow to with and without the cost, for each return the owner assumes: start value only,
         nothing added, in today's money. A model result, not a forecast.
The price of a fund is already net of this cost: it is shown to be seen, not to be subtracted from a return again.
It leaves out what a fund pays inside for trading. Nothing here says which fund to choose.
Output: JSON.
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402
from tools.txn_note import holds_account_number  # noqa: E402

MAX_TER = Decimal("0.05")
RATE_Q = Decimal("0.000001")
OLD_RATE_DAYS = 400                    # a factsheet changes yearly: an older rate is named


def _has_table(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fund_costs'").fetchone() is not None


def parse_ter(text: str, what: str = "--ter") -> Decimal:
    """'0.20%' or 0.0020 -> Decimal('0.0020'). A bare number is a fraction, so '0.2' is 20%: refused below."""
    raw = text.strip()
    try:
        value = Decimal(raw[:-1].strip()) / 100 if raw.endswith("%") else Decimal(raw)
    except InvalidOperation:
        db.fail(f"{what} must be a rate such as 0.20% or 0.0020, got {text!r}")
    if not value.is_finite() or value < ZERO or value > MAX_TER:
        db.fail(f"{what} must be between 0% and 5%, got {text!r}; for 0.2 percent write 0.2%")
    return value


def _fund(conn, key: str, currency: str | None):
    row = ru.resolve_instrument(conn, key, currency)
    if row["asset_class"] not in pc.FUND_CLASSES:
        db.fail(f"{row['symbol'] or row['name']} is a {row['asset_class']}, not a fund or ETF: it has no running cost")
    return row


def cmd_set(conn, args) -> dict:
    fund = _fund(conn, args.fund, args.currency)
    day = core.parse_date(args.as_of, "--as-of")
    ter = format(parse_ter(args.ter).normalize(), "f")      # one form, so '0.20%' and '0.0020' are the same rate
    source = " ".join(args.source.split())
    if not source or len(source) > 200:
        db.fail("--source must say where the rate came from, in at most 200 characters")
    if holds_account_number(source):
        db.fail("--source holds something shaped like an IBAN or account number; leave the number out")
    before = None
    if _has_table(conn):
        before = conn.execute("SELECT as_of, ter, source FROM fund_costs WHERE instrument_id = ? AND as_of = ?",
                              (fund["id"], day)).fetchone()
    after = {"as_of": day, "ter": ter, "source": source}
    out = {"fund": fund["symbol"] or fund["name"], "name": fund["name"], "before": dict(before) if before else None,
           "after": after, "stored": False}
    if before and dict(before) == after:
        out["notes"] = ["This rate is already stored; nothing changed."]
    elif not args.confirm:
        out["notes"] = ["Preview only: nothing was written. Add --confirm after the owner's yes."]
    else:
        db.init_schema(conn)          # creates fund_costs in a ledger made before this tool existed
        conn.execute("INSERT INTO fund_costs(instrument_id, as_of, ter, source, created_at) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(instrument_id, as_of) DO UPDATE SET ter = excluded.ter, source = excluded.source",
                     (fund["id"], day, ter, source, db.now_utc()))
        conn.commit()
        out["stored"] = True
    return out


def cmd_delete(conn, args) -> dict:
    fund = _fund(conn, args.fund, args.currency)
    day = core.parse_date(args.as_of, "--as-of")
    row = conn.execute("SELECT as_of, ter, source FROM fund_costs WHERE instrument_id = ? AND as_of = ?",
                       (fund["id"], day)).fetchone() if _has_table(conn) else None
    if row is None:
        db.fail(f"no rate stored for {args.fund} on {day}")
    out = {"fund": fund["symbol"] or fund["name"], "before": dict(row), "deleted": False}
    if not args.confirm:
        out["notes"] = ["Preview only: nothing was removed. Add --confirm after the owner's yes."]
        return out
    conn.execute("DELETE FROM fund_costs WHERE instrument_id = ? AND as_of = ?", (fund["id"], day))
    conn.commit()
    out["deleted"] = True
    return out


def cmd_list(conn, args) -> dict:
    rows = conn.execute("SELECT i.symbol, i.name, i.isin, c.as_of, c.ter, c.source FROM fund_costs c "
                        "JOIN instruments i ON i.id = c.instrument_id ORDER BY i.name, c.as_of DESC"
                        ).fetchall() if _has_table(conn) else []
    return {"rates": [dict(r) for r in rows], "count": len(rows)}


def _returns(text: str) -> list[Decimal]:
    try:
        values = [Decimal(v) for v in text.split(",") if v.strip()]
    except InvalidOperation:
        db.fail(f"--real-return must be comma-separated fractions such as 0.02,0.04, got {text!r}")
    if not values or any(not v.is_finite() or not Decimal("-0.1") <= v <= Decimal("0.2") for v in values):
        db.fail("--real-return must be fractions between -0.1 and 0.2, such as 0.02,0.04,0.06: the owner's assumption")
    return values


def cmd_report(conn, args) -> dict:
    as_of = core.parse_date(args.as_of, "--as-of")
    if (args.years is None) != (args.real_return is None):
        db.fail("--years and --real-return go together: the return is the owner's assumption")
    if args.years is not None and not 1 <= args.years <= 60:
        db.fail("--years must be between 1 and 60")
    returns = _returns(args.real_return) if args.real_return is not None else []
    compare = parse_ter(args.compare_ter, "--compare-ter") if args.compare_ter else None
    lines = valuation.holdings(conn, as_of)
    exps, _ = pc.exposures(conn, lines, as_of, look_through=False)
    portfolio = pc.total(exps, "portfolio")
    funds: dict[int, dict] = {}
    unvalued = []
    for ln in lines:
        if ln["type"] != "position" or ln["asset_class"] not in pc.FUND_CLASSES:
            continue
        if ln["value_base"] is None:
            unvalued.append({"fund": ln["label"], "missing": ln["missing"]})
            continue
        f = funds.setdefault(ln["instrument_id"], {"fund": ln["label"], "name": ln["instrument"], "isin": ln["isin"],
                                                   "value": ZERO, "accounts": [], "price_date": ln["price_date"],
                                                   "stale": False})
        f["value"] += ln["value_base"]
        f["accounts"].append(pc.account_label(ln))
        f["stale"] = f["stale"] or ln["stale"]
    rows, without, total, known = [], [], ZERO, ZERO
    for iid, f in funds.items():
        rate = conn.execute("SELECT as_of, ter, source FROM fund_costs WHERE instrument_id = ? AND as_of <= ? "
                            "ORDER BY as_of DESC LIMIT 1", (iid, as_of)).fetchone() if _has_table(conn) else None
        f["value"] = q2(f["value"])
        if rate is None:
            without.append({"fund": f["fund"], "name": f["name"], "isin": f["isin"], "value": f["value"]})
            continue
        cost = q2(f["value"] * D(rate["ter"]))
        total += cost
        known += f["value"]
        rows.append({**f, "ter": rate["ter"], "ter_as_of": rate["as_of"], "ter_source": rate["source"],
                     "yearly_cost": cost,
                     "ter_old": (date.fromisoformat(as_of) - date.fromisoformat(rate["as_of"])).days > OLD_RATE_DAYS})
    rows.sort(key=lambda r: (-r["yearly_cost"], r["fund"]))
    without.sort(key=lambda r: (-r["value"], r["fund"]))
    weighted = (total / known).quantize(RATE_Q) if known > ZERO else None
    notes = ["The price of a fund is already net of this cost: do not subtract it from a return again. What a fund "
             "pays inside for trading is not in it."]
    if without:
        notes.insert(0, f"{len(without)} fund(s) have no rate, so the total leaves them out: see funds_without_ter "
                        "(tools/fund_costs.py set, from the factsheet).")
    if unvalued:
        notes.insert(0, f"{len(unvalued)} fund(s) could not be valued and are in no figure: see funds_unvalued.")
    other_unvalued = [ln["label"] for ln in lines if ln["type"] == "position" and ln["value_base"] is None]
    if other_unvalued:
        notes.append("Not every position could be valued, so the cost is not given as a share of the portfolio.")
    if any(r["ter_old"] for r in rows):
        notes.append(f"A rate is more than {OLD_RATE_DAYS} days old: see ter_old. Factsheets change.")
    if any(r["stale"] for r in rows):
        notes.append("A value rests on stale data: see stale.")
    out = {"as_of": as_of, "base_currency": db.base_currency(conn), "funds": rows, "funds_without_ter": without,
           "funds_without_ter_count": len(without), "funds_unvalued": unvalued, "total_yearly_cost": q2(total),
           "known_value": q2(known), "weighted_ter": weighted,
           "positions_unvalued": other_unvalued,
           "cost_share_of_portfolio": ((total / portfolio).quantize(RATE_Q)
                                       if portfolio > ZERO and not other_unvalued else None),
           "complete": not without and not unvalued and not other_unvalued, "notes": notes,
           "definitions": {"yearly_cost": "value on the date x the rate in force on the date",
                           "weighted_ter": "total_yearly_cost / known_value, over the funds with a rate",
                           "cost_share_of_portfolio": "total_yearly_cost as a fraction of all positions"}}
    if compare is not None:
        at_other = q2(known * compare)
        out["compare"] = {"ter": format(compare.normalize(), "f"), "yearly_cost": at_other,
                          "yearly_difference": q2(total - at_other),
                          "about": "the same funds' value at this rate, for one year. Not a recommendation."}
    if returns:
        n, t = args.years, weighted or ZERO
        out["model"] = {"label": "model result, not a forecast", "years": n, "start_value": q2(known),
                        "assumes": "the owner's real return on the start value, nothing added or taken out, the "
                                   "weighted rate unchanged, in today's money",
                        "results": [{"real_return": str(r), "without_cost": q2(known * (1 + r) ** n),
                                     "with_cost": q2(known * ((1 + r) * (1 - t)) ** n),
                                     "cost_over_the_period": q2(known * (1 + r) ** n - known * ((1 + r) * (1 - t)) ** n),
                                     **({"with_compare_ter": q2(known * ((1 + r) * (1 - compare)) ** n)}
                                        if compare is not None else {})} for r in returns]}
    return out


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set", help="store a fund's running cost (preview without --confirm)")
    core.add_common(s)
    s.add_argument("--fund", required=True, help="symbol or ISIN")
    s.add_argument("--currency", help="the listing, when the fund has several")
    s.add_argument("--ter", required=True, help="0.20%% or 0.0020")
    s.add_argument("--source", required=True, help="where the rate came from")
    s.add_argument("--confirm", action="store_true", help="store it (without it: preview only)")
    s = sub.add_parser("delete", help="remove a stored rate (preview without --confirm)")
    core.add_common(s)
    s.add_argument("--fund", required=True)
    s.add_argument("--currency")
    s.add_argument("--confirm", action="store_true", help="remove it (without it: preview only)")
    s = sub.add_parser("list", help="every stored rate")
    core.add_common(s, as_of=False)
    s = sub.add_parser("report", help="what the funds cost a year")
    core.add_common(s)
    s.add_argument("--years", type=int)
    s.add_argument("--real-return", help="comma-separated fractions: the owner's assumption")
    s.add_argument("--compare-ter", help="the same year at another rate")
    args = p.parse_args()
    conn = db.connect(args.db)
    db.emit({"set": cmd_set, "delete": cmd_delete, "list": cmd_list, "report": cmd_report}[args.cmd](conn, args))


if __name__ == "__main__":
    main()
