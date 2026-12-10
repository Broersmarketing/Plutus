#!/usr/bin/env python3
"""Read the Bitvavo account balance and store it as today's snapshot: EUR cash, coin quantities and prices.

Usage: python tools/sync_bitvavo.py [--dry-run] [--db PATH]
       python tools/sync_bitvavo.py --key-is-view-only [--dry-run]     once per key: the owner's own statement

Needs BITVAVO_API_KEY and BITVAVO_API_SECRET in .env, and the owner's recorded confirmation that this key is
view-only. Create the key at Bitvavo with the "View access" right only (no trading, no withdrawals): this tool
sends GET requests and nothing else, and a key that can do more is a risk for no benefit, because whatever
reads .env on this Mac would then hold a key that can move the coins (Bitvavo's documentation: a withdrawal
through the API needs no 2FA and no e-mail confirmation). The key and secret are never accepted as arguments
and never printed.

The key check. Bitvavo's API has no request that reports what a key may do (its REST description, read on
2026-12-08: GET /account gives fees only). A missing right shows only as error 310 (trade), 311 (view) or 312
(withdraw) on a request that needs it. The documentation names no read request that needs the withdraw
right, and a request that withdraws or trades is never sent to find out. It does say that reading orders
needs the trade right as well, but an order read was never tried on a real key here, it would say nothing
about withdrawals, and this tool has no use for the orders. So the check rests on the owner, and every
result says so:
  --key-is-view-only   records that the owner looked at this key at Bitvavo (Settings > API) and saw "View
                       access" only: "Trade digital assets" off, "Withdraw digital assets" off. It is the
                       owner's statement about something no program here can see, so it is run by the owner,
                       or by an assistant only after the owner's yes for this key. It sends nothing to Bitvavo
                       and does not open the ledger. With --dry-run it shows what would be recorded and
                       records nothing. The flag counts only written out in full. It is refused while the
                       shell holds a BITVAVO_API_KEY that is not the one in .env: the statement is about the
                       key in .env, the one the daily job uses.
The record is one small file on this Mac, data/bitvavo_key_check.json: a short one-way fingerprint of the key
id (never the key or the secret), the date and the sentence confirmed. It is not in the ledger and not in the
online copy. Without a record for the key that is in .env the sync, --dry-run included, stops before any
request and says what to check at Bitvavo and which command records it. So the daily job's sync_bitvavo step
fails with that message, and the job's other steps go on, until the owner has confirmed the key. A new key
needs a new confirmation: one record is kept, for one key.
What it cannot do: notice rights that are added at Bitvavo to a key that was confirmed earlier.

What is read:
  GET /v2/balance        (signed)  per asset: available + inOrder
  GET /v2/stakingBalance (signed)  per asset: amount locked in fixed staking, which /balance leaves out
                                   quantity held = available + inOrder + fixed staking
  GET /v2/ticker/price   (public)  latest trade price per market; the <ASSET>-EUR market prices each coin
What is written, all dated today (the day of the request):
  account     "Bitvavo / Bitvavo" (kind crypto, EUR, sync method api), created on first run
  balance     the EUR amount as the cash balance of that account
  positions   ONE complete snapshot: every coin held, and quantity 0 for a coin of the previous snapshot
              that is gone. Cost basis is not known from a balance and is left empty, never set to zero
  prices      one price per coin held, in EUR. A coin without an EUR market gets no price and is reported
Safe to repeat: a second run on the same day replaces that day's snapshot.
Not read: trades, deposits and withdrawals. So there is no cost basis, no realised gain, no return figure
(tools/performance.py withholds it for this account), no reconciliation, and payments from the bank to
Bitvavo are not linked as transfers by this tool. The documentation does not say whether coins in
flexible staking or lending are in the balance: compare the first run with the totals in the Bitvavo app.
Output: JSON with the EUR balance, the positions and prices written, anything left without a price, and
key_check: what the statement "this key is view-only" rests on.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

TOOL = "sync_bitvavo.py"
INSTITUTION = ACCOUNT = "Bitvavo"
BASE_URL = "https://api.bitvavo.com"
CASH = "EUR"
ZERO = Decimal("0")
ERROR_HINTS = {  # Bitvavo errorCode -> what to do
    105: "rate limit reached; wait a few minutes before running again",
    304: "the request time was outside the allowed window; check this computer's clock",
    305: "the API key is not active (yet); confirm it at Bitvavo",
    307: "this computer's IP address is not on the key's whitelist",
    309: "the signature was rejected; check BITVAVO_API_SECRET in .env",
    311: "the key lacks the View (read-only) right",
}
KEY_CHECK_FILE = db.ROOT / "data" / "bitvavo_key_check.json"
CONFIRM_COMMAND = ".venv/bin/python tools/sync_bitvavo.py --key-is-view-only"
# The sentence the owner confirms. A record counts only for exactly this sentence: change it, and every key
# has to be confirmed again.
VIEW_ONLY_STATEMENT = "The Bitvavo API key in .env has the View right only: it cannot trade and it cannot withdraw."
CHECK_AT_BITVAVO = ("At Bitvavo, under Settings > API, look at the rights of the key that is in .env: only 'View access' may be "
                    "on; 'Trade digital assets' and 'Withdraw digital assets' must be off. If the key can do more, switch "
                    "that off there, or delete the key, make a new one with View access only and put that one in .env.")
WHO_CONFIRMS = ("The owner, or an assistant only after the owner's yes for this key. It is the owner's statement about "
                "what Bitvavo shows; it is never recorded on a guess or because this message names the command.")
NOT_REPORTED = ("Bitvavo's API does not report what a key may do, so this tool cannot check it and cannot see rights "
                "that are added to the key later")


def key_check_path() -> Path | None:
    """The file that holds the owner's confirmation: data/bitvavo_key_check.json, on this Mac only (it is not on
    the list of what goes to the online copy). PLUTUS_BITVAVO_KEY_CHECK names another file; in test mode
    (PLUTUS_NO_ENV) there is none without it, so no test reads or writes the owner's record."""
    explicit = os.environ.get("PLUTUS_BITVAVO_KEY_CHECK")
    if explicit:
        return Path(explicit)
    return None if os.environ.get("PLUTUS_NO_ENV") else KEY_CHECK_FILE


