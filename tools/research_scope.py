#!/usr/bin/env python3
"""What a research session may know about the portfolio: the names of what is held, and nothing else.

Usage: python tools/research_scope.py [--as-of YYYY-MM-DD] [--db PATH]

Output: JSON with one row per instrument held on the date: symbol, ISIN, name, asset class, listing
currency and country. No quantities, no values, no weights, no accounts, no institutions, no cost. The order
is alphabetical, so it does not reveal which holding is the largest.
Research with web access runs in its own session, without the ledger tools and without the send tools.
This list is the only thing that crosses from the ledger into that session, and looking a name up tells
the source that somebody is interested in it, nothing more.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today())
    args = p.parse_args()
    as_of = core.parse_date(args.as_of, "--as-of")
    conn = db.connect(args.db)
    seen: dict[int, dict] = {}
    for ln in valuation.holdings(conn, as_of):
        if ln["type"] == "position":
            seen[ln["instrument_id"]] = {"symbol": ln["symbol"], "isin": ln["isin"], "name": ln["instrument"],
                                         "asset_class": ln["asset_class"], "currency": ln["currency"],
                                         "country": ln["country"]}
    rows = sorted(seen.values(), key=lambda r: ((r["symbol"] or r["name"] or "").upper(), r["isin"] or ""))
    db.emit({"as_of": as_of, "count": len(rows), "holdings": rows,
             "contains": "names and identifiers only: no quantities, values, weights, accounts or institutions",
             "order": "alphabetical, not by size"})


if __name__ == "__main__":
    main()
