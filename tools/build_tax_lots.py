#!/usr/bin/env python3
"""Rebuild tax lots from buy / sell / split transactions (FIFO) and report realised and open lots.

Usage: python tools/build_tax_lots.py [--account REF] [--as-of YYYY-MM-DD] [--year YYYY] [--dry-run] [--db PATH]

For every account (or one with --account) the buys become lots, each sale consumes the oldest lots
first, and a split multiplies the lot quantities and divides their unit cost (kind='split' carries the
ratio in quantity, 2 = two-for-one). Cost per unit is in the account currency with fees included;
proceeds are the cash received net of fees. The tax_lots table is replaced for the accounts processed,
so running it twice gives the same rows.

Output: JSON with
  realised        one line per sale: proceeds, cost, gain and the lots it consumed (--year filters these)
  realised_totals proceeds, cost and gain per calendar year and currency (complete sales only)
  open_lots       lots with a remaining quantity (the unrealised holdings at cost; no market value here)
  problems        sales that exceed the known lots (missing history: gain is null for those), buys
                  without a knowable cost, trades without instrument or quantity
This is bookkeeping, not a tax return: FIFO is one of several methods and tax rules differ by country.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import import_lots as lots  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

TOOL = "build_tax_lots.py"
UNIT = Decimal("0.00000001")          # precision of the stored cost per unit
ZERO = Decimal("0")


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--account", help="only this account (default: every account with trades)")
    p.add_argument("--as-of", default=db.today(), help="use trades booked up to this date (default: today)")
    p.add_argument("--year", type=int, help="report only sales of this calendar year")
    p.add_argument("--dry-run", action="store_true", help="report, write nothing")
    args = p.parse_args()
    try:
        as_of = iu.iso_date(args.as_of)
    except ValueError as e:
        db.fail(f"--as-of: {e}")
    conn = db.connect(args.db)
    if args.account:
        accounts = [iu.resolve_account(conn, args.account)]
    else:
        accounts = conn.execute(
            "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
            "WHERE a.id IN (SELECT DISTINCT account_id FROM transactions WHERE kind IN ('buy','sell','split')) "
            "OR a.id IN (SELECT DISTINCT account_id FROM tax_lots) ORDER BY a.id").fetchall()

    src = db.start_source(conn, "derived", TOOL, f"FIFO up to {as_of}",
                          account_id=accounts[0]["id"] if args.account else None)
    realised, open_lots, problems, written = [], [], [], 0
    totals: dict[tuple[str, str], dict] = {}
    for acc in accounts:
        who = {"account_id": acc["id"], "account": f"{acc['institution']}/{acc['name']}",
               "currency": acc["currency"]}
        all_lots, sales, probs = lots.fifo(lots.trades(conn, acc["id"], as_of))
        problems += [{**who, **x} for x in probs]
        conn.execute("DELETE FROM tax_lots WHERE account_id = ?", (acc["id"],))
        for lot in all_lots:
            cpu = lot["cost_per_unit"].quantize(UNIT)
            conn.execute(
                "INSERT INTO tax_lots(account_id, instrument_id, acquired_date, quantity, remaining_quantity, "
                "cost_per_unit, source_id) VALUES (?,?,?,?,?,?,?)",
                (acc["id"], lot["instrument_id"], lot["acquired_date"], iu.plain(lot["quantity"]),
                 iu.plain(lot["remaining"]), iu.plain(cpu), src))
            written += 1
            if lot["remaining"] > ZERO:
                open_lots.append({**who, "instrument_id": lot["instrument_id"], "symbol": lot["symbol"],
                                  "isin": lot["isin"], "acquired_date": lot["acquired_date"],
                                  "quantity": lot["quantity"], "remaining_quantity": lot["remaining"],
                                  "cost_per_unit": cpu, "cost_known": lot["cost_known"],
                                  "remaining_cost": iu.q2(lot["remaining"] * lot["cost_per_unit"])
                                  if lot["cost_known"] else None})
        for s in sales:
            if args.year and int(s["date"][:4]) != args.year:
                continue
            line = {**who, "transaction_id": s["transaction_id"], "date": s["date"],
                    "instrument_id": s["instrument_id"], "symbol": s["symbol"], "isin": s["isin"],
                    "quantity": s["quantity"], "proceeds": iu.q2(s["proceeds"]),
                    "cost": iu.q2(s["cost"]) if s["cost"] is not None else None,
                    "gain": iu.q2(s["gain"]) if s["gain"] is not None else None,
                    "cost_known": s["cost_known"], "uncovered_quantity": s["uncovered_quantity"],
                    "matched_lots": [{**m, "cost_per_unit": m["cost_per_unit"].quantize(UNIT),
                                      "cost": iu.q2(m["cost"])} for m in s["matched_lots"]]}
            realised.append(line)
            t = totals.setdefault((s["date"][:4], acc["currency"]), {
                "year": s["date"][:4], "currency": acc["currency"], "sales": 0, "proceeds": ZERO, "cost": ZERO,
                "gain": ZERO, "sales_without_known_cost": 0})
            t["sales"] += 1
            if line["gain"] is None:
                t["sales_without_known_cost"] += 1
            else:
                t["proceeds"] += line["proceeds"]
                t["cost"] += line["cost"]
                t["gain"] += line["gain"]
    db.finish_source(conn, src, written)
    incomplete = [x for x in problems if x["problem"] in ("sale_exceeds_known_lots", "buy_without_cost",
                                                          "trade_without_instrument_or_quantity",
                                                          "split_ratio_not_positive")]
    out = {"as_of": as_of, "method": "FIFO, fees included in cost, proceeds net of fees",
           "accounts": [a["id"] for a in accounts], "lots_written": written, "open_lots": open_lots,
           "realised": realised, "realised_totals": [totals[k] for k in sorted(totals)],
           "problems": problems, "complete": not incomplete, "dry_run": args.dry_run,
           "source_id": None if args.dry_run else src}
    if args.year:
        out["year"] = args.year
    if incomplete:
        out["note"] = ("history is incomplete: totals leave out the sales whose cost is unknown "
                       "(gain null). Import the missing purchases and run again.")
    if args.dry_run:
        conn.rollback()
    else:
        conn.commit()
    db.emit(out)


if __name__ == "__main__":
    main()
