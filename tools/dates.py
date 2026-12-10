#!/usr/bin/env python3
"""Dates that are coming up: your own reminders plus the dated facts already in the ledger.

Usage:
  python tools/dates.py list [--as-of YYYY-MM-DD] [--within 60]
  python tools/dates.py add --name "Fixed rate ends" --date 2031-05-01 [--repeat yearly] [--note "..."]
  python tools/dates.py delete --name "Fixed rate ends"
  (every subcommand also takes --db PATH)

list shows, soonest first, everything dated on or after --as-of:
  reminder          what you stored with `add`. A yearly reminder moves to its next occurrence by itself
  loan_end          end date of a mortgage or loan in manual_assets
  goal              target date of a goal
  valuation_review  the first day a manual asset's latest valuation counts as out of date (over a year old).
                    Only a real valuation counts: an index_adjusted estimate (tools/house_index.py) never
                    moves this date; with only estimates the review is due on --as-of
Each item has days_until; `due` holds the items within --within days (default 60). A date that has passed
is listed under `overdue` when it still matters: a reminder that does not repeat, a loan end, a goal date
and a valuation that is already older than a year.
A Radar can watch `due` with an 'each' check, so nothing here needs a model.
Output: JSON. No amounts: this tool only reports dates.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402

TOOL = "dates.py"
INDEX_ESTIMATE = "index_adjusted"   # tools/house_index.py: an estimate, never a valuation


def next_yearly(due: str, as_of: str) -> str:
    """First anniversary of `due` on or after `as_of` (29 February falls on the 28th in other years)."""
    d, today = date.fromisoformat(due), date.fromisoformat(as_of)
    if d >= today:
        return due
    for year in (today.year, today.year + 1):
        try:
            cand = d.replace(year=year)
        except ValueError:
            cand = d.replace(year=year, day=28)
        if cand >= today:
            return cand.isoformat()
    raise AssertionError("unreachable")


def collect(conn, as_of: str) -> list[dict]:
    items = []
    for r in conn.execute("SELECT * FROM reminders ORDER BY due_date, name"):
        d = next_yearly(r["due_date"], as_of) if r["repeat"] == "yearly" else r["due_date"]
        items.append({"kind": "reminder", "name": r["name"], "date": d, "repeat": r["repeat"], "note": r["note"],
                      "source": "dates.py add"})
    for r in conn.execute("SELECT name, end_date FROM manual_assets WHERE is_liability = 1 AND end_date IS NOT NULL "
                          "AND (closed_at IS NULL OR closed_at > ?) ORDER BY end_date", (as_of,)):
        items.append({"kind": "loan_end", "name": r["name"], "date": r["end_date"], "repeat": "none", "note": None,
                      "source": "manual_assets.end_date"})
    for r in conn.execute("SELECT name, target_date FROM goals WHERE target_date IS NOT NULL ORDER BY target_date"):
        items.append({"kind": "goal", "name": r["name"], "date": r["target_date"], "repeat": "none", "note": None,
                      "source": "goals.target_date"})
    for r in conn.execute(
            "SELECT a.name, MAX(CASE WHEN v.method != ? THEN v.as_of END) AS real, MAX(v.as_of) AS last "
            "FROM manual_assets a JOIN valuations v ON v.manual_asset_id = a.id "
            "WHERE v.as_of <= ? AND (a.closed_at IS NULL OR a.closed_at > ?) GROUP BY a.id ORDER BY last",
            (INDEX_ESTIMATE, as_of, as_of)):
        # Only a real valuation counts: an estimate from a price index never moves the review date.
        # valuation.py calls it stale once it is MORE than VALUATION_STALE_DAYS old: that first day
        if r["real"] is None:      # only index estimates: due now
            review, note = as_of, "no real valuation, only estimates from a price index"
        else:
            review = (date.fromisoformat(r["real"]) + timedelta(days=valuation.VALUATION_STALE_DAYS + 1)).isoformat()
            note = f"latest valuation is dated {r['real']}"
        if r["last"] != r["real"]:
            note += f"; the index estimate of {r['last']} does not count as a valuation"
        items.append({"kind": "valuation_review", "name": r["name"], "date": review, "repeat": "none",
                      "note": note, "source": "valuations.as_of"})
    today = date.fromisoformat(as_of)
    for it in items:
        it["days_until"] = (date.fromisoformat(it["date"]) - today).days
    return sorted(items, key=lambda it: (it["date"], it["kind"], it["name"]))


def cmd_list(conn, args) -> dict:
    as_of = core.parse_date(args.as_of, "--as-of")
    if args.within < 0:
        db.fail("--within must be 0 or more days")
    items = collect(conn, as_of)
    upcoming = [it for it in items if it["days_until"] >= 0]
    return {"as_of": as_of, "within_days": args.within, "count": len(upcoming), "items": upcoming,
            "due": [it for it in upcoming if it["days_until"] <= args.within],
            "overdue": [it for it in items if it["days_until"] < 0]}


def cmd_add(conn, args) -> dict:
    name = args.name.strip()
    if not name:
        db.fail("--name cannot be empty")
    due = core.parse_date(args.date, "--date")
    old = conn.execute("SELECT * FROM reminders WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    if old:
        conn.execute("UPDATE reminders SET due_date = ?, repeat = ?, note = ? WHERE id = ?",
                     (due, args.repeat, args.note, old["id"]))
    else:
        conn.execute("INSERT INTO reminders(name, due_date, repeat, note, created_at) VALUES (?,?,?,?,?)",
                     (name, due, args.repeat, args.note, db.now_utc()))
    conn.commit()
    return {"action": "updated" if old else "added",
            "reminder": {"name": name, "date": due, "repeat": args.repeat, "note": args.note},
            "previous_date": old["due_date"] if old else None}


def cmd_delete(conn, args) -> dict:
    n = conn.execute("DELETE FROM reminders WHERE name = ? COLLATE NOCASE", (args.name.strip(),)).rowcount
    conn.commit()
    if not n:
        db.fail(f"no reminder called {args.name!r}",
                reminders=[r["name"] for r in conn.execute("SELECT name FROM reminders ORDER BY name")])
    return {"action": "deleted", "name": args.name.strip()}


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list", help="dates coming up, soonest first")
    core.add_common(s)
    s.add_argument("--within", type=int, default=60, help="days that count as due (default 60)")
    s = sub.add_parser("add", help="store or change a reminder")
    core.add_common(s, as_of=False)
    s.add_argument("--name", required=True)
    s.add_argument("--date", required=True, help="YYYY-MM-DD")
    s.add_argument("--repeat", choices=("none", "yearly"), default="none")
    s.add_argument("--note", help="a few words; never an account number")
    s = sub.add_parser("delete", help="remove a reminder")
    core.add_common(s, as_of=False)
    s.add_argument("--name", required=True)
    args = p.parse_args()
    conn = db.connect(args.db)
    db.init_schema(conn)          # creates the reminders table in a ledger made before this tool existed
    db.emit({"list": cmd_list, "add": cmd_add, "delete": cmd_delete}[args.cmd](conn, args))


if __name__ == "__main__":
    main()