def key_fingerprint(key: str) -> str:
    """A short one-way mark of the key id: enough to tell one key from another, useless for signing in.
    The secret takes no part in it."""
    return hashlib.sha256(("bitvavo-key-id:" + key).encode()).hexdigest()[:16]


def _is_date(value) -> bool:
    try:
        return isinstance(value, str) and bool(date.fromisoformat(value))
    except ValueError:
        return False


def key_confirmation(key: str) -> dict:
    """What the owner has confirmed about THIS key: {"confirmed": True, "confirmed_on", "statement"}, or
    {"confirmed": False, "reason"} with reason "not_confirmed" (no record, or one that cannot be read as a
    confirmation of the sentence above) or "another_key" (the record is for a different key)."""
    path = key_check_path()
    try:
        record = json.loads(path.read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError):
        record = None
    if (not isinstance(record, dict) or record.get("statement") != VIEW_ONLY_STATEMENT
            or not _is_date(record.get("confirmed_on")) or not isinstance(record.get("key_fingerprint"), str)):
        return {"confirmed": False, "reason": "not_confirmed"}
    if record["key_fingerprint"] != key_fingerprint(key):
        return {"confirmed": False, "reason": "another_key", "confirmed_on": record["confirmed_on"]}
    return {"confirmed": True, "confirmed_on": record["confirmed_on"], "statement": record["statement"]}


def stop_unconfirmed(state: dict) -> None:
    """End the run before anything is asked of Bitvavo. The first sentences carry what to check and the command,
    because the daily job keeps only the start of an error in its alert."""
    another = state["reason"] == "another_key"
    what = (f"the Bitvavo API key in .env is not the key confirmed as view-only on {state['confirmed_on']}" if another
            else "the Bitvavo API key in .env is not confirmed as view-only")
    check = {"confirmed": False, "reason": state["reason"], "check_at_bitvavo": CHECK_AT_BITVAVO,
             "record_with": CONFIRM_COMMAND, "who_records_it": WHO_CONFIRMS, "why": NOT_REPORTED + "."}
    if another:
        check["note"] = "A new key needs a new confirmation: the earlier one was for another key."
    db.fail(f"{what}; nothing was requested. The owner checks the key at Bitvavo (Settings > API: View only, no "
            f"trading, no withdrawals) and then records it once: {CONFIRM_COMMAND}", key_check=check)


