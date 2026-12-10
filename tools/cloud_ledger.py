#!/usr/bin/env python3
"""Keep this Mac's ledger and its private online copy (the vault) the same.

Usage:
  python tools/cloud_ledger.py status
  python tools/cloud_ledger.py sync [--confirm] [--take-mac | --take-cloud] [--lock | --unlock]
  python tools/cloud_ledger.py setup [--confirm]
  python tools/cloud_ledger.py unlock

The vault holds versions of one bundle: ledger.db, app_audit.jsonl, conversations/, imports/app_uploads/ and
job_heartbeat.jsonl (the daily job's last runs: step names, times and counts) - nothing else from data/. It is encrypted on this Mac with VAULT_KEY before it is sent; the storage service
(a private bucket in the Supabase project of .env) holds bytes it cannot read. The hosted app (deploy/app) works
on the same versions.

status  what changed on this Mac and what changed online since the two were last the same. Changes nothing.
sync    without --confirm: the same, plus exactly what would be sent and what would change here. Nothing moves.
        with --confirm: what only this Mac changed is stored as the next version; what only the online copy
        changed is brought here (the ledger file is replaced only after a safety copy in data/backups/cloud_ledger/);
        when both changed different things (a question asked online, an import here) the two are put together.
        When both changed the LEDGER it stops: one of the two has to give way, and that is the owner's decision.
        --take-mac keeps this Mac's ledger, --take-cloud the online one (this Mac's goes to the safety copies).
        --job-log also puts the daily job's last heartbeat lines in the bundle (step names, times, counts; no
        amounts), so the hosted app can say when the job last ran. The daily job adds it when CLOUD_JOB_LOG=yes.
        --lock takes the vault's lock first (the hosted app then leaves the ledger alone until --unlock) and waits
        a few seconds before it looks at what is online, so a change the hosted app was storing at that very
        moment is seen. The daily job does its first sync with --lock and its last with --unlock.
setup   without --confirm: says what it would do. With --confirm: makes VAULT_KEY (written to .env, never shown)
        when there is none, and makes the private bucket. Needs SUPABASE_URL and SUPABASE_SECRET_KEY in .env.
        Lose VAULT_KEY and the online copy cannot be read any more; this Mac's own files are not affected.

Without VAULT_KEY in .env nothing can be sent: that key is the switch. Prints one JSON object; no figures.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db                                # noqa: E402
from tools.lib import vault as V                        # noqa: E402
from tools.lib.output_delivery import load_settings     # noqa: E402

STATE = "cloud_ledger.json"
HOLDER = "the daily job on the Mac"
SAFETY_KEEP = 10
HEARTBEAT_LINES = 40
SETTLE_SECONDS = 5              # see take_lock


def settings() -> dict:
    s = load_settings()
    for name in ("VAULT_BUCKET", "VAULT_NAME"):
        s.setdefault(name, {"VAULT_BUCKET": "investeragent", "VAULT_NAME": "ledger"}[name])
    return s


def open_vault(s: dict) -> V.Vault:
    """The vault of .env. Tests point PLUTUS_VAULT_DIR at a folder instead; that can only ever be a local folder."""
    local = os.environ.get("PLUTUS_VAULT_DIR")
    if local:
        return V.Vault(V.DirStorage(Path(local)), V.read_key(os.environ.get("PLUTUS_VAULT_KEY")), s["VAULT_NAME"])
    return V.from_settings(s)


def read_state(folder: Path) -> dict:
    import json
    try:
        st = json.loads((folder / STATE).read_text())
        return st if isinstance(st.get("version"), int) and isinstance(st.get("manifest"), dict) else {}
    except (OSError, ValueError):
        return {}


def write_private(path: Path, text: str, append: bool = False) -> None:
    """Write `text` to `path` (or add it), in a file that is the owner's alone before the first byte is in it: a new
    file is made that way, and one that was there with wider permissions is narrowed first, not afterwards."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC), 0o600)
    with os.fdopen(fd, "a" if append else "w", encoding="utf-8") as f:
        os.fchmod(fd, 0o600)
        f.write(text)


