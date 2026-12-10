#!/usr/bin/env python3
"""Check Lightyear's capital gains statement against the ledger. Reads; writes nothing.

Usage: python tools/check_lightyear_gains.py --file PATH [--year YYYY] [--from YYYY-MM-DD --to YYYY-MM-DD] [--db PATH]

Lightyear's capital gains statement (CSV, one row per sale, amounts in EUR) is the broker's own account of
every sale. The account statement that tools/import_lightyear.py loads is a different export, so this is an
independent check of what the ledger holds:

  1. trades     every sale in the statement is found in the ledger (same day, same ISIN, same quantity to
                the last decimal) and every ledger sale in the statement's period is in the statement
  2. proceeds   Lightyear's proceeds (before the sale fee, in EUR) against the ledger's sale amount plus its
                fee. A USD sale is converted at the ECB rate of the sale day, so it differs a little from
                Lightyear's own rate; implied_rate is the rate Lightyear's figure works out to
  3. cost       Lightyear's cost basis against the ledger's, by the method named in the file name
                (AVERAGE_COST or FIFO). The ledger's cost includes buy fees; a USD purchase is converted at the
                ECB rate of the purchase day
Next to that, each sale shows the ledger's first-in-first-out cost and gain in EUR (proceeds after the
fee, as tools/build_tax_lots.py counts them), so the two methods can be compared. Neither is "the right
one": which method applies to you is a question for a tax adviser.

check per comparison: equal (within 0.01 EUR), close (within 1%: what different exchange rates explain),
differs, or unknown (the ledger cannot work it out: missing history or exchange rate).
The period is read from the file name (Lightyear names it ...-FROM,TO,...); --from/--to override it.
--year keeps only the sales of that calendar year. Output: JSON, amounts in EUR unless a field says local.
"""
from __future__ import annotations

import csv
import re
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.import_lightyear import INSTITUTION, ISIN_SUCCESSORS  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, import_lots, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402
from tools.lib.valuation import ZERO, q2  # noqa: E402

COLUMNS = ["Date", "Ticker", "Name", "ISIN", "Fees (EUR)", "Quantity", "Cost Basis (EUR)", "Proceeds (EUR)",
           "Capital Gains (EUR)"]
CLOSE = Decimal("0.01")          # 1%: what a different exchange rate source explains
CENT = Decimal("0.01")
METHODS = {"AVERAGE_COST": "average", "FIFO": "fifo"}


def dec(text: str, column: str) -> Decimal:
    try:
        return Decimal((text or "").strip())
    except InvalidOperation:
        raise ValueError(f"{column} is not a number: {text!r}")


