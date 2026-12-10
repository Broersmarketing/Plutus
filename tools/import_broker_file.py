#!/usr/bin/env python3
"""Import a broker CSV export into one account: a transactions export or a portfolio (positions) export.

Usage:
  python tools/import_broker_file.py --account REF --file PATH --type transactions [--profile generic]
        [--profiles-file PATH] [--dry-run] [--db PATH]
  python tools/import_broker_file.py --account REF --file PATH --type positions [--as-of YYYY-MM-DD]
        [--profile generic] [--profiles-file PATH] [--dry-run] [--db PATH]
  python tools/import_broker_file.py --list-profiles [--db PATH]

Profiles live in tools/lib/import_profiles.json. '--profile NAME' uses NAME or NAME_<type>, so the
default 'generic' means 'generic_transactions' or 'generic_positions'. Profiles marked
"verified": false were never checked against a real export.

transactions: rows become buy, sell, dividend, interest, tax, fee, deposit, withdrawal or split
  transactions with instrument, quantity, price, fee and fx_rate. amount is the signed cash effect in
  the account currency, fees included; when the file leaves it empty on a buy or sell it is computed
  from quantity x price / fx_rate and the fee, and counted in amounts_computed.
positions: the file is ONE complete snapshot of the account on a date (--as-of, or the file's date
  column). It replaces any snapshot already stored for that account and date.
Instruments are matched by ISIN + currency (or symbol + currency) and created when missing, with
asset_class 'other' when the file does not say; those are listed in instruments_created for review.
The same file (sha256) is never imported twice; transactions are deduplicated by dedupe_key (broker
reference when present, else a hash with an occurrence counter). --dry-run writes nothing.
Output: JSON with rows_read / rows_inserted / rows_skipped_duplicate, or the snapshot written.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

TOOL = "import_broker_file.py"
ZERO = Decimal("0")
KINDS = {"buy", "sell", "dividend", "interest", "tax", "fee", "deposit", "withdrawal", "split"}
NEGATIVE_KINDS = {"buy", "fee", "tax", "withdrawal"}
ASSET_CLASSES = {"equity", "etf", "fund", "bond", "crypto", "option", "commodity", "other"}


class Instruments:
    """Find instruments by ISIN + currency or symbol + currency; create the missing ones."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.cache: dict[tuple, int] = {}
        self.created: list[dict] = []
        self.updated: list[dict] = []

    def get(self, isin: str | None, symbol: str | None, name: str | None, currency: str,
            asset_class: str | None) -> int:
        key = (isin, symbol, currency)
        if key not in self.cache:
            self.cache[key] = self._find_or_create(isin, symbol, name, currency, asset_class)
        return self.cache[key]

    def currency_for(self, isin: str | None, symbol: str | None, in_file: dict, default: str) -> str:
        """Currency of a row that does not state one: the listing already known for this instrument.

        Looks at the other rows of the file and at the ledger; falls back to the account currency.
        Without this a dividend row with an empty currency would create a second, wrong listing.
        """
        known = set(in_file.get(isin or symbol, ()))
        if isin:
            known |= {r["currency"] for r in self.conn.execute(
                "SELECT currency FROM instruments WHERE isin = ?", (isin,))}
        elif symbol:
            known |= {r["currency"] for r in self.conn.execute(
                "SELECT currency FROM instruments WHERE symbol = ?", (symbol,))}
        if len(known) == 1:
            return known.pop()
        if not known or default in known:
            return default
        raise ValueError(f"{isin or symbol} is listed in several currencies ({', '.join(sorted(known))}) "
                         "and the row does not say which")

    def _find_or_create(self, isin, symbol, name, currency, asset_class) -> int:
        q = self.conn.execute
        if isin:
            row = q("SELECT id FROM instruments WHERE isin = ? AND currency = ?", (isin, currency)).fetchone()
            if row:
                return row["id"]
        by_symbol = None
        if symbol:
            by_symbol = q("SELECT id, isin FROM instruments WHERE symbol = ? AND currency = ?",
                          (symbol, currency)).fetchone()
            if by_symbol and (not isin or by_symbol["isin"] == isin):
                return by_symbol["id"]
            if by_symbol and by_symbol["isin"] is None:
                q("UPDATE instruments SET isin = ? WHERE id = ?", (isin, by_symbol["id"]))
                self.updated.append({"id": by_symbol["id"], "symbol": symbol, "isin_added": isin})
                return by_symbol["id"]
        # A new listing. Reuse what is known about the same ISIN in another currency.
        sibling = q("SELECT name, asset_class, country, sector FROM instruments WHERE isin = ? LIMIT 1",
                    (isin,)).fetchone() if isin else None
        cls = (asset_class or "").strip().lower()
        if cls not in ASSET_CLASSES:
            cls = sibling["asset_class"] if sibling else "other"
        cur = q("INSERT INTO instruments(symbol, isin, name, asset_class, currency, country, sector) "
                "VALUES (?,?,?,?,?,?,?)",
                (None if by_symbol else symbol, isin, name or (sibling["name"] if sibling else None) or symbol
                 or isin, cls, currency, sibling["country"] if sibling else None,
                 sibling["sector"] if sibling else None))
        info = {"id": cur.lastrowid, "isin": isin, "symbol": None if by_symbol else symbol,
                "name": name or symbol or isin, "currency": currency, "asset_class": cls,
                "needs_review": cls == "other"}
        if by_symbol:
            info["note"] = f"symbol {symbol} already belongs to another instrument; stored without symbol"
        self.created.append(info)
        return cur.lastrowid


