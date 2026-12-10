#!/usr/bin/env python3
"""The unattended daily job: generate its launchd files, run it, and report when it last ran.

Usage:
  python tools/schedule.py generate [--hour 7] [--minute 30] [--out-dir scripts]
  python tools/schedule.py run      [--as-of YYYY-MM-DD] [--dry-run] [--db PATH]
  python tools/schedule.py status   [--db PATH]

generate  Writes two files and installs NOTHING: scripts/run_scheduled.sh (the wrapper launchd starts) and
          scripts/com.plutus.daily.plist (the launchd job: every day at the given time, and once at
          login so a day on which the Mac was off is caught up). Both use absolute paths and the project
          venv. The output lists the exact commands to install and to uninstall the job.
run       What the wrapper calls. Loads .env, then runs these steps in order, each as its own process:
            1 import_inbox        statement files you put in data/imports/inbox/: each is loaded only when
                                  it adds up (tools/import_inbox.py), otherwise it stays there and the step
                                  counts as failed, so you hear about it. An empty folder is no work
            2 fetch_fx            ECB rates
            3 fetch_prices eodhd  only when EODHD_API_KEY is set in .env, otherwise skipped
            4 snapshot_net_worth  today; when days were missed, every day since the last snapshot
                                  (at most 90 days back)
            5 radar_run.py run-due --send
            6 export_dashboard --target local
            7 build_dashboard (the local web page, outputs/dashboard.html)
          Six more steps run only when they are switched on (otherwise they are listed under
          optional_steps_off and nothing is contacted). Five by .env:
            fetch_prices_yahoo    after step 2, when DAILY_YAHOO_PRICES=yes (sends the symbols you hold)
            sync_bitvavo          before the snapshot, when BITVAVO_API_KEY and BITVAVO_API_SECRET are set
                                  (the step fails until you have confirmed once that the key is view-only:
                                  tools/sync_bitvavo.py --key-is-view-only)
            sync_lightyear        before the snapshot, when LIGHTYEAR_CLIENT_ID is set (sign in once with
                                  tools/sync_lightyear.py login; the step fails when the sign-in expired
                                  or is refused: sign in again)
            digest                when DIGEST lists daily, weekly and/or monthly (e.g. DIGEST=weekly,daily):
                                  the summary of the last complete week or month, sent once per period,
                                  and with daily what matters today (tools/today.py), sent once a day and
                                  only on a day with something new (tools/digest.py). It runs after the
                                  Radars, so today's Radar results are in it
            backup                last, when BACKUP_DIR is set: backup_ledger.py create --out BACKUP_DIR,
                                  encrypted when BACKUP_PASSPHRASE is set
          A failing step does not stop the others: each works with the data that is there. One line per
          run is appended to .tmp/heartbeat.jsonl (or $PLUTUS_HEARTBEAT): start, end and the status of
          every step. When at least one step failed, ONE alert naming all failed steps is sent through
          send_email.py / send_telegram.py (whichever is configured in .env). The same failures on a later
          run are not sent again within 72 hours. No step calls a language model.
          --dry-run prints the commands without running anything and writes no heartbeat.
status    The last heartbeat and its age. Warns when it is older than 36 hours, when the last run had a
          failed step, or when there is no heartbeat at all.

macOS note: macOS protects ~/Desktop, ~/Documents and ~/Downloads. With the project in one of those, a launchd
job may be refused access ("Operation not permitted") until /bin/bash and the venv's python are given Full Disk
Access in System Settings > Privacy & Security, or the project is moved to a folder that is not protected (for
example ~/Plutus; then run generate again, because the files hold absolute paths).
Output: JSON.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shlex
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, output_delivery as delivery  # noqa: E402
from tools import radar_run  # noqa: E402

TOOLS_DIR = Path(__file__).resolve().parent
LABEL = "com.plutus.daily"
HEARTBEAT = db.ROOT / ".tmp" / "heartbeat.jsonl"
STALE_HOURS = 36
REPEAT_ALERT_HOURS = 72
MAX_CATCH_UP_DAYS = 90
STEP_TIMEOUT = 900


def heartbeat_path() -> Path:
    return Path(os.environ.get("PLUTUS_HEARTBEAT") or HEARTBEAT)


# ---------- generate ----------

def wrapper_script(project: Path) -> str:
    return f"""#!/bin/bash
