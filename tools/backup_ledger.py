#!/usr/bin/env python3
"""Back up the ledger: a consistent, compressed, optionally encrypted copy outside the project folder.

Usage:
  python tools/backup_ledger.py create --out DIR [--keep 14] [--encrypt] [--allow-local] [--db PATH]
  python tools/backup_ledger.py verify FILE
  python tools/backup_ledger.py list --out DIR

create  copies the database with SQLite's online backup API (safe while another tool is writing), checks
        the copy with PRAGMA integrity_check, and writes DIR/ledger-<UTC timestamp>.db.gz with owner-only
        permissions. Then it deletes the oldest backups so that the newest --keep (default 14) remain.
        DIR must be outside the project folder (another disk or a synced folder), because a copy next to
        the original is lost together with it; --allow-local overrides that for testing.
        A folder that syncs to a cloud service (iCloud Drive, ~/Library/CloudStorage for Dropbox, Google
        Drive and OneDrive, a ~/Dropbox-style folder, or Desktop and Documents when iCloud syncs them) is
        refused without --encrypt: an unencrypted ledger may not leave this Mac. There is no override.
        --encrypt adds passphrase encryption (file ends in .enc): AES-256-CBC with a PBKDF2 key
        (200000 rounds) through the system `openssl`. The passphrase is read from BACKUP_PASSPHRASE in
        .env and is never accepted as an argument or printed. Lose the passphrase and the backup is gone.
verify  unpacks a backup to a private temp file (decrypting when it ends in .enc), runs PRAGMA
        integrity_check and foreign_key_check, and reports table row counts. The temp file is removed.
list    shows the backups in DIR, newest first.
Restore by hand: gunzip the file (after `openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in X -out Y`
when encrypted) and put it at data/ledger.db. This tool never overwrites the live ledger.
Output: JSON.
"""
from __future__ import annotations

import gzip
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

NAME_RE = re.compile(r"^ledger-(\d{8}T\d{6}Z)(?:-(\d+))?\.db\.gz(\.enc)?$")
PASS_VAR = "BACKUP_PASSPHRASE"
PBKDF2_ROUNDS = "200000"
ROW_COUNT_TABLES = ("accounts", "transactions", "positions", "balances", "prices", "fx_rates",
                    "manual_assets", "valuations", "snapshots")


def sha256(path: Path) -> str:
    return db.file_sha256(path)


def backups_in(folder: Path) -> list[Path]:
    """Backup files in `folder`, newest first (by the timestamp in the name, then the counter)."""
    found = []
    for f in folder.iterdir() if folder.is_dir() else []:
        m = NAME_RE.match(f.name)
        if m and f.is_file():
            found.append(((m.group(1), int(m.group(2) or 0)), f))
    return [f for _, f in sorted(found, key=lambda x: x[0], reverse=True)]


def passphrase_env() -> dict:
    """Environment for openssl holding the passphrase. Stops the tool when none is configured."""
    from dotenv import load_dotenv
    if db.env_file() is not None:
        load_dotenv(db.env_file())
    value = os.environ.get(PASS_VAR, "")
    if len(value) < 12:
        db.fail(f"{PASS_VAR} in .env is missing or shorter than 12 characters; it is needed for encrypted backups")
    return {**os.environ, PASS_VAR: value}


def openssl(decrypt: bool, src: Path, dst: Path) -> None:
    exe = shutil.which("openssl")
    if not exe:
        db.fail("the openssl program was not found; encrypted backups are unavailable on this machine")
    cmd = [exe, "enc", "-aes-256-cbc", "-pbkdf2", "-iter", PBKDF2_ROUNDS, "-in", str(src), "-out", str(dst),
           "-pass", f"env:{PASS_VAR}"]
    cmd.insert(2, "-d") if decrypt else cmd.insert(2, "-salt")
    r = subprocess.run(cmd, env=passphrase_env(), capture_output=True, text=True)
    if r.returncode != 0:
        dst.unlink(missing_ok=True)
        db.fail("could not decrypt: wrong passphrase or damaged file" if decrypt else "openssl could not encrypt the backup")


def private_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def inside_project(path: Path) -> bool:
    try:
        path.resolve().relative_to(db.ROOT.resolve())
        return True
    except ValueError:
        return False


