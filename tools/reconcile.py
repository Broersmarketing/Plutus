#!/usr/bin/env python3
"""Reconcile accounts: stored balances against transactions, and derived holdings against snapshots.

Usage: python tools/reconcile.py [--account REF] [--from YYYY-MM-DD --to YYYY-MM-DD]
                                 [--include-closed] [--details] [--db PATH]

Cash, per account: for every two consecutive stored balances, the earlier balance plus the sum of the
transactions booked after it up to the later date must equal the later balance, to the cent. The
first balance is checked against everything before it when the account has an opening_balance
transaction. --from/--to (with --account) check exactly one pair of balance dates.
Positions, for brokerage, crypto and pension accounts: quantities derived from buy / sell / split
transactions up to the latest IMPORTED position snapshot must equal that snapshot, per instrument.

Read-only. Output: JSON with one block per account, every difference listed, and all_ok.
A difference means missing, duplicated or wrongly read data; nothing is corrected automatically.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import import_lots as lots  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

ZERO = Decimal("0")
POSITION_KINDS = {"brokerage", "crypto", "pension"}


def snapshot_only(conn, acc) -> bool:
    """An account synced by API that has balances or positions but no transaction at all: nothing to check."""
    return acc["sync_method"] == "api" and conn.execute(
        "SELECT 1 FROM transactions WHERE account_id = ? LIMIT 1", (acc["id"],)).fetchone() is None


def position_check(conn, acc) -> dict:
    """Compare quantities derived from trades with the latest snapshot that came from an import."""
    snap = conn.execute(
        "SELECT MAX(p.as_of) AS d FROM positions p LEFT JOIN import_log l ON l.id = p.source_id "
        "WHERE p.account_id = ? AND (l.tool IS NULL OR l.tool != 'rebuild_positions.py')",
        (acc["id"],)).fetchone()["d"]
    rows = lots.trades(conn, acc["id"], snap)
    if snap is not None and snapshot_only(conn, acc):
        return {"status": "snapshot_only_not_checked", "snapshot_date": snap, "trades": 0, "differences": [],
                "notes": ["positions come from a balance snapshot read from the institution and the ledger has "
                          "no transactions for this account, so quantities cannot be checked against trades"]}
    if snap is None:
        return {"status": "no_imported_snapshot", "differences": [], "trades": len(lots.trades(conn, acc["id"])),
                "notes": ["no position snapshot from a broker file to compare with"]}
    states, problems = lots.average_cost(rows)
    derived = {i: v["quantity"] for i, v in (states[max(states)] if states else {}).items()}
    stored = {r["instrument_id"]: Decimal(r["quantity"]) for r in conn.execute(
        "SELECT instrument_id, quantity FROM positions WHERE account_id = ? AND as_of = ?", (acc["id"], snap))}
    names = {r["id"]: r for r in conn.execute("SELECT id, symbol, isin, name FROM instruments")}
    diffs, matched = [], 0
    for iid in sorted(set(derived) | set(stored)):
        d, s = derived.get(iid, ZERO), stored.get(iid, ZERO)
        if d == s:
            matched += 1
            continue
        diffs.append({"instrument_id": iid, "symbol": names[iid]["symbol"], "isin": names[iid]["isin"],
                      "name": names[iid]["name"], "derived_quantity": d, "snapshot_quantity": s,
                      "difference": s - d})
    return {"status": "differences" if diffs else "ok", "snapshot_date": snap, "trades": len(rows),
            "instruments_matched": matched, "differences": diffs, "problems": problems,
            "notes": ["a difference means trades are missing from the ledger (or were imported twice), or a "
                      "corporate action (split, merger, transfer) is not recorded"] if diffs else []}


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--account", help="only this account (default: all open accounts)")
    p.add_argument("--from", dest="date_from", help="earlier balance date (needs --account and --to)")
    p.add_argument("--to", dest="date_to", help="later balance date (needs --account and --from)")
    p.add_argument("--include-closed", action="store_true")
    p.add_argument("--details", action="store_true", help="list every checked segment, not only differences")
    args = p.parse_args()
    for name in ("date_from", "date_to"):
        if getattr(args, name):
            try:
                setattr(args, name, iu.iso_date(getattr(args, name)))
            except ValueError as e:
                db.fail(str(e))
    if (args.date_from or args.date_to) and not (args.account and args.date_from and args.date_to):
        db.fail("--from and --to must be given together, with --account")
    conn = db.connect(args.db)
    if args.account:
        accounts = [iu.resolve_account(conn, args.account)]
    else:
        accounts = [a for a in conn.execute(
            "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
            "ORDER BY a.id") if args.include_closed or not a["closed_at"]]

    reports, n_diff = [], 0
    for acc in accounts:
        cash = iu.cash_reconciliation(conn, acc, args.date_from, args.date_to)
        if cash["status"] == "error":
            db.fail(cash["notes"][0])
        if cash["status"] != "no_balances" and snapshot_only(conn, acc):
            cash.update(status="balance_only_not_checked", segments=[], differences=[],
                        notes=["balances are read from the institution and the ledger has no transactions for "
                               "this account, so they cannot be checked against each other"])
        cash["segments_checked"] = len(cash["segments"])
        if not args.details:
            cash.pop("segments")
        rep = {"account": iu.account_brief(acc), "currency": acc["currency"], "cash": cash}
        ok = cash["status"] != "differences"
        n_diff += len(cash["differences"])
        if acc["kind"] in POSITION_KINDS:
            rep["positions"] = position_check(conn, acc)
            ok = ok and rep["positions"]["status"] != "differences"
            n_diff += len(rep["positions"]["differences"])
        rep["ok"] = ok
        reports.append(rep)
    unchecked = [r["account"]["id"] for r in reports if r["cash"]["status"] == "no_balances"]
    snapshot = [r["account"]["id"] for r in reports if r["cash"]["status"] == "balance_only_not_checked"
                or r.get("positions", {}).get("status") == "snapshot_only_not_checked"]
    db.emit({"accounts": reports, "accounts_checked": len(reports), "differences": n_diff,
             "all_ok": n_diff == 0, "accounts_without_balance": unchecked,
             "accounts_snapshot_only_not_checked": snapshot,
             "note": "all_ok means no difference was found in what could be checked; accounts without a "
                     "stored balance or imported snapshot are not proven correct"})


if __name__ == "__main__":
    main()