# Generated by tools/schedule.py generate. Do not edit by hand: change schedule.py and generate again.
# Daily Plutus job. It starts tools/schedule.py run with the project's own Python, which loads .env
# and runs: import_inbox, fetch_fx, fetch_prices (if configured), sync_bitvavo (if configured), sync_lightyear (if configured), snapshot_net_worth,
# radar_run.py run-due --send, export_dashboard --target local, build_dashboard, backup (if configured).
# Python tools only; no language model is called.
set -u
PROJECT={shlex.quote(str(project))}
PYTHON="$PROJECT/.venv/bin/python"
stamp() {{ date -u +%Y-%m-%dT%H:%M:%SZ; }}

umask 077
if ! cd "$PROJECT"; then
  echo "$(stamp) cannot open $PROJECT (macOS may be blocking access: see tools/schedule.py --help)" >&2
  exit 78
fi
if [ ! -x "$PYTHON" ]; then
  echo "$(stamp) no Python at $PYTHON (create the venv and install requirements.txt)" >&2
  exit 78
fi
exec "$PYTHON" "$PROJECT/tools/schedule.py" run "$@"
"""


def plist_bytes(project: Path, script: Path, hour: int, minute: int, log: Path) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": ["/bin/bash", str(script)],
        "WorkingDirectory": str(project),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }, sort_keys=False)


def cmd_generate(args) -> dict:
    if not (0 <= args.hour <= 23 and 0 <= args.minute <= 59):
        db.fail("--hour must be 0-23 and --minute 0-59")
    project = db.ROOT
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else project / "scripts"
    out_dir.mkdir(parents=True, exist_ok=True)
    # with the default folder the plist points at scripts/run_scheduled.sh inside the project
    script = out_dir / "run_scheduled.sh"
    plist = out_dir / f"{LABEL}.plist"
    log = Path.home() / "Library" / "Logs" / "plutus-daily.log"
    script.write_text(wrapper_script(project), encoding="utf-8")
    script.chmod(0o755)
    plist.write_bytes(plist_bytes(project, script, args.hour, args.minute, log))
    target = f"~/Library/LaunchAgents/{LABEL}.plist"
    q = shlex.quote
    return {
        "command": "generate", "installed": False, "label": LABEL,
        "files": {"wrapper": str(script), "plist": str(plist)},
        "runs_at": f"{args.hour:02d}:{args.minute:02d} every day, and once at login",
        "job_log": str(log), "heartbeat": str(heartbeat_path()),
        "install_commands": [
            f"cp {q(str(plist))} {target}",
            f"launchctl bootout gui/$(id -u)/{LABEL} 2>/dev/null; launchctl bootstrap gui/$(id -u) {target}",
            f"{q(str(project / '.venv' / 'bin' / 'python'))} {q(str(project / 'tools' / 'schedule.py'))} status",
        ],
        "uninstall_commands": [
            f"launchctl bootout gui/$(id -u)/{LABEL}",
            f"rm {target}",
        ],
        "try_once_by_hand": f"/bin/bash {q(str(script))} --dry-run",
        "notes": [
            "Nothing was installed or loaded. Run the install commands yourself in Terminal; the second "
            "one loads the job, which then runs once at once (RunAtLoad), and the third shows the heartbeat "
            "it wrote once that run is done.",
            "macOS protects ~/Desktop, ~/Documents and ~/Downloads. If the job log shows 'Operation not "
            "permitted', give /bin/bash and the venv's python Full Disk Access (System Settings > Privacy & "
            "Security > Full Disk Access), or move the project out of the protected folder and run "
            "'schedule.py generate' again.",
            "The files contain absolute paths: generate again after moving or renaming the project.",
            "The job only runs while this Mac is on and you are logged in. A missed day is caught up at the "
            "next login or wake: snapshots for the missed days, and each Radar once for its period.",
            "Alerts need ALERT_EMAIL_TO + SMTP_HOST or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID in .env.",
        ],
    }


# ---------- run ----------

def run_step(argv: list[str], env: dict, timeout: int = STEP_TIMEOUT) -> tuple[int, dict | None, str]:
    """Run one tool. Returns (exit code, parsed JSON or None, last line of stderr/stdout for errors)."""
    try:
        proc = subprocess.run([sys.executable, str(TOOLS_DIR / argv[0]), *argv[1:]], capture_output=True,
                              text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, None, f"did not finish within {timeout} seconds"
    except OSError as e:
        return 127, None, f"could not be started: {e}"
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = None
    tail = (proc.stderr.strip().splitlines() or proc.stdout.strip().splitlines() or [""])[-1]
    return proc.returncode, result if isinstance(result, dict) else None, tail[:300]


def last_snapshot(db_file: str, as_of: str) -> str | None:
    """Date of the newest stored snapshot on or before `as_of` (read-only), or None."""
    try:
        conn = sqlite3.connect(f"file:{Path(db_file).resolve()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT MAX(as_of) FROM snapshots WHERE as_of <= ?", (as_of,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def snapshot_args(db_file: str, as_of: str) -> tuple[list[str], str | None]:
    """Arguments for snapshot_net_worth.py: today only, or a daily backfill over the missed days."""
    last = last_snapshot(db_file, as_of)
    today = date.fromisoformat(as_of)
    if last is None or (today - date.fromisoformat(last)).days <= 1:
        return ["snapshot_net_worth.py", "--db", db_file, "--as-of", as_of], None
    start = max(date.fromisoformat(last) + timedelta(days=1), today - timedelta(days=MAX_CATCH_UP_DAYS))
    return (["snapshot_net_worth.py", "--db", db_file, "--backfill", start.isoformat(), as_of,
             "--freq", "daily"], f"catching up from {start.isoformat()} (last snapshot {last})")


def _yes(value: str | None) -> bool:
    return (value or "").strip().lower() in ("yes", "true", "1", "on")


def optional_steps(db_file: str, settings: dict) -> tuple[dict[str, dict], list[dict]]:
    """Steps that .env switches on: ({name: step}, [{name, reason}] for the ones that are off)."""
    on: dict[str, dict] = {}
    off: list[dict] = []
    if _yes(settings.get("DAILY_YAHOO_PRICES")) and settings.get("EODHD_API_KEY"):
        off.append({"name": "fetch_prices_yahoo", "reason": "EODHD_API_KEY is set: an instrument has one price "
                                                            "symbol, in one provider's format, so only EODHD runs"})
    elif _yes(settings.get("DAILY_YAHOO_PRICES")):
        on["fetch_prices_yahoo"] = {"name": "fetch_prices_yahoo", "argv": ["fetch_prices.py", "yahoo", "--db", db_file]}
    else:
        off.append({"name": "fetch_prices_yahoo", "reason": "DAILY_YAHOO_PRICES is not 'yes' in .env"})
    if settings.get("BITVAVO_API_KEY") and settings.get("BITVAVO_API_SECRET"):
        on["sync_bitvavo"] = {"name": "sync_bitvavo", "argv": ["sync_bitvavo.py", "--db", db_file]}
    else:
        off.append({"name": "sync_bitvavo", "reason": "BITVAVO_API_KEY / BITVAVO_API_SECRET are not set in .env"})
    if settings.get("LIGHTYEAR_CLIENT_ID"):
        on["sync_lightyear"] = {"name": "sync_lightyear", "argv": ["sync_lightyear.py", "sync", "--db", db_file]}
    else:
        off.append({"name": "sync_lightyear", "reason": "LIGHTYEAR_CLIENT_ID is not set in .env"})
    if settings.get("DIGEST"):
        on["digest"] = {"name": "digest", "argv": ["digest.py", "run-due", "--send", "--db", db_file]}
    else:
        off.append({"name": "digest", "reason": "DIGEST is not set in .env (daily, weekly and/or monthly, "
                                                "separated by commas)"})
    if settings.get("BACKUP_DIR"):
        argv = ["backup_ledger.py", "create", "--out", settings["BACKUP_DIR"], "--db", db_file]
        note = None
        if settings.get("BACKUP_PASSPHRASE"):
            argv.append("--encrypt")
        else:
            note = "not encrypted: BACKUP_PASSPHRASE is not set in .env"
        on["backup"] = {"name": "backup", "argv": argv, "note": note}
    else:
        off.append({"name": "backup", "reason": "BACKUP_DIR is not set in .env: the ledger is NOT backed up "
                                                "by the daily job"})
    if settings.get("VAULT_KEY"):      # the online copy (tools/cloud_ledger.py): the key in .env is the switch
        log = ["--job-log"] if _yes(settings.get("CLOUD_JOB_LOG")) else []      # the job's own run record goes too, or not
        on["cloud_in"] = {"name": "cloud_in", "argv": ["cloud_ledger.py", "sync", "--confirm", "--lock", "--db", db_file] + log,
                          "note": "brings what was changed in the hosted app to this Mac; the hosted app lets no change in until cloud_out"}
        on["cloud_out"] = {"name": "cloud_out", "argv": ["cloud_ledger.py", "sync", "--confirm", "--unlock", "--db", db_file] + log,
                           "note": "stores this run's result as the next encrypted version of the online copy"}
    else:
        off.append({"name": "cloud_ledger", "reason": "VAULT_KEY is not set in .env: there is no online copy"})
    return on, off


def plan(db_file: str, as_of: str, settings: dict) -> list[dict]:
    snap_argv, snap_note = snapshot_args(db_file, as_of)
    prices = {"name": "fetch_prices", "argv": ["fetch_prices.py", "eodhd", "--db", db_file]}
    if not settings.get("EODHD_API_KEY"):
        prices["skip"] = "EODHD_API_KEY is not set in .env (prices come from files)"
    extra, _ = optional_steps(db_file, settings)
    if "digest" in extra:
        extra["digest"]["argv"] += ["--as-of", as_of]
    steps = [
        extra.get("cloud_in"),        # before anything writes: this run then builds on what the hosted app changed
        # first, so the rates, the snapshot and the Radars of this run already see what was put in the inbox
        {"name": "import_inbox", "argv": ["import_inbox.py", "run", "--db", db_file]},
        {"name": "fetch_fx", "argv": ["fetch_fx.py", "--db", db_file]},
        prices,
        extra.get("fetch_prices_yahoo"),
        extra.get("sync_bitvavo"),
        extra.get("sync_lightyear"),
        {"name": "snapshot_net_worth", "argv": snap_argv, "note": snap_note},
        {"name": "radars", "argv": ["radar_run.py", "run-due", "--send", "--db", db_file, "--as-of", as_of]},
        {"name": "export_dashboard", "argv": ["export_dashboard.py", "--target", "local", "--db", db_file,
                                              "--as-of", as_of]},
        {"name": "build_dashboard", "argv": ["build_dashboard.py", "--db", db_file, "--as-of", as_of]},
        extra.get("digest"),
        extra.get("backup"),          # after everything that writes the ledger, so the copy holds it all
        extra.get("cloud_out"),       # and then the online copy gets the same, and the hosted app may change things again
    ]
    return [s for s in steps if s]


def judge(name: str, code: int, result: dict | None, tail: str) -> tuple[str, str | None, dict]:
    """Status of a finished step: ('ok' | 'failed', error text, a few facts for the heartbeat).
    The facts are counts, dates and statuses only: no amounts are copied into the heartbeat."""
    facts: dict = {}
    r = result or {}
    if name == "import_inbox":
        facts = {k: r.get(k) for k in ("files", "imported", "already_imported", "refused", "waiting")}
    elif name == "fetch_fx":
        facts = {k: r.get(k) for k in ("latest_date", "inserted", "updated")}
    elif name in ("fetch_prices", "fetch_prices_yahoo"):
        facts = {"inserted": r.get("inserted"), "updated": r.get("updated"),
                 "errors": len(r.get("errors") or []), "held_without_price": len(r.get("held_without_price") or [])}
    elif name == "sync_bitvavo":
        facts = {"positions": r.get("positions_count"), "without_price": len(r.get("without_price") or [])}
    elif name == "sync_lightyear":
        facts = {"positions": r.get("positions_count"), "without_price": len(r.get("without_price") or []),
                 "transactions_inserted": r.get("transactions_inserted")}
    elif name in ("cloud_in", "cloud_out"):
        facts = {"did": str(r.get("would") or "").split(":")[0] or None, "version": r.get("version"),
                 "changed_here": len(r.get("changed_here") or []), "conflict": r.get("conflict")}
    elif name == "digest":
        facts = {k: r.get(k) for k in ("enabled", "sent", "undelivered")}
    elif name == "backup":
        facts = {"encrypted": r.get("encrypted"), "kept": r.get("kept"), "integrity": r.get("integrity_check")}
    elif name == "snapshot_net_worth":
        facts = {k: r.get(k) for k in ("status", "complete", "stored", "updated", "unchanged", "refused")
                 if k in r}
    elif name == "radars":
        facts = {k: r.get(k) for k in ("ran", "triggered", "alerts", "failed", "undelivered")}
    elif name == "export_dashboard":
        facts = {"complete": r.get("complete"), "data_warnings": r.get("data_warnings")}
    elif name == "build_dashboard":
        facts = {"complete": r.get("complete"), "attention_items": r.get("attention_items")}
    if code != 0 or result is None or r.get("ok") is False:
        error = r.get("error") or tail or f"exit code {code}"
        if name == "radars" and r.get("undelivered"):
            error = f"{r['undelivered']} Radar alert(s) could not be delivered"
        if name == "import_inbox" and r.get("refused"):        # the reasons hold file names: they stay in the tool
            error = (f"{r['refused']} file(s) in the import inbox could not be loaded "
                     "(tools/import_inbox.py scan says why)")
        return "failed", " ".join(str(error).split())[:300], facts
    if name == "digest" and r.get("undelivered"):
        return "failed", f"{r['undelivered']} summary message(s) could not be delivered", facts
    if name in ("fetch_prices", "fetch_prices_yahoo") and facts["errors"]:
        return "failed", f"{facts['errors']} instrument(s) could not be fetched", facts
    if name == "snapshot_net_worth" and r.get("refused"):
        return "failed", f"{r['refused']} day(s) refused: something could not be valued (see data_quality.py)", facts
    return "ok", None, facts


def read_heartbeats(path: Path, limit: int = 50) -> list[dict]:
    """The last `limit` readable heartbeat lines, oldest first."""
    if not path.is_file():
        return []
    beats = []
    for raw in path.read_text(encoding="utf-8").splitlines()[-limit * 2:]:
        try:
            beat = json.loads(raw)
        except ValueError:
            continue
        if isinstance(beat, dict) and beat.get("end"):
            beats.append(beat)
    return beats[-limit:]


def _parse_ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def alert_needed(failed: list[dict], previous: list[dict], now: datetime) -> tuple[bool, str]:
    """One alert per run with failures, but not the same failures again within REPEAT_ALERT_HOURS."""
    if not failed:
        return False, "all steps ok"
    names = sorted(s["name"] for s in failed)
    for beat in reversed(previous):
        if beat.get("ok") is True:
            break                      # it worked in between: this is a new failure and deserves its own alert
        alert = beat.get("alert") or {}
        if alert.get("sent"):
            hours = (now - _parse_ts(beat["end"])).total_seconds() / 3600
            if sorted(alert.get("failed_steps") or []) == names and hours < REPEAT_ALERT_HOURS:
                return False, f"same failed steps as the alert sent {hours:.0f} hours ago"
            break
    return True, "at least one step failed"


def cmd_run(args, step_runner=run_step, deliver_fn=radar_run.deliver, env_path: Path | None = None,
            now_fn=db.now_utc) -> dict:
    settings = delivery.load_settings(env_path)
    env = {**os.environ, **settings}                       # .env reaches every step (PLUTUS_DB, keys)
    db_file = str(Path(args.db or settings.get("PLUTUS_DB") or os.environ.get("PLUTUS_DB") or db.DEFAULT_DB))
    as_of = args.as_of or db.today()
    try:
        date.fromisoformat(as_of)
    except ValueError:
        db.fail(f"--as-of must be YYYY-MM-DD, got {as_of!r}")
    steps = plan(db_file, as_of, settings)
    if args.dry_run:
        return {"command": "run", "dry_run": True, "as_of": as_of, "ledger": db_file,
                "steps": [{"name": s["name"], "would_run": None if s.get("skip") else " ".join(
                               shlex.quote(a) for a in s["argv"]),
                           "skipped": s.get("skip"), "note": s.get("note")} for s in steps],
                "optional_steps_off": optional_steps(db_file, settings)[1],
                "heartbeat": str(heartbeat_path())}

    start = now_fn()
    done = []
    ledger_missing = not Path(db_file).is_file()
    for s in steps:
        entry = {"name": s["name"], "status": "skipped", "seconds": 0, "exit_code": None, "error": None}
        if s.get("note"):
            entry["note"] = s["note"]
        if s.get("skip"):
            entry["error"] = s["skip"]
        elif ledger_missing:
            entry.update(status="failed", error=f"ledger not found at {db_file}")
        else:
            t0 = time.monotonic()
            code, result, tail = step_runner(s["argv"], env)
            status, error, facts = judge(s["name"], code, result, tail)
            entry.update(status=status, seconds=round(time.monotonic() - t0, 1), exit_code=code,
                         error=error, facts=facts)
        done.append(entry)

    failed = [s for s in done if s["status"] == "failed"]
    path = heartbeat_path()
    need, why = alert_needed(failed, read_heartbeats(path), _parse_ts(now_fn()))
    alert = {"needed": bool(failed), "sent": False, "reason": why,
             "failed_steps": [s["name"] for s in failed]}
    if need:
        lines = [f"Plutus daily job: {len(failed)} of {len(done)} steps failed (run for {as_of})."]
        lines += [f"- {s['name']}: {s['error']}" for s in failed]
        ok_names = ", ".join(s["name"] for s in done if s["status"] == "ok") or "none"
        lines.append(f"Steps that worked: {ok_names}. Details: tools/schedule.py status")
        text = delivery.mask_account_numbers("\n".join(lines))
        info = deliver_fn("Plutus daily job: a step failed", text, False)
        alert.update(sent=bool(info.get("delivered")), error=info.get("error"),
                     channels=[c["channel"] for c in info.get("channels", []) if c.get("sent")])
    beat = {"start": start, "end": now_fn(), "as_of": as_of, "ok": not failed, "steps": done, "alert": alert,
            "optional_steps_off": [x["name"] for x in optional_steps(db_file, settings)[1]]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(beat, ensure_ascii=False) + "\n")
        written = True
    except OSError as e:
        written = False
        beat["heartbeat_error"] = str(e)
    out = {"command": "run", "dry_run": False, "ledger": db_file, "heartbeat": str(path), "heartbeat_written": written, **beat}
    if written and not ledger_missing and any(s["name"] == "cloud_out" and "--job-log" in s["argv"] for s in steps):
        # the line just written reaches the online copy too, so the hosted app shows this run and not yesterday's
        code, result, _ = step_runner(["cloud_ledger.py", "sync", "--confirm", "--db", db_file, "--job-log"], env)
        out["online_copy_knows_this_run"] = code == 0 and bool((result or {}).get("ok"))
    return out


# ---------- status ----------

def cmd_status(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    path = heartbeat_path()
    beats = read_heartbeats(path)
    installed = (Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist").is_file()
    out = {"command": "status", "heartbeat": str(path), "found": bool(beats), "job_file_installed": installed,
           "stale_after_hours": STALE_HOURS, "last_run": None, "age_hours": None, "stale": None,
           "warnings": [], "recent": []}
    if not installed:
        out["warnings"].append(f"no {LABEL}.plist in ~/Library/LaunchAgents: the daily job is not installed "
                               "(see tools/schedule.py generate)")
    if not beats:
        out["warnings"].append("no heartbeat yet: the daily job has never completed a run")
        out["stale"] = True
        return out
    last = beats[-1]
    age = (now - _parse_ts(last["end"])).total_seconds() / 3600
    out.update(last_run=last, age_hours=round(age, 1), stale=age > STALE_HOURS,
               recent=[{"end": b["end"], "as_of": b.get("as_of"), "ok": b.get("ok"),
                        "failed_steps": [s["name"] for s in b.get("steps", []) if s.get("status") == "failed"]}
                       for b in beats[-7:]])
    if out["stale"]:
        out["warnings"].append(f"the last run ended {age:.0f} hours ago (more than {STALE_HOURS}): the job is "
                               "not running. Check that the Mac was on, the job is installed, and the job log.")
    if "backup" in (last.get("optional_steps_off") or []):
        out["warnings"].append("the daily job makes no backup: set BACKUP_DIR (a folder outside the project) "
                               "and BACKUP_PASSPHRASE in .env")
    failed = [s for s in last.get("steps", []) if s.get("status") == "failed"]
    for s in failed:
        out["warnings"].append(f"last run: step {s['name']} failed: {s.get('error')}")
    if failed and not (last.get("alert") or {}).get("sent"):
        reason = (last.get("alert") or {}).get("error") or (last.get("alert") or {}).get("reason")
        out["warnings"].append(f"no alert was sent for that failure ({reason})")
    return out


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("generate", parents=[common], help="write the wrapper script and the launchd plist")
    s.add_argument("--hour", type=int, default=7)
    s.add_argument("--minute", type=int, default=30)
    s.add_argument("--out-dir", help="where to write the two files (default: scripts/ in the project)")
    s = sub.add_parser("run", parents=[common], help="run the daily steps now")
    s.add_argument("--as-of", help="date to run for (default: today)")
    s.add_argument("--dry-run", action="store_true", help="show the steps, run nothing")
    sub.add_parser("status", parents=[common], help="when the job last ran and how it went")
    args = p.parse_args(argv)

    if args.command == "generate":
        db.emit(cmd_generate(args))
    elif args.command == "status":
        db.emit(cmd_status())
    else:
        out = cmd_run(args)
        db.emit(out)
        if not out.get("dry_run") and not out.get("ok"):
            sys.exit(1)


if __name__ == "__main__":
    main()
