#!/usr/bin/env python3
"""Run Radars: standing checks that are decided by code and only speak up when something changed.

Usage:
  python tools/radar_run.py list     [--as-of YYYY-MM-DD]
  python tools/radar_run.py run SLUG [--as-of YYYY-MM-DD] [--send] [--dry-run]
  python tools/radar_run.py run-due  [--as-of YYYY-MM-DD] [--send] [--dry-run]
  python tools/radar_run.py history SLUG [--limit 20]
  python tools/radar_run.py probe spending-pace [--as-of YYYY-MM-DD] [--months 3]
  python tools/radar_run.py triage list [--slug SLUG] [--status new|kept|dismissed|adviser|all] [--limit 50]
  python tools/radar_run.py triage set --slug SLUG --fingerprint FP --status kept|dismissed|adviser|new
  (every subcommand also takes --db PATH and --radars-dir DIR)

A Radar is DEFINED by the front matter of workflows/radars/<slug>.md and by nothing else. The markdown
below the front matter is the SOP an agent follows AFTER a trigger to explain it; this tool stops reading
at the closing '---' and never calls a language model. Messages are built by code from tool numbers.

Front matter (a small strict subset of YAML: 'key: value', one-line [lists], and a 'find:' list of
'- key: value' blocks; text with a colon, '#' or {placeholders} goes in "double quotes"):

  name: Allocation drift            shown in alerts
  enabled: true                     false = skipped by run-due (run SLUG still works)
  schedule: weekly:mon              daily | weekly:<mon..sun> | monthly:<1..31>
  check: drift.py                   a tool file in tools/; run as: check ARGS --db PATH --as-of DATE
  args: [--basis, portfolio]        extra arguments (optional)
  silence_days: 30                  remind after this many days when nothing changed (0 = every run)
  message: "..."                    default message template for the checks below (optional)
  find:                             one or more checks; every match is one finding
    - type: threshold               the number at a dotted path against a fixed limit
      path: runway_months           dotted path: keys, list indexes (-1 = last), field=value to pick an item
      op: ">"                       > >= < <= == !=
      limit: 12
    - type: each                    every item of a list (optionally only those matching 'where')
      path: outside_band
      key: [dimension, bucket]      field(s) that identify the item
      where: "status != within_band"            one 'field op value', or a list of them (all must hold)
      fingerprint_fields: [status]  extra fields that make it a NEW finding when they change (optional)
    - type: changed                 compared with the last settled run on an EARLIER as-of date
      path: net_worth               one value: finding when it moved more than by_pct percent / by_abs
      by_pct: 5
    - type: changed                 per item of a list: 'path' of each item, matched by key
      over: lines
      key: [account, label]
      where: "type == position"
      path: price
      by_pct: 10
    - type: changed                 without 'path': items that appeared in / disappeared from the list
      over: recurring
      key: key
      report: appeared              appeared | disappeared | both
      message: "New recurring charge: {name}"

Message templates use {field} from the finding: for 'threshold' value, limit, op, path; for 'each' the
item's own fields plus key; for 'changed' previous, current, change, change_pct (fraction), direction
(up/down), previous_as_of, key, and the item's fields. {result.some.path} reads the whole tool result;
{radar} and {as_of} are always there. Formats: {x:money} {x:pct} {x:pct0} {x:pct2} {x:abspct} {x:int}
{x:abs}. A template that names a field the finding does not have makes the run fail (never a blank).

What a run does: starts the check tool as a subprocess, extracts findings, computes a fingerprint (which
things were found, not their exact values), stores one radar_runs row, and decides:
  triggered = there are findings
  alert     = triggered AND (never alerted before, OR the fingerprint differs from the last alerted run,
              OR the run before this one was clear, OR silence_days have passed since the last alert)
A check tool that fails, a broken definition or a result that does not fit the definition is stored as a
failed run and reported as an alert of its own ("Radar X could not run"); it is never skipped silently.
run-due runs every enabled Radar whose schedule period (the day, the week starting on the given weekday,
the month starting on the given day) has no settled run yet, so missed days are caught up once.

Without --send the tool only reports (the alert counts as seen). With --send each alert goes through
tools/send_email.py and/or tools/send_telegram.py, whichever is configured in .env; the recipient comes
from .env only. If no channel accepts it the run is stored as 'undelivered', run-due will try again, and
the exit code is 1. --dry-run stores nothing and sends nothing (senders are called with --dry-run).
Alert text never contains account references: references known to the ledger and anything that looks like
an IBAN or long account number are removed before the text is stored, printed or sent.

Triage (the inbox): every distinct finding set of a Radar (one fingerprint) is one inbox item, whatever the
number of runs that found it. Its status is new (nothing noted), kept, dismissed or adviser (marked as a
question for a tax adviser, notary or lender). 'triage set' notes a status (new removes the note); 'triage
list' shows the items with the newest message, first and last date found and the status. A status never
changes what is alerted: alerts still follow the fingerprint rules above. 'list' and 'history' carry the
status of each triggered run as 'triage'.

probe spending-pace is a small check of its own, used by the weekly-spending Radar: spending so far this
month against the average of the same number of days in each of the previous N months. Every figure
comes from tools/cashflow.py summary (run once per month); the probe only adds the average and the ratio.
Output: JSON.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, output_delivery as delivery  # noqa: E402
from tools.lib import radar_core as core  # noqa: E402
from tools.lib.radar_core import RadarError  # noqa: E402

TOOLS_DIR = Path(__file__).resolve().parent
RADARS_DIR = db.ROOT / "workflows" / "radars"
CHECK_TIMEOUT = 300
CHANNELS = {  # channel -> (tool, .env keys that must be set)
    "email": ("send_email.py", ["ALERT_EMAIL_TO", "SMTP_HOST"]),
    "telegram": ("send_telegram.py", ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]),
}


# ---------- running tools ----------

def run_tool(tool: str, args: list[str], timeout: int = CHECK_TIMEOUT) -> tuple[dict | None, str | None]:
    """Run tools/<tool> and return (result, error). error is set when the tool could not be started,
    exited non-zero, printed something that is not one JSON object, or reported ok: false."""
    path = TOOLS_DIR / tool
    if not path.is_file():
        return None, f"tool {tool} does not exist in tools/"
    try:
        proc = subprocess.run([sys.executable, str(path), *args], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, f"{tool} did not finish within {timeout} seconds"
    except OSError as e:
        return None, f"{tool} could not be started: {e}"
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = None
    if isinstance(result, dict) and result.get("ok") is False:
        return result, f"{tool}: {result.get('error') or 'reported ok: false'}"
    if proc.returncode != 0:
        tail = (proc.stderr.strip().splitlines() or proc.stdout.strip().splitlines() or ["no output"])[-1]
        return None, f"{tool} exited with code {proc.returncode}: {tail[:300]}"
    if not isinstance(result, dict):
        return None, f"{tool} did not print a JSON object"
    return result, None


def deliver(subject: str, text: str, dry_run: bool = False, env_path: Path | None = None,
            runner=run_tool) -> dict:
    """Send one alert through every channel configured in .env. Returns what happened per channel.
    The recipient is never passed: the send tools read it from .env themselves."""
    settings = delivery.load_settings(env_path)
    out = {"delivered": False, "dry_run": dry_run, "channels": []}
    configured = [(name, tool) for name, (tool, keys) in CHANNELS.items()
                  if not delivery.missing(settings, keys)]
    if not configured:
        out["error"] = ("no alert channel is configured: set ALERT_EMAIL_TO and SMTP_HOST, or "
                        "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, in .env")
        return out
    with tempfile.TemporaryDirectory() as tmp:
        body = Path(tmp) / "alert.txt"
        body.write_text(text, encoding="utf-8")
        for name, tool in configured:
            args = ["--body-file", str(body)] + (["--dry-run"] if dry_run else [])
            if name == "email":
                args = ["--subject", subject] + args
            result, error = runner(tool, args, 120)
            sent = bool(result and result.get("sent")) and not error
            out["channels"].append({"channel": name, "tool": tool, "sent": sent,
                                    "error": error if not (dry_run and not error) else None})
            out["delivered"] = out["delivered"] or sent
    if not out["delivered"] and not dry_run:
        out["error"] = "; ".join(c["error"] or "not sent" for c in out["channels"])
    return out


# ---------- ledger access ----------

def scrub(conn, text: str) -> str:
    """Remove account references from outgoing text: every reference stored in the ledger (full or
    masked) and anything shaped like an IBAN or a 12+ digit account number."""
    refs = [r["ext_ref"] for r in conn.execute("SELECT ext_ref FROM accounts WHERE ext_ref IS NOT NULL")]
    for ref in sorted({r.strip() for r in refs if r and len(r.strip()) >= 4}, key=len, reverse=True):
        for form in (ref, ref.replace(" ", ""), db.mask_ref(ref)):
            text = text.replace(form, "[account]")
    return delivery.mask_account_numbers(text)


def _row(row) -> dict:
    data = json.loads(row["result_json"])
    return {"run_id": row["id"], "run_at": row["run_at"], "as_of": row["as_of"],
            "status": data.get("status", "ok"), "state": data.get("state"),
            "triggered": bool(row["triggered"]), "alerted": bool(row["alerted"]),
            "fingerprint": row["fingerprint"], "finding_count": len(data.get("findings", [])),
            "message": row["message"], "data": data}


def runs(conn, slug: str, limit: int | None = None) -> list[dict]:
    """Stored runs of one Radar, newest first."""
    sql = "SELECT * FROM radar_runs WHERE slug = ? ORDER BY id DESC"
    rows = conn.execute(sql + (" LIMIT ?" if limit else ""), (slug, limit) if limit else (slug,)).fetchall()
    return [_row(r) for r in rows]


TRIAGE_STATUSES = ("kept", "dismissed", "adviser")
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{32}$")


def triage_marks(conn, slug: str | None = None) -> dict:
    """{(slug, fingerprint): {status, noted_at}}. Empty for a ledger made before the table existed."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'radar_triage'").fetchone():
        return {}
    sql = "SELECT slug, fingerprint, status, noted_at FROM radar_triage" + (" WHERE slug = ?" if slug else "")
    return {(r["slug"], r["fingerprint"]): {"status": r["status"], "noted_at": r["noted_at"]}
            for r in conn.execute(sql, (slug,) if slug else ())}


