"""tools/cloud_ledger.py: this Mac's ledger and its online copy, kept the same. A folder stands in for the bucket."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
from tools.lib import vault as V                        # noqa: E402


def ledger(path: Path, value: int) -> None:
    path.unlink(missing_ok=True)
    c = sqlite3.connect(path)
    c.execute("create table t(x)")
    c.execute("insert into t values (?)", (value,))
    c.commit()
    c.close()


def value(path: Path) -> int:
    c = sqlite3.connect(path)
    try:
        return c.execute("select x from t").fetchone()[0]
    finally:
        c.close()


class Pair:
    """A Mac's data folder, a vault in a folder, and a stand-in for the hosted app that writes versions."""

    def __init__(self, tmp: Path):
        self.data, self.store, self.key = tmp / "data", tmp / "bucket", V.new_key()
        (self.data / "conversations").mkdir(parents=True)
        (self.data / "imports" / "bank").mkdir(parents=True)
        (self.data / "hosted_app").mkdir()
        ledger(self.data / "ledger.db", 1)
        (self.data / "app_audit.jsonl").write_text("one\n")
        (self.data / "conversations" / "a.json").write_text("{}")
        (self.data / "imports" / "bank" / "statement.csv").write_text("never sent")
        (self.data / "hosted_app" / "password.txt").write_text("never sent")
        self.vault = V.Vault(V.DirStorage(self.store), V.read_key(self.key), "ledger")
        self.tmp = tmp

    def run(self, *args, ok=True) -> dict:
        env = {**os.environ, "PLUTUS_VAULT_DIR": str(self.store), "PLUTUS_VAULT_KEY": self.key}
        p = subprocess.run([sys.executable, str(ROOT / "tools" / "cloud_ledger.py"), *args, f"--db={self.data / 'ledger.db'}"],
                           capture_output=True, text=True, env=env, timeout=120)
        out = json.loads(p.stdout)
        assert bool(out.get("ok")) is ok, p.stdout + p.stderr
        return out

    def online(self, change) -> int:
        """What the hosted app does: take the newest version, change it, store it as the next."""
        latest = self.vault.latest()
        work = self.tmp / f"online-{latest}"
        V.unpack(self.vault.fetch(latest), work)
        change(work)
        assert self.vault.store(latest + 1, V.pack(work))
        return latest + 1

    def newest(self) -> Path:
        out = self.tmp / f"look-{self.vault.latest()}-{len(list(self.tmp.iterdir()))}"
        V.unpack(self.vault.fetch(self.vault.latest()), out)
        return out


@pytest.fixture
def pair(tmp_path):
    return Pair(tmp_path)


def test_first_upload_needs_confirm_and_sends_only_the_bundle(pair):
    out = pair.run("sync")
    assert out["done"] is False and "first upload" in out["would"] and out["sends"]["as_version"] == 1
    assert pair.vault.latest() is None and not (pair.data / "cloud_ledger.json").exists()      # a preview moves nothing
    out = pair.run("sync", "--confirm")
    assert out["done"] and out["version"] == 1 and out["sends"]["files"] == 3
    got = pair.newest()
    assert V.members(got) == ["app_audit.jsonl", "conversations/a.json", "ledger.db"] and value(got / "ledger.db") == 1
    for blob in (pair.store / "ledger" / "v").iterdir():
        assert b"never sent" not in blob.read_bytes() and b"SQLite format" not in blob.read_bytes()
    assert pair.run("status")["would"].startswith("nothing")
    assert not list(pair.data.glob(".cloud-ledger-*"))                  # the work folder is gone
    assert "figures" not in json.dumps(out) and (pair.data / "cloud_ledger.json").stat().st_mode & 0o077 == 0


def test_a_change_here_goes_up_and_a_change_online_comes_down(pair):
    pair.run("sync", "--confirm")
    ledger(pair.data / "ledger.db", 2)
    out = pair.run("status")
    assert out["mac"]["changed"] == ["ledger.db"] and out["would"].startswith("upload") and pair.vault.latest() == 1
    assert pair.run("sync", "--confirm")["version"] == 2 and value(pair.newest() / "ledger.db") == 2

    pair.online(lambda d: (ledger(d / "ledger.db", 3), (d / "conversations" / "b.json").write_text('{"q": 1}')))
    out = pair.run("sync")
    assert out["cloud"]["changed"] == ["conversations/b.json", "ledger.db"] and out["would"].startswith("download")
    assert value(pair.data / "ledger.db") == 2                           # the preview changed nothing here
    out = pair.run("sync", "--confirm")
    assert out["done"] and out["version"] == 3 and "sends" not in out
    assert value(pair.data / "ledger.db") == 3 and (pair.data / "conversations" / "b.json").exists()
    assert value(Path(out["safety_copy"])) == 2                          # this Mac's ledger from before, kept
    assert pair.vault.latest() == 3 and pair.run("status")["would"].startswith("nothing")