def write_state(folder: Path, version: int) -> None:
    import json
    tmp = folder / (STATE + ".tmp")
    write_private(tmp, json.dumps({"version": version, "manifest": V.manifest(folder), "at": db.now_utc()}, indent=1))
    os.replace(tmp, folder / STATE)


def note_job_runs(folder: Path) -> None:
    """Copy the daily job's last heartbeat lines (step names, times, counts; no amounts) into the bundle."""
    src = Path(os.environ.get("PLUTUS_HEARTBEAT") or db.ROOT / ".tmp" / "heartbeat.jsonl")
    if not src.is_file():
        return
    text = "".join(src.read_text(encoding="utf-8").splitlines(keepends=True)[-HEARTBEAT_LINES:])
    target = folder / "job_heartbeat.jsonl"
    if not target.is_file() or target.read_text(encoding="utf-8") != text:
        write_private(target, text)


def diff(base: dict, now: dict) -> list[str]:
    return sorted(k for k in set(base) | set(now) if base.get(k) != now.get(k))


def safety_copy(folder: Path) -> str:
    """A copy of this Mac's ledger before its file is replaced. The newest few are kept."""
    out = folder / "backups" / "cloud_ledger"
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    target = out / f"ledger-{db.now_utc().replace(':', '').replace('-', '')}.db"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(V._ledger_bytes(folder / "ledger.db"))
    for old in sorted(out.glob("ledger-*.db"))[:-SAFETY_KEEP]:
        old.unlink()
    return str(target)


def bring_here(src: Path, folder: Path) -> dict:
    """Make this Mac's bundle files equal to `src`. Returns what changed; the ledger only after a safety copy."""
    mine, theirs = V.manifest(folder), V.manifest(src)
    changed, out = diff(mine, theirs), {}
    if "ledger.db" in changed and "ledger.db" in theirs:
        for side in ("-journal", "-wal"):
            if (folder / ("ledger.db" + side)).exists():
                raise V.VaultError("a tool is writing to the ledger, or was interrupted while it did; run "
                                   "tools/data_quality.py once and try again")
        if "ledger.db" in mine:
            out["safety_copy"] = safety_copy(folder)
    for rel in changed:
        target = folder / rel
        if rel not in theirs:
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.sync")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write((src / rel).read_bytes())
        os.replace(tmp, target)
    out["changed_here"] = changed
    return out


