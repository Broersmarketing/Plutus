#!/usr/bin/env python3
"""Instruments (securities master): add, update, list and find the things positions and prices point at.

Usage:
  python tools/instrument.py add --name "Demo World ETF" --asset-class etf --currency EUR
         [--symbol WLD] [--isin IE00...] [--figi ...] [--exchange XAMS] [--price-symbol WLD.AS]
         [--quote-factor 1] [--multiplier 1] [--country IE] [--sector Technology]
  python tools/instrument.py update --instrument WLD [--currency EUR] [--set-symbol ...] [--set-isin ...]
         [--name ...] [--asset-class ...] [--set-currency ...] [--exchange ...] [--price-symbol ...]
         [--quote-factor ...] [--multiplier ...] [--country ...] [--sector ...] [--figi ...]
  python tools/instrument.py list [--asset-class etf] [--held] [--as-of YYYY-MM-DD]
  python tools/instrument.py find QUERY

One row is one listing: the same ISIN may exist once per trading currency. `add` is safe to repeat: when
the listing (symbol+currency or isin+currency) already exists it returns that row and lists any fields
that differ instead of changing them (use `update`). quote_factor converts the stored close into currency
units (0.01 for London prices quoted in pence); multiplier is the contract size (100 for equity options).
In `update`, pass an empty string ("") to clear an optional field.
Output: JSON with the instrument row(s).
"""
from __future__ import annotations

import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "instrument.py"
ASSET_CLASSES = ("equity", "etf", "fund", "bond", "crypto", "option", "commodity", "other")
OPTIONAL_TEXT = ("symbol", "isin", "figi", "exchange", "price_symbol", "country", "sector")


def _isin_check_digit_ok(isin: str) -> bool:
    """ISO 6166: letters become 10..35, then the Luhn test over the digit string."""
    digits = "".join(str(int(c, 36)) for c in isin)
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _clean(args_value, field: str, warnings: list[str]):
    """Normalise one field value given on the command line. '' means "clear" (None)."""
    if args_value is None:
        return None
    v = str(args_value).strip()
    if v == "":
        return ""
    if field in ("symbol", "isin", "figi", "exchange", "country"):
        v = v.upper()
    if field == "isin":
        if not ru.ISIN_RE.match(v):
            db.fail(f"ISIN must be 2 letters, 9 letters/digits and a check digit, got {v!r}")
        if not _isin_check_digit_ok(v):
            warnings.append(f"ISIN {v} fails its check digit; verify it against the broker statement")
    if field == "currency":
        v = ru.parse_currency(v)
    if field in ("quote_factor", "multiplier"):
        d = ru.cli_decimal(v, field.replace("_", "-"))
        if d <= Decimal("0"):
            db.fail(f"{field.replace('_', '-')} must be greater than 0")
        v = ru.dec_str(d)
    return v


def _field_args(sp, *, update: bool) -> None:
    sym, isin, ccy = ("--set-symbol", "--set-isin", "--set-currency") if update else ("--symbol", "--isin", "--currency")
    sp.add_argument(sym, dest="symbol", help="ticker as the broker shows it")
    sp.add_argument(isin, dest="isin")
    sp.add_argument(ccy, dest="f_currency", required=not update, help="currency the price is quoted in")
    sp.add_argument("--name", required=not update)
    sp.add_argument("--asset-class", choices=ASSET_CLASSES, required=not update)
    sp.add_argument("--figi")
    sp.add_argument("--exchange", help="MIC of the listing, e.g. XAMS")
    sp.add_argument("--price-symbol", help="symbol at the price source when it differs (e.g. VWCE.XETRA)")
    sp.add_argument("--quote-factor", help="stored close x this = currency units (0.01 for pence)")
    sp.add_argument("--multiplier", help="contract multiplier (100 for most equity options)")
    sp.add_argument("--country", help="ISO country code of the issuer")
    sp.add_argument("--sector")


def _given(args, warnings: list[str]) -> dict:
    raw = {"symbol": args.symbol, "isin": args.isin, "currency": args.f_currency, "name": args.name,
           "asset_class": args.asset_class, "figi": args.figi, "exchange": args.exchange,
           "price_symbol": args.price_symbol, "quote_factor": args.quote_factor,
           "multiplier": args.multiplier, "country": args.country, "sector": args.sector}
    return {k: _clean(v, k, warnings) for k, v in raw.items() if v is not None}