def confirm_view_only(key: str, dry_run: bool) -> dict:
    """Record the owner's statement for the key in .env (with dry_run: only show it). No request, no ledger.
    One record is kept: confirming a new key replaces the confirmation of the previous one."""
    path = key_check_path()
    if path is None:
        db.fail("test mode (PLUTUS_NO_ENV): there is no file to record the confirmation in; "
                "PLUTUS_BITVAVO_KEY_CHECK names one")
    record = {"key_fingerprint": key_fingerprint(key), "confirmed_on": db.today(), "recorded_at": db.now_utc(),
              "statement": VIEW_ONLY_STATEMENT, "recorded_with": f"{TOOL} --key-is-view-only"}
    before = key_confirmation(key)                      # what this record takes the place of, shown in the preview too
    replaces = (f"the confirmation of this same key of {before['confirmed_on']}" if before["confirmed"] else
                f"the confirmation of another key of {before['confirmed_on']}: that key is unconfirmed from now on"
                if before["reason"] == "another_key" else None)
    if not dry_run:
        tmp = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Into a new file beside the record, then one rename. mkstemp makes it for this user only before the
            # first byte is in it, under a name nothing else has: a link left at a name that can be guessed is
            # never written through.
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".part")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(record, indent=2) + "\n")
            os.replace(tmp, path)                       # whole or not at all: half a record confirms nothing
        except OSError as e:
            try:
                if tmp:
                    os.unlink(tmp)                      # nothing half-made stays behind
            except OSError:
                pass
            db.fail(f"the confirmation could not be recorded: {type(e).__name__}", file=str(path))
    return {"confirmation": {"statement": record["statement"], "confirmed_on": record["confirmed_on"],
                             "of": "the key that is in .env now"},
            "stored": not dry_run, "dry_run": dry_run, "replaces": replaces, "kept_in": str(path),
            "kept": "a short one-way fingerprint of the key id, the date and the statement; never the key or the secret",
            "rests_on": "the owner's own statement: " + NOT_REPORTED,
            "to_check_at_bitvavo": CHECK_AT_BITVAVO, "who_records_it": WHO_CONFIRMS,
            "sent_to_bitvavo": "nothing", "written_to_the_ledger": "nothing",
            "next": "nothing was stored; without --dry-run the statement above is stored for the key in .env" if dry_run
                    else "tools/sync_bitvavo.py --dry-run reads the balance and writes nothing"}


def signature(secret: str, timestamp_ms: int, method: str, path: str, body: str = "") -> str:
    """Bitvavo request signature: hex HMAC-SHA256 of timestamp + method + path + body."""
    return hmac.new(secret.encode(), f"{timestamp_ms}{method}{path}{body}".encode(), hashlib.sha256).hexdigest()


def http_get(path: str, key: str | None = None, secret: str | None = None):
    """GET one endpoint and return the parsed JSON. Signed when a key is given. Only GET exists here."""
    import requests
    headers = {"User-Agent": "Plutus/1.0 (personal use)"}
    if key:
        ts = int(time.time() * 1000)
        headers.update({"Bitvavo-Access-Key": key, "Bitvavo-Access-Timestamp": str(ts),
                        "Bitvavo-Access-Signature": signature(secret, ts, "GET", path),
                        "Bitvavo-Access-Window": "10000"})
    try:
        r = requests.get(BASE_URL + path, headers=headers, timeout=30)
    except requests.RequestException as e:
        db.fail(f"could not reach Bitvavo: {type(e).__name__}", endpoint=path)
    if r.status_code != 200:
        try:
            answer = r.json()
            code, reason = answer.get("errorCode"), str(answer.get("error", ""))[:200]
        except (ValueError, AttributeError):
            code, reason = None, ""
        db.fail(f"Bitvavo answered HTTP {r.status_code}", endpoint=path, error_code=code, reason=reason,
                hint=ERROR_HINTS.get(code))
    try:
        return r.json()
    except ValueError:
        db.fail("Bitvavo gave an answer that is not JSON", endpoint=path)


def num(value, what: str) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"not a number in {what}: {value!r}")


def read_holdings(balance_rows, ticker_rows, staking_rows=()) -> tuple[Decimal, list[dict]]:
    """(EUR cash, [{symbol, quantity, staked, price, price_problem}]) from the API answers. Raises ValueError.

    price is None with price_problem "no_market" (no <SYMBOL>-EUR market), "no_price" (the market is there
    but Bitvavo states no price) or "unreadable". Only prices of coins held are read.
    """
    if not all(isinstance(x, (list, tuple)) for x in (balance_rows, ticker_rows, staking_rows)):
        raise ValueError("unexpected answer from Bitvavo: a list was expected")
    markets = {t["market"]: t.get("price") for t in ticker_rows if isinstance(t, dict) and t.get("market")}
    qty: dict[str, Decimal] = {}
    staked: dict[str, Decimal] = {}
    for rows, fields, into in ((balance_rows, ("available", "inOrder"), qty), (staking_rows, ("amount",), staked)):
        for b in rows:
            symbol = str(b.get("symbol", "")).strip().upper() if isinstance(b, dict) else ""
            if not symbol:
                raise ValueError("a balance row has no symbol")
            amount = sum((num(b.get(f, "0"), f"{symbol} {f}") for f in fields), ZERO)
            if amount < ZERO:
                raise ValueError(f"negative quantity for {symbol}")
            into[symbol] = into.get(symbol, ZERO) + amount
    cash, coins = qty.pop(CASH, ZERO) + staked.pop(CASH, ZERO), []
    for symbol in sorted(set(qty) | set(staked)):
        total = qty.get(symbol, ZERO) + staked.get(symbol, ZERO)
        if total <= ZERO:
            continue
        market, price, problem = f"{symbol}-{CASH}", None, None
        if market not in markets:
            problem = "no_market"
        elif markets[market] is None:
            problem = "no_price"
        else:
            try:
                price = num(markets[market], f"price of {market}")
            except ValueError:
                problem = "unreadable"
            if price is not None and price <= ZERO:
                price, problem = None, "no_price"
        coins.append({"symbol": symbol, "quantity": total, "staked": staked.get(symbol, ZERO), "price": price,
                      "price_problem": problem})
    return cash.quantize(Decimal("0.01")), coins


