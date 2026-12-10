#!/usr/bin/env python3
"""What matters today: today's Radar results, dates due soon, stale data, large price moves on what you hold
and the largest blind spots, in one ranked list. Built by code; silent when there is nothing.

Usage: python tools/today.py [--as-of YYYY-MM-DD] [--within 14] [--move-pct 5] [--move-days 7] [--top 3]
                             [--level full|totals] [--radars-dir DIR] [--db PATH]

Where each line comes from (every line carries its date and its source):
  radar     radar_runs: the newest stored run of each Radar for --as-of that found something or could not
            run. A result the owner marked 'dismissed' (table radar_triage, same slug and fingerprint) is
            left out; 'kept' and 'adviser' stay and show that status; no mark = 'new'.
  date      tools/dates.py list --within N: dates that have passed but still matter (overdue) and dates due
            within N days (default 14).
  move      a held instrument whose newest price (dated within --move-days of --as-of) differs from the
            price before it by at least --move-pct percent (default 5). euro = the price effect on what is
            held now: value x (new price - previous price) / new price, the value from
            tools/lib/valuation.holdings, all accounts together.
  finding   the --top (default 3) largest findings of tools/health_check.py (blind spots, with euro size).
  data_gaps (not ranked, always first) stale or missing data of severity high or medium, from
            tools/health_check.py (which takes it from tools/data_quality.py), and results it marks incomplete.
Ranking rule:
  1. 'now' group, before everything else: a Radar that could not run, Radar results (new, then adviser,
     then kept), dates that have passed, and dates due within 7 days (soonest first). These need a look
     whatever their size, and most have no euro amount; none is given a made-up one.
  2. 'by_amount' group: every line with a euro amount, largest first (by absolute amount).
  3. 'later' group: dates due later in the window, soonest first.
  system    (not ranked, after data_gaps; only when --as-of is today, because it is about now, not about a date)
            the state of the system itself: the daily job is not installed, has not finished a run for more
            than 36 hours, or its last run failed at a step (tools/schedule.py status, from the heartbeat);
            no alert channel has a value in .env, so Radar results and job failures reach nobody; prices
            are stale or missing while no daily price source is switched on. Which settings have a value is
            read, never a value. A system that cannot refresh, check or tell you anything makes every other
            line here older than it looks, so it is said first. At --level totals a failed step is named
            without its error text.
Silent day: when there is no line, no data gap and no system line, nothing_today is true.
'standing' marks lines that come back every day until something changes (the health_check findings).
news_fingerprint is a hash of WHICH other lines and data gaps there are (Radar slug + fingerprint + status,
date + name + group, moved instrument + price date, gap code + severity + data date), not of amounts or day
counts: tools/digest.py sends a daily message only when it differs from the one last sent, so a lasting gap
(a price that stays stale) or the same Radar result is not sent again every day.
--level totals leaves out names of accounts, institutions, instruments, counterparties and manual assets
(tools/mcp_server.py uses it at its default scope); Radar names, reminders and goals, which the owner
typed, stay. Moves are then one line with only their count (a price, a value or a percentage identifies
the holding), placed in the 'now' group, and the health_check findings are those of its --level totals. Nothing here says what to buy or sell.
Output: JSON.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import radar_run, schedule  # noqa: E402
from tools.lib import cashflow_core as cfc  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib import output_delivery as delivery  # noqa: E402
from tools.lib.radar_core import RadarError  # noqa: E402

SOON_DAYS = 7
STATUS_ORDER = {"could not run": 0, "new": 1, "adviser": 2, "kept": 3}
NAMED_DATE_KINDS = {"reminder", "goal"}          # names the owner typed; asset names are left out at totals


def D(value) -> Decimal:
    return Decimal(str(value))


def money(value, ccy: str = "EUR", signed: bool = False) -> str:
    v = D(value)
    return f"{ccy} {v:+,.2f}" if signed else f"{ccy} {v:,.2f}"


# ---------- Radar results ----------

def triage(conn) -> dict:
    """{(slug, fingerprint): status}; empty for a ledger made before radar_triage existed."""
    try:
        return {(r["slug"], r["fingerprint"]): r["status"]
                for r in conn.execute("SELECT slug, fingerprint, status FROM radar_triage")}
    except sqlite3.OperationalError:
        return {}


def radar_name(radars_dir: Path, slug: str) -> str:
    try:
        return radar_run.load(radars_dir, slug)["name"]
    except (RadarError, OSError):
        return slug


def radar_items(conn, as_of: str, radars_dir: Path, named: bool) -> tuple[list[dict], int]:
    marks = triage(conn)
    rows = conn.execute(
        "SELECT r.* FROM radar_runs r JOIN (SELECT slug, MAX(id) AS id FROM radar_runs WHERE as_of = ? "
        "GROUP BY slug) last ON last.id = r.id ORDER BY r.slug", (as_of,)).fetchall()
    items, dismissed = [], 0
    for r in rows:
        data = json.loads(r["result_json"])
        state = data.get("state") or ("triggered" if r["triggered"] else "clear")
        if state not in ("triggered", "failed"):
            continue
        mark = marks.get((r["slug"], r["fingerprint"]))
        if mark == "dismissed":
            dismissed += 1
            continue
        status = "could not run" if state == "failed" else (mark or "new")
        name = radar_name(radars_dir, r["slug"])
        findings = data.get("findings") or []
        if state == "failed":
            text = f"Radar '{name}' could not run" + (f": {data.get('error')}" if named and data.get("error") else "")
        else:
            text = f"Radar '{name}' found {len(findings)} thing(s) [{status}]"
        item = {"kind": "radar", "euro": None, "date": r["as_of"], "group": "now",
                "source": f"radar_runs id {r['id']} (tools/radar_run.py)", "description": text,
                "radar": r["slug"], "status": status, "finding_count": len(findings), "fingerprint": r["fingerprint"],
                "data_as_of": data.get("data_as_of"), "key": ["radar", r["slug"], r["fingerprint"], status]}
        if named:
            item["lines"] = [f.get("message") for f in findings[:5] if f.get("message")]
        items.append(item)
    return items, dismissed


# ---------- dates ----------

def date_items(res: dict, named: bool) -> list[dict]:
    out = []
    for it, overdue in [(i, True) for i in res.get("overdue", [])] + [(i, False) for i in res.get("due", [])]:
        kind = it["kind"].replace("_", " ")
        name = it["name"] if named or it["kind"] in NAMED_DATE_KINDS else f"a {kind}"
        days = it.get("days_until")
        if overdue:
            text, group = f"PASSED {it['date']}: {name} ({kind})", "now"
        else:
            text = f"{it['date']}: {name} ({kind}, in {days} day{'s' if days != 1 else ''})"
            group = "now" if days is not None and days <= SOON_DAYS else "later"
        out.append({"kind": "date", "euro": None, "date": it["date"], "group": group, "days_until": days,
                    "overdue": overdue, "source": f"dates.py list ({it.get('source')})", "description": text,
                    "key": ["date", it["date"], it["kind"], name, group]})
    return out


# ---------- large moves ----------

def move_items(conn, as_of: str, min_pct: Decimal, max_days: int, named: bool) -> list[dict]:
    lines = [ln for ln in valuation.holdings(conn, as_of)
             if ln["type"] == "position" and ln["value_base"] is not None and ln["price"]]
    held: dict[int, dict] = {}
    for ln in lines:                                   # one instrument held in several accounts: added up
        h = held.setdefault(ln["instrument_id"], {"line": ln, "value": Decimal(0)})
        h["value"] += ln["value_base"]
    earliest = (date.fromisoformat(as_of) - timedelta(days=max_days)).isoformat()
    ccy = db.base_currency(conn)
    out = []
    for iid, h in held.items():
        ln = h["line"]
        if ln["price_date"] < earliest:
            continue                                   # an old price is stale data, not news
        prev = conn.execute("SELECT close, date FROM prices WHERE instrument_id = ? AND date < ? "
                            "ORDER BY date DESC LIMIT 1", (iid, ln["price_date"])).fetchone()
        if prev is None or D(prev["close"]) == 0:
            continue
        new, old = ln["price"], D(prev["close"])
        change = (new - old) / old
        if abs(change) * 100 < min_pct:
            continue
        euro = valuation.q2(h["value"] * (new - old) / new)
        who = f"{ln['instrument']} ({ln['symbol']})" if named and ln.get("symbol") else \
            (ln["instrument"] if named else f"A holding ({ln['asset_class']})")
        pct_text = f"{change * 100:+.1f}%"
        item = {"kind": "move", "euro": euro, "date": ln["price_date"], "group": "by_amount",
                "source": "prices table, value from tools/lib/valuation.holdings",
                "description": f"{who}: price {pct_text} from {old} on {prev['date']} to {new} on "
                               f"{ln['price_date']}; {money(euro, ccy, signed=True)} on the holding "
                               f"(now {money(h['value'], ccy)}).",
                "change_pct": change.quantize(Decimal("0.0001")), "previous_date": prev["date"],
                "value": valuation.q2(h["value"]), "asset_class": ln["asset_class"],
                "instrument": ln["instrument"], "symbol": ln.get("symbol"), "price": new, "previous_price": old,
                "key": ["move", iid, ln["price_date"]]}
        out.append(item)
    if named or not out:
        return out
    # totals: a price, a value or a move in percent identifies the holding, so only the count is given
    newest = max(i["date"] for i in out)
    return [{"kind": "move", "euro": None, "date": newest, "group": "now", "count": len(out),
             "source": "prices table (detail left out at level totals)",
             "description": f"{len(out)} holding(s) moved by {min_pct}% or more since the price before "
                            f"(newest prices of {newest}); amounts are left out at this level.",
             "key": ["move", newest, len(out)]}]


# ---------- putting it together ----------

def rank(items: list[dict]) -> list[dict]:
    def key(it):
        g = {"now": 0, "by_amount": 1, "later": 2}[it["group"]]
        if it["group"] == "now":
            sub = (0, STATUS_ORDER.get(it.get("status"), 9), it["radar"]) if it["kind"] == "radar" else \
                  (1 if it.get("overdue") else 2, 0, it["date"])
            return (g, sub, "")
        if it["group"] == "by_amount":
            return (g, (-abs(it["euro"]), 0, it["kind"]), it["description"])
        return (g, (0, 0, it["date"]), it["description"])
    ordered = sorted(items, key=key)
    for n, it in enumerate(ordered, start=1):
        it["rank"] = n
    return ordered


PRICE_GAPS = {"price_stale", "price_missing"}


def system_state() -> dict:
    """The system itself, now: the daily job's last heartbeat, and which switches in .env have a value (the same
    rules the job uses to decide what it runs and where it sends). No value is read out."""
    settings = delivery.load_settings()
    return {"job": schedule.cmd_status(),
            "alert_channel": any(not delivery.missing(settings, keys) for _, keys in radar_run.CHANNELS.values()),
            "price_source": bool(settings.get("EODHD_API_KEY")) or schedule._yes(settings.get("DAILY_YAHOO_PRICES"))}


def system_lines(state: dict, gaps: list[dict], as_of: str, named: bool) -> list[dict]:
    """What is wrong with the system itself, worst first. Each line has a code, a severity, where it comes from
    and the date of the fact behind it."""
    job, lines = state["job"], []
    last = job.get("last_run") or {}
    ran = (last.get("end") or "")[:10] or None

    def add(code, severity, description, source="schedule.py status", when=ran, **more):
        lines.append({"code": code, "severity": severity, "description": description, "source": source,
                      "date": when or as_of, **more})
    if not job.get("job_file_installed"):
        add("job_not_installed", "high", "The daily job is not installed: nothing is refreshed, checked or backed "
            "up unless it is run by hand (tools/schedule.py generate shows how to install it).", when=as_of)
    if not job.get("found"):
        add("job_never_ran", "high", "The daily job has never finished a run.", when=as_of)
    elif job.get("stale"):
        add("job_not_running", "high", f"The daily job last finished on {ran}, {job['age_hours']} hours ago: rates, "
            "snapshots, Radars and the backup have stopped.", age_hours=job["age_hours"])
    for step in last.get("steps", []):
        if step.get("status") == "failed":
            add("job_step_failed", "high", f"The last daily run ({ran}) failed at the step {step['name']}"
                + (f": {step.get('error')}" if named and step.get("error") else "") + ".", step=step["name"])
    if not state["alert_channel"]:
        add("no_alert_channel", "medium", "No alert channel has a value in .env (Telegram or email): Radar results "
            "and failures of the daily job are sent to nobody. They only show here and in the app.",
            source=".env (which settings have a value)", when=as_of)
    if not state["price_source"] and any(g.get("code") in PRICE_GAPS for g in gaps):
        add("no_price_source", "medium", "Prices are stale or missing and no daily price source is switched on in "
            ".env (EODHD_API_KEY, or DAILY_YAHOO_PRICES=yes): prices only change when a file is imported.",
            source=".env (which settings have a value)", when=as_of)
    return sorted(lines, key=lambda x: 0 if x["severity"] == "high" else 1)   # stable: the order above within each


def build(conn, db_file: str, as_of: str, *, within: int = 14, move_pct: Decimal = Decimal("5"),
          move_days: int = 7, top: int = 3, level: str = "full", radars_dir: Path | None = None,
          runner=radar_run.run_tool, system_fn=system_state, today: str | None = None) -> dict:
    named = level == "full"
    radars_dir = radars_dir or radar_run.RADARS_DIR
    jobs = {"health": ("health_check.py", ["--as-of", as_of, "--level", level, "--db", db_file]),
            "dates": ("dates.py", ["list", "--within", str(within), "--as-of", as_of, "--db", db_file])}
    results = {k: runner(tool, args) for k, (tool, args) in jobs.items()}
    radars, dismissed = radar_items(conn, as_of, radars_dir, named)
    moves = move_items(conn, as_of, move_pct, move_days, named)
    failed, items, gaps = [], [*radars, *moves], []
    health, h_err = results["health"]
    if h_err:
        failed.append({"tool": "health_check.py", "error": h_err})
    else:
        gaps = [g for g in health.get("data_gaps", []) if g.get("severity") in ("high", "medium")]
        for f in health.get("findings", [])[:max(top, 0)]:
            items.append({"kind": "finding", "euro": D(f["euro"]), "date": f["as_of"], "group": "by_amount",
                          "standing": True, "source": f"{f['tool']} ({f['field']}) via health_check.py",
                          "description": f["description"], "what": f["what"]})
        if not health.get("complete", True):
            failed += [{"tool": t["tool"], "error": t["error"]} for t in health.get("tools_failed", [])]
    dates, d_err = results["dates"]
    if d_err:
        failed.append({"tool": "dates.py list", "error": d_err})
    else:
        items += date_items(dates, named)
    for it in items:
        it.setdefault("standing", False)
        if it["euro"] is not None:
            it["euro"] = valuation.q2(D(it["euro"]))
    ordered = rank(items)
    system_checked = as_of == (today or db.today())      # the job and the switches are facts about now
    system = system_lines(system_fn(), gaps, as_of, named) if system_checked else []
    news_keys = sorted(json.dumps(i["key"], default=str) for i in ordered if not i["standing"])
    news_keys += sorted(json.dumps(["gap", g.get("code"), g.get("severity"), g.get("tool"), g.get("data_date"),
                                    g.get("subject")], default=str) for g in gaps)
    return {
        "as_of": as_of, "base_currency": db.base_currency(conn), "level": level,
        "nothing_today": not ordered and not gaps and not system,
        "data_gaps": gaps,
        "system": system,
        "system_checked": system_checked,
        "items": ordered,
        "counts": {"items": len(ordered), "radar": len(radars), "radar_dismissed_left_out": dismissed,
                   "date": sum(i["kind"] == "date" for i in ordered),
                   "move": sum(m.get("count", 1) for m in moves),
                   "finding": sum(i["kind"] == "finding" for i in ordered), "data_gaps": len(gaps),
                   "system": len(system)},
        "news": bool(news_keys),
        "news_fingerprint": hashlib.sha256(json.dumps(news_keys).encode()).hexdigest()[:32] if news_keys else None,
        "settings": {"within_days": within, "move_pct": str(move_pct), "move_days": move_days, "top_findings": top},
        "tools_failed": failed,
        "complete": not failed,
        "ranking_rule": ("now (a Radar that could not run, Radar results new > adviser > kept, dates passed, "
                         f"dates within {SOON_DAYS} days) first; then every line with a euro amount, largest "
                         "absolute amount first; then later dates, soonest first. Data gaps and the state of "
                         "the system itself are listed before everything and are not ranked."),
    }


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--as-of", default=db.today(), help="the day (default: today)")
    p.add_argument("--within", type=int, default=14, help="dates due within this many days (default 14)")
    p.add_argument("--move-pct", default="5", help="smallest price move to list, in percent (default 5)")
    p.add_argument("--move-days", type=int, default=7,
                   help="only prices dated within this many days of --as-of count as a move (default 7)")
    p.add_argument("--top", type=int, default=3, help="how many health_check findings to include (default 3)")
    p.add_argument("--level", choices=["full", "totals"], default="full",
                   help="totals = no names of accounts, institutions, instruments or counterparties")
    p.add_argument("--radars-dir", help="folder with the Radar files, for their names (default: workflows/radars)")
    args = p.parse_args(argv)
    as_of = cfc.parse_date(args.as_of, "--as-of")
    try:
        move_pct = Decimal(args.move_pct)
    except ArithmeticError:
        move_pct = None
    if move_pct is None or not move_pct.is_finite() or move_pct < 0:
        db.fail("--move-pct must be a number of percent, e.g. 5")
    if not (0 <= args.within <= 3650 and 0 <= args.move_days <= 366 and 0 <= args.top <= 50):
        db.fail("--within must be 0-3650, --move-days 0-366 and --top 0-50")
    conn = db.connect(args.db)
    db.emit(build(conn, str(db.db_path(args.db)), as_of, within=args.within, move_pct=move_pct,
                  move_days=args.move_days, top=args.top, level=args.level,
                  radars_dir=Path(args.radars_dir) if args.radars_dir else None))


if __name__ == "__main__":
    main()
