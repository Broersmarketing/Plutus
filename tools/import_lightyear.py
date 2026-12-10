#!/usr/bin/env python3
"""Import a Lightyear account statement (CSV export) into the ledger.

Usage: python tools/import_lightyear.py --file PATH [--dry-run] [--db PATH]

Lightyear statements were the source until the MCP sync (tools/sync_lightyear.py); once an account is
synced that way this tool refuses, because the activity would be stored twice. A Lightyear account holds cash in several
currencies, so it becomes one ledger account per currency ("Lightyear EUR", "Lightyear USD"), created on
first import. Overlapping exports are safe: every row carries Lightyear's own reference, and a reference
is never loaded twice. Verified against a real export on 2026-10-12.

How the columns are read (amounts are in the row's CCY):
  Buy         cash out = Gross Amount (what was paid, fee included); Net Amt. is what went into shares
  Sell        cash in  = Net Amt. (proceeds after the fee)
  Dividend    two rows: dividend +Gross Amount, tax -Tax Amt. (when a tax was withheld)
  Interest    interest on uninvested cash, read like a dividend: +Gross Amount, tax -Tax Amt. (when withheld)
  Reward      cash in  = Net Amt. (a bonus paid by Lightyear; stored as kind "other")
  Deposit    cash in  = Net Amt.
  Withdrawal  cash out = Net Amt. (already negative in the file)
  Conversion  two rows share one reference, one per currency; cash = Gross Amount (signed); both legs
              get the same transfer group, so the conversion counts as money moved between your own accounts
After loading, positions are rebuilt from the trades and, when the history is complete, the cash balance
of each currency account is stored for the date of the last row. A statement that does not start at the
opening of the account is incomplete: sales of shares bought earlier cannot be matched, and cash cannot
be stated. The output says so; nothing is guessed.
Output: JSON with rows read, inserted and skipped, instruments created (asset class is a guess to review),
the positions result per account and the balances written.
"""
from __future__ import annotations

import argparse
import csv
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402

TOOL = "import_lightyear.py"
INSTITUTION = "Lightyear"
COLUMNS = ["Date", "Reference", "Ticker", "ISIN", "Type", "Quantity", "CCY", "Price/share", "Gross Amount",
           "FX Rate", "Fee", "Net Amt.", "Tax Amt."]
ZERO = Decimal("0")
FUND_ISIN_PREFIXES = ("IE", "LU")  # where UCITS funds are usually domiciled: a guess, reported for review
# The same share under a new ISIN after a one-for-one exchange: old rows are booked to the new ISIN, so the
# holding is one instrument. Only identifier changes belong here, never a merger or split with another ratio.
ISIN_SUCCESSORS = {"US09247X1019": "US09290D1019"}  # BlackRock, 2024-10-01


def dec(text: str | None) -> Decimal | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError(f"not a number: {text!r}")