def ensure_account(conn) -> tuple[int, bool]:
    inst = conn.execute("SELECT id FROM institutions WHERE name = ?", (INSTITUTION,)).fetchone()
    inst_id = inst["id"] if inst else conn.execute(
        "INSERT INTO institutions(name, kind, country, created_at) VALUES (?, 'exchange', 'NL', ?)",
        (INSTITUTION, db.now_utc())).lastrowid
    acc = conn.execute("SELECT id FROM accounts WHERE institution_id = ? AND name = ?", (inst_id, ACCOUNT)).fetchone()
    if acc:
        return acc["id"], False
    return conn.execute(
        "INSERT INTO accounts(institution_id, name, kind, currency, sync_method, tax_wrapper, stale_after_days, "
        "created_at) VALUES (?, ?, 'crypto', ?, 'api', 'taxable', 7, ?)",
        (inst_id, ACCOUNT, CASH, db.now_utc())).lastrowid, True


def ensure_instrument(conn, symbol: str) -> int:
    row = conn.execute("SELECT id, asset_class FROM instruments WHERE symbol = ? AND currency = ?",
                       (symbol, CASH)).fetchone()
    if row is None:
        return conn.execute("INSERT INTO instruments(symbol, name, asset_class, currency) VALUES (?,?,'crypto',?)",
                            (symbol, symbol, CASH)).lastrowid
    if row["asset_class"] != "crypto":
        raise ValueError(f"{symbol} ({CASH}) is already in the ledger as {row['asset_class']}, not crypto; "
                         "give that instrument another symbol with tools/instrument.py before syncing")
    return row["id"]


def store(conn, cash: Decimal, coins: list[dict], as_of: str) -> dict:
    """Write the snapshot for as_of in one transaction. Returns what was written."""
    acc_id, created = ensure_account(conn)
    src = db.start_source(conn, "api", TOOL, BASE_URL + "/v2/balance", account_id=acc_id, note="balance snapshot")
    conn.execute("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?,?,?,?) "
                 "ON CONFLICT(account_id, as_of) DO UPDATE SET amount = excluded.amount, source_id = excluded.source_id",
                 (acc_id, as_of, str(cash), src))
    previous = conn.execute("SELECT MAX(as_of) AS d FROM positions WHERE account_id = ? AND as_of < ?",
                            (acc_id, as_of)).fetchone()["d"]
    before = {r["instrument_id"]: r["symbol"] for r in conn.execute(
        "SELECT p.instrument_id, n.symbol FROM positions p JOIN instruments n ON n.id = p.instrument_id "
        "WHERE p.account_id = ? AND p.as_of = ? AND CAST(p.quantity AS REAL) != 0", (acc_id, previous))}
    conn.execute("DELETE FROM positions WHERE account_id = ? AND as_of = ?", (acc_id, as_of))
    held = set()
    for c in coins:
        iid = ensure_instrument(conn, c["symbol"])
        held.add(iid)
        conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                     "VALUES (?,?,?,?,NULL,?)", (acc_id, iid, as_of, iu.plain(c["quantity"]), src))
        if c["price"] is not None:
            conn.execute("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (?,?,?,?,?) "
                         "ON CONFLICT(instrument_id, date) DO UPDATE SET close = excluded.close, "
                         "currency = excluded.currency, source_id = excluded.source_id",
                         (iid, as_of, iu.plain(c["price"]), CASH, src))
    gone = sorted(symbol for iid, symbol in before.items() if iid not in held)
    for iid in before:
        if iid not in held:
            conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                         "VALUES (?,?,?,'0',NULL,?)", (acc_id, iid, as_of, src))
    db.finish_source(conn, src, 1 + len(coins) + len(gone))
    return {"account_id": acc_id, "account_created": created, "source_id": src, "previous_snapshot": previous,
            "no_longer_held_since_previous": gone}