def triage_of(marks: dict, slug: str, run: dict) -> str | None:
    """The inbox status of one stored run: None for a run that found nothing (or could not run)."""
    if not run["triggered"]:
        return None
    return (marks.get((slug, run["fingerprint"])) or {}).get("status", "new")


def baseline(history: list[dict], as_of: str) -> dict | None:
    """What 'changed' checks compare with: the newest settled run on an earlier as-of date."""
    for r in history:
        if r["status"] == "ok" and r["as_of"] < as_of:
            return {"as_of": r["as_of"], "observed": r["data"].get("observed") or {}}
    return None


def decide(state: str, fp: str, silence_days: int, as_of: str, history: list[dict]) -> tuple[bool, str]:
    """Is an alert due? history = earlier runs, newest first. Returns (due, reason in plain words)."""
    if state == "clear":
        return False, "nothing found"
    what = "findings" if state == "triggered" else "failure"
    last_alert = next((r for r in history if r["alerted"]), None)
    if last_alert is None:
        return True, f"first alert for this Radar ({what})"
    if fp != last_alert["fingerprint"]:
        return True, f"different from the last alert on {last_alert['as_of']}"
    # an undelivered run settled nothing: look past it, so a failed delivery is retried, not silenced
    settled = [r for r in history if r.get("status") != "undelivered"]
    previous = settled[0] if settled else history[0]
    if previous["state"] == "clear":
        return True, f"back after a clear run on {previous['as_of']}"
    days = (date.fromisoformat(as_of) - date.fromisoformat(last_alert["as_of"])).days
    if days >= silence_days:
        return True, f"reminder: unchanged since the alert on {last_alert['as_of']} ({days} days ago)"
    until = (date.fromisoformat(last_alert["as_of"]) + timedelta(days=silence_days)).isoformat()
    return False, f"same {what} as the alert on {last_alert['as_of']}; silent until {until}"


