#!/usr/bin/env python3
"""Store the net worth of a date in the snapshots table (the history behind every trend chart).

Usage:
  python tools/snapshot_net_worth.py [--as-of YYYY-MM-DD] [--allow-incomplete] [--dry-run]
  python tools/snapshot_net_worth.py --backfill FROM TO [--freq month-end|daily] [--allow-incomplete] [--dry-run]

The numbers come from the shared valuation code, so a snapshot always equals tools/net_worth.py for that
date. One row per date; running again replaces the row only when a number changed (later imports can
improve an old date). A date on which something cannot be valued (missing price, FX rate or valuation) is
refused, because a silently understated net worth would poison the history. With --allow-incomplete it is
stored anyway, and breakdown_json records "complete": false plus the list of unvalued items.
Dates with no data at all are skipped, and dates in the future are refused.
--backfill stores every month end (default) or every day from FROM to TO inclusive.
Output: JSON with one result per date (stored / unchanged / refused / skipped) and the totals.
Exit code 1 when a single date is refused; a backfill reports refused dates and still exits 0.
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

MAX_DATES = 4000


def month_ends(start: str, end: str) -> list[str]:
    """Last calendar day of every month that falls inside [start, end]."""
    out = []
    d = date.fromisoformat(start).replace(day=1)
    last = date.fromisoformat(end)
    while d <= last:
        nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        me = nxt - timedelta(days=1)
        if start <= me.isoformat() <= end:
            out.append(me.isoformat())
        d = nxt
    return out


def every_day(start: str, end: str) -> list[str]:
    d, last, out = date.fromisoformat(start), date.fromisoformat(end), []
    while d <= last:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def snapshot(conn, as_of: str, *, allow_incomplete: bool, dry_run: bool) -> dict:
    """Value one date and upsert it. Returns a result dict with a `status`."""
    lines = valuation.holdings(conn, as_of)
    # An asset bought after this date is not a gap in this date's net worth. valuation lists it as
    # "missing valuation"; it adds nothing to the totals either way, so leaving it out keeps the totals
    # equal to net_worth.py and only stops it from blocking the backfill of earlier dates.
    later = {r["id"] for r in conn.execute(
        "SELECT id FROM manual_assets WHERE acquired_date IS NOT NULL AND acquired_date > ?", (as_of,))}
    lines = [ln for ln in lines if not (ln["type"] == "manual" and ln["value_base"] is None
                                        and ln["missing"] == ["valuation"] and ln["manual_asset_id"] in later)]
    if not lines:
        return {"as_of": as_of, "status": "skipped", "reason": "no accounts, balances or assets on this date"}
    s = valuation.summarize(lines, db.base_currency(conn), as_of)
    result = {"as_of": as_of, "base_currency": s["base_currency"], "assets": s["assets"],
              "liabilities": s["liabilities"], "net_worth": s["net_worth"], "complete": s["complete"],
              "unvalued": s["unvalued"], "stale_count": len(s["stale"])}
    if not s["complete"] and not allow_incomplete:
        return {**result, "status": "refused",
                "reason": f"{len(s['unvalued'])} item(s) cannot be valued; fix them (see tools/data_quality.py) "
                          "or pass --allow-incomplete to store the understated total with the gap recorded"}
    breakdown = json.dumps({
        "complete": s["complete"], "unvalued": s["unvalued"], "stale": s["stale"], "line_count": len(lines),
        "by_asset_class": s["by_asset_class"], "by_account": s["by_account"], "by_currency": s["by_currency"],
    }, default=str, sort_keys=True, ensure_ascii=False)
    new = (s["base_currency"], str(s["assets"]), str(s["liabilities"]), str(s["net_worth"]), breakdown)
    old = conn.execute("SELECT * FROM snapshots WHERE as_of = ?", (as_of,)).fetchone()
    if old is not None and (old["base_currency"], old["assets"], old["liabilities"], old["net_worth"],
                            old["breakdown_json"]) == new:
        return {**result, "status": "unchanged"}
    if old is not None:
        result["previous_net_worth"] = valuation.q2(valuation.D(old["net_worth"]))
    if not dry_run:
        conn.execute(
            "INSERT INTO snapshots(as_of, base_currency, assets, liabilities, net_worth, breakdown_json, created_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(as_of) DO UPDATE SET base_currency = excluded.base_currency, "
            "assets = excluded.assets, liabilities = excluded.liabilities, net_worth = excluded.net_worth, "
            "breakdown_json = excluded.breakdown_json, created_at = excluded.created_at",
            (as_of, *new, db.now_utc()))
    verb = "updated" if old is not None else "stored"
    return {**result, "status": f"would be {verb}" if dry_run else verb}


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", help="date to snapshot (default: today)")
    p.add_argument("--backfill", nargs=2, metavar=("FROM", "TO"), help="snapshot a range of dates")
    p.add_argument("--freq", choices=("month-end", "daily"), default="month-end",
                   help="which dates of the backfill range (default: month-end)")
    p.add_argument("--allow-incomplete", action="store_true",
                   help="store even when something is unvalued; the gap is recorded in breakdown_json")
    p.add_argument("--dry-run", action="store_true", help="compute and compare, write nothing")
    args = p.parse_args()
    if args.as_of and args.backfill:
        db.fail("use either --as-of or --backfill, not both")
    conn = db.connect(args.db)
    today = db.today()

    if args.backfill:
        start, end = ru.parse_date(args.backfill[0], "FROM"), ru.parse_date(args.backfill[1], "TO")
        if start > end:
            db.fail("FROM is after TO")
        if end > today:
            db.fail(f"TO is in the future (today is {today}); a snapshot needs data that exists")
        dates = month_ends(start, end) if args.freq == "month-end" else every_day(start, end)
        if len(dates) > MAX_DATES:
            db.fail(f"{len(dates)} dates is more than the limit of {MAX_DATES}; use a shorter range or month-end")
    else:
        as_of = ru.parse_date(args.as_of, "--as-of") if args.as_of else today
        if as_of > today:
            db.fail(f"--as-of is in the future (today is {today}); a snapshot needs data that exists")
        dates = [as_of]

    results = [snapshot(conn, d, allow_incomplete=args.allow_incomplete, dry_run=args.dry_run) for d in dates]
    conn.commit()

    if not args.backfill:
        r = results[0]
        if r["status"] == "refused":
            db.fail(r["reason"], **{k: v for k, v in r.items() if k not in ("status", "reason")})
        db.emit({**r, "dry_run": args.dry_run})
        return
    count = lambda *names: sum(1 for r in results if r["status"].removeprefix("would be ") in names)  # noqa: E731
    db.emit({
        "backfill": {"from": start, "to": end, "freq": args.freq, "dates": len(dates)},
        "dry_run": args.dry_run,
        "stored": count("stored"), "updated": count("updated"), "unchanged": count("unchanged"),
        "refused": count("refused"), "skipped_no_data": count("skipped"),
        "incomplete_stored": sum(1 for r in results if r.get("complete") is False and r["status"] != "refused"),
        "all_stored": count("refused") == 0,
        "refused_dates": [{"as_of": r["as_of"], "unvalued": r["unvalued"]} for r in results if r["status"] == "refused"],
        "snapshots": [{k: r.get(k) for k in ("as_of", "status", "assets", "liabilities", "net_worth", "complete")}
                      for r in results if r["status"] != "skipped"],
    })


if __name__ == "__main__":
    main()
