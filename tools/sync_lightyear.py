#!/usr/bin/env python3
"""Read the Lightyear account through Lightyear's MCP server (read-only) and store it in the ledger.

Usage:
  python tools/sync_lightyear.py client-metadata --url https://ADDRESS/lightyear-client.json
  python tools/sync_lightyear.py login
  python tools/sync_lightyear.py status [--live]
  python tools/sync_lightyear.py sync [--dry-run] [--db PATH]

This replaces the Lightyear statement files: once an account is synced this way, tools/import_lightyear.py
refuses Lightyear statements (and so does the inbox), because the same deposit would otherwise be counted
twice under two different references.

Setup, once: Lightyear knows a program by the address of a small public JSON document. `client-metadata`
prints that document for the address you choose; publish it there and put the address in .env as
LIGHTYEAR_CLIENT_ID. Then `login` opens Lightyear's sign-in in the browser. It asks for account:read only;
a token that was granted anything else is refused, at sign-in, at every refresh and when it is read back
from its file (tools/lib/lightyear_mcp.py). The token is kept in lightyear_token.json
(gitignored, never printed). Nothing here can place an order, change a plan, or move money.

What `sync` reads:  listAccounts, getBalances (positions at 15-minute delayed prices, cash per currency),
                    listActivity (from the day of the last statement row, or ten days before the last sync)
What it writes, all positions and balances dated today:
  positions   ONE complete snapshot in "Lightyear <account currency>" (Lightyear EUR): every instrument
              held, quantities added up over Lightyear's portfolios (an instrument can sit in the main
              portfolio and in an investment plan), cost basis as Lightyear states it, in the account
              currency. A Lightyear account that held positions before (Lightyear USD, from statements)
              gets quantity 0 for them today: the positions moved, they are not counted twice.
  prices      per instrument, value / quantity in the instrument's currency (15 minutes delayed)
  balances    the cash of each currency in "Lightyear <CCY>", created when missing; 0 for a Lightyear
              account whose currency holds no cash any more
  transactions  only what moves money in or out or is income: deposits, withdrawals, dividends (gross, and
              tax withheld as its own row), interest, coupons, rewards, refunds, charges and other cash
              transactions. Trades, conversions and moves inside Lightyear are counted, not stored: their
              effect is in the snapshot. Activities have no reference, so each is keyed on its booking
              time to the microsecond; on the day of the last statement row, an activity is skipped when
              the statement already holds a row with the same date, currency and amount
  accounts    every Lightyear account is marked as synced (sync method api, out of date after 7 days)
Safe to repeat: a second run on the same day replaces that day's snapshot and adds no transaction twice.
Refused (nothing written): more than one Lightyear account granted, or money in Lightyear Savings (not
handled yet, and leaving it out would make net worth short).
Output: JSON with what was read and written, instruments created, and warnings.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.import_lightyear import ISIN_SUCCESSORS  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402
from tools.lib import lightyear_mcp as ly  # noqa: E402

TOOL = "sync_lightyear.py"
INSTITUTION = "Lightyear"
STATEMENT_TOOL = "import_lightyear.py"
LOCAL = ZoneInfo("Europe/Amsterdam")
ZERO = Decimal("0")
FIRST_DAY = "2015-01-01"
LOOKBACK_DAYS = 10          # activity can book days after it happened; re-read this far back, dedupe keeps it once
MAX_PAGES = 400
ASSET_CLASS = {"ETF": "etf", "COMMON_STOCK": "equity", "ADR": "equity", "GDR": "equity", "CRYPTO": "crypto",
               "BOND": "bond", "MUTUAL_FUND": "fund", "INVESTMENT_TRUST": "fund", "ETC": "commodity"}
# activity type -> ledger kind, for what is stored. DIVIDEND and INTEREST are split into gross and tax below.
STORED = {"DEPOSIT": "deposit", "WITHDRAWAL": "withdrawal", "DIVIDEND": "dividend", "INTEREST": "interest",
          "COUPON_PAYMENT": "interest", "REWARD": "other", "REFUND": "other", "CHARGE": "fee", "LEI_ORDER": "fee",
          "TRANSACTION": "other"}
INSIDE = {"ORDER", "INVESTMENT_PLAN_ORDER", "ORDER_DRAFT", "CONVERSION", "INTERNAL_TRANSFER",
          "INTERNAL_PORTFOLIO_TRANSFER", "BOND_MATURITY", "MERGER_AND_ACQUISITION"}
SHARES_IN_OR_OUT = {"STOCK_TRANSFER", "PORTFOLIO_TRANSFER"}
DESCRIPTION = {"DEPOSIT": "Deposit", "WITHDRAWAL": "Withdrawal", "INTEREST": "Interest on cash",
               "COUPON_PAYMENT": "Coupon", "REWARD": "Reward", "REFUND": "Refund", "CHARGE": "Charge",
               "LEI_ORDER": "LEI fee", "TRANSACTION": "Lightyear cash transaction (often tax withheld)"}


def num(value, what: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"not a number in {what}: {value!r}")


def money(obj, what: str) -> tuple[Decimal, str] | None:
    if not isinstance(obj, dict) or obj.get("amount") is None:
        return None
    return num(obj["amount"], what), str(obj.get("currency") or "").upper()


# ---------- reading ----------

def read_snapshot(bal: dict) -> dict:
    """getBalances -> {account_currency, cash {CCY: Decimal}, positions [..], savings [..]}. Raises ValueError."""
    if not isinstance(bal, dict) or not bal.get("currency"):
        raise ValueError("unexpected answer from getBalances: no account currency")
    acc_ccy = str(bal["currency"]).upper()
    cash: dict[str, Decimal] = {}
    for c in bal.get("cash") or []:
        ccy = str(c.get("currency") or "").upper()
        if not ccy:
            raise ValueError("a cash line has no currency")
        cash[ccy] = cash.get(ccy, ZERO) + num(c.get("amount", 0), f"cash {ccy}")
    held: dict[str, dict] = {}
    for pf in bal.get("portfolios") or []:
        for p in pf.get("positions") or []:
            key = p.get("instrumentId") or f"{p.get('symbol')}|{p.get('currency')}"
            if not p.get("symbol") or not p.get("currency"):
                raise ValueError("a position has no symbol or currency")
            qty = num(p.get("quantity", 0), f"quantity of {p['symbol']}")
            value = None if p.get("value") is None else num(p["value"], f"value of {p['symbol']}")
            cost = None if p.get("costBasis") is None else num(p["costBasis"], f"cost basis of {p['symbol']}")
            h = held.setdefault(key, {"symbol": p["symbol"], "isin": p.get("isin") or None, "name": p.get("name"),
                                      "type": p.get("type"), "currency": str(p["currency"]).upper(),
                                      "quantity": ZERO, "value": ZERO, "cost_basis": ZERO, "portfolios": 0})
            h["quantity"] += qty
            h["value"] = None if value is None or h["value"] is None else h["value"] + value
            h["cost_basis"] = None if cost is None or h["cost_basis"] is None else h["cost_basis"] + cost
            h["portfolios"] += 1
    positions = []
    for h in sorted(held.values(), key=lambda x: (x["symbol"], x["currency"])):
        if h["quantity"] <= ZERO:
            continue
        h["isin"] = ISIN_SUCCESSORS.get(h["isin"], h["isin"])
        h["price"] = None if h["value"] is None else (h["value"] / h["quantity"]).quantize(Decimal("0.000001")).normalize()
        positions.append(h)
    return {"account_currency": acc_ccy, "cash": {k: v.quantize(Decimal("0.01")) for k, v in cash.items()},
            "positions": positions, "savings": list(bal.get("savings") or [])}


def local_date(stamp: str) -> str:
    t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(LOCAL).date().isoformat()


def read_activity(pages: list[dict]) -> tuple[list[dict], dict, list[str]]:
    """listActivity pages -> (transactions to store, {type: count} seen but not stored, warnings)."""
    instruments: dict[str, dict] = {}
    for page in pages:
        instruments.update(page.get("instruments") or {})
    txs, inside, warnings = [], {}, []
    for it in (i for page in pages for i in page.get("items") or []):
        kind, state = it.get("type"), it.get("state")
        if state != "COMPLETE":
            continue
        when = it.get("time") or it.get("bookedTime")
        booked = it.get("bookedTime") or when
        if not when:
            raise ValueError(f"a {kind} activity has no time")
        day = local_date(when)
        if kind in INSIDE:
            inside[kind] = inside.get(kind, 0) + 1
            continue
        if kind in SHARES_IN_OR_OUT:
            inside[kind] = inside.get(kind, 0) + 1
            warnings.append(f"Shares moved in or out of Lightyear on {day} ({kind}). That is not stored as money "
                            "in or out, so a performance figure across that date is not reliable.")
            continue
        if kind not in STORED:
            inside[kind] = inside.get(kind, 0) + 1
            warnings.append(f"An activity of a type this tool does not know ({kind}, {day}) was not stored.")
            continue
        amt = money(it.get("amount"), f"{kind} amount")
        if amt is None or not amt[1]:
            continue                        # no cash moved (yet)
        amount, ccy = amt
        inst = instruments.get(it.get("instrumentId") or "") or {}
        symbol = inst.get("symbol")
        base = {"date": day, "currency": ccy, "booked": booked, "type": kind, "instrument": inst or None,
                "instrument_key": it.get("instrumentId")}
        if kind in ("DIVIDEND", "INTEREST"):
            d = it.get("details") or {}
            gross, tax = money(d.get("grossAmount"), "gross"), money(d.get("taxAmount"), "tax")
            label = f"Dividend {symbol}" if kind == "DIVIDEND" else "Interest on cash"
            if gross and gross[1] == ccy and (tax is None or tax[1] == ccy) and \
                    gross[0] - (tax[0] if tax else ZERO) == amount:
                txs.append({**base, "kind": STORED[kind], "amount": gross[0], "desc": label, "leg": "gross"})
                if tax and tax[0] != ZERO:
                    txs.append({**base, "kind": "tax", "amount": -tax[0], "desc": f"{label}: tax withheld",
                                "leg": "tax"})
            else:                           # gross and tax not in the paid currency: store what was paid
                txs.append({**base, "kind": STORED[kind], "amount": amount, "desc": f"{label} (net)", "leg": "net"})
            continue
        desc = DESCRIPTION[kind] + (f" {symbol}" if symbol and kind in ("COUPON_PAYMENT", "REFUND") else "")
        txs.append({**base, "kind": STORED[kind], "amount": amount, "desc": desc, "leg": "cash"})
    return txs, inside, warnings


# ---------- ledger ----------

def lightyear_accounts(conn) -> list:
    return conn.execute("SELECT a.* FROM accounts a JOIN institutions i ON i.id = a.institution_id "
                        "WHERE i.name = ? ORDER BY a.id", (INSTITUTION,)).fetchall()


def window(conn, today: str) -> dict:
    """From which day activity is read, and the last day that came from a statement file."""
    ids = [a["id"] for a in lightyear_accounts(conn)]
    if not ids:
        return {"from": FIRST_DAY, "last_statement_day": None, "last_synced_day": None}
    marks = ",".join("?" * len(ids))
    last = lambda tool: conn.execute(  # noqa: E731
        f"SELECT MAX(t.booked_date) AS d FROM transactions t JOIN import_log s ON s.id = t.source_id "
        f"WHERE t.account_id IN ({marks}) AND s.tool = ?", (*ids, tool)).fetchone()["d"]
    stmt, synced = last(STATEMENT_TOOL), last(TOOL)
    start = stmt or FIRST_DAY
    if synced:
        start = max(start, (date.fromisoformat(synced) - timedelta(days=LOOKBACK_DAYS)).isoformat())
    return {"from": min(start, today), "last_statement_day": stmt, "last_synced_day": synced}


def drop_overlap(conn, txs: list[dict], last_statement_day: str | None) -> tuple[list[dict], int]:
    """Leave out activity a statement already holds: before its last day all of it, on that day a match."""
    if not last_statement_day:
        return txs, 0
    keep, dropped = [], 0
    for t in txs:
        if t["date"] < last_statement_day:
            dropped += 1
            continue
        if t["date"] == last_statement_day and conn.execute(
                "SELECT 1 FROM transactions t JOIN accounts a ON a.id = t.account_id "
                "JOIN institutions i ON i.id = a.institution_id JOIN import_log s ON s.id = t.source_id "
                "WHERE i.name = ? AND s.tool = ? AND t.booked_date = ? AND t.currency = ? "
                "AND CAST(t.amount AS REAL) = CAST(? AS REAL)",
                (INSTITUTION, STATEMENT_TOOL, t["date"], t["currency"], str(t["amount"]))).fetchone():
            dropped += 1
            continue
        keep.append(t)
    return keep, dropped


def ensure_account(conn, ccy: str, created: list[str]) -> int:
    inst = conn.execute("SELECT id FROM institutions WHERE name = ?", (INSTITUTION,)).fetchone()
    inst_id = inst["id"] if inst else conn.execute(
        "INSERT INTO institutions(name, kind, country, created_at) VALUES (?, 'broker', 'EE', ?)",
        (INSTITUTION, db.now_utc())).lastrowid
    name = f"{INSTITUTION} {ccy}"
    acc = conn.execute("SELECT id FROM accounts WHERE institution_id = ? AND name = ?", (inst_id, name)).fetchone()
    if acc:
        return acc["id"]
    created.append(name)
    return conn.execute(
        "INSERT INTO accounts(institution_id, name, kind, currency, sync_method, tax_wrapper, stale_after_days, "
        "created_at) VALUES (?, ?, 'brokerage', ?, 'api', 'taxable', 7, ?)",
        (inst_id, name, ccy, db.now_utc())).lastrowid


def ensure_instrument(conn, p: dict, created: list[dict], differs: list[dict]) -> int:
    symbol, isin, ccy = p["symbol"], p.get("isin"), p["currency"]
    row = conn.execute("SELECT id, asset_class FROM instruments WHERE isin = ? AND currency = ?",
                       (isin, ccy)).fetchone() if isin else None
    if row is None:
        row = conn.execute("SELECT id, isin, asset_class FROM instruments WHERE symbol = ? AND currency = ?",
                           (symbol, ccy)).fetchone()
        if row is not None and isin and row["isin"] and row["isin"] != isin:
            raise ValueError(f"{symbol} ({ccy}) is in the ledger with ISIN {row['isin']}, Lightyear says {isin}")
    wanted = ASSET_CLASS.get(p.get("type") or "", "other")
    if row is not None:
        if p.get("type") and row["asset_class"] != wanted:
            differs.append({"symbol": symbol, "currency": ccy, "ledger": row["asset_class"],
                            "lightyear_type": p["type"]})
        return row["id"]
    iid = conn.execute(
        "INSERT INTO instruments(symbol, isin, name, asset_class, currency, country) VALUES (?,?,?,?,?,?)",
        (symbol, isin, p.get("name") or symbol, wanted, ccy,
         isin[:2] if isin and wanted == "equity" else None)).lastrowid
    created.append({"id": iid, "symbol": symbol, "isin": isin, "currency": ccy, "asset_class": wanted})
    return iid


def store(conn, snap: dict, txs: list[dict], as_of: str) -> dict:
    """Write the snapshot and the new transactions in one go (the caller commits or rolls back)."""
    accounts_created: list[str] = []
    instruments_created: list[dict] = []
    differs: list[dict] = []
    src = db.start_source(conn, "api", TOOL, ly.MCP_URL + " getBalances, listActivity", note="Lightyear sync")
    pos_acc = ensure_account(conn, snap["account_currency"], accounts_created)
    cash_acc = {ccy: ensure_account(conn, ccy, accounts_created) for ccy in snap["cash"]}
    for t in txs:
        cash_acc.setdefault(t["currency"], ensure_account(conn, t["currency"], accounts_created))
    switched = [a["name"] for a in lightyear_accounts(conn) if a["sync_method"] != "api"]
    conn.execute("UPDATE accounts SET sync_method = 'api', stale_after_days = 7 WHERE institution_id = "
                 "(SELECT id FROM institutions WHERE name = ?)", (INSTITUTION,))
    rows = 0
    for a in lightyear_accounts(conn):           # cash: what Lightyear states, 0 for a currency it no longer holds
        amount = snap["cash"].get(a["currency"], ZERO)
        conn.execute("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?,?,?,?) "
                     "ON CONFLICT(account_id, as_of) DO UPDATE SET amount = excluded.amount, "
                     "source_id = excluded.source_id", (a["id"], as_of, str(amount.quantize(Decimal("0.01"))), src))
        rows += 1
    moved: dict[str, list[str]] = {}
    for a in lightyear_accounts(conn):           # positions: one complete snapshot per account, today
        previous = conn.execute("SELECT MAX(as_of) AS d FROM positions WHERE account_id = ? AND as_of < ?",
                                (a["id"], as_of)).fetchone()["d"]
        before = {r["instrument_id"]: r["symbol"] for r in conn.execute(
            "SELECT p.instrument_id, n.symbol FROM positions p JOIN instruments n ON n.id = p.instrument_id "
            "WHERE p.account_id = ? AND p.as_of = ? AND CAST(p.quantity AS REAL) != 0", (a["id"], previous))}
        conn.execute("DELETE FROM positions WHERE account_id = ? AND as_of = ?", (a["id"], as_of))
        held = set()
        if a["id"] == pos_acc:
            for p in snap["positions"]:
                iid = ensure_instrument(conn, p, instruments_created, differs)
                held.add(iid)
                cost = None if p["cost_basis"] is None else iu.plain(p["cost_basis"].quantize(Decimal("0.01")))
                conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, "
                             "source_id) VALUES (?,?,?,?,?,?)", (a["id"], iid, as_of, iu.plain(p["quantity"]), cost, src))
                rows += 1
                if p["price"] is not None:
                    conn.execute("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (?,?,?,?,?) "
                                 "ON CONFLICT(instrument_id, date) DO UPDATE SET close = excluded.close, "
                                 "currency = excluded.currency, source_id = excluded.source_id",
                                 (iid, as_of, format(p["price"], "f"), p["currency"], src))
        gone = sorted(sym for iid, sym in before.items() if iid not in held)
        for iid in before:
            if iid not in held:
                conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, "
                             "source_id) VALUES (?,?,?,'0',NULL,?)", (a["id"], iid, as_of, src))
                rows += 1
        if gone:
            moved[a["name"]] = gone
    inserted = 0
    for t in txs:
        inst = t["instrument"]
        iid = ensure_instrument(conn, {"symbol": inst["symbol"], "isin": inst.get("isin"), "name": inst.get("name"),
                                       "type": inst.get("type"), "currency": str(inst["currency"]).upper()},
                                instruments_created, differs) if inst and inst.get("symbol") and inst.get("currency") else None
        key = db.dedupe_key("lightyear-mcp", t["type"], t["booked"], t["instrument_key"], t["currency"], t["leg"])
        cur = conn.execute(
            "INSERT OR IGNORE INTO transactions(account_id, booked_date, amount, currency, kind, description, "
            "instrument_id, source_id, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?)",
            (cash_acc[t["currency"]], t["date"], str(t["amount"]), t["currency"], t["kind"], t["desc"], iid, src, key))
        inserted += cur.rowcount
    db.finish_source(conn, src, rows + inserted)
    seen = set()
    return {"source_id": src, "accounts_created": accounts_created, "accounts_switched_to_sync": switched,
            "instruments_created": instruments_created,
            "asset_class_differs": [d for d in differs if (k := (d["symbol"], d["currency"])) not in seen and not seen.add(k)],
            "no_longer_held_since_previous": moved, "transactions_inserted": inserted,
            "transactions_already_there": len(txs) - inserted}


# ---------- commands ----------

def settings() -> str:
    from dotenv import load_dotenv
    if db.env_file() is not None:
        load_dotenv(db.env_file())
    return os.environ.get("LIGHTYEAR_CLIENT_ID", "").strip()


def client() -> ly.Client:
    client_id = settings()
    if not client_id:
        db.fail("LIGHTYEAR_CLIENT_ID is not set in .env",
                hint="see `.venv/bin/python tools/sync_lightyear.py client-metadata --help`")
    try:
        return ly.Client(ly.token_path(), client_id)
    except ly.LightyearError as e:
        db.fail(str(e), hint=e.hint)


def fetch(c: ly.Client, start: str, today: str) -> tuple[dict, list[dict]]:
    accounts = (c.call("listAccounts") or {}).get("items") or []
    if len(accounts) != 1:
        raise ValueError(f"Lightyear granted {len(accounts)} accounts; this tool handles exactly one")
    acc_id = accounts[0]["id"]
    bal = c.call("getBalances", {"accountId": acc_id})
    pages = []
    for page in range(MAX_PAGES):
        answer = c.call("listActivity", {"accountId": acc_id, "from": start, "to": today, "page": page, "size": 50})
        pages.append(answer)
        if not answer.get("hasMore"):
            break
    else:
        raise ValueError(f"more than {MAX_PAGES} pages of activity; run again later")
    return bal, pages


def cmd_sync(args) -> None:
    conn = db.connect(args.db)
    as_of = db.today()
    span = window(conn, as_of)
    c = client()
    try:
        bal, pages = fetch(c, span["from"], as_of)
        snap = read_snapshot(bal)
        if snap["savings"]:
            raise ValueError("the account holds Lightyear Savings, which this tool does not store yet; nothing was "
                             "written, so net worth is not silently short")
        txs, inside, act_warnings = read_activity(pages)
    except ly.LightyearError as e:
        db.fail(str(e), hint=e.hint)
    except ValueError as e:
        db.fail(str(e))
    txs, overlap = drop_overlap(conn, txs, span["last_statement_day"])
    result = {"as_of": as_of, "source": "Lightyear MCP (getBalances at 15-minute delayed prices; listActivity)",
              "dry_run": args.dry_run, "activity_read_from": span["from"],
              "last_statement_day": span["last_statement_day"], "account_currency": snap["account_currency"],
              "cash": [{"currency": k, "amount": v, "as_of": as_of} for k, v in sorted(snap["cash"].items())],
              "positions": [{"symbol": p["symbol"], "isin": p["isin"], "currency": p["currency"],
                             "quantity": iu.plain(p["quantity"]),
                             "cost_basis": None if p["cost_basis"] is None else p["cost_basis"].quantize(Decimal("0.01")),
                             "cost_basis_currency": snap["account_currency"],
                             "price": None if p["price"] is None else format(p["price"], "f"), "price_date": as_of,
                             "in_portfolios": p["portfolios"]} for p in snap["positions"]],
              "positions_count": len(snap["positions"]),
              "without_price": [p["symbol"] for p in snap["positions"] if p["price"] is None],
              "transactions_to_store": len(txs),
              "transactions": [{"date": t["date"], "kind": t["kind"], "currency": t["currency"], "amount": t["amount"],
                                "description": t["desc"]} for t in txs],
              "skipped_already_in_statement": overlap,
              "activity_seen_not_stored": inside}
    warnings = list(act_warnings)
    if result["without_price"]:
        warnings.append("No value from Lightyear for " + ", ".join(result["without_price"]) + ": held but not priced.")
    if inside:
        warnings.append("Trades, conversions and moves inside Lightyear are not stored as transactions (their effect "
                        "is in today's snapshot), so realised gains and fees per trade after the last statement are "
                        "not in the ledger.")
    if not args.dry_run:
        try:
            result.update(store(conn, snap, txs, as_of))
            conn.commit()
        except Exception as exc:  # nothing half-written
            conn.rollback()
            db.fail(f"sync failed, nothing was written: {exc}")
        if result["asset_class_differs"]:
            warnings.append("The ledger's asset class differs from Lightyear's type for " + ", ".join(
                f"{d['symbol']} ({d['ledger']} vs {d['lightyear_type']})" for d in result["asset_class_differs"])
                + ". Correct it with tools/instrument.py where the ledger is wrong.")
    db.emit({**result, "warnings": warnings})


def cmd_login(_args) -> None:
    client_id = settings()
    if not client_id:
        db.fail("LIGHTYEAR_CLIENT_ID is not set in .env",
                hint="publish the document from `client-metadata --url ADDRESS` and put ADDRESS in .env")
    path = ly.token_path()
    if path is None:
        db.fail("sign-in is switched off in test mode (PLUTUS_NO_ENV)")
    print("Opening Lightyear's sign-in in the browser (read access only). Waiting up to 5 minutes...",
          file=sys.stderr)
    try:
        facts = ly.login(client_id, path)
    except ly.LightyearError as e:
        db.fail(str(e), hint=e.hint)
    db.emit({"signed_in": True, "scope": facts["scope"], "can_refresh": facts["refresh"],
             "expires_at": datetime.fromtimestamp(facts["expires_at"], timezone.utc).isoformat(),
             "token_file": "lightyear_token.json (gitignored, never printed)",
             "next": ".venv/bin/python tools/sync_lightyear.py sync --dry-run"})


def _when(at: object) -> str | None:
    """A time from the token file as text; None when the file holds no time there, or one no calendar has.
    Status answers for a damaged file too: sign_in_refused says what is wrong with it."""
    if isinstance(at, bool) or not isinstance(at, int):
        return None
    try:
        return datetime.fromtimestamp(at, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def cmd_status(args) -> None:
    client_id = settings()
    token = ly.load_token(ly.token_path())
    refused = ly.stored_problem(token) if token else None    # on file, but sync will not use or refresh it
    usable = bool(token and token.get("access_token")) and refused is None
    conn = db.connect(args.db)
    last = conn.execute("SELECT MAX(started_at) AS d FROM import_log WHERE tool = ?", (TOOL,)).fetchone()["d"]
    out = {"client_id_set": bool(client_id), "signed_in": usable,
           "sign_in_refused": f"{refused}. {ly.SIGN_IN_AGAIN}" if refused else None,
           # only the scope of a sign-in that passed the allow list, so allowed names and nothing else. What a
           # refused file records is text from outside: sign_in_refused names it, cut short and in plain characters
           "scope": token.get("scope") if usable else None,
           "token_for_this_client_id": bool(token and token.get("client_id") == client_id),
           "access_expires_at": _when(token.get("expires_at")) if token else None,
           "can_refresh": usable and bool(token.get("refresh_token")), "last_sync": last,
           "accounts": [{"account": f"{INSTITUTION} / {a['name']}", "sync_method": a["sync_method"]}
                        for a in lightyear_accounts(conn)],
           "read_tools_allowed": sorted(ly.READ_TOOLS)}
    if args.live:
        try:
            out["live_accounts_granted"] = len((client().call("listAccounts") or {}).get("items") or [])
        except ly.LightyearError as e:
            db.fail(str(e), hint=e.hint)
    db.emit(out)


def cmd_metadata(args) -> None:
    try:
        doc = ly.client_metadata(args.url)
    except ly.LightyearError as e:
        db.fail(str(e))
    db.emit({"publish_at": args.url, "document": doc,
             "then": [f"put LIGHTYEAR_CLIENT_ID={args.url} in .env",
                      ".venv/bin/python tools/sync_lightyear.py login"],
             "note": "The document holds no secret: only the name, the address on this Mac the sign-in returns "
                     "to, and the read scope."})


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="read Lightyear and store today's snapshot and new activity")
    s.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger")
    s.add_argument("--dry-run", action="store_true", help="read from Lightyear and report, write nothing")
    s = sub.add_parser("login", help="sign in to Lightyear in the browser (read access only)")
    s = sub.add_parser("status", help="sign-in state and last sync, without reading Lightyear")
    s.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger")
    s.add_argument("--live", action="store_true", help="also ask Lightyear which accounts it grants")
    s = sub.add_parser("client-metadata", help="print the public document Lightyear needs to know this program")
    s.add_argument("--url", required=True, help="the https address where you will publish it")
    args = p.parse_args()
    {"sync": cmd_sync, "login": cmd_login, "status": cmd_status, "client-metadata": cmd_metadata}[args.cmd](args)


if __name__ == "__main__":
    main()