def is_due(radar: dict, history: list[dict], as_of: str) -> tuple[bool, str]:
    start = core.period_start(radar["schedule_parsed"], as_of)
    done = next((r for r in history if r["status"] == "ok" and start <= r["as_of"] <= as_of), None)
    return (done is None), start


# ---------- radar files ----------

def radar_files(radars_dir: Path) -> list[Path]:
    return sorted(p for p in radars_dir.glob("*.md")) if radars_dir.is_dir() else []


def load(radars_dir: Path, slug: str) -> dict:
    if not core.SLUG_RE.match(slug):
        raise RadarError(f"'{slug}' is not a Radar name (lower-case letters, digits and dashes)")
    path = radars_dir / f"{slug}.md"
    if not path.is_file():
        known = ", ".join(p.stem for p in radar_files(radars_dir)) or "none"
        raise RadarError(f"no Radar '{slug}' in {radars_dir} (known: {known})")
    return core.load_radar(path)


# ---------- one run ----------

def execute(conn, radars_dir: Path, slug: str, as_of: str, db_file: str, *, send: bool, dry_run: bool,
            deliver_fn=deliver) -> dict:
    """Run one Radar and store the result. Never raises for a broken Radar: that is a failed run."""
    history = runs(conn, slug)
    name, radar, error, result = slug, None, None, None
    findings, observed, notes, lines = [], {}, [], []
    try:
        radar = load(radars_dir, slug)
        name = radar["name"]
        result, error = run_tool(radar["check"], [*radar["args"], "--db", db_file, "--as-of", as_of])
        if error is None:
            found = core.evaluate(radar, result, baseline(history, as_of))
            findings, observed, notes = found["findings"], found["observed"], found["notes"]
            extra = {"radar": name, "as_of": as_of}
            for f in findings:
                f["message"] = scrub(conn, core.render(radar["find"][f["check"]]["message"],
                                                       f["fields"], result, extra))
            lines = [f["message"] for f in findings]
    except RadarError as e:
        error = str(e)
    if error is not None:
        error = scrub(conn, " ".join(str(error).split()))[:500]
        findings, observed, lines = [], {}, []

    state = "failed" if error else ("triggered" if findings else "clear")
    fp = core.FAILED_FINGERPRINT if error else core.fingerprint(findings)
    silence = radar["silence_days"] if radar else 30
    due, reason = decide(state, fp, silence, as_of, history)
    message = None
    if state == "failed":
        message = core.failure_text(name, slug, as_of, error)
    elif state == "triggered":
        message = scrub(conn, core.alert_text(radar, as_of, lines))

    delivery_info = None
    status = "failed" if error else "ok"
    alerted = due
    if due and send:
        subject = f"Plutus Radar: {name}" + (" could not run" if error else "")
        delivery_info = deliver_fn(subject, message, dry_run)
        if not dry_run and not delivery_info.get("delivered"):
            alerted = False
            if status == "ok":
                status = "undelivered"

    stored = {
        "status": status, "state": state, "error": error,
        "period_start": core.period_start(radar["schedule_parsed"], as_of) if radar else None,
        "check": {"tool": radar["check"], "args": radar["args"]} if radar else None,
        "data_as_of": result.get("as_of") if isinstance(result, dict) else None,
        "findings": [{k: f[k] for k in ("check", "type", "key", "message", "fields")} for f in findings],
        "observed": observed, "notes": notes,
        "alert": {"due": due, "reason": reason, "sent": bool(send and delivery_info
                                                              and delivery_info.get("delivered")),
                  "delivery": delivery_info},
    }
    run_id = None
    if not dry_run:
        cur = conn.execute(
            "INSERT INTO radar_runs(slug, run_at, as_of, result_json, fingerprint, triggered, alerted, message) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (slug, db.now_utc(), as_of, json.dumps(stored, default=str, ensure_ascii=False), fp,
             int(state == "triggered"), int(alerted), message))
        conn.commit()
        run_id = cur.lastrowid
    last_alert = next((r for r in history if r["alerted"]), None)
    return {
        "radar": slug, "name": name, "as_of": as_of, "run_id": run_id, "status": status, "state": state,
        "triggered": state == "triggered", "alert": due, "alert_reason": reason, "error": error,
        "finding_count": len(findings), "findings": stored["findings"], "fingerprint": fp,
        "message": message if due else None,
        "delivery": delivery_info, "notes": notes,
        "previous_alert": {"run_id": last_alert["run_id"], "as_of": last_alert["as_of"]} if last_alert else None,
        "compared_with": (baseline(history, as_of) or {}).get("as_of") if observed else None,
        "sop": radar["file"] if radar else str(radars_dir / f"{slug}.md"),
        "dry_run": dry_run,
    }