def parse(path: str) -> list[dict]:
    """Read the export into rows, oldest first. Raises ValueError with the line number on a bad row."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError("not a Lightyear account statement: missing column(s) " + ", ".join(missing))
        rows = []
        for n, raw in enumerate(reader, start=2):
            try:
                when = datetime.strptime(raw["Date"].strip(), "%d/%m/%Y %H:%M:%S")
                isin = raw["ISIN"].strip() or None
                if not raw["Reference"].strip():
                    raise ValueError("no Reference; rows cannot be told apart without one")
                rows.append({
                    "line": n, "when": when, "date": when.date().isoformat(),
                    "ref": raw["Reference"].strip(), "ticker": raw["Ticker"].strip() or None,
                    "isin": ISIN_SUCCESSORS.get(isin, isin), "type": raw["Type"].strip(),
                    "qty": dec(raw["Quantity"]), "ccy": raw["CCY"].strip().upper(),
                    "price": dec(raw["Price/share"]), "gross": dec(raw["Gross Amount"]),
                    "fx": dec(raw["FX Rate"]), "fee": dec(raw["Fee"]), "net": dec(raw["Net Amt."]),
                    "tax": dec(raw["Tax Amt."]),
                })
            except (ValueError, KeyError) as exc:
                raise ValueError(f"line {n}: {exc}")
    rows.sort(key=lambda r: (r["when"], r["line"]))
    return rows


AMOUNT_COLUMNS = {"Buy": ("gross", "qty"), "Sell": ("net", "qty"), "Dividend": ("gross",), "Interest": ("gross",),
                  "Reward": ("net",), "Deposit": ("net",), "Withdrawal": ("net",), "Conversion": ("gross",)}
COLUMN_NAMES = {"gross": "Gross Amount", "net": "Net Amt.", "qty": "Quantity"}


def to_transactions(row: dict) -> list[dict]:
    """One export row -> one or two ledger transactions (signed cash effect in the row's currency)."""
    t, ref = row["type"], row["ref"]
    empty = [COLUMN_NAMES[c] for c in AMOUNT_COLUMNS.get(t, ()) if row[c] is None]
    if empty:
        raise ValueError(f"line {row['line']}: {t} row has nothing in " + ", ".join(empty))
    base = {"date": row["date"], "ccy": row["ccy"], "ref": ref, "ticker": row["ticker"], "isin": row["isin"],
            "qty": None, "price": None, "fee": None, "fx": None, "group": None}
    time = row["when"].strftime("%H:%M")
    if t == "Buy":
        return [{**base, "kind": "buy", "amount": -row["gross"], "qty": row["qty"], "price": row["price"],
                 "fee": row["fee"], "desc": f"Buy {row['ticker']} ({time})", "key": "buy"}]
    if t == "Sell":
        return [{**base, "kind": "sell", "amount": row["net"], "qty": -row["qty"], "price": row["price"],
                 "fee": row["fee"], "desc": f"Sell {row['ticker']} ({time})", "key": "sell"}]
    if t == "Dividend":
        out = [{**base, "kind": "dividend", "amount": row["gross"], "desc": f"Dividend {row['ticker']}",
                "key": "dividend"}]
        if row["tax"] and row["tax"] != ZERO:
            out.append({**base, "kind": "tax", "amount": -row["tax"],
                        "desc": f"Dividend tax withheld {row['ticker']}", "key": "tax"})
        return out
    if t == "Interest":
        out = [{**base, "kind": "interest", "amount": row["gross"], "desc": "Interest on cash", "key": "interest"}]
        if row["tax"] and row["tax"] != ZERO:
            out.append({**base, "kind": "tax", "amount": -row["tax"], "desc": "Interest tax withheld", "key": "tax"})
        return out
    if t == "Reward":
        return [{**base, "kind": "other", "amount": row["net"], "desc": "Reward", "key": "reward"}]
    if t == "Deposit":
        return [{**base, "kind": "deposit", "amount": row["net"], "desc": "Deposit", "key": "deposit"}]
    if t == "Withdrawal":
        return [{**base, "kind": "withdrawal", "amount": row["net"], "desc": "Withdrawal", "key": "withdrawal"}]
    if t == "Conversion":
        return [{**base, "kind": "transfer", "amount": row["gross"], "fee": row["fee"], "fx": row["fx"],
                 "ticker": None, "isin": None, "group": f"lightyear:{ref}",
                 "desc": f"Currency conversion ({row['ccy']} leg)", "key": "conversion"}]
    raise ValueError(f"line {row['line']}: unknown transaction type {t!r}")


def ensure_account(conn, ccy: str, created: list[str]) -> int:
    inst = conn.execute("SELECT id FROM institutions WHERE name = ?", (INSTITUTION,)).fetchone()
    if inst is None:
        inst_id = conn.execute("INSERT INTO institutions(name, kind, country, created_at) VALUES (?, 'broker', 'EE', ?)",
                               (INSTITUTION, db.now_utc())).lastrowid
    else:
        inst_id = inst["id"]
    name = f"{INSTITUTION} {ccy}"
    acc = conn.execute("SELECT id FROM accounts WHERE institution_id = ? AND name = ?", (inst_id, name)).fetchone()
    if acc:
        return acc["id"]
    created.append(name)
    return conn.execute(
        "INSERT INTO accounts(institution_id, name, kind, currency, sync_method, tax_wrapper, stale_after_days, "
        "created_at) VALUES (?, ?, 'brokerage', ?, 'file', 'taxable', 35, ?)",
        (inst_id, name, ccy, db.now_utc())).lastrowid


def ensure_instrument(conn, ticker: str, isin: str | None, ccy: str, created: list[dict]) -> int:
    row = None
    if isin:
        row = conn.execute("SELECT id FROM instruments WHERE isin = ? AND currency = ?", (isin, ccy)).fetchone()
    if row is None and isin:   # the ledger may still hold the share under the ISIN this one replaced
        for old in (o for o, new in ISIN_SUCCESSORS.items() if new == isin):
            row = conn.execute("SELECT id FROM instruments WHERE isin = ? AND currency = ?", (old, ccy)).fetchone()
            if row is not None:
                conn.execute("UPDATE instruments SET isin = ? WHERE id = ?", (isin, row["id"]))
                return row["id"]
    if row is None:
        row = conn.execute("SELECT id, isin FROM instruments WHERE symbol = ? AND currency = ?", (ticker, ccy)).fetchone()
        if row is not None and isin and row["isin"] and row["isin"] != isin:
            raise ValueError(f"ticker {ticker} ({ccy}) is already in the ledger with ISIN {row['isin']}, file says {isin}")
    if row is not None:
        return row["id"]
    guess = "etf" if (isin or "").startswith(FUND_ISIN_PREFIXES) else "equity"
    iid = conn.execute(
        "INSERT INTO instruments(symbol, isin, name, asset_class, currency, country) VALUES (?,?,?,?,?,?)",
        (ticker, isin, ticker, guess, ccy, (isin or "")[:2] or None)).lastrowid
    created.append({"id": iid, "symbol": ticker, "isin": isin, "currency": ccy, "asset_class_guess": guess})
    return iid


def run_tool(script: str, args: list[str], db_file: str) -> dict:
    import json
    res = subprocess.run([sys.executable, str(Path(__file__).with_name(script)), "--db", db_file, *args],
                         capture_output=True, text=True)
    try:
        return json.loads(res.stdout)
    except ValueError:
        return {"ok": False, "error": f"{script} gave no JSON"}


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--file", required=True, help="the account statement CSV exported from Lightyear")
    p.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    args = p.parse_args()
    path = Path(args.file)
    if not path.exists():
        db.fail(f"file not found: {path.name}")
    try:
        rows = parse(str(path))
        txs = [t for r in rows for t in to_transactions(r)]
    except ValueError as exc:
        db.fail(str(exc))
    if not rows:
        db.fail("the file has no rows")
    keys = [(t["ref"], t["ccy"], t["key"]) for t in txs]
    twice = sorted({k[0] for k in keys if keys.count(k) > 1})
    if twice:   # would be dropped as "already imported" below, and the cash sum would be short
        db.fail("the file uses the same reference for more than one row of the same kind: " + ", ".join(twice[:5]))

    conn = db.connect(args.db)
    synced = conn.execute("SELECT a.name FROM accounts a JOIN institutions i ON i.id = a.institution_id "
                          "WHERE i.name = ? AND a.sync_method = 'api'", (INSTITUTION,)).fetchall()
    if synced:   # the MCP sync stores the same activity under other keys: a statement would count it twice
        db.fail("Lightyear is synced through Lightyear's MCP (tools/sync_lightyear.py), so statement files are no "
                "longer loaded: the same deposits and dividends would be counted twice",
                accounts=[r["name"] for r in synced], hint=".venv/bin/python tools/sync_lightyear.py sync")
    file_hash = db.file_sha256(path)
    earlier = db.already_imported(conn, file_hash)
    by_type: dict[str, int] = {}
    for r in rows:
        by_type[r["type"]] = by_type.get(r["type"], 0) + 1
    summary = {"file": path.name, "rows_read": len(rows), "rows_by_type": by_type,
               "date_range": {"from": rows[0]["date"], "to": rows[-1]["date"]},
               "currencies": sorted({r["ccy"] for r in rows}), "dry_run": args.dry_run}
    if earlier:
        db.emit({**summary, "already_imported": True, "import_id": earlier["id"], "rows_inserted": 0})
        return
    if args.dry_run:
        db.emit({**summary, "already_imported": False, "transactions_to_write": len(txs)})
        return

    accounts_created: list[str] = []
    instruments_created: list[dict] = []
    inserted = skipped = 0
    try:
        src = db.start_source(conn, "file", TOOL, path.name, file_hash)
        accounts = {ccy: ensure_account(conn, ccy, accounts_created) for ccy in summary["currencies"]}
        for t in txs:
            iid = ensure_instrument(conn, t["ticker"], t["isin"], t["ccy"], instruments_created) if t["ticker"] else None
            key = db.dedupe_key("lightyear", t["ref"], t["ccy"], t["key"])
            s = lambda v: None if v is None else str(v)
            cur = conn.execute(
                "INSERT OR IGNORE INTO transactions(account_id, booked_date, amount, currency, kind, description, "
                "ext_id, instrument_id, quantity, price, fee, fx_rate, transfer_group_id, source_id, dedupe_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (accounts[t["ccy"]], t["date"], str(t["amount"]), t["ccy"], t["kind"], t["desc"], t["ref"], iid,
                 s(t["qty"]), s(t["price"]), s(t["fee"]), s(t["fx"]), t["group"], src, key))
            inserted += cur.rowcount
            skipped += 1 - cur.rowcount
        db.finish_source(conn, src, inserted)
        conn.commit()
    except Exception as exc:  # nothing half-written: roll the whole file back
        conn.rollback()
        db.fail(f"import failed, nothing was written: {exc}")

    db_file = str(db.db_path(args.db))
    positions, complete = {}, True
    for ccy, acc_id in accounts.items():
        res = run_tool("rebuild_positions.py", ["--account", str(acc_id)], db_file)
        ok = bool(res.get("ok") and res.get("complete") and res.get("written", True))
        complete = complete and ok
        positions[ccy] = {"complete": bool(res.get("complete")), "written": bool(res.get("written")),
                          "problems": (res.get("problems") or [])[:10], "problem_count": len(res.get("problems") or []),
                          "held": len([x for x in (res.get("latest_snapshot") or {}).get("positions", [])
                                       if Decimal(str(x["quantity"])) != ZERO]),
                          "error": res.get("error")}

    balances, negative = {}, []
    for ccy, acc_id in accounts.items():
        total = sum((Decimal(r["amount"]) for r in conn.execute(
            "SELECT amount FROM transactions WHERE account_id = ?", (acc_id,))), ZERO).quantize(Decimal("0.01"))
        balances[ccy] = {"sum_of_all_rows": total, "stored": False}
        if total < ZERO:
            negative.append(ccy)
    cash_complete = complete and not negative
    if cash_complete:
        src2 = db.start_source(conn, "derived", TOOL, f"cash balance from {path.name}")
        for ccy, acc_id in accounts.items():
            # the sum of every row is the balance after the LATEST row in the ledger, whatever this file covered
            latest = conn.execute("SELECT MAX(booked_date) AS d FROM transactions WHERE account_id = ?",
                                  (acc_id,)).fetchone()["d"]
            conn.execute("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?,?,?,?) "
                         "ON CONFLICT(account_id, as_of) DO UPDATE SET amount = excluded.amount, source_id = excluded.source_id",
                         (acc_id, latest, str(balances[ccy]["sum_of_all_rows"]), src2))
            balances[ccy].update(stored=True, as_of=latest)
        db.finish_source(conn, src2, len(accounts))
        conn.commit()

    warnings = []
    if not complete:
        warnings.append("The trade history is incomplete: at least one sale is larger than the shares bought in the "
                        "imported rows. Import a statement that starts when the account was opened; positions and "
                        "cash are not reliable until then.")
    if negative:
        warnings.append("Cash adds up to a negative amount in " + ", ".join(negative) + ": the statement does not "
                        "start at the opening of the account, so no cash balance was stored.")
    if instruments_created:
        warnings.append("Asset class of new instruments is a guess from the ISIN country (IE/LU = ETF, else equity). "
                        "Correct it with tools/instrument.py where it is wrong.")
    db.emit({**summary, "already_imported": False, "import_id": src, "rows_inserted": inserted,
             "rows_skipped_duplicate": skipped, "accounts": {c: i for c, i in accounts.items()},
             "accounts_created": accounts_created, "instruments_created": instruments_created,
             "positions": positions, "history_complete": complete, "cash": balances,
             "cash_balance_stored": cash_complete, "warnings": warnings,
             "next": ["tools/fetch_prices.py", "tools/fetch_fx.py", "tools/instrument.py list"]})


if __name__ == "__main__":
    main()