def _profile(args, kind: str) -> tuple[str, dict]:
    profiles = iu.load_profiles(args.profiles_file)
    for name in (args.profile, f"{args.profile}_{args.type}"):
        if profiles.get(name, {}).get("kind") == kind:
            return name, profiles[name]
    names = sorted(k for k, v in profiles.items() if v.get("kind") == kind)
    raise iu.ImportError_(f"no {kind} profile named {args.profile!r}; available: {', '.join(names)}")


def _num(text: str, prof: dict) -> Decimal | None:
    return iu.parse_decimal(text, prof.get("decimal", "."), prof.get("thousands", "")) if text else None


def currencies_in_file(table: iu.Table, cols: dict) -> dict[str, set[str]]:
    """ISIN (or symbol) -> the currencies the file states for it on any row."""
    found: dict[str, set[str]] = {}
    for _, values in table.rows:
        ccy = iu.Table.value(values, cols.get("currency")).upper()
        ident = iu.norm_ref(iu.Table.value(values, cols.get("isin"))) or \
            iu.norm_ref(iu.Table.value(values, cols.get("symbol")))
        if ccy and ident:
            found.setdefault(ident, set()).add(ccy)
    return found


def parse_transactions(table: iu.Table, prof: dict, acc, instruments: Instruments) -> tuple[list[dict], int]:
    rule = prof.get("kind_rule", {"mode": "column", "map": {k: [k] for k in KINDS}})
    by_column = rule.get("mode", "column") == "column"
    cols = table.columns(prof.get("columns", {}), ("date", "type") if by_column else ("date", "quantity"))
    words = {w.casefold(): kind for kind, ws in rule.get("map", {}).items() for w in ws}
    unknown_kinds = set(rule.get("map", {})) - KINDS
    if unknown_kinds:
        raise iu.ImportError_(f"profile maps to unknown transaction kinds: {sorted(unknown_kinds)}")
    fmt = prof.get("date_format", "%Y-%m-%d")
    in_file = currencies_in_file(table, cols)
    rows, errors, computed = [], [], 0
    for line_no, values in table.rows:
        get = lambda k: iu.Table.value(values, cols.get(k))   # noqa: E731
        try:
            booked = iu.parse_date(get("date"), fmt)
            qty, price, fee, fx = (_num(get(k), prof) for k in ("quantity", "price", "fee", "fx_rate"))
            amount = _num(get("amount"), prof)
            if by_column:
                kind = words.get(get("type").casefold())
                if kind is None:
                    raise ValueError(f"unknown transaction type {get('type')!r}")
            else:
                if qty is None or qty == ZERO:
                    raise ValueError("quantity is empty or zero, so buy or sell cannot be told")
                kind = "buy" if qty > ZERO else "sell"
            isin = iu.norm_ref(get("isin")) or None
            symbol = iu.norm_ref(get("symbol")) or None
            currency = get("currency").upper() or instruments.currency_for(isin, symbol, in_file, acc["currency"])
            if fx is not None:
                if fx <= ZERO:
                    raise ValueError("fx_rate must be positive")
                if prof.get("fx_invert"):
                    fx = Decimal(1) / fx
            fee = abs(fee) if fee is not None else None
            if kind in ("buy", "sell", "split"):
                if not (isin or symbol):
                    raise ValueError(f"a {kind} needs an ISIN or a symbol")
                if qty is None or qty == ZERO:
                    raise ValueError(f"a {kind} needs a quantity")
            if kind == "split":
                if qty < ZERO:
                    raise ValueError("a split ratio must be positive")
                amount = amount or ZERO
            elif kind in ("buy", "sell"):
                qty = abs(qty) if kind == "buy" else -abs(qty)
                if amount is None:
                    if price is None:
                        raise ValueError(f"a {kind} needs an amount or a price")
                    gross = abs(qty) * price
                    if currency != acc["currency"]:
                        if fx is None:
                            raise ValueError(f"priced in {currency} but the account is in {acc['currency']}: "
                                             "an amount or an fx_rate is needed")
                        gross = gross / fx
                    amount = -(gross + (fee or ZERO)) if kind == "buy" else gross - (fee or ZERO)
                    amount = amount.quantize(iu.CENT, rounding=ROUND_HALF_UP)
                    computed += 1
            elif amount is None:
                raise ValueError(f"a {kind} needs an amount")
            if prof.get("amount_sign", "signed") == "by_kind" and kind != "split":
                amount = -abs(amount) if kind in NEGATIVE_KINDS else abs(amount)
            if (kind == "buy" and amount > ZERO) or (kind == "sell" and amount < ZERO):
                raise ValueError(f"a {kind} with amount {amount} has the wrong sign; if the file gives unsigned "
                                 "amounts set \"amount_sign\": \"by_kind\" in the profile")
            ident = symbol or isin or ""
            desc = iu.clean(get("description")) or iu.clean(
                f"{kind.capitalize()} {iu.canon(abs(qty)) if qty is not None and kind != 'split' else ''} "
                f"{ident}" + (f" {iu.canon(qty)}-for-1" if kind == "split" else ""))
            ref = get("reference") or None
            rows.append({
                "account_id": acc["id"], "booked_date": booked, "amount": iu.money(amount),
                "currency": acc["currency"], "kind": kind, "description": desc,
                "ext_id": None if ref is None or iu.norm_ref(ref) in iu.NO_REF else ref,
                "quantity": iu.plain(qty) if kind in ("buy", "sell", "split") else None,
                "price": iu.plain(price) if price is not None else None,
                "fee": iu.money(fee) if fee is not None else None,
                "fx_rate": iu.plain(fx) if fx is not None else None,
                "hash_extra": (kind, ident, iu.canon(qty) if qty is not None else "",
                               iu.canon(price) if price is not None else ""),
                "_instrument": (isin, symbol, iu.clean(get("name")), currency, get("asset_class"))
                if (isin or symbol) else None})
        except ValueError as e:
            errors.append(f"line {line_no}: {e}")
    if errors:
        raise iu.RowErrors(errors)
    return rows, computed