def look(folder: Path, v: V.Vault, work: Path, prefer: str | None = None) -> dict:
    """Where the two stand, and the merged bundle in `work/merged` when they can be put together."""
    if (folder / "ledger.db-journal").exists():
        raise V.VaultError("a tool is writing to the ledger, or was interrupted while it did; run tools/data_quality.py "
                           "once and try again")
    st = read_state(folder)
    base, synced = st.get("manifest") or {}, st.get("version")
    mine, latest = V.manifest(folder), v.latest()
    out = {"vault": {"bucket": getattr(v.storage, "bucket", "a local folder"), "name": v.prefix, "newest_version": latest},
           "mac": {"last_same_at_version": synced, "last_same_at": st.get("at"), "changed": diff(base, mine) if st else sorted(mine)},
           "cloud": {"changed": []}}
    if "ledger.db" not in mine:
        raise V.VaultError(f"no ledger in {folder}")
    merged = work / "merged"
    _copy_bundle(folder, merged)
    if latest is None:
        out["would"] = "first upload: this Mac's bundle becomes version 1"
        return {**out, "next": 1, "store": True, "bring": False}
    if latest == synced:
        out["would"] = "upload: this Mac's changes become the next version" if out["mac"]["changed"] else "nothing: the two are the same"
        return {**out, "next": latest + 1, "store": bool(out["mac"]["changed"]), "bring": False}
    theirs = work / "theirs"
    V.unpack(v.fetch(latest), theirs)
    cloud = V.manifest(theirs)
    out["cloud"]["changed"] = diff(base, cloud) if st else sorted(cloud)
    if cloud == mine:
        out["would"] = "nothing to move: the two are already the same (only the note of it is updated)"
        return {**out, "next": latest, "store": False, "bring": False, "adopt": latest}
    clash = V.merge(base, merged, theirs)               # writes nothing when the two cannot be put together
    if clash and prefer == "cloud":                    # the online copy wins where both changed
        for rel in clash:
            if (theirs / rel).is_file():
                (merged / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(theirs / rel, merged / rel)
            else:
                (merged / rel).unlink(missing_ok=True)
        clash = V.merge(base, merged, theirs)
    elif clash and prefer == "mac":                    # this Mac wins there: as if the online copy had left them alone
        clash = V.merge({**base, **{rel: cloud.get(rel) for rel in clash}}, merged, theirs)
    if clash:
        out["conflict"] = clash
        out["would"] = ("stop: both this Mac and the online copy changed " + ", ".join(clash) + ". One has to give way: "
                        "`sync --take-mac` keeps this Mac's, `sync --take-cloud` the online one (ask the owner)")
        return {**out, "store": False, "bring": False}
    result = V.manifest(merged)
    store, bring = result != cloud, result != mine
    out["would"] = {(True, True): "put together: the online changes come here and the result becomes the next version",
                    (True, False): "upload: this Mac's bundle (it already holds the online changes) becomes the next version",
                    (False, True): "download: the online changes come to this Mac",
                    (False, False): "nothing"}[(store, bring)]
    return {**out, "next": latest + 1 if store else latest, "store": store, "bring": bring}


def _kept(path: Path, folder: Path) -> bool:
    """Whether `path` is part of the bundle or a folder on the way to a part of it."""
    rel = path.relative_to(folder).as_posix()
    if path.is_dir():
        return any(d == rel or d.startswith(rel + "/") or rel.startswith(d + "/") for d in V.FOLDERS)
    return V._allowed(rel) and not path.is_symlink()


def _copy_bundle(folder: Path, out: Path) -> None:
    """This Mac's bundle files, copied to `out`; the ledger as a consistent copy, also while a tool has it open."""
    shutil.copytree(folder, out, ignore=lambda d, names: [n for n in names if not _kept(Path(d) / n, folder)])
    (out / "ledger.db").write_bytes(V._ledger_bytes(folder / "ledger.db"))


def sync(folder: Path, v: V.Vault, confirm: bool, prefer: str | None = None, job_log: bool = False) -> dict:
    if confirm and job_log:
        note_job_runs(folder)
    for _ in range(3):
        work = Path(tempfile.mkdtemp(prefix=".cloud-ledger-", dir=folder))     # next to the ledger, never in .tmp/
        try:
            os.chmod(work, 0o700)
            res = look(folder, v, work, prefer)
            plan = {k: res.pop(k, None) for k in ("next", "store", "bring", "adopt")}
            if plan["store"]:
                packed = V.pack(work / "merged")
                res["sends"] = {"files": len(V.members(work / "merged")), "encrypted_bytes": len(packed) + 32, "as_version": plan["next"]}
            if not confirm or res.get("conflict"):
                res["done"] = False
                return res
            if plan["store"] and not v.store(plan["next"], packed):
                continue                                # the hosted app stored a version in the meantime: look again
            if plan["bring"]:
                res.update(bring_here(work / "merged", folder))
            if plan["store"] or plan["bring"] or plan["adopt"]:
                write_state(folder, plan["next"])
            if plan["store"] and plan["next"] % 5 == 0:
                v.prune()
            res.update(done=True, version=plan["next"])
            return res
        finally:
            shutil.rmtree(work, ignore_errors=True)
    raise V.VaultError("the online copy kept changing while this Mac tried to store its own; try again")


def take_lock(v: V.Vault, pause=None) -> bool:
    """Take the vault's lock for this run, then give a store that was already on its way the time to arrive.

    The hosted app looks at the lock immediately before it stores a version. A store that passed that look a moment
    before the lock was there is not stopped by it, and a run that looked at what is online straight away would not
    see it: both would then change the ledger from the same version, and one of the two would have to give way. So
    the look comes SETTLE_SECONDS after the lock. A folder standing in for the bucket has nothing on its way."""
    if not v.lock(HOLDER):
        return False
    if not isinstance(v.storage, V.DirStorage):
        (pause or time.sleep)(SETTLE_SECONDS)
    return True


def setup(confirm: bool) -> dict:
    s = settings()
    need = [n for n, ok in (("SUPABASE_URL", s.get("SUPABASE_URL")), ("SUPABASE_SECRET_KEY", s.get("SUPABASE_SECRET_KEY") or s.get("SUPABASE_SERVICE_ROLE_KEY"))) if not ok]
    out = {"command": "setup", "bucket": s["VAULT_BUCKET"], "name": s["VAULT_NAME"], "key_in_env": bool(s.get("VAULT_KEY")),
           "would": ([] if s.get("VAULT_KEY") else ["make VAULT_KEY and write it to .env (never shown)"])
           + [f"make the private bucket {s['VAULT_BUCKET']} in the Supabase project of .env when it is not there"]}
    if need:
        db.fail("not set in .env: " + ", ".join(need), **out)
    if not confirm:
        out["done"] = False
        return out
    env = db.env_file()
    if env is None:
        db.fail("no .env in this mode", **out)
    if not s.get("VAULT_KEY"):
        key = V.new_key()
        tail = b""
        if env.exists() and env.stat().st_size:
            with open(env, "rb") as f:
                f.seek(-1, os.SEEK_END)
                tail = f.read(1)
        # an older .env may be readable by others: it is narrowed before the key is in it, not after
        write_private(env, ("" if tail in (b"", b"\n") else "\n") + f"VAULT_KEY={key}\n", append=True)
        s["VAULT_KEY"] = key
        out["key_made"] = True
    v = V.from_settings(s)
    v.storage.ensure()
    out.update(done=True, key_in_env=True, newest_version=v.latest())
    return out


def main() -> None:
    p = db.base_parser(__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    parsers = {name: sub.add_parser(name) for name in ("status", "sync", "setup", "unlock")}
    for sp in parsers.values():                        # the ledger path is accepted after the command too
        sp.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    parsers["setup"].add_argument("--confirm", action="store_true")
    sp = parsers["sync"]
    sp.add_argument("--confirm", action="store_true")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--take-mac", action="store_true")
    g.add_argument("--take-cloud", action="store_true")
    g2 = sp.add_mutually_exclusive_group()
    g2.add_argument("--lock", action="store_true")
    g2.add_argument("--unlock", action="store_true")
    sp.add_argument("--job-log", action="store_true")
    a = p.parse_args()
    folder = db.db_path(a.db).resolve().parent
    try:
        if a.command == "setup":
            return db.emit(setup(a.confirm))
        s = settings()
        if not s.get("VAULT_KEY") and not os.environ.get("PLUTUS_VAULT_DIR"):
            db.fail("there is no online copy: VAULT_KEY is not set in .env (`cloud_ledger.py setup` makes it, after the owner's yes)",
                    command=a.command, online_copy=False)
        v = open_vault(s)
        if a.command == "unlock":
            v.unlock()
            return db.emit({"command": "unlock", "done": True})
        confirm = a.command == "sync" and a.confirm
        if a.command == "sync" and a.lock and confirm and not take_lock(v):
            held = v.lock_info() or {}
            db.fail(f"the vault is locked by {held.get('holder', 'someone')}; `cloud_ledger.py unlock` when that job is not running any more",
                    command="sync")
        try:
            res = sync(folder, v, confirm, "mac" if getattr(a, "take_mac", False) else "cloud" if getattr(a, "take_cloud", False) else None,
                       job_log=getattr(a, "job_log", False))
        finally:
            if a.command == "sync" and a.unlock and confirm:
                v.unlock()
        held = v.lock_info()
        res = {"command": a.command, **res, "locked_by": held.get("holder") if held else None}
        if res.get("conflict"):
            res["ok"] = False
            res["error"] = res["would"]
        db.emit(res)
        if res.get("conflict"):
            sys.exit(1)
    except V.VaultError as e:
        db.fail(str(e), command=a.command)


if __name__ == "__main__":
    main()