# ---------- probe: spending pace ----------

def _same_day_months_back(as_of: date, k: int) -> date:
    """The same day of the month k months earlier; a month end maps to a month end (30 Sep -> 31 Aug)."""
    month_index = as_of.year * 12 + (as_of.month - 1) - k
    year, month = divmod(month_index, 12)
    last = (date(year + (month == 11), (month + 1) % 12 + 1, 1) - timedelta(days=1)).day
    is_month_end = (as_of + timedelta(days=1)).month != as_of.month
    return date(year, month + 1, last if is_month_end else min(as_of.day, last))


def spending_pace(db_file: str, as_of: str, months: int, runner=run_tool) -> dict:
    """Spending from the 1st of the month up to `as_of`, against the same days of the previous months."""
    day = date.fromisoformat(as_of)
    rows = []
    for k in range(months + 1):
        through = _same_day_months_back(day, k)
        result, error = runner("cashflow.py", ["summary", "--months", "1", "--db", db_file,
                                               "--as-of", through.isoformat()])
        if error:
            db.fail(f"spending-pace: {error}")
        month = through.isoformat()[:7]
        last = next((m for m in result.get("months") or [] if m.get("month") == month), None)
        if last is None:                      # no transactions at all up to that day: nothing spent
            last = {"spending": "0.00", "transaction_count": 0}
        if core.to_decimal(last.get("spending")) is None:
            db.fail(f"spending-pace: cashflow.py summary has no spending figure for {month}")
        base = result.get("base_currency")
        rows.append({"month": month, "through": through.isoformat(), "spending_to_date": last["spending"],
                     "transactions": last.get("transaction_count") or 0,
                     "complete": bool(result.get("complete", True))})
    current, previous = rows[0], rows[1:]
    # the oldest months with no spending at all are before the ledger really starts: leave them out
    used = list(previous)
    while used and Decimal(used[-1]["spending_to_date"]) == 0:
        used.pop()
    cents = Decimal("0.01")
    average = ratio = difference = None
    if used:
        average = (sum(Decimal(r["spending_to_date"]) for r in used) / len(used)).quantize(cents, ROUND_HALF_UP)
        difference = (Decimal(current["spending_to_date"]) - average).quantize(cents)
        if average > 0:
            ratio = (Decimal(current["spending_to_date"]) / average).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    return {
        "command": "probe spending-pace", "as_of": as_of, "base_currency": base, "month": current["month"],
        "day_of_month": day.day, "spending_to_date": current["spending_to_date"],
        "previous_months": previous, "months_requested": months, "months_used": len(used),
        "average_to_date": average, "difference": difference, "ratio": ratio,
        "complete": all(r["complete"] for r in rows),
        "definitions": {
            "spending_to_date": "cashflow.py summary spending of the month, transactions up to the as-of day",
            "average_to_date": "mean of the same figure up to the same day of each previous month (a month "
                               "end is compared with month ends); the oldest months without any spending "
                               "are left out as being before the start of the ledger",
            "ratio": "spending_to_date / average_to_date; null when there is nothing to compare with",
        },
    }


