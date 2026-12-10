"""Helpers shared by the reference-data tools (instruments, prices, FX, fund holdings, manual assets).

Nothing here values holdings: that stays in valuation.py. This module only parses user input and
tabular files strictly (it never guesses a number) and resolves "which instrument did you mean".
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import db, valuation

ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
CCY_RE = re.compile(r"^[A-Z]{3}$")


# ---------- CLI ----------

def add_db_arg(parser: argparse.ArgumentParser) -> None:
    """Let --db be given after a subcommand as well as before it."""
    parser.add_argument("--db", default=argparse.SUPPRESS,
                        help="path to the ledger (default: data/ledger.db or $PLUTUS_DB)")


def parse_date(text: str, label: str = "date") -> str:
    """Strict ISO date. Stops the tool with a clear message otherwise."""
    try:
        return date.fromisoformat(str(text).strip()).isoformat()
    except ValueError:
        db.fail(f"{label} must be YYYY-MM-DD, got {text!r}")


def parse_currency(text: str, label: str = "currency") -> str:
    code = str(text).strip().upper()
    if not CCY_RE.match(code):
        db.fail(f"{label} must be a 3-letter ISO code, got {text!r}")
    return code


def to_decimal(text, *, decimal_comma: bool = False) -> Decimal:
    """Parse a number strictly. Raises ValueError rather than guess.

    Default: '.' is the decimal mark and no thousands separators are accepted ("1234.56").
    With decimal_comma=True: ',' is the decimal mark and '.' or spaces are thousands separators.
    A trailing '%' is dropped. Floats coming from a spreadsheet cell go through repr().
    """
    if text is None:
        raise ValueError("empty")
    if isinstance(text, Decimal):
        return text
    if isinstance(text, bool):
        raise ValueError("not a number")
    if isinstance(text, int):
        return Decimal(text)
    if isinstance(text, float):
        d = Decimal(repr(text))
        if not d.is_finite():
            raise ValueError("not a finite number")
        return d
    s = str(text).strip().replace(" ", " ")
    if s.endswith("%"):
        s = s[:-1].strip()
    if not s:
        raise ValueError("empty")
    if decimal_comma:
        s = s.replace(".", "").replace(" ", "").replace(",", ".")
    elif "," in s:
        raise ValueError(f"{text!r} contains a comma; pass --decimal-comma if ',' is the decimal mark")
    if not re.match(r"^[+-]?(\d+(\.\d*)?|\.\d+)$", s):
        raise ValueError(f"{text!r} is not a plain number")
    try:
        return Decimal(s)
    except InvalidOperation as e:  # pragma: no cover - the regex already filters these
        raise ValueError(f"{text!r} is not a number") from e


def cli_decimal(text: str, label: str) -> Decimal:
    try:
        return to_decimal(text)
    except ValueError as e:
        db.fail(f"{label}: {e}")


def dec_str(value: Decimal) -> str:
    """Plain decimal string for storage: no exponent, input precision kept ('1.1000' stays '1.1000')."""
    return format(value, "f")


def days_between(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def add_days(d: str, n: int) -> str:
    return (date.fromisoformat(d) + timedelta(days=n)).isoformat()


def audit(conn: sqlite3.Connection, tool: str, ref: str, rows: int = 1, note: str | None = None) -> int:
    """Log a manual change to a table that has no source_id column, so there is still a trail."""
    sid = db.start_source(conn, "manual", tool, ref, note=note)
    db.finish_source(conn, sid, rows)
    return sid


def file_source(conn: sqlite3.Connection, tool: str, path: Path, note: str | None = None) -> int:
    """Open an import_log row for a file. The sha256 is stored once: import_log.file_hash is UNIQUE,
    so a later import of the same bytes (allowed for reference data, which is upserted) records the
    hash in the note instead."""
    digest = db.file_sha256(path)
    seen = conn.execute("SELECT id FROM import_log WHERE file_hash = ?", (digest,)).fetchone()
    if seen is None:
        return db.start_source(conn, "file", tool, path.name, file_hash=digest, note=note)
    extra = f"same file as import {seen['id']} (sha256 {digest[:12]})"
    return db.start_source(conn, "file", tool, path.name, note=f"{note}; {extra}" if note else extra)


# ---------- instruments ----------

INSTRUMENT_COLS = ("id", "symbol", "isin", "figi", "name", "asset_class", "currency", "exchange",
                   "price_symbol", "quote_factor", "multiplier", "country", "sector")


def instrument_dict(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in INSTRUMENT_COLS}


def find_instruments(conn: sqlite3.Connection, key: str, currency: str | None = None) -> list[sqlite3.Row]:
    """Exact, case-insensitive match on symbol, ISIN or price_symbol; a bare number also matches the id."""
    key = str(key).strip()
    rows = conn.execute(
        "SELECT * FROM instruments WHERE upper(symbol) = upper(?) OR upper(isin) = upper(?) "
        "OR upper(price_symbol) = upper(?) ORDER BY id", (key, key, key)).fetchall()
    if not rows and key.isdigit():
        rows = conn.execute("SELECT * FROM instruments WHERE id = ?", (int(key),)).fetchall()
    if currency:
        rows = [r for r in rows if r["currency"] == currency]
    return rows


def resolve_instrument(conn: sqlite3.Connection, key: str, currency: str | None = None) -> sqlite3.Row:
    """Exactly one instrument, or stop: an unknown or ambiguous reference is never guessed."""
    rows = find_instruments(conn, key, currency)
    if not rows:
        db.fail(f"no instrument matches {key!r}" + (f" in {currency}" if currency else "")
                + "; add it with tools/instrument.py add")
    if len(rows) > 1:
        db.fail(f"{key!r} matches {len(rows)} listings; pass --currency or the instrument id",
                candidates=[instrument_dict(r) for r in rows])
    return rows[0]


def held_instrument_ids(conn: sqlite3.Connection, as_of: str) -> set[int]:
    """Instruments with a non-zero position on `as_of`, as valuation sees it."""
    return {ln["instrument_id"] for ln in valuation.holdings(conn, as_of) if ln["type"] == "position"}


# ---------- tabular files (CSV / XLSX) ----------

def _norm(s) -> str:
    return re.sub(r"\s+", " ", "" if s is None else str(s)).strip().lower()


def read_table(path: Path, *, sheet: str | None = None, delimiter: str | None = None) -> list[list]:
    """Rows of a CSV or XLSX file as lists of cells. CSV cells are strings; XLSX cells keep their type."""
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        import warnings
        from openpyxl import load_workbook
        with warnings.catch_warnings():   # issuer files often lack a default style; that changes no cell
            warnings.filterwarnings("ignore", message="Workbook contains no default style")
            wb = load_workbook(path, read_only=True, data_only=True)
        try:
            if sheet is not None and sheet not in wb.sheetnames:
                db.fail(f"sheet {sheet!r} not found", sheets=wb.sheetnames)
            ws = wb[sheet] if sheet is not None else wb[wb.sheetnames[0]]
            return [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    if suffix == ".xls":
        db.fail("old .xls files are not supported; save the file as .xlsx or .csv")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
    if delimiter is None:
        delimiter = sniff_delimiter(text)
    return [row for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def sniff_delimiter(text: str) -> str:
    """The delimiter that yields the widest table in the first 60 lines (',' wins ties)."""
    head = "\n".join(text.splitlines()[:60])
    best, best_cols = ",", 0
    for cand in (",", ";", "\t", "|"):
        cols = max((len(r) for r in csv.reader(io.StringIO(head), delimiter=cand)), default=0)
        if cols > best_cols:
            best, best_cols = cand, cols
    return best


def match_header(rows: list[list], wanted: dict[str, list[str]], required: list[list[str]],
                 scan: int = 80) -> tuple[int | None, dict[str, int], list[str]]:
    """Locate the header row (issuer files start with a preamble) and map logical columns to indexes.

    wanted:   logical name -> accepted header texts, most specific first (compared case-insensitively).
    required: groups of logical names; each group needs at least one member present.
    Returns (row index of the header, {logical name: column index}, []), or (None, {}, the first non-empty
    rows) when no row qualifies.
    """
    seen_headers: list[str] = []
    for i, row in enumerate(rows[:scan]):
        cells = [_norm(c) for c in row]
        if not any(cells):
            continue
        mapping: dict[str, int] = {}
        for logical, names in wanted.items():
            for name in names:
                if _norm(name) in cells:
                    mapping[logical] = cells.index(_norm(name))
                    break
        if all(any(m in mapping for m in group) for group in required):
            return i, mapping, []
        if len(seen_headers) < 3:
            seen_headers.append(" | ".join(c for c in cells if c)[:200])
    return None, {}, seen_headers


def find_header(rows: list[list], wanted: dict[str, list[str]], required: list[list[str]],
                scan: int = 80) -> tuple[int, dict[str, int]]:
    """match_header for a command line tool: stops the tool when no header row is found."""
    head, mapping, seen_headers = match_header(rows, wanted, required, scan)
    if head is None:
        db.fail("could not find the header row; name the columns explicitly",
                needed=[" or ".join(g) for g in required], first_rows=seen_headers)
    return head, mapping


def cell(row: list, idx: int | None):
    """Cell as a stripped string ('' when absent). Numbers from XLSX are returned unchanged."""
    if idx is None or idx >= len(row) or row[idx] is None:
        return ""
    v = row[idx]
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return v
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return str(v).strip()


# Issuer files spell countries out; instruments.country holds ISO codes. Unknown names are kept as given.
COUNTRY_CODES = {
    "united states": "US", "usa": "US", "united states of america": "US", "u.s.": "US",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "netherlands": "NL", "the netherlands": "NL",
    "germany": "DE", "france": "FR", "switzerland": "CH", "japan": "JP", "canada": "CA", "australia": "AU",
    "china": "CN", "taiwan": "TW", "india": "IN", "korea (south)": "KR", "south korea": "KR",
    "korea, republic of": "KR", "korea": "KR", "ireland": "IE", "spain": "ES", "italy": "IT", "sweden": "SE",
    "denmark": "DK", "norway": "NO", "finland": "FI", "belgium": "BE", "austria": "AT", "portugal": "PT",
    "luxembourg": "LU", "hong kong": "HK", "singapore": "SG", "brazil": "BR", "mexico": "MX",
    "south africa": "ZA", "israel": "IL", "new zealand": "NZ", "saudi arabia": "SA",
    "united arab emirates": "AE", "indonesia": "ID", "thailand": "TH", "malaysia": "MY", "poland": "PL",
    "greece": "GR", "turkey": "TR", "chile": "CL", "philippines": "PH", "qatar": "QA", "kuwait": "KW",
    "czech republic": "CZ", "hungary": "HU", "colombia": "CO", "peru": "PE", "egypt": "EG",
}


def country_code(text: str) -> tuple[str | None, bool]:
    """(value to store, whether it is a recognised ISO code). Two-letter input is taken as a code."""
    s = (text or "").strip()
    if not s or s in ("-", "--"):
        return None, True
    if len(s) == 2 and s.isalpha():
        return s.upper(), True
    code = COUNTRY_CODES.get(s.lower())
    return (code, True) if code else (s, False)