def import_transactions(conn, args, acc, table, prof, src) -> dict:
    instruments = Instruments(conn)
    rows, computed = parse_transactions(table, prof, acc, instruments)
    iu.assign_dedupe_keys(acc["id"], rows)
    inserted = 0
    by_kind: dict[str, int] = {}
    for r in rows:
        ins = r.pop("_instrument")
        r["instrument_id"] = instruments.get(*ins) if ins else None
        r["source_id"] = src
        if iu.insert_transaction(conn, r):
            inserted += 1
            by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
    dates = [r["booked_date"] for r in rows]
    return {"rows_read": len(rows), "rows_inserted": inserted, "rows_skipped_duplicate": len(rows) - inserted,
            "inserted_by_kind": dict(sorted(by_kind.items())), "amounts_computed": computed,
            "date_range": {"from": min(dates), "to": max(dates)} if dates else None,
            "instruments_created": instruments.created, "instruments_updated": instruments.updated,
            "_count": inserted,
            "next": "run tools/rebuild_positions.py (when the broker gives no portfolio export), "
                    "tools/build_tax_lots.py and tools/reconcile.py for this account"}


def import_positions(conn, args, acc, table, prof, src) -> dict:
    cols = table.columns(prof.get("columns", {}), ("quantity",))
    if not (cols.get("isin") or cols.get("symbol")):
        raise iu.ImportError_(f"the file has neither an ISIN nor a symbol column. Header found: {table.header}")
    fmt = prof.get("date_format", "%Y-%m-%d")
    instruments = Instruments(conn)
    in_file = currencies_in_file(table, cols)
    parsed, errors, file_dates = [], [], set()
    for line_no, values in table.rows:
        get = lambda k: iu.Table.value(values, cols.get(k))   # noqa: E731
        try:
            isin, symbol = iu.norm_ref(get("isin")) or None, iu.norm_ref(get("symbol")) or None
            if not (isin or symbol):
                raise ValueError("no ISIN and no symbol (a cash line? record cash with account.py set-balance)")
            qty = _num(get("quantity"), prof)
            if qty is None:
                raise ValueError("quantity is empty")
            if get("date"):
                file_dates.add(iu.parse_date(get("date"), fmt))
            currency = get("currency").upper() or instruments.currency_for(isin, symbol, in_file, acc["currency"])
            parsed.append((isin, symbol, iu.clean(get("name")), currency, get("asset_class"), qty,
                           _num(get("cost_basis"), prof)))
        except ValueError as e:
            errors.append(f"line {line_no}: {e}")
    if errors:
        raise iu.RowErrors(errors)
    if not parsed:
        raise iu.ImportError_("the file contains no positions")
    if len(file_dates) > 1:
        raise iu.ImportError_(f"the file holds more than one snapshot date: {sorted(file_dates)}")
    as_of = args.as_of or (file_dates.pop() if file_dates else None)
    if as_of is None:
        raise iu.ImportError_("the file has no date column: pass --as-of YYYY-MM-DD (the date of the export)")
    if args.as_of and file_dates and file_dates != {args.as_of}:
        raise iu.ImportError_(f"--as-of {args.as_of} differs from the date in the file {sorted(file_dates)}")

    held: dict[int, list] = {}                             # instrument_id -> [quantity, cost or None, has cost]
    for isin, symbol, name, currency, cls, qty, cost in parsed:
        iid = instruments.get(isin, symbol, name, currency, cls)
        cur = held.setdefault(iid, [ZERO, ZERO, True])
        cur[0] += qty
        cur[1] += cost or ZERO
        cur[2] = cur[2] and cost is not None
    previous = conn.execute("SELECT MAX(as_of) AS d FROM positions WHERE account_id = ? AND as_of < ?",
                            (acc["id"], as_of)).fetchone()["d"]
    dropped = []
    if previous:
        for r in conn.execute("SELECT p.instrument_id, p.quantity, n.symbol, n.isin FROM positions p "
                              "JOIN instruments n ON n.id = p.instrument_id WHERE p.account_id = ? AND p.as_of = ?",
                              (acc["id"], previous)):
            if Decimal(r["quantity"]) != ZERO and r["instrument_id"] not in held:
                dropped.append({"instrument_id": r["instrument_id"], "symbol": r["symbol"], "isin": r["isin"],
                                "previous_quantity": Decimal(r["quantity"])})
    replaced = conn.execute("DELETE FROM positions WHERE account_id = ? AND as_of = ?",
                            (acc["id"], as_of)).rowcount
    positions = []
    for iid, (qty, cost, has_cost) in held.items():
        conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                     "VALUES (?,?,?,?,?,?)",
                     (acc["id"], iid, as_of, iu.plain(qty), iu.money(cost) if has_cost else None, src))
        n = conn.execute("SELECT symbol, isin, name FROM instruments WHERE id = ?", (iid,)).fetchone()
        positions.append({"instrument_id": iid, "symbol": n["symbol"], "isin": n["isin"], "name": n["name"],
                          "quantity": qty, "cost_basis": iu.q2(cost) if has_cost else None})
    return {"as_of": as_of, "rows_read": len(parsed), "positions_written": len(positions),
            "positions_replaced": replaced, "positions": positions, "previous_snapshot": previous,
            "no_longer_held_since_previous": dropped, "instruments_created": instruments.created,
            "instruments_updated": instruments.updated, "_count": len(positions)}


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--account", help="account to import into")
    p.add_argument("--file", help="path of the CSV export")
    p.add_argument("--type", choices=["transactions", "positions"], help="what the file contains")
    p.add_argument("--profile", default="generic", help="profile name (default: generic)")
    p.add_argument("--profiles-file", help="alternative profiles JSON (default: tools/lib/import_profiles.json)")
    p.add_argument("--as-of", help="positions only: date of the snapshot when the file has no date column")
    p.add_argument("--dry-run", action="store_true", help="parse and report, write nothing")
    p.add_argument("--list-profiles", action="store_true", help="show the available broker profiles")
    args = p.parse_args()
    try:
        if args.list_profiles:
            db.emit({"profiles": iu.describe_profiles(("broker_transactions", "broker_positions"),
                                                      args.profiles_file)})
            return
        if not (args.account and args.file and args.type):
            db.fail("--account, --file and --type are required")
        if args.as_of:
            try:
                args.as_of = iu.iso_date(args.as_of)
            except ValueError as e:
                db.fail(f"--as-of: {e}")
        conn = db.connect(args.db)
        acc = iu.resolve_account(conn, args.account)
        path = Path(args.file)
        if not path.is_file():
            db.fail(f"file not found: {path}")
        if acc["closed_at"]:
            db.fail(f"account {acc['id']} was closed on {acc['closed_at']}")
        out: dict = {"file": path.name, "type": args.type, "account": iu.account_brief(acc),
                     "dry_run": args.dry_run}
        file_hash = db.file_sha256(path)
        prior = db.already_imported(conn, file_hash)
        if prior:
            db.emit({**out, "already_imported": True, "import_id": prior["id"],
                     "imported_at": prior["started_at"], "imported_into_account_id": prior["account_id"],
                     "rows_read": 0, "rows_inserted": 0, "rows_skipped_duplicate": 0,
                     "note": "this exact file was imported before; nothing was changed"})
            return
        name, prof = _profile(args, f"broker_{args.type}")
        warnings = []
        if not prof.get("verified"):
            warnings.append(f"profile '{name}' is unverified: it was never checked against a real export. "
                            "Check a few rows by hand and run tools/reconcile.py.")
        table = iu.Table(path, prof)
        src = db.start_source(conn, "file", TOOL, path.name, file_hash, acc["id"], note=f"{args.type} / {name}")
        work = import_transactions if args.type == "transactions" else import_positions
        result = work(conn, args, acc, table, prof, src)
        db.finish_source(conn, src, result.pop("_count"))
        if any(i["needs_review"] for i in result["instruments_created"]):
            warnings.append("new instruments were created with asset_class 'other': set the right class, "
                            "country and sector before relying on allocation figures")
        out.update({"profile": name, "already_imported": False, "import_id": None if args.dry_run else src,
                    "currency": acc["currency"], **result, "warnings": warnings})
        if args.dry_run:
            conn.rollback()
            out["note"] = "dry run: nothing was written"
        else:
            conn.commit()
        db.emit(out)
    except iu.ImportError_ as e:
        db.fail(str(e), **({"errors": e.errors} if hasattr(e, "errors") else {}))


if __name__ == "__main__":
    main()