# ---------- commands ----------

def cmd_list(conn, radars_dir: Path, as_of: str) -> dict:
    out = []
    marks = triage_marks(conn)
    for path in radar_files(radars_dir):
        slug = path.stem
        history = runs(conn, slug, 50)
        last = history[0] if history else None
        entry = {"radar": slug, "file": str(path), "valid": True, "error": None,
                 "last_run": {**{k: last[k] for k in ("run_id", "as_of", "status", "state", "alerted",
                                                      "finding_count")}, "triage": triage_of(marks, slug, last)}
                 if last else None}
        try:
            radar = core.load_radar(path)
            due, start = is_due(radar, history, as_of)
            entry.update(name=radar["name"], description=radar["description"], enabled=radar["enabled"],
                         schedule=radar["schedule"], check=radar["check"], args=radar["args"],
                         checks=[f["type"] for f in radar["find"]], silence_days=radar["silence_days"],
                         period_start=start, due=bool(due and radar["enabled"]))
        except RadarError as e:
            entry.update(valid=False, error=str(e), due=False)
        out.append(entry)
    return {"command": "list", "as_of": as_of, "radars_dir": str(radars_dir), "count": len(out),
            "invalid": sum(not r["valid"] for r in out), "due": sum(r["due"] for r in out), "radars": out}


