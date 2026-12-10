#!/usr/bin/env python3
"""Net worth on a date: assets, liabilities, and breakdowns by asset class, account and currency.

Usage: python tools/net_worth.py [--as-of YYYY-MM-DD] [--lines] [--db PATH]
Output: JSON. Every line carries its data date and source_id; unvalued and stale items are listed.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today(), help="valuation date (default: today)")
    p.add_argument("--lines", action="store_true", help="include every holding line")
    args = p.parse_args()
    conn = db.connect(args.db)
    lines = valuation.holdings(conn, args.as_of)
    out = valuation.summarize(lines, db.base_currency(conn), args.as_of)
    if args.lines:
        out["lines"] = lines
    db.emit(out)


if __name__ == "__main__":
    main()
