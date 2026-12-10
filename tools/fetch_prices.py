#!/usr/bin/env python3
"""Load end-of-day prices into the prices table. A price is stored only when a source states it: never guessed.

Usage:
  python tools/fetch_prices.py csv --from-file prices.csv [--all] [--as-of YYYY-MM-DD] [--decimal-comma]
         [--date-format %d-%m-%Y] [--delimiter ';'] [--symbol-col ..] [--isin-col ..] [--date-col ..]
         [--close-col ..] [--currency-col ..] [--dry-run]
  python tools/fetch_prices.py eodhd [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--all] [--instrument WLD] [--dry-run]
  python tools/fetch_prices.py yahoo [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--all] [--instrument WLD] [--dry-run]
  python tools/fetch_prices.py set --instrument WLD --date YYYY-MM-DD --close 112.00 --note "broker app"
         [--currency EUR] [--allow-zero]

Providers:
  csv    a file with columns symbol and/or isin, date, close and optionally currency.
  eodhd  EODHD end-of-day API. Needs EODHD_API_KEY in .env. Uses instruments.price_symbol (EODHD format
         such as VWCE.XETRA, AAPL.US, BTC-EUR.CC); an instrument without one is skipped, not guessed.
         Stores the unadjusted close. London prices arrive in pence: set quote_factor 0.01 on the instrument.
  yahoo  Yahoo Finance public chart data. Free, no key, not an official API: it can change or stop without
         notice and its terms are for personal use. Uses instruments.price_symbol in Yahoo format (VUAA.DE,
         NVDA, NOKIA.HE, BTC-EUR); an instrument without one is skipped, not guessed. The answer states its
         own currency: a symbol quoted in another currency than the instrument is rejected. Closes arrive
         as single-precision numbers and are rounded to 7 significant digits. Yahoo adjusts old closes for
         later share splits; that is undone, so every date carries the price that was traded (the ledger
         records a split as its own transaction). While a market is open, and for half an hour after its
         scheduled end, the newest bar is the latest trade, not a close (listed under live_bars); the next
         run replaces it.
  set    one price typed in by hand, with a note saying where it came from.

One price_symbol per instrument: it is in the format of the provider you use.
Only instruments held on --as-of (default today) are loaded unless --all is given. The close is stored in
the instrument's own quote unit; a CSV row whose currency disagrees with the instrument is rejected.
Safe to repeat: identical prices are left alone, changed ones are updated and listed.
Output: JSON with rows inserted/updated/unchanged, skipped and rejected rows with the reason, and the
held instruments that still have no price.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import ROUND_HALF_EVEN, Context, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "fetch_prices.py"
EODHD_URL = "https://eodhd.com/api/eod/{symbol}"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_DIGITS = Context(prec=7, rounding=ROUND_HALF_EVEN)   # what a single-precision number can carry
YAHOO_SETTLE_SECONDS = 1800   # closing auction and delayed feed: a bar is final this long after the session end
PENCE = ("GBX", "GBp")
CSV_COLUMNS = {
    "symbol": ["symbol", "ticker"],
    "isin": ["isin"],
    "date": ["date", "datum"],
    "close": ["close", "price", "koers", "slotkoers"],
    "currency": ["currency", "ccy", "valuta"],
}
MAX_LISTED = 50


class Quote:
    """One price as a provider states it, before it is checked against the ledger."""

    def __init__(self, instrument_id: int, day: str, close: Decimal):
        self.instrument_id, self.day, self.close = instrument_id, day, close


def currency_problem(inst, stated: str) -> str | None:
    """Why a price stated in `stated` cannot be stored for this instrument (None when it can)."""
    pence_listing = inst["currency"] == "GBP" and Decimal(inst["quote_factor"]) == Decimal("0.01")
    if stated in PENCE:
        return None if pence_listing else (
            f"price is in pence but instrument {inst['id']} is quoted in {inst['currency']} "
            f"with quote_factor {inst['quote_factor']}")
    if stated.upper() != inst["currency"]:
        return f"price is in {stated} but the instrument is quoted in {inst['currency']}"
    if pence_listing:
        return "price is in GBP but the instrument expects pence (quote_factor 0.01)"
    return None


# ---------- provider: csv ----------

def read_csv_quotes(conn, args, allowed: set[int] | None) -> tuple[list[Quote], dict]:
    path = Path(args.from_file)
    if not path.is_file():
        db.fail(f"file not found: {path}")
    rows = ru.read_table(path, delimiter=args.delimiter)
    wanted = {k: list(v) for k, v in CSV_COLUMNS.items()}
    for key in wanted:
        given = getattr(args, f"{key}_col")
        if given:
            wanted[key] = [given]
    head, cols = ru.find_header(rows, wanted, [["symbol", "isin"], ["date"], ["close"]])
    quotes: list[Quote] = []
    rejected: list[dict] = []
    not_held: dict[str, int] = {}
    unknown: dict[str, int] = {}
    no_currency = 0
    for n, row in enumerate(rows[head + 1:], start=head + 2):
        if not any(str(c).strip() for c in row if c is not None):
            continue
        sym, isin = str(ru.cell(row, cols.get("symbol"))), str(ru.cell(row, cols.get("isin")))
        ccy = str(ru.cell(row, cols.get("currency")))
        key = isin or sym

        def reject(reason: str) -> None:
            rejected.append({"line": n, "instrument": key, "reason": reason})

        if not key:
            reject("no symbol or ISIN")
            continue
        found = ru.find_instruments(conn, key)
        if not found and isin and sym:
            found = ru.find_instruments(conn, sym)
        if not found:
            unknown[key] = unknown.get(key, 0) + 1
            continue
        if len(found) > 1 and ccy:  # several listings: the stated currency picks one
            listing_ccy = "GBP" if ccy in PENCE else ccy.upper()
            found = [r for r in found if r["currency"] == listing_ccy] or found
        if len(found) > 1:
            reject(f"matches {len(found)} listings ({', '.join(r['currency'] for r in found)}); "
                   "add a currency column")
            continue
        inst = found[0]
        if ccy:
            problem = currency_problem(inst, ccy)
            if problem:
                reject(problem)
                continue
        raw_date = ru.cell(row, cols["date"])
        try:
            day = (datetime.strptime(str(raw_date), args.date_format).date().isoformat()
                   if args.date_format else datetime.fromisoformat(str(raw_date)).date().isoformat())
        except ValueError:
            reject(f"bad date {raw_date!r}")
            continue
        try:
            close = ru.to_decimal(ru.cell(row, cols["close"]), decimal_comma=args.decimal_comma)
        except ValueError as e:
            reject(f"bad close: {e}")
            continue
        if close <= 0:
            reject(f"close {close} is not a positive price")
            continue
        if allowed is not None and inst["id"] not in allowed:
            label = inst["symbol"] or inst["isin"]
            not_held[label] = not_held.get(label, 0) + 1
            continue
        if not ccy:
            no_currency += 1
        quotes.append(Quote(inst["id"], day, close))
    info = {"source": path.name, "rejected": rejected, "skipped_not_held": not_held,
            "unknown_instruments": unknown, "rows_without_currency": no_currency, "path": path}
    return quotes, info


# ---------- provider: eodhd ----------

def parse_eodhd(text: str) -> list[tuple[str, Decimal]]:
    """[(date, unadjusted close)] from an EODHD /api/eod JSON answer. Numbers are read as Decimal."""
    data = json.loads(text, parse_float=Decimal, parse_int=Decimal)
    if not isinstance(data, list):
        raise ValueError("unexpected answer (not a list of daily bars)")
    out = []
    for bar in data:
        if not isinstance(bar, dict) or "date" not in bar or "close" not in bar:
            raise ValueError("a bar has no date or close")
        day = datetime.fromisoformat(str(bar["date"])).date().isoformat()
        close = bar["close"]
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            continue  # a missing or zero close is not a price
        out.append((day, close))
    return out


def http_get_eodhd(symbol: str, params: dict) -> tuple[int, str]:
    """(status, body). Errors are reported without the URL so the API token can never be printed."""
    import requests
    try:
        r = requests.get(EODHD_URL.format(symbol=requests.utils.quote(symbol, safe=".-")), params=params,
                         timeout=60)
    except requests.RequestException as e:
        return 0, type(e).__name__
    return r.status_code, r.text


def fetch_eodhd_quotes(conn, args, instruments, as_of: str, http_get=http_get_eodhd) -> tuple[list[Quote], dict]:
    from dotenv import load_dotenv
    if db.env_file() is not None:
        load_dotenv(db.env_file())
    key = os.environ.get("EODHD_API_KEY", "").strip()
    if not key:
        db.fail("EODHD_API_KEY is not set in .env; use the csv provider or the set subcommand instead")
    end = ru.parse_date(args.date_to, "--to") if args.date_to else as_of
    quotes: list[Quote] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    fetched: list[dict] = []
    for inst in instruments:
        label = inst["symbol"] or inst["isin"]
        symbol = inst["price_symbol"] or (inst["symbol"] if inst["symbol"] and "." in inst["symbol"] else None)
        if not symbol:
            skipped.append({"instrument": label, "reason": "no price_symbol; set one in EODHD format "
                            "(e.g. VWCE.XETRA) with tools/instrument.py update"})
            continue
        if args.date_from:
            start = ru.parse_date(args.date_from, "--from")
        else:
            last = conn.execute("SELECT MAX(date) AS d FROM prices WHERE instrument_id = ? AND date <= ?",
                                (inst["id"], end)).fetchone()["d"]
            start = ru.add_days(last, 1) if last else ru.add_days(end, -30)
        if start > end:
            fetched.append({"instrument": label, "price_symbol": symbol, "bars": 0, "note": "already up to date"})
            continue
        status, body = http_get(symbol, {"api_token": key, "fmt": "json", "from": start, "to": end})
        if status != 200:
            errors.append({"instrument": label, "price_symbol": symbol,
                           "error": f"HTTP {status}" if status else f"network error ({body})"})
            continue
        try:
            bars = parse_eodhd(body)
        except ValueError as e:
            errors.append({"instrument": label, "price_symbol": symbol, "error": f"unreadable answer: {e}"})
            continue
        quotes += [Quote(inst["id"], d, c) for d, c in bars if start <= d <= end]
        fetched.append({"instrument": label, "price_symbol": symbol, "from": start, "to": end, "bars": len(bars)})
    return quotes, {"source": "eodhd.com/api/eod", "skipped": skipped, "errors": errors, "fetched": fetched}


# ---------- provider: yahoo ----------

def parse_yahoo(text: str, now: int) -> tuple[dict, list[tuple[str, Decimal]], str | None]:
    """(meta, [(date, close)], live_date) from a Yahoo chart answer for interval=1d.

    A bar's date is the trading day at the exchange: the bar time in the exchange's own time zone, so bars
    on both sides of a daylight-saving change get the right day. Closes before a split are multiplied back
    to the traded price. live_date is the date of the newest bar while it can still change at `now` (epoch
    seconds), else None.
    """
    data = json.loads(text, parse_float=Decimal, parse_int=Decimal)
    chart = data.get("chart") if isinstance(data, dict) else None
    if not isinstance(chart, dict) or not chart.get("result"):
        reason = ((chart or {}).get("error") or {}).get("description") if isinstance(chart, dict) else None
        raise ValueError(str(reason or "no chart result")[:200])
    res = chart["result"][0]
    meta = res.get("meta") or {}
    if not meta.get("currency"):
        raise ValueError("the answer does not state a currency")
    offset = int(meta.get("gmtoffset") or 0)
    try:
        zone = ZoneInfo(str(meta.get("exchangeTimezoneName") or ""))
    except (ValueError, OSError):   # no or unknown zone name: the single offset of the answer
        zone = timezone(timedelta(seconds=offset))

    def local_day(ts) -> str:
        return datetime.fromtimestamp(int(ts), zone).date().isoformat()

    splits = []   # (date the split took effect, factor that turns an adjusted earlier close into the traded one)
    for sp in ((res.get("events") or {}).get("splits") or {}).values():
        num_, den = sp.get("numerator"), sp.get("denominator")
        if not all(isinstance(x, Decimal) and x.is_finite() and x > 0 for x in (num_, den)):
            raise ValueError("a split in the answer has no usable ratio")
        splits.append((local_day(sp["date"]), num_ / den))
    stamps = res.get("timestamp") or []
    closes = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
    if len(stamps) != len(closes):
        raise ValueError("dates and closes do not line up")
    bars: dict[str, Decimal] = {}
    for ts, close in zip(stamps, closes):
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            continue  # no trade that day: not a price
        day = local_day(ts)
        for split_day, factor in splits:
            if day < split_day:
                close = close * factor
        close = YAHOO_DIGITS.plus(close).normalize()
        if close > 0:
            bars[day] = close
    session_end = ((meta.get("currentTradingPeriod") or {}).get("regular") or {}).get("end")
    newest = max(bars) if bars else None
    final = session_end is not None and now >= int(session_end) + YAHOO_SETTLE_SECONDS
    live = newest if newest == local_day(now) and not final else None
    info = {"currency": str(meta["currency"]), "name": meta.get("longName") or meta.get("shortName"),
            "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"), "type": meta.get("instrumentType")}
    return info, sorted(bars.items()), live


def http_get_yahoo(symbol: str, params: dict) -> tuple[int, str]:
    import requests
    try:
        r = requests.get(YAHOO_URL.format(symbol=requests.utils.quote(symbol, safe=".-=^")), params=params,
                         timeout=60, headers={"User-Agent": "Mozilla/5.0 (Plutus; personal use)"})
    except requests.RequestException as e:
        return 0, type(e).__name__
    return r.status_code, r.text


def fetch_yahoo_quotes(conn, args, instruments, as_of: str, http_get=http_get_yahoo,
                       now: int | None = None) -> tuple[list[Quote], dict]:
    now = int(time.time()) if now is None else now
    end = ru.parse_date(args.date_to, "--to") if args.date_to else as_of
    quotes: list[Quote] = []
    skipped, errors, fetched, live_bars = [], [], [], []
    for inst in instruments:
        label = inst["symbol"] or inst["isin"]
        symbol = inst["price_symbol"]
        if not symbol:
            skipped.append({"instrument": label, "reason": "no price_symbol; set one in Yahoo format "
                            "(e.g. VUAA.DE) with tools/instrument.py update"})
            continue
        if args.date_from:
            start = ru.parse_date(args.date_from, "--from")
        else:
            last = conn.execute("SELECT MAX(date) AS d FROM prices WHERE instrument_id = ? AND date <= ?",
                                (inst["id"], end)).fetchone()["d"]
            start = last if last else ru.add_days(end, -30)   # from the last stored day: it may have been live
        if start > end:
            db.fail("--from is after --to")
        epoch = lambda d: int(datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp())
        # one day of margin on both sides: bar times are exchange-local, the dates here are not
        status, body = http_get(symbol, {"period1": epoch(ru.add_days(start, -1)),
                                         "period2": epoch(ru.add_days(end, 2)), "interval": "1d",
                                         "events": "split"})
        if status != 200:
            errors.append({"instrument": label, "price_symbol": symbol,
                           "error": f"HTTP {status}" if status else f"network error ({body})"})
            continue
        try:
            meta, bars, live = parse_yahoo(body, now)
        except (ValueError, TypeError, AttributeError) as e:
            errors.append({"instrument": label, "price_symbol": symbol, "error": f"unreadable answer: {e}"})
            continue
        problem = currency_problem(inst, meta["currency"])
        if problem:
            errors.append({"instrument": label, "price_symbol": symbol, "error": problem, "source_name": meta["name"]})
            continue
        kept = [(d, c) for d, c in bars if start <= d <= end]
        quotes += [Quote(inst["id"], d, c) for d, c in kept]
        if live and any(d == live for d, _ in kept):
            live_bars.append({"instrument": label, "date": live})
        fetched.append({"instrument": label, "price_symbol": symbol, "source_name": meta["name"],
                        "source_exchange": meta["exchange"], "source_type": meta["type"],
                        "from": start, "to": end, "bars": len(kept)})
    return quotes, {"source": "query1.finance.yahoo.com/v8/finance/chart", "skipped": skipped, "errors": errors,
                    "fetched": fetched, "live_bars": live_bars}


# ---------- storing ----------

def store(conn, quotes: list[Quote], *, kind: str, ref: str, path: Path | None, note: str | None,
          dry_run: bool) -> dict:
    """Upsert quotes. The last quote wins when a file repeats an instrument/date."""
    latest = {(q.instrument_id, q.day): q.close for q in quotes if q.close > 0 or kind == "manual"}
    inst = {r["id"]: r for r in conn.execute("SELECT * FROM instruments")}
    inserts, updates, unchanged = [], [], 0
    for (iid, day), close in sorted(latest.items()):
        old = conn.execute("SELECT close FROM prices WHERE instrument_id = ? AND date = ?", (iid, day)).fetchone()
        if old is None:
            inserts.append((iid, day, close))
        elif Decimal(old["close"]) != close:
            updates.append((iid, day, close, old["close"]))
        else:
            unchanged += 1
    source_id = None
    if (inserts or updates) and not dry_run:
        if path is not None:
            source_id = ru.file_source(conn, TOOL, path, note=note)
        else:
            source_id = db.start_source(conn, kind, TOOL, ref, note=note)
        conn.executemany("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (?,?,?,?,?)",
                         [(i, d, ru.dec_str(c), inst[i]["currency"], source_id) for i, d, c in inserts])
        conn.executemany("UPDATE prices SET close = ?, currency = ?, source_id = ? WHERE instrument_id = ? AND date = ?",
                         [(ru.dec_str(c), inst[i]["currency"], source_id, i, d) for i, d, c, _ in updates])
        db.finish_source(conn, source_id, len(inserts) + len(updates))
        conn.commit()
    per: dict[int, dict] = {}
    for (iid, day), close in latest.items():
        e = per.setdefault(iid, {"instrument": inst[iid]["symbol"] or inst[iid]["isin"], "instrument_id": iid,
                                 "currency": inst[iid]["currency"], "rows": 0, "first_date": day,
                                 "last_date": day, "last_close": close})
        e["rows"] += 1
        e["first_date"] = min(e["first_date"], day)
        if day >= e["last_date"]:
            e["last_date"], e["last_close"] = day, close
    return {
        "dry_run": dry_run, "source_id": source_id,
        "inserted": len(inserts), "updated": len(updates), "unchanged": unchanged,
        "changed_prices": [{"instrument": inst[i]["symbol"] or inst[i]["isin"], "date": d, "old": old,
                            "new": ru.dec_str(c)} for i, d, c, old in updates[:MAX_LISTED]],
        "instruments": sorted(per.values(), key=lambda e: e["instrument"] or ""),
    }


def held_without_price(conn, as_of: str) -> list[dict]:
    from tools.lib import valuation
    seen, out = set(), []
    for ln in valuation.holdings(conn, as_of):
        if ln["type"] == "position" and "price" in ln["missing"] and ln["instrument_id"] not in seen:
            seen.add(ln["instrument_id"])
            out.append({"instrument": ln["label"], "instrument_id": ln["instrument_id"], "isin": ln["isin"]})
    return out


def target_instruments(conn, args, as_of: str) -> list:
    rows = conn.execute("SELECT * FROM instruments ORDER BY id").fetchall()
    if getattr(args, "instrument", None):
        return [ru.resolve_instrument(conn, args.instrument)]
    if args.all:
        return rows
    held = ru.held_instrument_ids(conn, as_of)
    return [r for r in rows if r["id"] in held]


def cmd_set(conn, args) -> dict:
    inst = ru.resolve_instrument(conn, args.instrument, ru.parse_currency(args.currency) if args.currency else None)
    day = ru.parse_date(args.date, "--date")
    close = ru.cli_decimal(args.close, "--close")
    if close < 0 or (close == 0 and not args.allow_zero):
        db.fail("--close must be a positive price (pass --allow-zero to record a worthless holding as 0)")
    if not args.note.strip():
        db.fail("--note is required: say where this price came from")
    out = store(conn, [Quote(inst["id"], day, close)], kind="manual",
                ref=f"manual price {inst['symbol'] or inst['isin']} {day}", path=None, note=args.note.strip(),
                dry_run=False)
    out.update({"provider": "set", "note": args.note.strip()})
    return out


def main() -> None:
    p = db.base_parser(__doc__)
    sub = p.add_subparsers(dest="provider", required=True)
    sp = sub.add_parser("csv", help="load prices from a CSV file")
    sp.add_argument("--from-file", required=True)
    sp.add_argument("--decimal-comma", action="store_true", help="numbers look like 1.234,56")
    sp.add_argument("--date-format", help="strptime format when dates are not ISO, e.g. %%d-%%m-%%Y")
    sp.add_argument("--delimiter", help="column separator (default: detected)")
    for c in CSV_COLUMNS:
        sp.add_argument(f"--{c}-col", help=f"header of the {c} column (default: detected)")
    sp = sub.add_parser("eodhd", help="download from EODHD (needs EODHD_API_KEY in .env)")
    sp.add_argument("--from", dest="date_from", help="first date (default: day after the last stored price, "
                                                      "or 30 days back when there is none)")
    sp.add_argument("--to", dest="date_to", help="last date (default: --as-of)")
    sp.add_argument("--instrument", help="only this instrument (symbol, ISIN or id)")
    sp = sub.add_parser("yahoo", help="download from Yahoo Finance public chart data (free, no key, unofficial)")
    sp.add_argument("--from", dest="date_from", help="first date (default: the last stored price date, "
                                                      "or 30 days back when there is none)")
    sp.add_argument("--to", dest="date_to", help="last date (default: --as-of)")
    sp.add_argument("--instrument", help="only this instrument (symbol, ISIN or id)")
    for name in ("csv", "eodhd", "yahoo"):
        s = sub.choices[name]
        s.add_argument("--all", action="store_true", help="include instruments that are not currently held")
        s.add_argument("--as-of", default=db.today(), help="date that decides what is 'held' (default: today)")
        s.add_argument("--dry-run", action="store_true", help="read and compare, write nothing")
    sp = sub.add_parser("set", help="store one price by hand")
    sp.add_argument("--instrument", required=True, help="symbol, ISIN or id")
    sp.add_argument("--currency", help="pick the listing when the symbol exists in several currencies")
    sp.add_argument("--date", required=True)
    sp.add_argument("--close", required=True)
    sp.add_argument("--note", required=True, help="where the price came from")
    sp.add_argument("--allow-zero", action="store_true")
    for s in sub.choices.values():
        ru.add_db_arg(s)
    args = p.parse_args()
    conn = db.connect(args.db)

    if args.provider == "set":
        out = cmd_set(conn, args)
        as_of = db.today()
    else:
        as_of = ru.parse_date(args.as_of, "--as-of")
        targets = target_instruments(conn, args, as_of)
        if args.provider == "csv":
            allowed = None if args.all else {r["id"] for r in targets}
            quotes, info = read_csv_quotes(conn, args, allowed)
            path = info.pop("path")
            out = store(conn, quotes, kind="file", ref=path.name, path=path, note="prices from CSV",
                        dry_run=args.dry_run)
            info["rejected_count"] = len(info["rejected"])
            info["rejected"] = info["rejected"][:MAX_LISTED]
        elif args.provider == "yahoo":
            quotes, info = fetch_yahoo_quotes(conn, args, targets, as_of)
            out = store(conn, quotes, kind="api", ref=info["source"], path=None,
                        note="Yahoo Finance chart, close as traded (splits undone); newest bar may be the latest trade",
                        dry_run=args.dry_run)
        else:
            quotes, info = fetch_eodhd_quotes(conn, args, targets, as_of)
            out = store(conn, quotes, kind="api", ref=info["source"], path=None,
                        note="EODHD end-of-day, unadjusted close", dry_run=args.dry_run)
        out.update({"provider": args.provider, "scope": "all instruments" if args.all else f"held on {as_of}",
                    **info})
    out["as_of"] = as_of
    out["held_without_price"] = held_without_price(conn, as_of)
    db.emit(out)


if __name__ == "__main__":
    main()