def cmd_run_due(conn, radars_dir: Path, as_of: str, db_file: str, send: bool, dry_run: bool,
                deliver_fn=deliver) -> dict:
    results, skipped = [], []
    for path in radar_files(radars_dir):
        slug = path.stem
        history = runs(conn, slug, 200)
        try:
            radar = core.load_radar(path)
        except RadarError:
            radar = None                      # a broken definition is run so that it is reported, once a day
        if radar is not None:
            if not radar["enabled"]:
                skipped.append({"radar": slug, "reason": "disabled"})
                continue
            due, start = is_due(radar, history, as_of)
            if not due:
                skipped.append({"radar": slug, "reason": f"already ran for the period starting {start}"})
                continue
        elif any(r["as_of"] == as_of for r in history):
            skipped.append({"radar": slug, "reason": "broken definition, already reported today"})
            continue
        results.append(execute(conn, radars_dir, slug, as_of, db_file, send=send, dry_run=dry_run,
                               deliver_fn=deliver_fn))
    return {
        "command": "run-due", "as_of": as_of, "send": send, "dry_run": dry_run,
        "ran": len(results), "triggered": sum(r["triggered"] for r in results),
        "alerts": sum(r["alert"] for r in results), "failed": sum(r["state"] == "failed" for r in results),
        "undelivered": sum(r["status"] == "undelivered" or
                           (r["alert"] and send and not dry_run and not (r["delivery"] or {}).get("delivered"))
                           for r in results),
        "results": results, "skipped": skipped,
    }


def cmd_history(conn, radars_dir: Path, slug: str, limit: int) -> dict:
    history = runs(conn, slug, limit)
    if not history and not (radars_dir / f"{slug}.md").is_file():
        db.fail(f"no Radar '{slug}' and no stored runs for it")
    marks = triage_marks(conn, slug)
    return {"command": "history", "radar": slug, "count": len(history),
            "runs": [{**{k: r[k] for k in ("run_id", "run_at", "as_of", "status", "state", "triggered",
                                           "alerted", "finding_count", "fingerprint", "message")},
                      "triage": triage_of(marks, slug, r),
                      "alert_reason": (r["data"].get("alert") or {}).get("reason"),
                      "error": r["data"].get("error"),
                      "findings": [{"key": f["key"], "message": f["message"]}
                                   for f in r["data"].get("findings", [])]} for r in history]}


