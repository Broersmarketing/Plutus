#!/usr/bin/env python3
"""Derive dated position snapshots for an account from its buy / sell / split transactions.

Usage: python tools/rebuild_positions.py --account REF [--as-of YYYY-MM-DD] [--force] [--dry-run] [--db PATH]

For accounts whose broker gives only a transactions export. One complete snapshot is written for every
date on which a trade was booked (up to --as-of, default today): quantity and average-cost basis per
instrument, in the account currency, fees included. An instrument that was sold completely stays in
later snapshots with quantity 0, so valuation sees it is gone. kind='split' rows carry the ratio in
quantity (2 = two-for-one): quantity is multiplied, total cost stays the same.

Safe to re-run: snapshots written earlier by this tool are replaced. Dates that already have a
snapshot imported from a broker file are left alone and listed. If the history is incomplete (a sale
larger than the holding, a trade without instrument or quantity) nothing is written unless --force.
Output: JSON with the snapshot dates written, the latest snapshot and every problem found.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import import_lots as lots  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

TOOL = "rebuild_positions.py"
BLOCKING = {"sale_exceeds_holding", "trade_without_instrument_or_quantity", "split_ratio_not_positive"}


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--account", required=True, help="id, 'Institution/Name', name or full reference")
    p.add_argument("--as-of", default=db.today(), help="use trades booked up to this date (default: today)")
    p.add_argument("--force", action="store_true", help="write snapshots even when the history has problems")
    p.add_argument("--dry-run", action="store_true", help="report, write nothing")
    args = p.parse_args()
    try:
        as_of = iu.iso_date(args.as_of)
    except ValueError as e:
        db.fail(f"--as-of: {e}")
    conn = db.connect(args.db)
    acc = iu.resolve_account(conn, args.account)

    # A snapshot imported from a broker file is the truth for its date: start from the latest one and
    # replay only the trades booked after it. Without one, start from nothing.
    start = conn.execute(
        "SELECT MAX(p.as_of) AS d FROM positions p LEFT JOIN import_log l ON l.id = p.source_id "
        "WHERE p.account_id = ? AND p.as_of <= ? AND (l.tool IS NULL OR l.tool != ?)",
        (acc["id"], as_of, TOOL)).fetchone()["d"]
    seed = None
    if start:
        seed = {r["instrument_id"]: {"quantity": Decimal(r["quantity"]),
                                     "cost_basis": Decimal(r["cost_basis"]) if r["cost_basis"] is not None else None}
                for r in conn.execute("SELECT instrument_id, quantity, cost_basis FROM positions "
                                      "WHERE account_id = ? AND as_of = ?", (acc["id"], start))}
    rows = [t for t in lots.trades(conn, acc["id"], as_of) if not start or t["booked_date"] > start]
    snaps, problems = lots.average_cost(rows, seed)
    blocking = [x for x in problems if x["problem"] in BLOCKING]
    out: dict = {"account": iu.account_brief(acc), "as_of": as_of, "currency": acc["currency"],
                 "method": "average cost, fees included", "started_from_imported_snapshot": start,
                 "trades_read": len(rows), "problems": problems,
                 "complete": not blocking, "dry_run": args.dry_run}
    names = {r["id"]: r for r in conn.execute("SELECT id, symbol, isin, name FROM instruments")}

    def show(state: dict) -> list[dict]:
        return [{"instrument_id": i, "symbol": names[i]["symbol"], "isin": names[i]["isin"],
                 "name": names[i]["name"], "quantity": v["quantity"],
                 "cost_basis": iu.q2(v["cost_basis"]) if v["cost_basis"] is not None else None}
                for i, v in sorted(state.items())]

    last = max(snaps) if snaps else None
    if last:
        out["latest_snapshot"] = {"as_of": last, "positions": show(snaps[last])}
    elif seed:   # no trade after the imported snapshot: it is still the current state
        out["latest_snapshot"] = {"as_of": start, "positions": show(seed)}
    else:
        out["latest_snapshot"] = None
    if blocking and not args.force:
        out.update(written=False, snapshots_written=0, note=(
            "the transaction history is incomplete, so derived positions would be wrong; nothing was "
            "written. Import the missing history (or an opening position), or pass --force."))
        db.emit(out)
        return

    # Dates with a snapshot that did not come from this tool belong to a broker file: leave them alone.
    imported = {r["as_of"] for r in conn.execute(
        "SELECT DISTINCT p.as_of FROM positions p LEFT JOIN import_log l ON l.id = p.source_id "
        "WHERE p.account_id = ? AND (l.tool IS NULL OR l.tool != ?)", (acc["id"], TOOL))}
    src = db.start_source(conn, "derived", TOOL, f"account {acc['id']} up to {as_of}", account_id=acc["id"])
    removed = conn.execute(
        "DELETE FROM positions WHERE account_id = ? AND as_of <= ? "
        "AND source_id IN (SELECT id FROM import_log WHERE tool = ?)", (acc["id"], as_of, TOOL)).rowcount
    written, dates, skipped = 0, [], []
    for d in sorted(snaps):
        if d in imported:
            skipped.append(d)
            continue
        dates.append(d)
        for iid, v in snaps[d].items():
            cost = v["cost_basis"]
            conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                         "VALUES (?,?,?,?,?,?)", (acc["id"], iid, d, iu.plain(v["quantity"]),
                                                  iu.plain(iu.q2(cost)) if cost is not None else None, src))
            written += 1
    db.finish_source(conn, src, written, status="ok" if not blocking else "partial")
    out.update(written=not args.dry_run, source_id=None if args.dry_run else src, snapshots_written=len(dates),
               snapshot_dates=dates, position_rows_written=written, previous_derived_rows_replaced=removed,
               dates_skipped_imported_snapshot=skipped)
    if not rows:
        out["note"] = "no buy, sell or split transactions for this account up to the date"
    if args.dry_run:
        conn.rollback()
        out["note"] = "dry run: nothing was written"
    else:
        conn.commit()
    db.emit(out)


if __name__ == "__main__":
    main()