def test_an_import_here_and_a_question_online_are_put_together(pair):
    pair.run("sync", "--confirm")
    ledger(pair.data / "ledger.db", 2)
    with open(pair.data / "app_audit.jsonl", "a") as f:
        f.write("mac\n")

    def asked(d):
        (d / "conversations" / "phone.json").write_text('{"q": 1}')
        with open(d / "app_audit.jsonl", "a") as f:
            f.write("online\n")
    pair.online(asked)
    out = pair.run("sync", "--confirm")
    assert out["would"].startswith("put together") and out["version"] == 3 and "safety_copy" not in out
    got = pair.newest()
    assert value(got / "ledger.db") == 2 and (got / "conversations" / "phone.json").exists()
    assert (got / "app_audit.jsonl").read_text() == "one\nmac\nonline\n"
    assert (pair.data / "conversations" / "phone.json").exists() and V.manifest(pair.data) == V.manifest(got)


def test_two_changed_ledgers_stop_until_one_is_chosen(pair):
    pair.run("sync", "--confirm")
    ledger(pair.data / "ledger.db", 2)
    pair.online(lambda d: (ledger(d / "ledger.db", 3), (d / "conversations" / "phone.json").write_text("{}")))
    out = pair.run("sync", "--confirm", ok=False)
    assert out["conflict"] == ["ledger.db"] and "--take-mac" in out["error"] and out["done"] is False
    assert value(pair.data / "ledger.db") == 2 and pair.vault.latest() == 2 and not (pair.data / "conversations" / "phone.json").exists()

    preview = pair.run("sync", "--take-cloud")
    assert preview["done"] is False and value(pair.data / "ledger.db") == 2
    out = pair.run("sync", "--confirm", "--take-cloud")
    assert out["done"] and value(pair.data / "ledger.db") == 3 and value(Path(out["safety_copy"])) == 2
    assert (pair.data / "conversations" / "phone.json").exists()


def test_take_mac_keeps_this_ledger_and_the_online_conversations(pair):
    pair.run("sync", "--confirm")
    ledger(pair.data / "ledger.db", 2)
    pair.online(lambda d: (ledger(d / "ledger.db", 3), (d / "conversations" / "phone.json").write_text("{}")))
    out = pair.run("sync", "--confirm", "--take-mac")
    assert out["done"] and out["version"] == 3
    got = pair.newest()
    assert value(got / "ledger.db") == 2 and (got / "conversations" / "phone.json").exists()
    assert value(pair.data / "ledger.db") == 2 and (pair.data / "conversations" / "phone.json").exists()


def test_a_mac_that_never_synced_does_not_overwrite_what_is_online(pair, tmp_path):
    pair.run("sync", "--confirm")
    (pair.data / "cloud_ledger.json").unlink()                           # as on a new Mac
    assert pair.run("sync", "--confirm")["would"].startswith("nothing to move") and pair.vault.latest() == 1
    (pair.data / "cloud_ledger.json").unlink()
    ledger(pair.data / "ledger.db", 9)
    out = pair.run("sync", "--confirm", ok=False)
    assert "ledger.db" in out["conflict"] and pair.vault.latest() == 1 and value(pair.newest() / "ledger.db") == 1


def test_the_lock_is_taken_and_given_back_and_an_interrupted_write_stops_a_download(pair):
    pair.run("sync", "--confirm", "--lock")
    assert pair.vault.lock_info()["holder"] == "the daily job on the Mac"
    assert "locked" in pair.run("sync", "--confirm", "--lock", ok=False)["error"]
    assert pair.run("status")["locked_by"] == "the daily job on the Mac"
    ledger(pair.data / "ledger.db", 2)
    out = pair.run("sync", "--confirm", "--unlock")
    assert out["version"] == 2 and out["locked_by"] is None and pair.vault.lock_info() is None
    pair.online(lambda d: ledger(d / "ledger.db", 3))
    (pair.data / "ledger.db-journal").write_text("a write that did not finish")
    out = pair.run("sync", "--confirm", ok=False)
    assert "interrupted" in out["error"] and value(pair.data / "ledger.db") == 2


def test_without_a_key_nothing_can_be_sent(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    ledger(data / "ledger.db", 1)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PLUTUS_VAULT")}
    for args in (["status"], ["sync", "--confirm"], ["unlock"]):
        p = subprocess.run([sys.executable, str(ROOT / "tools" / "cloud_ledger.py"), *args, f"--db={data / 'ledger.db'}"],
                           capture_output=True, text=True, env=env, timeout=60)
        out = json.loads(p.stdout)
        assert out["ok"] is False and "VAULT_KEY" in out["error"] and p.returncode != 0
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "cloud_ledger.py"), "setup", "--confirm", f"--db={data / 'ledger.db'}"],
                       capture_output=True, text=True, env=env, timeout=60)
    assert json.loads(p.stdout)["ok"] is False and "SUPABASE_URL" in json.loads(p.stdout)["error"]