def cmd_add(conn, args) -> dict:
    warnings: list[str] = []
    f = {k: v for k, v in _given(args, warnings).items() if v != ""}
    if not f.get("symbol") and not f.get("isin"):
        db.fail("give at least --symbol or --isin so the instrument can be found again")
    existing = conn.execute(
        "SELECT * FROM instruments WHERE currency = ? AND ((symbol IS NOT NULL AND symbol = ?) "
        "OR (isin IS NOT NULL AND isin = ?)) ORDER BY id",
        (f["currency"], f.get("symbol"), f.get("isin"))).fetchall()
    if len(existing) > 1:
        db.fail("symbol and ISIN point at two different existing instruments in this currency",
                candidates=[ru.instrument_dict(r) for r in existing])
    if existing:
        row = existing[0]
        diffs = {k: {"stored": row[k], "given": v} for k, v in f.items()
                 if (Decimal(row[k]) != Decimal(v) if k in ("quote_factor", "multiplier") else row[k] != v)}
        return {"action": "add", "created": False, "instrument": ru.instrument_dict(row),
                "differences": diffs, "warnings": warnings,
                "note": "already exists; nothing changed" + (" (use update to change the fields listed)" if diffs else "")}
    f.setdefault("quote_factor", "1")
    f.setdefault("multiplier", "1")
    cols = list(f)
    cur = conn.execute(f"INSERT INTO instruments({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                       [f[c] for c in cols])
    sid = ru.audit(conn, TOOL, f"add instrument {f.get('symbol') or f.get('isin')} {f['currency']}")
    conn.commit()
    row = conn.execute("SELECT * FROM instruments WHERE id = ?", (cur.lastrowid,)).fetchone()
    if f["asset_class"] != "crypto" and not f.get("isin"):
        warnings.append("no ISIN: fund look-through and matching across brokers work best with one")
    return {"action": "add", "created": True, "instrument": ru.instrument_dict(row), "source_id": sid,
            "warnings": warnings}


def cmd_update(conn, args) -> dict:
    warnings: list[str] = []
    row = ru.resolve_instrument(conn, args.instrument,
                                ru.parse_currency(args.currency) if args.currency else None)
    f = _given(args, warnings)
    if not f:
        db.fail("nothing to update: pass at least one field")
    for k in ("name", "asset_class", "currency", "quote_factor", "multiplier"):
        if f.get(k) == "":
            db.fail(f"{k.replace('_', '-')} cannot be cleared")
    new = {k: (None if v == "" else v) for k, v in f.items()}
    changed = {k: {"from": row[k], "to": v} for k, v in new.items() if row[k] != v}
    merged = {**ru.instrument_dict(row), **new}
    if not merged["symbol"] and not merged["isin"]:
        db.fail("an instrument needs a symbol or an ISIN")
    if not changed:
        return {"action": "update", "updated": False, "instrument": ru.instrument_dict(row),
                "changed": {}, "warnings": warnings}
    if "currency" in changed or "quote_factor" in changed or "multiplier" in changed:
        n = conn.execute("SELECT COUNT(*) AS n FROM prices WHERE instrument_id = ?", (row["id"],)).fetchone()["n"]
        if n:
            warnings.append(f"{n} stored prices will now be read with the new currency/quote factor/"
                            "multiplier; check the valuation of this instrument")
    try:
        conn.execute(f"UPDATE instruments SET {', '.join(k + ' = ?' for k in changed)} WHERE id = ?",
                     [new[k] for k in changed] + [row["id"]])
    except sqlite3.IntegrityError:
        db.fail("another instrument already has this symbol or ISIN in this currency")
    sid = ru.audit(conn, TOOL, f"update instrument {row['id']}: {', '.join(sorted(changed))}")
    conn.commit()
    row = conn.execute("SELECT * FROM instruments WHERE id = ?", (row["id"],)).fetchone()
    return {"action": "update", "updated": True, "instrument": ru.instrument_dict(row),
            "changed": changed, "source_id": sid, "warnings": warnings}


def _with_last_price(conn, row, as_of: str) -> dict:
    d = ru.instrument_dict(row)
    p = conn.execute("SELECT date, close FROM prices WHERE instrument_id = ? AND date <= ? "
                     "ORDER BY date DESC LIMIT 1", (row["id"], as_of)).fetchone()
    d["last_price"] = p["close"] if p else None
    d["last_price_date"] = p["date"] if p else None
    return d


def cmd_list(conn, args) -> dict:
    as_of = ru.parse_date(args.as_of, "--as-of")
    rows = conn.execute("SELECT * FROM instruments ORDER BY asset_class, COALESCE(symbol, isin), currency").fetchall()
    held = ru.held_instrument_ids(conn, as_of)
    out = []
    for r in rows:
        if args.asset_class and r["asset_class"] != args.asset_class:
            continue
        if args.held and r["id"] not in held:
            continue
        d = _with_last_price(conn, r, as_of)
        d["held"] = r["id"] in held
        out.append(d)
    return {"action": "list", "as_of": as_of, "count": len(out), "instruments": out}


def cmd_find(conn, args) -> dict:
    q = args.query.strip()
    if not q:
        db.fail("empty query")
    exact = ru.find_instruments(conn, q)
    ids = {r["id"] for r in exact}
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    partial = conn.execute(
        "SELECT * FROM instruments WHERE name LIKE ? ESCAPE '\\' OR symbol LIKE ? ESCAPE '\\' "
        "OR isin LIKE ? ESCAPE '\\' ORDER BY id", (like, like, like)).fetchall()
    as_of = db.today()
    matches = [{**_with_last_price(conn, r, as_of), "match": "exact"} for r in exact]
    matches += [{**_with_last_price(conn, r, as_of), "match": "partial"} for r in partial if r["id"] not in ids]
    return {"action": "find", "query": q, "count": len(matches), "matches": matches}


def main() -> None:
    p = db.base_parser(__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("add", help="add a listing (safe to repeat)")
    _field_args(sp, update=False)
    sp = sub.add_parser("update", help="change fields of one instrument")
    sp.add_argument("--instrument", required=True, help="symbol, ISIN, price symbol or id")
    sp.add_argument("--currency", help="pick the listing when the symbol/ISIN exists in several currencies")
    _field_args(sp, update=True)
    sp = sub.add_parser("list", help="all instruments, with the last stored price")
    sp.add_argument("--asset-class", choices=ASSET_CLASSES)
    sp.add_argument("--held", action="store_true", help="only instruments held on --as-of")
    sp.add_argument("--as-of", default=db.today())
    sp = sub.add_parser("find", help="search symbol, ISIN and name")
    sp.add_argument("query")
    for s in sub.choices.values():
        ru.add_db_arg(s)
    args = p.parse_args()
    conn = db.connect(args.db)
    out = {"add": cmd_add, "update": cmd_update, "list": cmd_list, "find": cmd_find}[args.command](conn, args)
    db.emit(out)


if __name__ == "__main__":
    main()