SYNC_PAIRS = [("Library", "Mobile Documents"), ("Library", "CloudStorage")]   # iCloud Drive; File Provider
SYNC_HOME_FOLDERS = {"Dropbox", "Google Drive", "OneDrive", "Box", "pCloud Drive", "iCloud Drive"}


def synced_folder(path: Path) -> str | None:
    """Why this folder syncs to a cloud service, or None. Decided from the path alone, plus one check whether
    iCloud also syncs Desktop and Documents (it then keeps a Desktop folder in iCloud Drive)."""
    resolved = path.expanduser().resolve()
    parts = resolved.parts
    for a, b in SYNC_PAIRS:
        if any(parts[i] == a and parts[i + 1] == b for i in range(len(parts) - 1)):
            return f"it is inside ~/{a}/{b}, which syncs to a cloud service"
    home = Path.home().resolve()
    try:
        rel = resolved.relative_to(home).parts
    except ValueError:
        return None
    if rel and rel[0] in SYNC_HOME_FOLDERS:
        return f"it is inside ~/{rel[0]}, which syncs to a cloud service"
    icloud_desktop = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Desktop"
    if rel and rel[0] in ("Desktop", "Documents") and icloud_desktop.exists():
        return f"it is inside ~/{rel[0]}, which iCloud syncs on this Mac"
    return None


