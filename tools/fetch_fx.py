#!/usr/bin/env python3
"""Load ECB euro foreign exchange reference rates into fx_rates (1 EUR = rate units of the currency).

Usage:
  python tools/fetch_fx.py                       # last 90 days from the ECB
  python tools/fetch_fx.py --full                # full history since 1999 from the ECB
  python tools/fetch_fx.py --from-file ecb.xml   # offline: a saved eurofxref XML file
  python tools/fetch_fx.py --list                # read-only: the currencies the ledger can convert
  options: [--currencies USD,GBP] [--since YYYY-MM-DD] [--dry-run] [--db PATH]

Source: https://www.ecb.europa.eu/stats/eurofxref/ (official daily reference rates, published around
16:00 CET on TARGET business days; no rate on weekends and holidays, valuation uses the latest earlier one).
Safe to repeat: a rate already stored with the same value is left alone; a changed value is updated and
counted. Output: JSON with the date range, rows inserted/updated/unchanged, the latest rate date, and
any currency used in the ledger that still has no rate.
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "fetch_fx.py"
URL_90D = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"
URL_FULL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.xml"


def parse_ecb_xml(data: bytes) -> tuple[dict[str, dict[str, Decimal]], list[str]]:
    """{date: {currency: rate}} from an ECB eurofxref file, plus a list of entries that were rejected.

    The file is a 'Cube' tree: <Cube time="2026-10-09"><Cube currency="USD" rate="1.0954"/>...</Cube>.
    """
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("file contains a DOCTYPE or entity declaration; this is not an ECB rates file")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"not valid XML: {e}") from e
    rates: dict[str, dict[str, Decimal]] = {}
    rejected: list[str] = []
    for day in root.iter():
        if not day.tag.endswith("Cube") or "time" not in day.attrib:
            continue
        try:
            d = date.fromisoformat(day.attrib["time"]).isoformat()
        except ValueError:
            rejected.append(f"bad date {day.attrib['time']!r}")
            continue
        for c in day:
            ccy, raw = c.attrib.get("currency", ""), c.attrib.get("rate", "")
            try:
                rate = ru.to_decimal(raw)
            except ValueError:
                rejected.append(f"{d} {ccy}: bad rate {raw!r}")
                continue
            if not ru.CCY_RE.match(ccy) or rate <= 0:
                rejected.append(f"{d} {ccy!r}: rate {raw!r}")
                continue
            rates.setdefault(d, {})[ccy] = rate
    if not rates:
        raise ValueError("no <Cube time=...> entries found; this is not an ECB eurofxref file")
    return rates, rejected


def download(url: str) -> bytes:
    import requests
    try:
        r = requests.get(url, timeout=60, headers={"User-Agent": "Plutus/1.0 (personal use)"})
    except requests.RequestException as e:
        db.fail(f"could not reach the ECB: {type(e).__name__}", url=url)
    if r.status_code != 200:
        db.fail(f"ECB answered HTTP {r.status_code}", url=url)
    return r.content


def ledger_currencies(conn) -> set[str]:
    rows = conn.execute("SELECT currency FROM accounts UNION SELECT currency FROM instruments "
                        "UNION SELECT currency FROM manual_assets UNION SELECT currency FROM goals").fetchall()
    return {r["currency"] for r in rows} | {db.base_currency(conn)}


def list_currencies(conn) -> None:
    """The currencies an amount can be converted from: EUR (the reference), the base currency, and every
    currency with at least one stored rate, each with the date of its latest rate."""
    latest = {r["quote"].upper(): r["latest"] for r in conn.execute(
        "SELECT quote, MAX(date) AS latest FROM fx_rates GROUP BY quote")}
    base = db.base_currency(conn)
    codes = sorted({"EUR", base} | set(latest))
    db.emit({"base_currency": base,
             "currencies": [{"code": c, "latest_rate_date": latest.get(c),
                             "note": "reference currency" if c == "EUR" else None} for c in codes]})


def main() -> None:
    p = db.base_parser(__doc__)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--full", action="store_true", help="download the full history instead of 90 days")
    g.add_argument("--from-file", help="read a saved ECB XML file instead of downloading")
    g.add_argument("--list", action="store_true",
                   help="read-only: list EUR, the base currency and every currency with a stored rate")
    p.add_argument("--currencies", help="comma-separated list to keep (default: all in the file)")
    p.add_argument("--since", help="ignore rates before this date")
    p.add_argument("--dry-run", action="store_true", help="parse and compare, write nothing")
    args = p.parse_args()
    conn = db.connect(args.db)
    if args.list:
        return list_currencies(conn)
    since = ru.parse_date(args.since, "--since") if args.since else None
    wanted = None
    if args.currencies:
        wanted = {ru.parse_currency(c, "--currencies") for c in args.currencies.split(",") if c.strip()}
        wanted.discard("EUR")  # EUR is the reference currency: always 1, never stored

    if args.from_file:
        path = Path(args.from_file)
        if not path.is_file():
            db.fail(f"file not found: {path}")
        data, origin = path.read_bytes(), path.name
    else:
        origin = URL_FULL if args.full else URL_90D
        data = download(origin)
    try:
        rates, rejected = parse_ecb_xml(data)
    except ValueError as e:
        db.fail(str(e), source=origin)

    new = {(d, c): r for d, per_day in rates.items() if not since or d >= since
           for c, r in per_day.items() if wanted is None or c in wanted}
    in_file = {c for per_day in rates.values() for c in per_day}
    not_in_file = sorted(wanted - in_file) if wanted else []
    if not new:
        db.fail("nothing to load after applying --since/--currencies", source=origin,
                file_dates=[min(rates), max(rates)], currencies_not_in_file=not_in_file)

    dates = sorted({d for d, _ in new})
    stored = {(r["date"], r["quote"]): Decimal(r["rate"]) for r in conn.execute(
        "SELECT date, quote, rate FROM fx_rates WHERE date >= ? AND date <= ?", (dates[0], dates[-1]))}
    inserts = [(d, c, ru.dec_str(r)) for (d, c), r in new.items() if (d, c) not in stored]
    updates = [(d, c, ru.dec_str(r), ru.dec_str(stored[(d, c)])) for (d, c), r in new.items()
               if (d, c) in stored and stored[(d, c)] != r]
    unchanged = len(new) - len(inserts) - len(updates)

    source_id = None
    if (inserts or updates) and not args.dry_run:
        if args.from_file:
            source_id = ru.file_source(conn, TOOL, path, note="ECB euro reference rates")
        else:
            source_id = db.start_source(conn, "api", TOOL, origin, note="ECB euro reference rates")
        conn.executemany("INSERT INTO fx_rates(date, quote, rate, source_id) VALUES (?,?,?,?)",
                         [(d, c, r, source_id) for d, c, r in inserts])
        conn.executemany("UPDATE fx_rates SET rate = ?, source_id = ? WHERE date = ? AND quote = ?",
                         [(r, source_id, d, c) for d, c, r, _ in updates])
        db.finish_source(conn, source_id, len(inserts) + len(updates))
        conn.commit()

    have = {r["quote"] for r in conn.execute("SELECT DISTINCT quote FROM fx_rates")}
    if args.dry_run:
        have |= {c for _, c in new}
    latest = dates[-1]
    db.emit({
        "source": origin,
        "dry_run": args.dry_run,
        "source_id": source_id,
        "first_date": dates[0],
        "latest_date": latest,
        "days": len(dates),
        "currencies": sorted({c for _, c in new}),
        "inserted": len(inserts),
        "updated": len(updates),
        "unchanged": unchanged,
        "changed_rates": [{"date": d, "currency": c, "old": old, "new": r} for d, c, r, old in updates[:50]],
        "latest_rates": {c: ru.dec_str(r) for (d, c), r in sorted(new.items()) if d == latest},
        "currencies_not_in_file": not_in_file,
        "rejected": rejected[:50],
        "ledger_currencies_without_rate": sorted(ledger_currencies(conn) - have - {"EUR"}),
    })


if __name__ == "__main__":
    main()