def main() -> None:
    p = db.base_parser(__doc__)
    p.allow_abbrev = False      # a flag counts only written out in full: "--key" or "--k" is not the owner's statement
    p.add_argument("--dry-run", action="store_true", help="read from Bitvavo and report, write nothing")
    p.add_argument("--key-is-view-only", action="store_true",
                   help="the owner's statement, once per key: record that the key in .env has the View right only at "
                        "Bitvavo (no trading, no withdrawals). Sends no request; with --dry-run records nothing")
    args = p.parse_args()
    from dotenv import dotenv_values, load_dotenv
    env = db.env_file()
    if env is not None:
        load_dotenv(env)
    key = os.environ.get("BITVAVO_API_KEY", "").strip()
    secret = os.environ.get("BITVAVO_API_SECRET", "").strip()
    missing = [n for n, v in (("BITVAVO_API_KEY", key), ("BITVAVO_API_SECRET", secret)) if not v]
    if missing:
        db.fail(" and ".join(missing) + " not set in .env; use a key with the View right only (no trading, no "
                f"withdrawals), which the owner then confirms once: {CONFIRM_COMMAND}")
    if args.key_is_view_only:
        # .env does not replace a key the shell already holds, and the daily job uses the key in .env. That is the
        # key the owner looked up, so it is the only one the statement is recorded (or previewed) for.
        if env is not None and (dotenv_values(env).get("BITVAVO_API_KEY") or "").strip() != key:
            db.fail("BITVAVO_API_KEY is set in this shell and is not the key in .env; nothing was recorded, because "
                    "the statement is about the key in .env, the one the daily job uses. Take it out of the shell "
                    "(unset BITVAVO_API_KEY BITVAVO_API_SECRET) and run this again")
        db.emit(confirm_view_only(key, args.dry_run))
        return
    confirmed = key_confirmation(key)
    if not confirmed["confirmed"]:          # rule 13: a key nobody vouched for is not used, not even to read
        stop_unconfirmed(confirmed)
    conn = db.connect(args.db)

    as_of = db.today()
    try:
        cash, coins = read_holdings(http_get("/v2/balance", key, secret), http_get("/v2/ticker/price"),
                                    http_get("/v2/stakingBalance", key, secret))
    except ValueError as exc:
        db.fail(str(exc))
    unpriced = [c["symbol"] for c in coins if c["price"] is None]
    result = {"as_of": as_of, "source": "api.bitvavo.com (balance, fixed staking; latest trade price per EUR market)",
              "dry_run": args.dry_run, "account": f"{INSTITUTION} / {ACCOUNT}",
              "key_check": {"confirmed_on": confirmed["confirmed_on"], "statement": confirmed["statement"],
                            "checked_with_bitvavo": False,
                            "rests_on": f"confirmed by the owner on {confirmed['confirmed_on']}; {NOT_REPORTED}"},
              "cash": {"currency": CASH, "amount": cash, "as_of": as_of},
              "positions": [{"symbol": c["symbol"], "quantity": iu.plain(c["quantity"]),
                             "of_which_fixed_staking": iu.plain(c["staked"]),
                             "price": None if c["price"] is None else iu.plain(c["price"]), "price_problem": c["price_problem"],
                             "price_currency": CASH if c["price"] is not None else None, "price_date": as_of}
                            for c in coins],
              "positions_count": len(coins), "without_price": unpriced}
    warnings = []
    if unpriced:
        warnings.append("No usable EUR price at Bitvavo for " + ", ".join(
            f"{c['symbol']} ({c['price_problem']})" for c in coins if c["price"] is None) + ": held but not valued. "
                        "Store a price by hand with tools/fetch_prices.py set, with a note saying where it came from.")
    if coins:
        warnings.append("Cost basis is unknown: a balance does not say what was paid. Gains for this account "
                        "cannot be stated.")
    warnings.append("Deposits, withdrawals and trades are not read, so tools/performance.py withholds gain and "
                    "returns while this account is in scope, and tools/reconcile.py cannot check it.")
    if not args.dry_run:
        try:
            result.update(store(conn, cash, coins, as_of))
            conn.commit()
        except Exception as exc:  # nothing half-written
            conn.rollback()
            db.fail(f"sync failed, nothing was written: {exc}")
    db.emit({**result, "warnings": warnings})


if __name__ == "__main__":
    main()