def cmd_triage_list(conn, radars_dir: Path, slug: str | None, status: str, limit: int) -> dict:
    """The inbox: one item per Radar and fingerprint among the runs that found something, newest first."""
    if slug is not None and not core.SLUG_RE.match(slug):
        db.fail(f"'{slug}' is not a Radar name (lower-case letters, digits and dashes)")
    marks = triage_marks(conn, slug)
    names = {}
    for path in radar_files(radars_dir):
        try:
            names[path.stem] = core.load_radar(path)["name"]
        except RadarError:
            names[path.stem] = path.stem
    rows = conn.execute(
        "SELECT slug, fingerprint, MIN(as_of) AS first_found, MAX(as_of) AS last_found, COUNT(*) AS runs, "
        "MAX(id) AS last_id, MAX(alerted) AS alerted, MAX(run_at) AS last_run_at FROM radar_runs "
        "WHERE triggered = 1" + (" AND slug = ?" if slug else "") +
        " GROUP BY slug, fingerprint ORDER BY MAX(as_of) DESC, MAX(id) DESC", (slug,) if slug else ()).fetchall()
    items, counts = [], {"new": 0, **{k: 0 for k in TRIAGE_STATUSES}}
    for r in rows:
        mark = marks.get((r["slug"], r["fingerprint"])) or {}
        state = mark.get("status", "new")
        counts[state] += 1
        if status != "all" and state != status:
            continue
        if len(items) >= limit:
            continue
        last = _row(conn.execute("SELECT * FROM radar_runs WHERE id = ?", (r["last_id"],)).fetchone())
        items.append({
            "radar": r["slug"], "name": names.get(r["slug"], r["slug"]), "fingerprint": r["fingerprint"],
            "status": state, "noted_at": mark.get("noted_at"),
            "found_again_since_noted": bool(mark) and r["last_run_at"] > mark["noted_at"],
            "first_found": r["first_found"], "last_found": r["last_found"], "runs": r["runs"],
            "alerted": bool(r["alerted"]), "finding_count": last["finding_count"], "message": last["message"],
            "findings": [f["message"] for f in last["data"].get("findings", [])]})
    total = sum(counts.values())
    return {"command": "triage list", "radar": slug, "status": status, "count": len(items), "total": total,
            "counts": counts, "items": items}


def cmd_triage_set(conn, slug: str, fp: str, status: str) -> dict:
    """Note what the owner decided about one finding set. 'new' removes the note. Alerting is unaffected."""
    if not core.SLUG_RE.match(slug):
        db.fail(f"'{slug}' is not a Radar name (lower-case letters, digits and dashes)")
    if not FINGERPRINT_RE.match(fp):
        db.fail("--fingerprint must be the 32-character fingerprint of a stored run (see triage list)")
    if status not in TRIAGE_STATUSES + ("new",):
        db.fail("--status must be kept, dismissed, adviser or new")
    if not conn.execute("SELECT 1 FROM radar_runs WHERE slug = ? AND fingerprint = ? AND triggered = 1",
                        (slug, fp)).fetchone():
        db.fail(f"Radar '{slug}' has no stored run that found something with this fingerprint")
    db.init_schema(conn)              # creates radar_triage in a ledger made before the inbox existed
    before = triage_marks(conn, slug).get((slug, fp))
    previous = before["status"] if before else "new"
    noted_at = None
    if status == "new":
        conn.execute("DELETE FROM radar_triage WHERE slug = ? AND fingerprint = ?", (slug, fp))
    elif previous != status:
        noted_at = db.now_utc()
        conn.execute("INSERT INTO radar_triage(slug, fingerprint, status, noted_at) VALUES (?,?,?,?) "
                     "ON CONFLICT(slug, fingerprint) DO UPDATE SET status = excluded.status, "
                     "noted_at = excluded.noted_at", (slug, fp, status, noted_at))
    else:
        noted_at = before["noted_at"]
    conn.commit()
    return {"command": "triage set", "radar": slug, "fingerprint": fp, "status": status, "previous": previous,
            "changed": previous != status, "noted_at": noted_at}


