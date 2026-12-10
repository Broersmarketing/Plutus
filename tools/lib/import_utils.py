"""Shared helpers for the account and file-import tools.

Number and date parsing, account lookup, CSV column profiles, dedupe keys, balance upserts and the
cash reconciliation that both the importers and tools/reconcile.py report.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import db

ZERO = Decimal("0")
CENT = Decimal("0.01")
PROFILES_PATH = Path(__file__).with_name("import_profiles.json")
NO_REF = {"", "NONREF", "NOTPROVIDED", "NOT PROVIDED", "NOREF", "N/A", "-"}


class ImportError_(Exception):
    """A problem with the file or profile that must stop the import (nothing is written)."""


class RowErrors(ImportError_):
    """Rows that could not be read; the first 20 messages are reported."""

    def __init__(self, errors: list[str]):
        super().__init__(f"{len(errors)} row(s) could not be read; nothing was imported")
        self.errors = errors[:20]


# ---------- numbers and dates ----------

def parse_decimal(text, decimal_sep: str = ".", thousands: str = "") -> Decimal:
    """Parse '1.234,56', '+12,00', '-3.50', '(4.00)' into a Decimal. Raises ValueError when unreadable."""
    if text is None:
        raise ValueError("empty number")
    s = str(text).strip().replace(" ", "").replace(" ", "")
    if not s:
        raise ValueError("empty number")
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    if s.endswith("-"):                       # trailing minus, used by some exports
        negative, s = not negative, s[:-1]
    if thousands and thousands in s:
        whole = s.lstrip("+-").split(decimal_sep)[0] if decimal_sep != thousands else s.lstrip("+-")
        groups = whole.split(thousands)
        if not (1 <= len(groups[0]) <= 3 and groups[0].isdigit() and all(len(g) == 3 and g.isdigit() for g in groups[1:])):
            raise ValueError(f"{text!r}: {thousands!r} is not used as a thousands separator here "
                             f"(the profile says decimal {decimal_sep!r}, thousands {thousands!r})")
        s = s.replace(thousands, "")
    if decimal_sep != ".":
        if "." in s:
            raise ValueError(f"unexpected '.' in number {text!r} (decimal separator is {decimal_sep!r})")
        s = s.replace(decimal_sep, ".")
    elif "," in s:
        raise ValueError(f"unexpected ',' in number {text!r} (decimal separator is '.')")
    try:
        value = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"not a number: {text!r}") from None
    if not value.is_finite():
        raise ValueError(f"not a finite number: {text!r}")
    return -value if negative else value


def plain(value: Decimal) -> str:
    """Decimal as a plain string, never in exponent notation."""
    return format(value, "f")


def canon(value: Decimal) -> str:
    """Canonical text of a number for hashing: 10.50 and 10.5 give the same string."""
    if value == ZERO:
        return "0"
    return format(value.normalize(), "f")


def money(value: Decimal) -> str:
    """Text to store for a cash amount: at least two decimals, more only when the source had more."""
    if -value.as_tuple().exponent <= 2:
        return plain(value.quantize(CENT))
    return plain(value)


def q2(value: Decimal) -> Decimal:
    return value.quantize(CENT)


def parse_date(text, formats) -> str:
    """Parse a date with one of the strptime formats; returns ISO YYYY-MM-DD."""
    s = str(text or "").strip()
    if not s:
        raise ValueError("empty date")
    for fmt in ([formats] if isinstance(formats, str) else list(formats)):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"date {s!r} does not match {formats}")


def iso_date(text: str) -> str:
    """Validate an ISO date (accepts a full ISO timestamp and keeps the date part)."""
    s = str(text or "").strip()
    try:
        return date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        raise ValueError(f"not an ISO date: {text!r}") from None


def day_before(iso: str) -> str:
    return (date.fromisoformat(iso) - timedelta(days=1)).isoformat()


def clean(text) -> str | None:
    """Collapse whitespace; empty becomes None."""
    if text is None:
        return None
    s = " ".join(str(text).split())
    return s or None


def norm_ref(ref) -> str:
    return "".join(str(ref or "").split()).upper()


# ---------- accounts ----------

def resolve_account(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    """Find one account by id, 'Institution/Name', name, or full external reference (IBAN)."""
    ref = str(ref).strip()
    base = ("SELECT a.*, i.name AS institution FROM accounts a "
            "JOIN institutions i ON i.id = a.institution_id WHERE ")
    if ref.isdigit():
        rows = conn.execute(base + "a.id = ?", (int(ref),)).fetchall()
    else:
        rows = []
        if "/" in ref:
            inst, name = ref.split("/", 1)
            rows = conn.execute(base + "lower(i.name) = lower(?) AND lower(a.name) = lower(?)",
                                (inst.strip(), name.strip())).fetchall()
        if not rows:
            rows = conn.execute(base + "lower(a.name) = lower(?)", (ref,)).fetchall()
        if not rows:
            rows = [r for r in conn.execute(base + "a.ext_ref IS NOT NULL").fetchall()
                    if norm_ref(r["ext_ref"]) == norm_ref(ref)]
    if not rows:
        db.fail(f"no account matches {db.mask_ref(ref) if len(ref) > 12 else ref!r}; "
                "run tools/account.py list")
    if len(rows) > 1:
        db.fail("more than one account matches; use the account id or 'Institution/Name'",
                candidates=[{"id": r["id"], "account": f"{r['institution']}/{r['name']}"} for r in rows])
    return rows[0]


def account_brief(acc: sqlite3.Row) -> dict:
    return {"id": acc["id"], "institution": acc["institution"], "name": acc["name"], "kind": acc["kind"],
            "currency": acc["currency"], "ref": db.mask_ref(acc["ext_ref"]),
            "is_liability": bool(acc["is_liability"])}


def balance_sign(acc) -> Decimal:
    """Balances of liability accounts are stored as positive 'amount owed': the cash sign is flipped."""
    return Decimal("-1") if acc["is_liability"] else Decimal("1")


def put_balance(conn: sqlite3.Connection, account_id: int, as_of: str, amount: Decimal, source_id: int,
                overwrite: bool = False) -> dict:
    """Store a balance. An existing different amount is kept and reported as a conflict unless overwrite."""
    row = conn.execute("SELECT id, amount FROM balances WHERE account_id = ? AND as_of = ?",
                       (account_id, as_of)).fetchone()
    out = {"as_of": as_of, "amount": q2(amount)}
    if row is None:
        conn.execute("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?,?,?,?)",
                     (account_id, as_of, money(amount), source_id))
        return {**out, "status": "inserted"}
    if Decimal(row["amount"]) == amount:
        return {**out, "status": "unchanged"}
    if overwrite:
        conn.execute("UPDATE balances SET amount = ?, source_id = ? WHERE id = ?",
                     (money(amount), source_id, row["id"]))
        return {**out, "status": "updated", "previous_amount": q2(Decimal(row["amount"]))}
    return {**out, "status": "conflict", "stored_amount": q2(Decimal(row["amount"])),
            "note": "a different balance is already stored for this date; it was kept"}


# ---------- dedupe ----------

def assign_dedupe_keys(account_id: int, rows: list[dict]) -> None:
    """Set row['dedupe_key'] on every parsed row.

    With a bank reference: account + reference + date + amount + occurrence. The date and amount are
    part of the key because some banks repeat one reference on unrelated entries; a truly unique
    reference still gives the same key in every export. Without a reference: account + date + amount +
    counterparty + description + extra parts, plus an occurrence counter among identical rows of that
    day, so two identical same-day payments are both kept and an overlapping export repeats the keys.
    """
    seen: dict[tuple, int] = {}
    for r in rows:
        amount = canon(Decimal(r["amount"]))
        ref = norm_ref(r.get("ext_id"))
        if ref and ref not in NO_REF:
            ident = ("ref", account_id, ref, r["booked_date"], amount)
        else:
            text = [(clean(r.get(k)) or "").casefold() for k in ("counterparty", "description")]
            ident = ("hash", account_id, r["booked_date"], amount, *text,
                     *[str(p if p is not None else "") for p in r.get("hash_extra", ())])
        seen[ident] = seen.get(ident, 0) + 1
        r["dedupe_key"] = db.dedupe_key(*ident, seen[ident])


TX_COLUMNS = ("account_id", "booked_date", "value_date", "amount", "currency", "kind", "description",
              "counterparty", "counterparty_iban", "ext_id", "instrument_id", "quantity", "price", "fee",
              "fx_rate", "source_id", "dedupe_key")


def insert_transaction(conn: sqlite3.Connection, row: dict) -> bool:
    """Insert one transaction unless its dedupe_key is already in the ledger. True when inserted."""
    if conn.execute("SELECT 1 FROM transactions WHERE dedupe_key = ?", (row["dedupe_key"],)).fetchone():
        return False
    conn.execute(f"INSERT INTO transactions({', '.join(TX_COLUMNS)}) "
                 f"VALUES ({', '.join('?' * len(TX_COLUMNS))})", [row.get(c) for c in TX_COLUMNS])
    return True


# ---------- CSV profiles ----------

def load_profiles(path: str | None = None) -> dict:
    p = Path(path) if path else PROFILES_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ImportError_(f"cannot read profiles file {p}: {e}") from None
    return {k: v for k, v in data.items() if not k.startswith("_")}


def get_profile(name: str, kind: str, path: str | None = None) -> dict:
    profiles = load_profiles(path)
    prof = profiles.get(name)
    if prof is None or prof.get("kind") != kind:
        names = sorted(k for k, v in profiles.items() if v.get("kind") == kind)
        raise ImportError_(f"no {kind} profile named {name!r}; available: {', '.join(names)}")
    return prof


def describe_profiles(kinds: tuple[str, ...], path: str | None = None) -> list[dict]:
    return [{"name": k, "kind": v.get("kind"), "verified": bool(v.get("verified")),
             "description": v.get("description"), "columns": v.get("columns")}
            for k, v in sorted(load_profiles(path).items()) if v.get("kind") in kinds]


def read_text(path: str | Path, encoding: str | None = None) -> str:
    raw = Path(path).read_bytes()
    for enc in [e for e in (encoding, "utf-8-sig", "cp1252") if e]:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1")


class Table:
    """A delimited file read through a profile. Column specs are resolved against the header once."""

    def __init__(self, path: str | Path, profile: dict):
        text = read_text(path, profile.get("encoding"))
        lines = text.splitlines(keepends=True)[int(profile.get("skip_rows", 0)):]
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines:
            raise ImportError_("the file has no header row")
        delim = profile.get("delimiter", ",")
        if delim == "auto":
            delim = max([";", ",", "\t", "|"], key=lambda d: lines[0].count(d))
        reader = csv.reader(io.StringIO("".join(lines)), delimiter=delim,
                            quotechar=profile.get("quotechar", '"'))
        self.header: list[str] = []
        self.rows: list[tuple[int, list[str]]] = []      # (line number in file, values)
        offset = int(profile.get("skip_rows", 0))
        for values in reader:
            if not self.header:
                self.header = [v.strip() for v in values]
                continue
            if not any(v.strip() for v in values):
                continue
            values = values + [""] * (len(self.header) - len(values))
            self.rows.append((offset + reader.line_num, values))
        self._lower = [h.casefold() for h in self.header]

    def _index(self, name: str) -> int | None:
        name = str(name)
        if name.startswith("#"):
            i = int(name[1:])
            return i if 0 <= i < len(self.header) else None
        if name.startswith("after:"):
            i = self._index(name[6:])
            return i + 1 if i is not None and i + 1 < len(self.header) else None
        try:
            return self._lower.index(name.strip().casefold())
        except ValueError:
            return None

    def resolve(self, spec) -> list[int] | None:
        """Column spec -> list of column indexes (None when absent).

        "name" | "#3" (0-based position) | "after:name" (column right of it) |
        ["alt1", "alt2"] (first that exists) | {"join": [...]} (all that exist, joined with a space).
        """
        if spec is None:
            return None
        if isinstance(spec, dict):
            found = [i for i in (self._index(n) for n in spec.get("join", [])) if i is not None]
            return found or None
        for name in ([spec] if isinstance(spec, str) else spec):
            i = self._index(name)
            if i is not None:
                return [i]
        return None

    def columns(self, specs: dict, required: tuple[str, ...]) -> dict:
        cols = {k: self.resolve(v) for k, v in specs.items()}
        missing = [k for k in required if not cols.get(k)]
        if missing:
            raise ImportError_(
                "the file does not have the columns this profile expects for: "
                + ", ".join(f"{k} ({specs.get(k)!r})" for k in missing)
                + f". Header found: {self.header}")
        return cols

    @staticmethod
    def value(values: list[str], idx: list[int] | None) -> str:
        if not idx:
            return ""
        return " ".join(v for v in (values[i].strip() for i in idx if i < len(values)) if v)


# ---------- cash reconciliation ----------

def cash_reconciliation(conn: sqlite3.Connection, acc, date_from: str | None = None,
                        date_to: str | None = None) -> dict:
    """Check every pair of consecutive stored balances of one account against its transactions.

    For balances on d1 < d2: balance(d1) + sum(transactions with d1 < booked_date <= d2) must equal
    balance(d2) to the cent (sign flipped for liability accounts). The earliest balance is checked
    against the sum of everything up to it when the account has an opening_balance transaction.
    With date_from and date_to, only that one pair of balance dates is checked.
    """
    sign = balance_sign(acc)
    bals = [(r["as_of"], Decimal(r["amount"])) for r in conn.execute(
        "SELECT as_of, amount FROM balances WHERE account_id = ? ORDER BY as_of", (acc["id"],))]
    txs = [(r["booked_date"], Decimal(r["amount"]), r["kind"]) for r in conn.execute(
        "SELECT booked_date, amount, kind FROM transactions WHERE account_id = ? ORDER BY booked_date",
        (acc["id"],))]
    out: dict = {"balances": len(bals), "transactions": len(txs), "segments": [], "differences": [],
                 "notes": []}
    if not bals:
        out["status"] = "no_balances"
        out["notes"].append("no stored balance: nothing to reconcile against")
        return out

    def flow(after: str | None, upto: str) -> tuple[Decimal, int]:
        sel = [a for d, a, _ in txs if (after is None or d > after) and d <= upto]
        return sum(sel, ZERO), len(sel)

    def segment(d1: str | None, b1: Decimal, d2: str, b2: Decimal) -> dict:
        total, n = flow(d1, d2)
        expected = b1 + sign * total
        seg = {"from": d1, "to": d2, "opening_balance": q2(b1), "transactions_sum": q2(total),
               "transactions": n, "expected_balance": q2(expected), "stored_balance": q2(b2),
               "difference": q2(b2) - q2(expected), "ok": q2(b2) == q2(expected)}
        out["segments"].append(seg)
        if not seg["ok"]:
            out["differences"].append(seg)
        return seg

    if date_from or date_to:
        by_date = dict(bals)
        missing = [d for d in (date_from, date_to) if d not in by_date]
        if not (date_from and date_to) or missing or date_from >= date_to:
            out["status"] = "error"
            out["notes"].append("--from and --to must both be dates with a stored balance, from < to; "
                                f"stored balance dates: {[d for d, _ in bals]}")
            return out
        segment(date_from, by_date[date_from], date_to, by_date[date_to])
    else:
        first_d, first_b = bals[0]
        if any(k == "opening_balance" and d <= first_d for d, _, k in txs):
            segment(None, ZERO, first_d, first_b)
        else:
            out["notes"].append(f"the first balance ({first_d}) has no opening_balance transaction "
                                "before it, so it is taken as the starting point and not checked")
        for (d1, b1), (d2, b2) in zip(bals, bals[1:]):
            segment(d1, b1, d2, b2)
        after = sum(1 for d, _, _ in txs if d > bals[-1][0])
        if after:
            out["notes"].append(f"{after} transaction(s) are booked after the last balance "
                                f"({bals[-1][0]}) and are not covered by any check")
        out["transactions_after_last_balance"] = after
    out["last_balance_date"] = bals[-1][0]
    out["status"] = "differences" if out["differences"] else "ok"
    return out


def fill_month_end_balances(conn: sqlite3.Connection, acc, source_id: int) -> int:
    """Store the end-of-month cash balance for every month between two stored balances of an account.

    A statement gives a balance at its start and end only; without the months in between, the history
    would be a flat line. Each value is the earlier stored balance plus the transactions booked up to
    that month end, and is written only inside a stretch whose two stored balances reconcile to the
    cent, so nothing is invented. Existing balance rows are never changed. Returns the rows written.
    """
    import calendar
    sign = balance_sign(acc)
    stored = [(r["as_of"], Decimal(r["amount"])) for r in conn.execute(
        "SELECT as_of, amount FROM balances WHERE account_id = ? ORDER BY as_of", (acc["id"],))]
    written = 0
    for (d1, b1), (d2, b2) in zip(stored, stored[1:]):
        txs = [(r["booked_date"], Decimal(r["amount"])) for r in conn.execute(
            "SELECT booked_date, amount FROM transactions WHERE account_id = ? AND booked_date > ? "
            "AND booked_date <= ? ORDER BY booked_date", (acc["id"], d1, d2))]
        if q2(b1 + sign * sum((a for _, a in txs), Decimal("0"))) != q2(b2):
            continue                                   # this stretch does not add up: derive nothing from it
        year, month = int(d1[:4]), int(d1[5:7])
        while True:
            end = f"{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"
            if end >= d2:
                break
            if end > d1:
                amount = b1 + sign * sum((a for d, a in txs if d <= end), Decimal("0"))
                cur = conn.execute("INSERT OR IGNORE INTO balances(account_id, as_of, amount, source_id) "
                                   "VALUES (?,?,?,?)", (acc["id"], end, plain(q2(amount)), source_id))
                written += cur.rowcount
            month += 1
            if month > 12:
                year, month = year + 1, 1
    return written

