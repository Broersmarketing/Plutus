"""The project was called InvesterAgent, and its settings INVESTER_*. They are PLUTUS_* now. An old name left in .env
or the shell is no longer read, so a tool that went on would quietly use the default ledger, folder or log instead of
the one that name points at. It is refused, by name, and nothing of its value is repeated."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.lib import db, output_delivery  # noqa: E402


def test_an_old_name_in_the_shell_is_refused_and_its_value_not_repeated(tmp_path, monkeypatch):
    monkeypatch.setenv("INVESTER_DB", str(tmp_path / "the-other-ledger.db"))
    assert db.old_names() == ["INVESTER_DB"]
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "net_worth.py")], capture_output=True, text=True,
                         timeout=120)
    answer = json.loads(out.stdout)
    assert out.returncode == 1 and answer["ok"] is False
    assert "INVESTER_DB" in answer["error"] and "PLUTUS_DB" in answer["error"]
    assert "the-other-ledger" not in out.stdout + out.stderr          # the value is not read into the answer


def test_an_old_name_in_env_is_refused_where_the_settings_are_read(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("BACKUP_DIR=/somewhere\nINVESTER_RUN_LOG=/elsewhere/log.jsonl\n")
    assert db.old_names(env) == ["INVESTER_RUN_LOG"]
    try:
        output_delivery.load_settings(env)
    except SystemExit as e:
        assert e.code == 1
    else:
        raise AssertionError("an old name in .env was read past")
    env.write_text("BACKUP_DIR=/somewhere\nPLUTUS_RUN_LOG=/elsewhere/log.jsonl\n")
    assert db.old_names(env) == [] and output_delivery.load_settings(env)["PLUTUS_RUN_LOG"] == "/elsewhere/log.jsonl"


def test_without_old_names_nothing_changes(monkeypatch, tmp_path):
    for name in [k for k in __import__("os").environ if k.startswith("INVESTER_")]:
        monkeypatch.delenv(name)
    assert db.old_names() == [] and db.db_path(str(tmp_path / "x.db")) == tmp_path / "x.db"