def build_parser() -> argparse.ArgumentParser:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger")
    common.add_argument("--radars-dir", default=argparse.SUPPRESS,
                        help="folder with the Radar files (default: workflows/radars)")
    common.add_argument("--as-of", default=argparse.SUPPRESS, help="date to check (default: today)")
    p.add_argument("--radars-dir", help="folder with the Radar files (default: workflows/radars)")
    p.add_argument("--as-of", help="date to check (default: today)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", parents=[common], help="all Radars, whether they are valid and due")
    for name in ("run", "run-due"):
        s = sub.add_parser(name, parents=[common])
        if name == "run":
            s.add_argument("slug", help="file name of the Radar without .md")
        s.add_argument("--send", action="store_true", help="deliver alerts by email and/or Telegram")
        s.add_argument("--dry-run", action="store_true", help="store nothing and send nothing")
    s = sub.add_parser("history", parents=[common], help="stored runs of one Radar, newest first")
    s.add_argument("slug")
    s.add_argument("--limit", type=int, default=20)
    s = sub.add_parser("probe", parents=[common], help="derived checks used by Radars")
    s.add_argument("probe", choices=["spending-pace"])
    s.add_argument("--months", type=int, default=3, help="previous months to average (default 3)")
    s = sub.add_parser("triage", parents=[common], help="the inbox: what was found and what you decided about it")
    tsub = s.add_subparsers(dest="triage_command", required=True)
    t = tsub.add_parser("list", parents=[common], help="one item per Radar and finding set, newest first")
    t.add_argument("--slug", help="only this Radar")
    t.add_argument("--status", default="all", choices=["all", "new", *TRIAGE_STATUSES])
    t.add_argument("--limit", type=int, default=50)
    t = tsub.add_parser("set", parents=[common], help="note kept / dismissed / adviser, or new to clear it")
    t.add_argument("--slug", required=True)
    t.add_argument("--fingerprint", required=True)
    t.add_argument("--status", required=True, choices=["new", *TRIAGE_STATUSES])
    return p


def main(argv: list[str] | None = None, deliver_fn=deliver) -> None:
    args = build_parser().parse_args(argv)
    as_of = args.as_of or db.today()
    try:
        date.fromisoformat(as_of)
    except ValueError:
        db.fail(f"--as-of must be YYYY-MM-DD, got {as_of!r}")
    radars_dir = Path(args.radars_dir) if args.radars_dir else RADARS_DIR
    db_file = str(db.db_path(args.db))

    if args.command == "probe":
        if not 1 <= args.months <= 24:
            db.fail("--months must be between 1 and 24")
        db.connect(args.db).close()
        db.emit(spending_pace(db_file, as_of, args.months))
        return

    conn = db.connect(args.db)
    if args.command == "triage":
        if args.triage_command == "list":
            db.emit(cmd_triage_list(conn, radars_dir, args.slug, args.status, max(args.limit, 1)))
        else:
            db.emit(cmd_triage_set(conn, args.slug, args.fingerprint, args.status))
        return
    if args.command == "list":
        db.emit(cmd_list(conn, radars_dir, as_of))
    elif args.command == "history":
        db.emit(cmd_history(conn, radars_dir, args.slug, max(args.limit, 1)))
    elif args.command == "run":
        try:
            load(radars_dir, args.slug)
        except RadarError as e:
            if not (radars_dir / f"{args.slug}.md").is_file():
                db.fail(str(e))               # a name that does not exist is a typo, not a failed Radar
        out = execute(conn, radars_dir, args.slug, as_of, db_file, send=args.send, dry_run=args.dry_run,
                      deliver_fn=deliver_fn)
        db.emit({"command": "run", **out})
        if out["status"] == "undelivered" or (out["alert"] and args.send and not args.dry_run
                                               and not (out["delivery"] or {}).get("delivered")):
            sys.exit(1)
    else:
        out = cmd_run_due(conn, radars_dir, as_of, db_file, args.send, args.dry_run, deliver_fn)
        db.emit(out)
        if out["undelivered"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