def integrity(path: Path) -> dict:
    """Open a database file read-only and check it."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        result = [r[0] for r in conn.execute("PRAGMA integrity_check")]
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ROW_COUNT_TABLES if t in tables}
        last_snapshot = (conn.execute("SELECT MAX(as_of) FROM snapshots").fetchone()[0]
                         if "snapshots" in tables else None)
        last_tx = (conn.execute("SELECT MAX(booked_date) FROM transactions").fetchone()[0]
                   if "transactions" in tables else None)
    finally:
        conn.close()
    return {"integrity_check": "ok" if result == ["ok"] else result[:10], "integrity_ok": result == ["ok"],
            "foreign_key_violations": len(fk), "is_ledger": "import_log" in tables, "tables": len(tables),
            "row_counts": counts, "last_transaction_date": last_tx, "last_snapshot_date": last_snapshot}


def cmd_create(args) -> dict:
    os.umask(0o077)   # every file and folder this run creates is owner-only from the first byte
    src = db.db_path(args.db)
    if not src.exists():
        db.fail(f"ledger not found at {src}")
    out = Path(args.out).expanduser()
    if inside_project(out) and not args.allow_local:
        db.fail(f"{out} is inside the project folder; a backup next to the original is lost with it. "
                "Choose a folder on another disk or in a synced folder (or pass --allow-local for a test)")
    synced = synced_folder(out)
    if synced and not args.encrypt:
        db.fail(f"{out} syncs to a cloud service ({synced}); an unencrypted ledger may not go there. "
                "Add --encrypt (BACKUP_PASSPHRASE in .env), or choose a folder that stays on this Mac or an "
                "external disk")
    if args.keep < 1:
        db.fail("--keep must be at least 1")
    if args.encrypt:
        passphrase_env()  # fail before any file is written
    out.mkdir(parents=True, exist_ok=True)

    stamp = db.now_utc().replace("-", "").replace(":", "")
    suffix = ".db.gz.enc" if args.encrypt else ".db.gz"
    # two backups in the same second: the later one gets the next counter, so it also sorts as newer
    same_second = [int(m.group(2) or 0) for m in (NAME_RE.match(f.name) for f in backups_in(out))
                   if m.group(1) == stamp]
    n = max(same_second) + 1 if same_second else 0
    target = out / f"ledger-{stamp}{'-' + str(n) if n else ''}{suffix}"

    fd, tmp_name = tempfile.mkstemp(prefix=".ledger-backup-", suffix=".db", dir=out)
    os.close(fd)
    tmp_db, tmp_gz = Path(tmp_name), Path(tmp_name + ".gz")
    try:
        source = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)
        dest = sqlite3.connect(tmp_db)
        try:
            source.backup(dest)
        finally:
            dest.close()
            source.close()
        check = integrity(tmp_db)
        if not check["integrity_ok"]:
            db.fail("the copy failed its integrity check; no backup was written", **check)
        plain_sha = sha256(tmp_db)
        with open(tmp_db, "rb") as fin, gzip.open(tmp_gz, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
        private_file(tmp_gz)
        if args.encrypt:
            openssl(False, tmp_gz, target)
        else:
            os.replace(tmp_gz, target)
        private_file(target)
    finally:
        tmp_db.unlink(missing_ok=True)
        tmp_gz.unlink(missing_ok=True)

    removed = []
    for old in backups_in(out)[args.keep:]:
        if old == target:  # never delete the backup that was just made
            continue
        old.unlink()
        removed.append(old.name)
    kept = backups_in(out)
    return {"action": "create", "backup": str(target), "encrypted": args.encrypt,
            "size_bytes": target.stat().st_size, "database_bytes": src.stat().st_size,
            "sha256": sha256(target), "database_sha256": plain_sha, "created_at": db.now_utc(),
            **check, "keep": args.keep, "kept": len(kept), "removed": removed,
            "local_only": inside_project(out),
            "warnings": (["this backup is inside the project folder; it does not protect against losing the disk"]
                         if inside_project(out) else [])
                        + ([] if args.encrypt else ["not encrypted: keep this folder private, or use --encrypt"])}


def cmd_verify(args) -> dict:
    path = Path(args.file).expanduser()
    if not path.is_file():
        db.fail(f"file not found: {path}")
    encrypted = path.name.endswith(".enc")
    work = Path(tempfile.mkdtemp(prefix="ledger-verify-"))
    try:
        gz = path
        if encrypted:
            gz = work / "backup.db.gz"
            openssl(True, path, gz)
        plain = work / "backup.db"
        try:
            with gzip.open(gz, "rb") as fin, open(plain, "wb") as fout:
                shutil.copyfileobj(fin, fout, 1 << 20)
        except (OSError, EOFError, gzip.BadGzipFile) as e:
            db.fail(f"the backup cannot be unpacked ({type(e).__name__}): the file is damaged"
                    + (" or the passphrase is wrong" if encrypted else ""), backup=str(path))
        private_file(plain)
        try:
            check = integrity(plain)
        except sqlite3.DatabaseError as e:
            db.fail(f"the unpacked file is not a readable SQLite database: {e}", backup=str(path))
        digest = sha256(plain)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    ok = check["integrity_ok"] and check["is_ledger"] and check["foreign_key_violations"] == 0
    out = {"action": "verify", "backup": str(path), "encrypted": encrypted, "valid": ok,
           "size_bytes": path.stat().st_size, "sha256": sha256(path), "database_sha256": digest, **check}
    if not ok:
        db.fail("the backup opened but did not pass the checks", **{k: v for k, v in out.items() if k != "action"})
    return out


def cmd_list(args) -> dict:
    out = Path(args.out).expanduser()
    files = backups_in(out)
    return {"action": "list", "folder": str(out), "count": len(files),
            "backups": [{"file": f.name, "size_bytes": f.stat().st_size, "encrypted": f.name.endswith(".enc"),
                         "timestamp": NAME_RE.match(f.name).group(1)} for f in files],
            "newest": files[0].name if files else None}


def main() -> None:
    p = db.base_parser(__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("create", help="write a new backup and prune old ones")
    sp.add_argument("--out", required=True, help="folder for backups, outside the project")
    sp.add_argument("--keep", type=int, default=14, help="how many backups to keep (default 14)")
    sp.add_argument("--encrypt", action="store_true", help=f"encrypt with {PASS_VAR} from .env")
    sp.add_argument("--allow-local", action="store_true", help="permit a folder inside the project")
    sp = sub.add_parser("verify", help="check that a backup can be opened and is intact")
    sp.add_argument("file")
    sp = sub.add_parser("list", help="show the backups in a folder")
    sp.add_argument("--out", required=True)
    for s in sub.choices.values():
        ru.add_db_arg(s)
    args = p.parse_args()
    db.emit({"create": cmd_create, "verify": cmd_verify, "list": cmd_list}[args.command](args))


if __name__ == "__main__":
    main()
