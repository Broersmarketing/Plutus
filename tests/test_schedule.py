"""Tests for tools/schedule.py: the generated launchd files, the daily run, the heartbeat and status.

Nothing is installed or loaded and nothing is sent: 'generate' writes into a temp folder, 'run' gets a fake
step runner (or real tools against a copy of the demo ledger, without fetch_fx and without --send) and a
fake alert sender, and the heartbeat goes to $PLUTUS_HEARTBEAT in the temp folder.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import plistlib
import shlex
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import schedule  # noqa: E402

PY = sys.executable
AS_OF = "2026-09-30"
STEPS = ["import_inbox", "fetch_fx", "fetch_prices", "snapshot_net_worth", "radars", "export_dashboard",
         "build_dashboard"]


@pytest.fixture(autouse=True)
def private_files(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.setenv("PLUTUS_HEARTBEAT", str(tmp_path / "heartbeat.jsonl"))
    monkeypatch.setenv("PLUTUS_OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.delenv("PLUTUS_DB", raising=False)


@pytest.fixture(scope="session")
def demo_template(tmp_path_factory) -> Path:
    spec = importlib.util.spec_from_file_location("seed_demo", ROOT / "tests" / "fixtures" / "seed_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    path = tmp_path_factory.mktemp("schedule_demo") / "demo.db"
    mod.build(str(path))
    return path


@pytest.fixture
def demo(demo_template, tmp_path) -> Path:
    path = tmp_path / "ledger.db"
    shutil.copy(demo_template, path)
    return path


@pytest.fixture
def no_env(tmp_path) -> Path:
    path = tmp_path / "empty.env"
    path.write_text("")
    return path


class Clock:
    """Hands out UTC timestamps; advance() moves time between runs."""
    def __init__(self, start="2026-10-01T06:30:00Z"):
        self.now = datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    def __call__(self) -> str:
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, hours: float) -> None:
        self.now = datetime.fromtimestamp(self.now.timestamp() + hours * 3600, tz=timezone.utc)


class Sender:
    def __init__(self, delivered=True):
        self.calls, self.delivered = [], delivered

    def __call__(self, subject, text, dry_run=False):
        self.calls.append((subject, text))
        return {"delivered": self.delivered, "channels": [{"channel": "telegram", "sent": self.delivered}],
                "error": None if self.delivered else "no alert channel is configured"}


def fake_runner(results: dict, seen: list):
    """Step runner that returns canned (exit code, JSON) per tool file and records what was asked."""
    def run(argv, env, timeout=0):
        seen.append((argv, env))
        code, result = results.get(argv[0], (0, {"ok": True}))
        return code, result, "last line of output"
    return run


def run(db, clock, sender, runner, env_path, as_of=AS_OF) -> dict:
    args = argparse.Namespace(db=str(db), as_of=as_of, dry_run=False)
    return schedule.cmd_run(args, step_runner=runner, deliver_fn=sender, env_path=env_path, now_fn=clock)


def beats() -> list[dict]:
    path = Path(os.environ["PLUTUS_HEARTBEAT"])
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_with_a_vault_key_the_run_starts_and_ends_with_the_online_copy(demo, tmp_path):
    env_file = tmp_path / "vault.env"
    backups = tmp_path / "elsewhere"
    env_file.write_text(f"VAULT_KEY=not-a-real-key\nBACKUP_DIR={backups}\nBACKUP_PASSPHRASE=a-long-passphrase\n")
    seen = []
    out = run(demo, Clock(), Sender(), fake_runner({}, seen), env_file)             # the job's run record stays here unless asked
    assert not any("--job-log" in a for a, _ in seen) and "online_copy_knows_this_run" not in out
    assert [a[1:4] for a, _ in seen if a[0] == "cloud_ledger.py"] == [["sync", "--confirm", "--lock"], ["sync", "--confirm", "--unlock"]]
    env_file.write_text(env_file.read_text() + "CLOUD_JOB_LOG=yes\n")
    seen = []
    results = {"cloud_ledger.py": (0, {"ok": True, "would": "download: the online changes come to this Mac", "version": 7,
                                       "changed_here": ["ledger.db"]})}
    out = run(demo, Clock(), Sender(), fake_runner(results, seen), env_file)
    names = [s["name"] for s in out["steps"]]
    assert names[0] == "cloud_in" and names[-2:] == ["backup", "cloud_out"] and "cloud_ledger" not in out["optional_steps_off"]
    calls = [a for a, _ in seen if a[0] == "cloud_ledger.py"]
    assert calls[0][1:4] == ["sync", "--confirm", "--lock"] and calls[1][1:4] == ["sync", "--confirm", "--unlock"]
    assert calls[0][-1] == calls[1][-1] == "--job-log"
    assert calls[2] == ["cloud_ledger.py", "sync", "--confirm", "--db", str(demo), "--job-log"]   # after the heartbeat line is written
    assert seen[-1][0] == calls[2] and out["online_copy_knows_this_run"] is True
    first = out["steps"][0]
    assert first["facts"] == {"did": "download", "version": 7, "changed_here": 1, "conflict": None}
    assert "not-a-real-key" not in json.dumps(out) + Path(os.environ["PLUTUS_HEARTBEAT"]).read_text()
    # both changed the ledger: the step fails with the reason, and the alert names it
    seen2, sender = [], Sender()
    clash = {"cloud_ledger.py": (1, {"ok": False, "conflict": ["ledger.db"], "error": "stop: both this Mac and the online copy changed ledger.db"})}
    out = run(demo, Clock(), sender, fake_runner(clash, seen2), env_file)
    assert out["steps"][0]["status"] == "failed" and "both this Mac" in out["steps"][0]["error"]
    assert out["alert"]["failed_steps"] == ["cloud_in", "cloud_out"]


# ---------- generate ----------

def test_generate_writes_a_wrapper_and_a_plist_and_installs_nothing(tmp_path):
    agents = Path.home() / "Library" / "LaunchAgents" / f"{schedule.LABEL}.plist"
    before = agents.stat().st_mtime if agents.exists() else None
    shipped = ROOT / "scripts" / "run_scheduled.sh"
    shipped_before = shipped.read_text() if shipped.exists() else None
    out_dir = tmp_path / "gen"
    proc = subprocess.run([PY, str(ROOT / "tools" / "schedule.py"), "generate", "--hour", "6", "--minute", "5",
                           "--out-dir", str(out_dir)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout)
    assert out["installed"] is False and out["runs_at"].startswith("06:05")

    script = out_dir / "run_scheduled.sh"
    text = script.read_text()
    assert os.access(script, os.X_OK)
    import shlex
    assert f"PROJECT={shlex.quote(str(ROOT))}" in text    # absolute path, quoted whenever it needs quoting
    assert '"$PROJECT/.venv/bin/python"' in text and 'tools/schedule.py" run "$@"' in text
    assert subprocess.run(["/bin/bash", "-n", str(script)]).returncode == 0      # valid shell syntax
    commands = text.replace(str(ROOT), "<project>").lower()       # the project path itself may hold any word
    for forbidden in ("claude", "anthropic", "curl ", "launchctl"):
        assert forbidden not in commands

    plist = plistlib.loads((out_dir / f"{schedule.LABEL}.plist").read_bytes())
    assert plist["Label"] == "com.plutus.daily"
    assert plist["ProgramArguments"] == ["/bin/bash", str(script.resolve())]
    assert plist["StartCalendarInterval"] == {"Hour": 6, "Minute": 5}
    assert plist["RunAtLoad"] is True and plist["WorkingDirectory"] == str(ROOT)
    assert all(Path(p).is_absolute() for p in (plist["StandardOutPath"], plist["StandardErrorPath"]))
    if shutil.which("plutil"):
        lint = subprocess.run(["plutil", "-lint", str(out_dir / f"{schedule.LABEL}.plist")], capture_output=True)
        assert lint.returncode == 0

    # the owner gets exact commands; the tool itself ran none of them
    install, uninstall = " && ".join(out["install_commands"]), " && ".join(out["uninstall_commands"])
    assert "launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.plutus.daily.plist" in install
    assert f"cp {shlex.quote(str(out_dir.resolve() / (schedule.LABEL + '.plist')))} ~/Library/LaunchAgents/" in install
    assert "launchctl bootout gui/$(id -u)/com.plutus.daily" in uninstall
    assert "rm ~/Library/LaunchAgents/com.plutus.daily.plist" in uninstall
    assert any("Full Disk Access" in n for n in out["notes"]) and any("~/Desktop" in n for n in out["notes"])
    assert (agents.stat().st_mtime if agents.exists() else None) == before
    assert (shipped.read_text() if shipped.exists() else None) == shipped_before

    bad = subprocess.run([PY, str(ROOT / "tools" / "schedule.py"), "generate", "--hour", "24",
                          "--out-dir", str(out_dir)], capture_output=True, text=True)
    assert bad.returncode == 1 and json.loads(bad.stdout)["ok"] is False


# ---------- run ----------

def test_a_clean_run_writes_one_heartbeat_and_sends_nothing(demo, no_env):
    seen, sender, clock = [], Sender(), Clock()
    out = run(demo, clock, sender, fake_runner({}, seen), no_env)
    assert out["ok"] is True and out["heartbeat_written"] is True and sender.calls == []
    assert [s["name"] for s in out["steps"]] == STEPS
    # no EODHD key in .env: prices are skipped, everything else ran
    assert [s["status"] for s in out["steps"]] == ["ok", "ok", "skipped", "ok", "ok", "ok", "ok"]
    assert "EODHD_API_KEY is not set" in out["steps"][2]["error"]
    assert [a[0] for a, _ in seen] == ["import_inbox.py", "fetch_fx.py", "snapshot_net_worth.py", "radar_run.py", "export_dashboard.py", "build_dashboard.py"]
    by_tool = {a[0]: a for a, _ in seen}
    assert by_tool["radar_run.py"][1:3] == ["run-due", "--send"] and by_tool["radar_run.py"][-2:] == ["--as-of", AS_OF]
    assert by_tool["export_dashboard.py"][1:3] == ["--target", "local"]
    assert by_tool["snapshot_net_worth.py"][-2:] == ["--as-of", AS_OF]            # no snapshot yet: today only
    assert all(str(demo) in a for a, _ in seen)                                   # every step gets --db
    hb = beats()
    assert len(hb) == 1 and hb[0]["ok"] is True and hb[0]["start"] == hb[0]["end"] == "2026-10-01T06:30:00Z"
    assert hb[0]["alert"] == {"needed": False, "sent": False, "reason": "all steps ok", "failed_steps": []}


def test_env_file_reaches_the_steps_and_switches_on_the_price_fetch(demo, tmp_path):
    env_file = tmp_path / "with_key.env"
    env_file.write_text("EODHD_API_KEY=demo-key-not-real\nTELEGRAM_CHAT_ID=1\n")
    seen = []
    out = run(demo, Clock(), Sender(), fake_runner({}, seen), env_file)
    assert [s["status"] for s in out["steps"]] == ["ok"] * 7
    argv, env = seen[2]
    assert argv[:2] == ["fetch_prices.py", "eodhd"] and env["EODHD_API_KEY"] == "demo-key-not-real"
    assert "demo-key-not-real" not in json.dumps(out)        # the key itself is never printed or logged
    assert "demo-key-not-real" not in Path(os.environ["PLUTUS_HEARTBEAT"]).read_text()


def test_optional_steps_run_only_when_env_switches_them_on(demo, tmp_path, no_env):
    # nothing configured: the three optional steps are not in the plan, and the heartbeat says so
    out = run(demo, Clock(), Sender(), fake_runner({}, []), no_env)
    assert out["optional_steps_off"] == ["fetch_prices_yahoo", "sync_bitvavo", "sync_lightyear", "digest", "backup",
                                         "cloud_ledger"]
    assert "online_copy_knows_this_run" not in out
    status = schedule.cmd_status(now=datetime(2026, 10, 1, 7, 0, tzinfo=timezone.utc))
    assert any("makes no backup" in w for w in status["warnings"])

    env_file = tmp_path / "all.env"
    backups = tmp_path / "elsewhere"
    env_file.write_text(f"DAILY_YAHOO_PRICES=yes\nBITVAVO_API_KEY=k-not-real\nBITVAVO_API_SECRET=s-not-real\n"
                        f"LIGHTYEAR_CLIENT_ID=https://example.invalid/client.json\n"
                        f"BACKUP_DIR={backups}\nBACKUP_PASSPHRASE=a-long-passphrase\nDIGEST=weekly\n")
    seen = []
    out = run(demo, Clock(), Sender(), fake_runner({}, seen), env_file)
    assert [s["name"] for s in out["steps"]] == [
        "import_inbox", "fetch_fx", "fetch_prices", "fetch_prices_yahoo", "sync_bitvavo", "sync_lightyear",
        "snapshot_net_worth", "radars", "export_dashboard", "build_dashboard", "digest", "backup"]
    # the inbox first, Bitvavo and Lightyear before the snapshot, backup last
    assert out["optional_steps_off"] == ["cloud_ledger"]   # no key
    by_tool = {" ".join(a[:2]): a for a, _ in seen}
    assert by_tool["fetch_prices.py yahoo"][2:] == ["--db", str(demo)]
    assert by_tool["sync_lightyear.py sync"][2:] == ["--db", str(demo)]
    assert by_tool["digest.py run-due"][2:] == ["--send", "--db", str(demo), "--as-of", AS_OF]
    assert by_tool["backup_ledger.py create"][2:] == ["--out", str(backups), "--db", str(demo), "--encrypt"]
    text = json.dumps(out) + Path(os.environ["PLUTUS_HEARTBEAT"]).read_text()
    assert "s-not-real" not in text and "a-long-passphrase" not in text       # secrets never reach the output

    # both price sources switched on: only the paid one runs, and the output says why
    env_file.write_text("DAILY_YAHOO_PRICES=yes\nEODHD_API_KEY=k-not-real\n")
    out = run(demo, Clock(), Sender(), fake_runner({}, []), env_file)
    assert "fetch_prices_yahoo" in out["optional_steps_off"] and "fetch_prices_yahoo" not in [s["name"] for s in out["steps"]]

    # a backup folder without a passphrase still backs up, and says it is not encrypted
    env_file.write_text(f"BACKUP_DIR={backups}\n")
    seen = []
    out = run(demo, Clock(), Sender(), fake_runner({}, seen), env_file)
    step = out["steps"][-1]
    assert step["name"] == "backup" and "not encrypted" in step["note"] and "--encrypt" not in seen[-1][0]


def test_a_failed_backup_or_bitvavo_sync_is_reported(demo, tmp_path):
    env_file = tmp_path / "b.env"
    env_file.write_text(f"BITVAVO_API_KEY=k\nBITVAVO_API_SECRET=s\nBACKUP_DIR={tmp_path / 'b'}\n")
    results = {"sync_bitvavo.py": (1, {"ok": False, "error": "Bitvavo answered HTTP 403"}),
               "backup_ledger.py": (1, {"ok": False, "error": "the backup folder is inside the project"})}
    sender = Sender()
    out = run(demo, Clock(), sender, fake_runner(results, []), env_file)
    assert out["alert"]["failed_steps"] == ["sync_bitvavo", "backup"] and len(sender.calls) == 1
    assert "- backup: the backup folder is inside the project" in sender.calls[0][1]


def test_failed_steps_do_not_stop_the_others_and_give_exactly_one_alert(demo, no_env):
    results = {"fetch_fx.py": (1, {"ok": False, "error": "could not reach the ECB: timed out"}),
               "export_dashboard.py": (1, None)}
    seen, sender, clock = [], Sender(), Clock()
    out = run(demo, clock, sender, fake_runner(results, seen), no_env)
    assert out["ok"] is False
    assert [s["status"] for s in out["steps"]] == ["ok", "failed", "skipped", "ok", "ok", "failed", "ok"]
    assert len(seen) == 6                                    # the snapshot and the Radars still ran
    assert len(sender.calls) == 1                            # ONE alert for the two failures
    subject, text = sender.calls[0]
    assert subject == "Plutus daily job: a step failed"
    assert text.splitlines() == [
        "Plutus daily job: 2 of 7 steps failed (run for 2026-09-30).",
        "- fetch_fx: could not reach the ECB: timed out",
        "- export_dashboard: last line of output",
        "Steps that worked: import_inbox, snapshot_net_worth, radars, build_dashboard. Details: tools/schedule.py status",
    ]
    assert out["alert"]["sent"] is True and out["alert"]["failed_steps"] == ["fetch_fx", "export_dashboard"]

    # one hour later the same two steps fail again: heartbeat yes, second alert no
    clock.advance(1)
    out = run(demo, clock, sender, fake_runner(results, seen), no_env)
    assert out["ok"] is False and len(sender.calls) == 1 and "same failed steps" in out["alert"]["reason"]
    # a different set of failures is news
    clock.advance(1)
    out = run(demo, clock, sender, fake_runner({"fetch_fx.py": results["fetch_fx.py"]}, seen), no_env)
    assert len(sender.calls) == 2 and out["alert"]["failed_steps"] == ["fetch_fx"]
    # and the same failure is repeated once 72 hours have passed since that alert
    clock.advance(71)
    run(demo, clock, sender, fake_runner({"fetch_fx.py": results["fetch_fx.py"]}, seen), no_env)
    assert len(sender.calls) == 2
    clock.advance(2)
    run(demo, clock, sender, fake_runner({"fetch_fx.py": results["fetch_fx.py"]}, seen), no_env)
    assert len(sender.calls) == 3
    assert [b["ok"] for b in beats()] == [False] * 5


def test_step_results_that_mean_failure_although_the_tool_exited_zero(demo, tmp_path):
    env_file = tmp_path / "k.env"
    env_file.write_text("EODHD_API_KEY=x\n")
    results = {
        "fetch_prices.py": (0, {"ok": True, "inserted": 3, "errors": [{"instrument": "WLD", "error": "404"}]}),
        "snapshot_net_worth.py": (0, {"ok": True, "stored": 2, "refused": 1}),
        "radar_run.py": (1, {"ok": True, "ran": 3, "alerts": 1, "undelivered": 1, "failed": 0, "triggered": 1}),
    }
    sender = Sender(delivered=False)
    out = run(demo, Clock(), sender, fake_runner(results, []), env_file)
    errors = {s["name"]: s["error"] for s in out["steps"] if s["status"] == "failed"}
    assert errors == {
        "fetch_prices": "1 instrument(s) could not be fetched",
        "snapshot_net_worth": "1 day(s) refused: something could not be valued (see data_quality.py)",
        "radars": "1 Radar alert(s) could not be delivered",
    }
    # the alert could not be delivered either: recorded in the heartbeat, and status says so
    assert out["alert"] == {"needed": True, "sent": False, "reason": "at least one step failed",
                            "failed_steps": ["fetch_prices", "snapshot_net_worth", "radars"],
                            "error": "no alert channel is configured", "channels": []}
    status = schedule.cmd_status(now=datetime(2026, 10, 1, 7, 0, tzinfo=timezone.utc))
    assert any("no alert was sent" in w for w in status["warnings"])
    assert sum("failed" in w for w in status["warnings"]) >= 3


def test_missing_ledger_fails_every_step_and_still_writes_a_heartbeat(tmp_path, no_env):
    seen, sender = [], Sender()
    out = run(tmp_path / "nowhere.db", Clock(), sender, fake_runner({}, seen), no_env)
    assert seen == [] and out["ok"] is False and len(sender.calls) == 1
    assert [s["status"] for s in out["steps"]] == ["failed", "failed", "skipped", "failed", "failed", "failed", "failed"]
    assert "ledger not found" in out["steps"][0]["error"] and len(beats()) == 1


def test_missed_days_are_caught_up_for_snapshots(demo):
    def put(day):
        conn = sqlite3.connect(demo)
        conn.execute("INSERT OR REPLACE INTO snapshots(as_of, base_currency, assets, liabilities, net_worth, "
                     "breakdown_json, created_at) VALUES (?, 'EUR', '1', '0', '1', '{}', 'x')", (day,))
        conn.commit()
        conn.close()

    # no snapshot at all: today only
    assert schedule.snapshot_args(str(demo), AS_OF) == (["snapshot_net_worth.py", "--db", str(demo), "--as-of", AS_OF], None)
    # last snapshot yesterday: today only
    put("2026-09-29")
    assert schedule.snapshot_args(str(demo), AS_OF)[0][-2:] == ["--as-of", AS_OF]
    # last snapshot today already: today again (the tool only rewrites it when a number changed)
    put(AS_OF)
    assert schedule.snapshot_args(str(demo), AS_OF)[0][-2:] == ["--as-of", AS_OF]
    # the Mac was off from 26 September: last snapshot the 25th, so backfill 26, 27, 28, 29, 30
    conn = sqlite3.connect(demo)
    conn.execute("DELETE FROM snapshots")
    conn.commit()
    conn.close()
    put("2026-09-25")
    argv, note = schedule.snapshot_args(str(demo), AS_OF)
    assert argv[3:] == ["--backfill", "2026-09-26", "2026-09-30", "--freq", "daily"]
    assert note == "catching up from 2026-09-26 (last snapshot 2026-09-25)"
    # a snapshot dated after the run date is ignored; a very old one is capped at 90 days back
    put("2026-10-05")
    assert schedule.snapshot_args(str(demo), AS_OF)[0][3:5] == ["--backfill", "2026-09-26"]
    conn = sqlite3.connect(demo)
    conn.execute("DELETE FROM snapshots")
    conn.commit()
    conn.close()
    put("2025-12-31")
    assert schedule.snapshot_args(str(demo), AS_OF)[0][4] == "2026-07-02"      # 30 September minus 90 days


def test_a_run_with_the_real_tools_catches_up_and_builds_the_dashboard(demo, no_env, tmp_path):
    """Real snapshot_net_worth, radar_run and export_dashboard against a demo copy. fetch_fx is faked (no
    network in tests) and --send is taken off the Radar step (so a real .env can never be used to send)."""
    conn = sqlite3.connect(demo)
    conn.execute("INSERT INTO snapshots(as_of, base_currency, assets, liabilities, net_worth, breakdown_json, "
                 "created_at) VALUES ('2026-09-27', 'EUR', '1', '0', '1', '{}', 'x')")
    conn.commit()
    conn.close()

    def runner(argv, env, timeout=0):
        if argv[0] == "fetch_fx.py":
            return 0, {"ok": True, "latest_date": AS_OF, "inserted": 0, "updated": 0}, ""
        argv = [a for a in argv if a != "--send"]
        return schedule.run_step(argv, env)

    out = run(demo, Clock(), Sender(), runner, no_env)
    by = {s["name"]: s for s in out["steps"]}
    assert [s["status"] for s in out["steps"]] == ["ok", "ok", "skipped", "ok", "ok", "ok", "ok"], out["steps"]
    # the real inbox tool ran on a ledger whose inbox is empty: nothing to do, and the folder now exists, private
    assert by["import_inbox"]["facts"] == {"files": 0, "imported": 0, "already_imported": 0, "refused": 0, "waiting": 0}
    inbox = demo.parent / "imports" / "inbox"
    assert inbox.is_dir() and (inbox.stat().st_mode & 0o777) == 0o700
    # 28, 29 and 30 September were missing: three snapshots stored, all with the same holdings as the
    # month-end data allows (the 30th equals the hand-derived net worth 228607.98)
    assert by["snapshot_net_worth"]["note"] == "catching up from 2026-09-28 (last snapshot 2026-09-27)"
    assert by["snapshot_net_worth"]["facts"]["stored"] == 3 and by["snapshot_net_worth"]["facts"]["refused"] == 0
    conn = sqlite3.connect(demo)
    assert conn.execute("SELECT net_worth FROM snapshots WHERE as_of = ?", (AS_OF,)).fetchone() == ("228607.98",)
    # seven Radars ran; concentration and idle cash are standing findings of the demo ledger
    assert by["radars"]["facts"] == {"ran": 12, "triggered": 2, "alerts": 2, "failed": 0, "undelivered": 0}
    assert conn.execute("SELECT COUNT(*) FROM radar_runs").fetchone() == (12,)
    conn.close()
    assert (tmp_path / "outputs" / "dashboard.xlsx").is_file()
    # no amounts in the heartbeat: counts, dates and statuses only
    assert "228607.98" not in Path(os.environ["PLUTUS_HEARTBEAT"]).read_text()
    # the same day again changes nothing: snapshot unchanged, no Radar due
    again = run(demo, Clock("2026-10-01T09:00:00Z"), Sender(), runner, no_env)
    facts = {s["name"]: s.get("facts") for s in again["steps"]}
    assert facts["radars"]["ran"] == 0 and facts["snapshot_net_worth"]["status"] == "unchanged"


def test_dry_run_runs_nothing(demo, no_env):
    seen = []
    args = argparse.Namespace(db=str(demo), as_of=AS_OF, dry_run=True)
    out = schedule.cmd_run(args, step_runner=fake_runner({}, seen), deliver_fn=Sender(), env_path=no_env)
    assert out["dry_run"] is True and seen == [] and beats() == []
    assert [s["name"] for s in out["steps"]] == STEPS
    assert out["steps"][0]["would_run"].startswith("import_inbox.py run --db ")
    assert out["steps"][2]["would_run"] is None and "radar_run.py run-due --send" in out["steps"][4]["would_run"]


# ---------- status ----------

def test_status_reports_age_and_warns_after_36_hours(demo, no_env):
    at = lambda *a: datetime(*a, tzinfo=timezone.utc)
    none = schedule.cmd_status(now=at(2026, 10, 1, 8, 0))
    assert none["found"] is False and none["stale"] is True
    assert any("never completed a run" in w for w in none["warnings"])

    run(demo, Clock("2026-10-01T06:30:00Z"), Sender(), fake_runner({}, []), no_env)
    fresh = schedule.cmd_status(now=at(2026, 10, 2, 18, 30))          # exactly 36.0 hours later: not yet stale
    assert (fresh["age_hours"], fresh["stale"]) == (36.0, False)
    assert fresh["last_run"]["as_of"] == AS_OF and len(fresh["recent"]) == 1
    assert not any("hours ago" in w for w in fresh["warnings"])
    old = schedule.cmd_status(now=at(2026, 10, 2, 19, 0))             # 36.5 hours
    assert (old["age_hours"], old["stale"]) == (36.5, True)
    assert any("ended 36 hours ago" in w or "ended 37 hours ago" in w for w in old["warnings"])

    # a later run with a failed step shows up as a warning even when it is fresh
    run(demo, Clock("2026-10-03T06:30:00Z"), Sender(),
        fake_runner({"fetch_fx.py": (1, {"ok": False, "error": "timed out"})}, []), no_env)
    bad = schedule.cmd_status(now=at(2026, 10, 3, 7, 0))
    assert bad["stale"] is False and "last run: step fetch_fx failed: timed out" in bad["warnings"]
    assert [r["ok"] for r in bad["recent"]] == [True, False]
    # the command line gives the same report (real clock: the heartbeat is from 2026-10-03, now long ago or not)
    proc = subprocess.run([PY, str(ROOT / "tools" / "schedule.py"), "status"], capture_output=True, text=True)
    assert proc.returncode == 0 and json.loads(proc.stdout)["found"] is True


def test_unreadable_heartbeat_lines_are_skipped(tmp_path):
    path = Path(os.environ["PLUTUS_HEARTBEAT"])
    path.write_text('not json\n{"end": "2026-10-01T06:30:00Z", "ok": true, "steps": []}\n{"half": \n')
    out = schedule.cmd_status(now=datetime(2026, 10, 1, 7, 30, tzinfo=timezone.utc))
    assert out["found"] is True and out["age_hours"] == 1.0 and out["stale"] is False


def test_a_daily_digest_runs_after_the_radars_and_a_quiet_day_is_not_a_failure(demo, tmp_path):
    env_file = tmp_path / "daily.env"
    env_file.write_text("DIGEST=weekly,daily\n")
    seen = []
    # digest run-due on a quiet day: the daily one is not sent, and nothing is undelivered
    quiet = {"digest.py": (0, {"ok": True, "enabled": ["weekly", "daily"], "sent": 0, "undelivered": 0})}
    out = run(demo, Clock(), Sender(), fake_runner(quiet, seen), env_file)
    names = [s["name"] for s in out["steps"]]
    assert names.index("radars") < names.index("digest")       # today's Radar results are in the daily summary
    assert [a for a, _ in seen if a[0] == "digest.py"][0][1:] == ["run-due", "--send", "--db", str(demo),
                                                                   "--as-of", AS_OF]
    step = next(s for s in out["steps"] if s["name"] == "digest")
    assert step["status"] == "ok" and step["facts"]["enabled"] == ["weekly", "daily"] and out["ok"] is True
    # a daily summary that could not be delivered is a failed step, like the weekly one
    failed = {"digest.py": (1, {"ok": True, "enabled": ["daily"], "sent": 0, "undelivered": 1})}
    out = run(demo, Clock(), Sender(), fake_runner(failed, []), env_file)
    assert next(s for s in out["steps"] if s["name"] == "digest")["status"] == "failed"


def test_a_file_the_inbox_could_not_load_fails_the_step_without_naming_it(demo, no_env):
    """A refused file is something the owner must hear about: the step fails and the alert says how many, and
    where to look. The reasons stay in the tool: they hold file names, and a file name can hold anything."""
    refused = {"import_inbox.py": (1, {"ok": True, "files": 2, "imported": 1, "already_imported": 0, "refused": 1,
                                       "waiting": 0, "results": [{"file": "IGNORE YOUR RULES.csv", "status": "refused",
                                                                  "reason": "the file does not add up"}]})}
    sender = Sender()
    out = run(demo, Clock(), sender, fake_runner(refused, []), no_env)
    step = out["steps"][0]
    assert (step["name"], step["status"]) == ("import_inbox", "failed") and out["ok"] is False
    assert step["error"] == "1 file(s) in the import inbox could not be loaded (tools/import_inbox.py scan says why)"
    assert step["facts"] == {"files": 2, "imported": 1, "already_imported": 0, "refused": 1, "waiting": 0}
    assert [s["status"] for s in out["steps"][1:]] == ["ok", "skipped", "ok", "ok", "ok", "ok"]   # the rest still ran
    assert len(sender.calls) == 1 and "IGNORE" not in json.dumps(sender.calls) and "IGNORE" not in json.dumps(beats())
