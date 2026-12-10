#!/usr/bin/env python3
"""Create the ledger database (or upgrade it with any missing tables). Safe to run repeatedly.

Usage: python tools/db_init.py [--db PATH] [--base-currency EUR]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--base-currency", help="reporting currency, stored in settings (default EUR)")
    args = p.parse_args()
    path = db.db_path(args.db)
    existed = path.exists()
    conn = db.connect(args.db, must_exist=False)
    db.init_schema(conn)
    if args.base_currency:
        conn.execute("INSERT INTO settings(key, value) VALUES ('base_currency', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (args.base_currency.upper(),))
        conn.commit()
    try:
        os.chmod(path, 0o600)  # the ledger is private: owner read/write only
    except OSError:
        pass
    tables = [r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    db.emit({"db": str(path), "created": not existed, "base_currency": db.base_currency(conn),
             "tables": tables})


if __name__ == "__main__":
    main()