def parse(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError("not a Lightyear capital gains statement: missing column(s) " + ", ".join(missing))
        rows = []
        for n, raw in enumerate(reader, start=2):
            try:
                when = datetime.strptime(raw["Date"].strip(), "%d/%m/%Y %H:%M:%S")
                isin = raw["ISIN"].strip() or None
                rows.append({"line": n, "date": when.date().isoformat(), "time": when.strftime("%H:%M:%S"),
                             "ticker": raw["Ticker"].strip() or None, "name": raw["Name"].strip() or None,
                             "isin": ISIN_SUCCESSORS.get(isin, isin),
                             "quantity": dec(raw["Quantity"], "Quantity"), "fee": dec(raw["Fees (EUR)"], "Fees"),
                             "cost": dec(raw["Cost Basis (EUR)"], "Cost Basis"),
                             "proceeds": dec(raw["Proceeds (EUR)"], "Proceeds"),
                             "gain": dec(raw["Capital Gains (EUR)"], "Capital Gains")})
            except (ValueError, KeyError) as exc:
                raise ValueError(f"line {n}: {exc}")
    rows.sort(key=lambda r: (r["date"], r["time"], r["line"]))
    return rows


def compare(theirs: Decimal, ours: Decimal | None) -> dict:
    if ours is None:
        return {"lightyear": q2(theirs), "ledger": None, "difference": None, "difference_pct": None, "check": "unknown"}
    diff = theirs - ours
    pct = (diff / ours) if ours != ZERO else None
    if abs(diff) <= CENT:
        check = "equal"
    elif pct is not None and abs(pct) <= CLOSE:
        check = "close"
    else:
        check = "differs"
    return {"lightyear": q2(theirs), "ledger": q2(ours), "difference": q2(diff),
            "difference_pct": None if pct is None else (pct * 100).quantize(Decimal("0.01")), "check": check}


def ledger_sales(conn) -> tuple[list[dict], list[dict]]:
    """Every sale in the Lightyear accounts with its local and EUR figures by both methods, and the problems
    of the replay (missing history)."""
    accounts = conn.execute("SELECT a.id, a.name, a.currency FROM accounts a JOIN institutions i "
                            "ON i.id = a.institution_id WHERE i.name = ? ORDER BY a.id", (INSTITUTION,)).fetchall()
    out, problems = [], []
    for acc in accounts:
        rows = import_lots.trades(conn, acc["id"])
        eur_rows = pc.trades_converted(conn, rows, acc["currency"], "EUR", sells=True)
        avg_local, avg_eur = [], []
        _, probs = import_lots.average_cost(rows, sales=avg_local)
        import_lots.average_cost(eur_rows, sales=avg_eur)
        _, fifo_local, _ = import_lots.fifo(rows)
        _, fifo_eur, _ = import_lots.fifo(eur_rows)
        problems += [{**p, "account": acc["name"]} for p in probs]
        by_id = lambda xs: {x["transaction_id"]: x for x in xs}  # noqa: E731
        al, ae, fl, fe = by_id(avg_local), by_id(avg_eur), by_id(fifo_local), by_id(fifo_eur)
        conv = {t["id"]: t for t in eur_rows}
        for t in rows:
            if t["kind"] != "sell":
                continue
            net = import_lots._dec(t["amount"]) or ZERO
            fee = abs(import_lots._dec(t["fee"]) or ZERO)
            gross = net + fee
            gross_eur = pc._rate_on(conn, gross, acc["currency"], "EUR", t["booked_date"])
            rate = valuation.fx_rate(conn, acc["currency"], t["booked_date"])
            no_rate = conv[t["id"]].get("no_rate", False)
            f = fe[t["id"]]
            out.append({
                "transaction_id": t["id"], "account": acc["name"], "currency": acc["currency"],
                "date": t["booked_date"], "symbol": t["symbol"], "isin": t["isin"],
                "quantity": abs(import_lots._dec(t["quantity"]) or ZERO),
                "proceeds_local": gross, "fee_local": fee, "proceeds_eur": gross_eur,
                "ecb_rate": rate[0] if rate and acc["currency"] != "EUR" else None,
                "average_cost_local": al[t["id"]]["cost"], "average_cost_eur": ae[t["id"]]["cost"],
                "fifo_cost_local": fl[t["id"]]["cost"], "fifo_gain_local": fl[t["id"]]["gain"],
                "fifo_cost_eur": None if no_rate else f["cost"], "fifo_gain_eur": None if no_rate else f["gain"],
            })
    return out, problems


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--file", required=True, help="the capital gains statement CSV exported from Lightyear")
    p.add_argument("--year", type=int, help="only the sales of this calendar year")
    p.add_argument("--from", dest="date_from", help="start of the statement's period (default: from the file name)")
    p.add_argument("--to", dest="date_to", help="end of the statement's period (default: from the file name)")
    args = p.parse_args()
    path = Path(args.file)
    if not path.exists():
        db.fail(f"file not found: {path.name}")
    try:
        rows = parse(path)
    except ValueError as exc:
        db.fail(str(exc))
    m = re.search(r"(\d{4}-\d{2}-\d{2}),(\d{4}-\d{2}-\d{2})", path.name)
    if args.date_from or args.date_to:
        if not (args.date_from and args.date_to):
            db.fail("give both --from and --to")
        period = {"from": core.parse_date(args.date_from, "--from"), "to": core.parse_date(args.date_to, "--to"),
                  "source": "arguments"}
    elif m:
        period = {"from": m.group(1), "to": m.group(2), "source": "file name"}
    else:
        db.fail("the period is not in the file name: give --from and --to (the dates the statement was made for)")
    method = next((v for k, v in METHODS.items() if k in path.name.upper()), None)
    outside = [r["line"] for r in rows if not period["from"] <= r["date"] <= period["to"]]
    if outside:
        db.fail(f"rows outside the period {period['from']} to {period['to']} (lines {outside[:5]}): wrong period?")
    if args.year:
        period = {**period, "from": max(period["from"], f"{args.year}-01-01"),
                  "to": min(period["to"], f"{args.year}-12-31"), "year": args.year}
        rows = [r for r in rows if period["from"] <= r["date"] <= period["to"]]

    conn = db.connect(args.db)
    ledger, replay_problems = ledger_sales(conn)
    ledger = [s for s in ledger if period["from"] <= s["date"] <= period["to"]]
    used: set[int] = set()
    sales, not_in_ledger = [], []
    for r in rows:
        same_day = [s for s in ledger if s["transaction_id"] not in used and s["date"] == r["date"]
                    and (s["isin"] == r["isin"] if r["isin"] else s["symbol"] == r["ticker"])]
        hit = next((s for s in same_day if s["quantity"] == r["quantity"]), None)
        row = {"date": r["date"], "time": r["time"], "ticker": r["ticker"], "isin": r["isin"], "quantity": r["quantity"]}
        if hit is None:
            not_in_ledger.append({**row, "reason": "a sale of this holding on this day is in the ledger with another "
                                                   "quantity: " + ", ".join(str(s["quantity"]) for s in same_day)
                                  if same_day else "no sale of this holding on this day in the ledger"})
            continue
        used.add(hit["transaction_id"])
        ours = hit["average_cost_eur"] if method == "average" else hit["fifo_cost_eur"] if method == "fifo" else None
        sale = {**row, "account": hit["account"], "currency": hit["currency"], "transaction_id": hit["transaction_id"],
                "proceeds": compare(r["proceeds"], hit["proceeds_eur"]),
                "cost": compare(r["cost"], ours) if method else None,
                "lightyear_gain": q2(r["gain"]), "lightyear_fee": q2(r["fee"]),
                "ledger_average_cost": None if hit["average_cost_eur"] is None else q2(hit["average_cost_eur"]),
                "ledger_fifo_cost": None if hit["fifo_cost_eur"] is None else q2(hit["fifo_cost_eur"]),
                "ledger_fifo_gain": None if hit["fifo_gain_eur"] is None else q2(hit["fifo_gain_eur"]),
                "local": None if hit["currency"] == "EUR" else {
                    "currency": hit["currency"], "proceeds": q2(hit["proceeds_local"]), "fee": q2(hit["fee_local"]),
                    "average_cost": None if hit["average_cost_local"] is None else q2(hit["average_cost_local"]),
                    "fifo_cost": None if hit["fifo_cost_local"] is None else q2(hit["fifo_cost_local"]),
                    "fifo_gain": None if hit["fifo_gain_local"] is None else q2(hit["fifo_gain_local"]),
                    "ecb_rate": hit["ecb_rate"],
                    "implied_rate": (hit["proceeds_local"] / r["proceeds"]).quantize(Decimal("0.00001"))
                    if r["proceeds"] != ZERO else None}}
        sales.append(sale)
    not_in_file = [{"date": s["date"], "symbol": s["symbol"], "isin": s["isin"], "quantity": s["quantity"],
                    "account": s["account"], "transaction_id": s["transaction_id"]}
                   for s in ledger if s["transaction_id"] not in used]

    self_check = [{"line": r["line"], "date": r["date"], "ticker": r["ticker"],
                   "proceeds_minus_cost": q2(r["proceeds"] - r["cost"]), "capital_gains": q2(r["gain"])}
                  for r in rows if abs(r["proceeds"] - r["cost"] - r["gain"]) > CENT]
    count = lambda key, check: sum(1 for s in sales if s[key] and s[key]["check"] == check)  # noqa: E731
    checks = {k: {c: count(k, c) for c in ("equal", "close", "differs", "unknown")} for k in ("proceeds", "cost")}
    by_year: dict[str, dict] = {}
    for r in rows:
        y = by_year.setdefault(r["date"][:4], {"sales": 0, "proceeds": ZERO, "cost": ZERO, "gain": ZERO, "fees": ZERO})
        y["sales"] += 1
        for k, v in (("proceeds", r["proceeds"]), ("cost", r["cost"]), ("gain", r["gain"]), ("fees", r["fee"])):
            y[k] += v
    known_fifo = [s["ledger_fifo_gain"] for s in sales if s["ledger_fifo_gain"] is not None]
    matched_avg = [s for s in sales if s["ledger_average_cost"] is not None and s["proceeds"]["ledger"] is not None]
    problems = []
    if not_in_ledger:
        problems.append(f"{len(not_in_ledger)} sale(s) in the statement are not in the ledger: see not_in_ledger")
    if not_in_file:
        problems.append(f"{len(not_in_file)} ledger sale(s) in the period are not in the statement: see not_in_file")
    if replay_problems:
        problems.append("the ledger's Lightyear history is incomplete (a sale larger than what was bought, or a buy "
                        "without a cost): see replay_problems")
    if self_check:
        problems.append("in some rows of the statement proceeds minus cost is not the capital gain: see file_self_check")
    if method is None:
        problems.append("the file name does not say AVERAGE_COST or FIFO, so cost basis was not compared")
    unknown = checks["proceeds"]["unknown"] + checks["cost"]["unknown"]
    if unknown:
        problems.append(f"{unknown} comparison(s) could not be made: a missing exchange rate or missing history")
    db.emit({
        "file": path.name, "method_in_file": {"average": "AVERAGE_COST", "fifo": "FIFO"}.get(method),
        "period": period, "rows_read": len(rows), "currency": "EUR",
        "matched": len(sales), "not_in_ledger": not_in_ledger, "not_in_file": not_in_file, "checks": checks,
        "sales": sales,
        "statement_totals_by_year": {y: {**v, **{k: q2(v[k]) for k in ("proceeds", "cost", "gain", "fees")}}
                                     for y, v in sorted(by_year.items())},
        "matched_totals": {
            "lightyear_gain": q2(sum((s["lightyear_gain"] for s in sales), ZERO)),
            "ledger_average_cost_gain": q2(sum((s["proceeds"]["ledger"] - s["ledger_average_cost"]
                                                 for s in matched_avg), ZERO)) if len(matched_avg) == len(sales) else None,
            "ledger_fifo_gain": q2(sum(known_fifo, ZERO)) if len(known_fifo) == len(sales) else None},
        "file_self_check": self_check,
        "replay_problems": replay_problems[:20],
        "complete": not problems,
        "problems": problems,
        "notes": [
            "Lightyear's proceeds are before the sale fee and its capital gain does not take the fee off; the "
            "fee is listed apart. ledger_average_cost_gain is counted the same way (proceeds before fee minus "
            "average cost), so it compares with lightyear_gain.",
            "ledger_fifo_gain is first-in-first-out with proceeds after the fee, as tools/build_tax_lots.py counts it.",
            "USD amounts are converted at ECB rates of the purchase and sale days; Lightyear uses its own rate, so a "
            "'close' difference on a USD sale is expected.",
            "This lists the broker's figures next to the ledger's. It is not a tax calculation: which method and "
            "which figures count for your return is a question for a tax adviser.",
        ],
    })


if __name__ == "__main__":
    main()
