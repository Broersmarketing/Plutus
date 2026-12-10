#!/usr/bin/env python3
"""The daily, weekly and monthly summary: a short text built by code from tool results, with no model involved.

Usage:
  python tools/digest.py show daily|weekly|monthly [--as-of YYYY-MM-DD] [--level totals|full] [--db PATH]
  python tools/digest.py run-due [--send] [--as-of YYYY-MM-DD] [--db PATH]

show     builds the summary and prints it. Nothing is sent or stored.
         daily   = --as-of itself: what matters today (tools/today.py)
         weekly  = the last Monday-to-Sunday week that ended before --as-of
         monthly = the calendar month before the month of --as-of
run-due  builds every kind that is switched on in .env (DIGEST is a comma-separated list of daily, weekly
         and monthly, e.g. DIGEST=weekly or DIGEST=weekly,daily) and whose period has not been sent yet.
         Without --send it only shows what would go out. With --send it goes through send_email.py /
         send_telegram.py to the recipient fixed in .env, and the period is recorded as sent only after
         delivery worked, so a failed send is tried again. A weekly or monthly summary whose net worth figures
         could not be built is not sent either, nor a daily one when tools/today.py failed. A daily summary
         is not sent on a quiet day: when today.py has no Radar result, date, large move or data gap, and
         only the standing blind spots (which would repeat every day) are left; nor when those lines are the
         same as in the last daily summary sent (today.py news_fingerprint), so a price that stays stale is
         reported once, not every day. Only the current period is considered: a day or week in which the
         job never ran is not sent later.
         The daily summary is built with today.py --level totals (no names of instruments, accounts or
         counterparties, no prices or per-holding amounts); 'show daily --level full' shows the detail
         locally and is never sent.
What is in the weekly and monthly summary, each figure with the date of its data: what is stale or missing
(first), net worth and why it changed (tools/net_worth_change.py), income and spending, for a month also the
largest spending categories and the budgets, Radars that triggered in the period, and dates coming up in the
next 30 days. The daily one is today.py's ranked list: data gaps first, then each line with its date and
source. Every figure comes from another tool's result; this tool only arranges them. Account numbers are masked.
Output: JSON with the text of each summary and what happened to it.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import radar_run  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, output_delivery as delivery  # noqa: E402

TOOLS = Path(__file__).resolve().parent
KINDS = ("daily", "weekly", "monthly")
DAILY_LINES = 12                     # ranked lines shown in the daily summary
SENT_KEY = "digest.last_{}"          # settings key holding the end date of the last period sent
DAILY_NEWS_KEY = "digest.daily_news"  # news_fingerprint (tools/today.py) of the last daily summary sent
TOP_CATEGORIES = 5
DATES_WITHIN = 30
PART_LABELS = [("income_minus_spending", "income minus spending"), ("investment_result", "investments"),
               ("revaluations", "revaluations"), ("debt_repaid", "debt repaid"),
               ("newly_added", "newly added to the ledger"), ("closed_or_sold", "closed or sold"),
               ("moved_to_or_from_outside", "moved to or from accounts outside the ledger"),
               ("unexplained", "not explained by transactions")]


def run_tool(script: str, args: list[str], db_file: str) -> dict:
    """Run a sibling tool and return its JSON; a tool that fails gives {'ok': False, 'error': ...}."""
    try:
        res = subprocess.run([sys.executable, str(TOOLS / script), *args, "--db", db_file],
                             capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
        out = json.loads(res.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
        return {"ok": False, "error": f"{script} failed: {type(exc).__name__}"}
    return out if isinstance(out, dict) else {"ok": False, "error": f"{script} gave no result"}


def period(kind: str, as_of: str) -> tuple[str, str]:
    """(first day, last day) of the period: as_of itself for daily, else the last complete one before as_of."""
    d = date.fromisoformat(as_of)
    if kind == "daily":
        return as_of, as_of
    if kind == "weekly":
        end = d - timedelta(days=d.weekday() + 1)          # the Sunday before as_of
        return (end - timedelta(days=6)).isoformat(), end.isoformat()
    month = core.add_months(core.month_of(as_of), -1)
    return f"{month}-01", core.month_end(month)


def money(text, ccy: str, signed: bool = False) -> str:
    v = Decimal(str(text))
    return f"{ccy} {v:+,.2f}" if signed else f"{ccy} {v:,.2f}"


def pct(text) -> str:
    return f"{Decimal(str(text)) * 100:.1f}%"


def build_daily(conn, db_file: str, as_of: str, level: str = "totals") -> dict:
    """today.py's ranked list as plain text. Not sendable when today.py failed or there is nothing new since
    the last daily summary that was sent (same news_fingerprint). Built at --level totals unless asked."""
    t = run_tool("today.py", ["--as-of", as_of, "--level", level], db_file)
    lines = [f"Plutus daily: what matters on {as_of}"]
    problems: list[str] = []
    if not t.get("ok"):
        problems.append(f"today: {t.get('error')}")
    else:
        if t.get("data_gaps"):
            lines.append("STALE OR MISSING (every figure below depends on it):")
            grouped: dict[tuple, list] = {}           # at level totals gaps have no subject: one line per kind
            for g in t["data_gaps"]:
                if g.get("subject") or g.get("detail"):
                    what = g.get("detail") or g["code"].replace("_", " ")
                    subject = f"{g['subject']}: " if g.get("subject") else ""
                    when = f"data {g['data_date']}, " if g.get("data_date") else ""
                    lines.append(f"  {subject}{what} ({when}{g.get('tool')})")
                else:
                    grouped.setdefault((g["code"], g.get("tool")), []).append(g.get("data_date"))
            for (code, tool), dates in grouped.items():
                known = sorted(d for d in dates if d)
                when = f"oldest data {known[0]}, " if known else ""
                lines.append(f"  {code.replace('_', ' ')}: {len(dates)} item(s) ({when}{tool})")
        if t.get("system"):
            lines.append("THE SYSTEM ITSELF:")
            lines += [f"  {x['description']} [{x['date']}, {x['source']}]" for x in t["system"]]
        items = t.get("items", [])
        if items:
            lines.append("")
        for it in items[:DAILY_LINES]:
            lines.append(f"{it['rank']}. {it['description']} [{it['date']}, {it['source']}]")
            lines += [f"     - {ln}" for ln in it.get("lines", [])[:3]]
        if len(items) > DAILY_LINES:
            lines.append(f"... and {len(items) - DAILY_LINES} more (tools/today.py lists them).")
        if t.get("nothing_today"):
            lines.append("Nothing needs attention today.")
        for f in t.get("tools_failed", []):
            problems.append(f"{f['tool']}: {f['error']}")
    if problems:
        lines += ["", "Could not be included: " + "; ".join(problems)]
    lines += ["", f"Built by code on {as_of} from the ledger; no figure was written by a model."]
    text = radar_run.scrub(conn, delivery.mask_account_numbers("\n".join(lines)))
    blocker = None
    fp = t.get("news_fingerprint")
    if not t.get("ok"):
        blocker = "not sent: tools/today.py could not run"
    elif not t.get("news"):
        blocker = "quiet day"
    elif fp and fp == db.get_setting(conn, DAILY_NEWS_KEY):
        blocker = "same as last sent"
    return {"kind": "daily", "from": as_of, "to": as_of, "level": level, "text": text, "problems": problems,
            "complete": not problems, "has_news": bool(t.get("news")), "news_fingerprint": fp,
            "send_blocker": blocker}


def build(conn, db_file: str, kind: str, as_of: str) -> dict:
    if kind == "daily":
        return build_daily(conn, db_file, as_of)
    start, end = period(kind, as_of)
    before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    lines = [f"Plutus {kind} summary: {start} to {end}"]
    problems: list[str] = []

    dq = run_tool("data_quality.py", ["--as-of", as_of], db_file)
    if dq.get("ok"):
        stale = [f"{a['account']} (data to {a['last_balance_date'] or a['last_position_date'] or 'none'})"
                 for a in dq.get("accounts", []) if a.get("stale")]
        counts = dq.get("issue_counts", {})
        if stale:
            lines.append("STALE: " + "; ".join(stale) + ". Figures below stop at those dates.")
        if not dq.get("net_worth_complete", True):
            lines.append(f"INCOMPLETE: {dq.get('unvalued_items')} holding(s) cannot be valued and are missing "
                         "from net worth.")
        if counts.get("high") or counts.get("medium"):
            lines.append(f"Data issues on {as_of}: {counts.get('high', 0)} high, {counts.get('medium', 0)} medium "
                         "(tools/data_quality.py lists them).")
    else:
        problems.append(f"data quality: {dq.get('error')}")

    ch = run_tool("net_worth_change.py", ["--from", before, "--to", end], db_file)
    if ch.get("ok"):
        ccy = ch["base_currency"]
        lines += ["", f"Net worth on {end}: {money(ch['net_worth_to'], ccy)} "
                      f"({money(ch['change'], ccy, signed=True)} since {before})"]
        for key, label in PART_LABELS:
            if Decimal(ch["parts"][key]) != 0:
                lines.append(f"  {label}: {money(ch['parts'][key], ccy, signed=True)}")
        d = ch["income_minus_spending_detail"]
        lines += ["", f"Income {money(d['income'], ccy)}, spending {money(d['spending'], ccy)} "
                      f"({start} to {end}, bank and card accounts)"]
        if not ch.get("complete"):
            lines.append("  Note: something could not be valued or converted in this period.")
    else:
        problems.append(f"net worth change: {ch.get('error')}")

    if kind == "monthly":
        month = start[:7]
        cf = run_tool("cashflow.py", ["summary", "--from", month, "--to", month, "--as-of", end], db_file)
        if cf.get("ok") and cf.get("months"):
            m = cf["months"][0]
            ccy = cf["base_currency"]
            if m.get("savings_rate") is not None:
                lines.append(f"Savings rate {month}: {pct(m['savings_rate'])} (data to {cf.get('data_through')})")
            top = list(m["spending_by_category"].items())[:TOP_CATEGORIES]
            if top:
                lines.append(f"Largest spending categories in {month}:")
                lines += [f"  {name}: {money(v, ccy)}" for name, v in top]
        elif not cf.get("ok"):
            problems.append(f"cash flow: {cf.get('error')}")
        bud = run_tool("budget.py", ["status", "--month", month, "--as-of", end], db_file)
        if bud.get("ok") and bud.get("budgets"):
            ccy = bud["base_currency"]
            lines.append(f"Budgets in {month}:")
            for b in bud["budgets"]:
                state = f"over by {money(b['over_by'], ccy)}" if b["over_budget"] else f"{money(b['left'], ccy)} left"
                lines.append(f"  {b['category']}: {money(b['spent'], ccy)} of {money(b['monthly_limit'], ccy)}, {state}")
        elif not bud.get("ok"):
            problems.append(f"budgets: {bud.get('error')}")

    fired = conn.execute(
        "SELECT slug, as_of FROM radar_runs WHERE triggered = 1 AND as_of BETWEEN ? AND ? ORDER BY as_of, slug",
        (start, end)).fetchall()
    if fired:
        seen: dict[str, list[str]] = {}
        for r in fired:
            seen.setdefault(r["slug"], []).append(r["as_of"])
        lines += ["", "Radars that found something in this period:"]
        lines += [f"  {slug}: {days[0]}" + (f" to {days[-1]}" if days[-1] != days[0] else "")
                  for slug, days in seen.items()]

    dates = run_tool("dates.py", ["list", "--within", str(DATES_WITHIN), "--as-of", as_of], db_file)
    if dates.get("ok") and (dates.get("due") or dates.get("overdue")):
        lines += ["", f"Dates in the next {DATES_WITHIN} days:"]
        lines += [f"  {it['date']}: {it['name']} ({it['kind'].replace('_', ' ')}, in {it['days_until']} days)"
                  for it in dates["due"]]
        lines += [f"  PASSED {it['date']}: {it['name']} ({it['kind'].replace('_', ' ')})" for it in dates["overdue"]]
    elif not dates.get("ok"):
        problems.append(f"dates: {dates.get('error')}")

    if problems:
        lines += ["", "Could not be included: " + "; ".join(problems)]
    lines += ["", f"Built by code on {as_of} from the ledger; no figure was written by a model."]
    text = radar_run.scrub(conn, delivery.mask_account_numbers("\n".join(lines)))
    return {"kind": kind, "from": start, "to": end, "text": text, "problems": problems,
            "complete": not problems, "has_net_worth": bool(ch.get("ok")),
            "send_blocker": None if ch.get("ok") else "not sent: the net worth figures could not be built"}


def cmd_show(conn, args, db_file: str) -> dict:
    if args.kind == "daily":
        return {"command": "show", "as_of": args.as_of,
                **build_daily(conn, db_file, args.as_of, getattr(args, "level", None) or "totals")}
    return {"command": "show", "as_of": args.as_of, **build(conn, db_file, args.kind, args.as_of)}


def cmd_run_due(conn, args, db_file: str, deliver_fn=radar_run.deliver, env_path: Path | None = None) -> dict:
    settings = delivery.load_settings(env_path)
    wanted = [k.strip().lower() for k in (settings.get("DIGEST") or "").split(",") if k.strip()]
    unknown = [k for k in wanted if k not in KINDS]
    if unknown:
        db.fail(f"DIGEST in .env has unknown value(s) {unknown}; use daily, weekly and/or monthly, "
                "separated by commas")
    out = {"command": "run-due", "as_of": args.as_of, "send": args.send, "enabled": wanted, "digests": [],
           "sent": 0, "undelivered": 0}
    if not wanted:
        out["note"] = ("No digest is switched on: set DIGEST in .env to daily, weekly and/or monthly, separated "
                       "by commas (e.g. DIGEST=weekly,daily).")
    for kind in wanted:
        start, end = period(kind, args.as_of)
        last = db.get_setting(conn, SENT_KEY.format(kind))
        if last and last >= end:
            out["digests"].append({"kind": kind, "from": start, "to": end, "status": "already sent"})
            continue
        d = build(conn, db_file, kind, args.as_of)
        if not args.send:
            out["digests"].append({**d, "status": "due, not sent (no --send)"})
            continue
        if d["send_blocker"] == "quiet day":    # nothing new today: no message, and nothing is recorded
            out["digests"].append({**d, "status": "not sent: nothing new today"})
            continue
        if d["send_blocker"] == "same as last sent":   # a lasting gap or the same Radar result: not again
            out["digests"].append({**d, "status": "not sent: nothing new since the last daily summary"})
            continue
        if d["send_blocker"]:             # a summary without its main figures is not sent; tried again next run
            out["undelivered"] += 1
            out["digests"].append({**d, "status": d["send_blocker"]})
            continue
        subject = (f"Plutus daily: what matters on {end}" if kind == "daily"
                   else f"Plutus {kind} summary {start} to {end}")
        info = deliver_fn(subject, d["text"], False)
        if info.get("delivered"):
            conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                         "value = excluded.value", (SENT_KEY.format(kind), end))
            if kind == "daily" and d.get("news_fingerprint"):
                conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                             "value = excluded.value", (DAILY_NEWS_KEY, d["news_fingerprint"]))
            conn.commit()
            out["sent"] += 1
            out["digests"].append({**d, "status": "sent",
                                   "channels": [c["channel"] for c in info.get("channels", []) if c.get("sent")]})
        else:
            out["undelivered"] += 1
            out["digests"].append({**d, "status": "not delivered", "error": info.get("error")})
    return out


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show", help="build and print one summary; sends nothing")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("--level", choices=["totals", "full"],
                   help="daily only: totals (default, what would be sent) or full (with names; shown here only)")
    core.add_common(s)
    s = sub.add_parser("run-due", help="build (and with --send deliver) the summaries that are due")
    core.add_common(s)
    s.add_argument("--send", action="store_true", help="deliver through the send tools and record it")
    args = p.parse_args(argv)
    args.as_of = core.parse_date(args.as_of, "--as-of")
    conn = db.connect(args.db)
    db_file = str(db.db_path(args.db))
    out = cmd_show(conn, args, db_file) if args.cmd == "show" else cmd_run_due(conn, args, db_file)
    db.emit(out)
    if out.get("undelivered"):
        sys.exit(1)


if __name__ == "__main__":
    main()
