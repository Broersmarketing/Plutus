"""Shared ledger access for all tools: connection, provenance logging, CLI conventions."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def env_file() -> Path | None:
    """The project's .env, or None when PLUTUS_NO_ENV is set (the tests set it, so no test can read the
    owner's keys or send to the owner's address). It can only switch .env off, never point to another file,
    so nothing typed can redirect a message or swap a key."""
    return None if os.environ.get("PLUTUS_NO_ENV") else ROOT / ".env"
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
DEFAULT_DB = ROOT / "data" / "ledger.db"


OLD_PREFIX = "INVESTER_"      # this project's settings were called INVESTER_* before it was named Plutus


def old_names(env_path: Path | None = None) -> list[str]:
    """Settings that still carry the project's old name (INVESTER_DB and the like), in the environment or in .env.
    Names only: no value is read into the answer. Such a name is no longer read, so a tool that went on without it
    would quietly use the default ledger, folder or log instead of the one it names."""
    names = {k for k in os.environ if k.startswith(OLD_PREFIX)}
    path = env_path or env_file()
    if path is not None and path.is_file():
        from dotenv import dotenv_values
        names |= {k for k in dotenv_values(path) if k.startswith(OLD_PREFIX)}
    return sorted(names)


def refuse_old_names(env_path: Path | None = None) -> None:
    found = old_names(env_path)
    if found:
        fail(f"{', '.join(found)}: settings with the project's old name are no longer read. Rename each to "
             f"PLUTUS_{found[0][len(OLD_PREFIX):]} and so on (in .env or in the shell), so nothing quietly falls back "
             "to the default ledger, folder or log")


def db_path(explicit: str | None = None) -> Path:
    """Resolve the ledger path: --db flag, then PLUTUS_DB, then data/ledger.db. Refuses when a setting with the
    project's old name is still there (refuse_old_names)."""
    refuse_old_names()
    return Path(explicit or os.environ.get("PLUTUS_DB") or DEFAULT_DB)


def tool_env(heartbeat: str | Path | None = None) -> dict[str, str] | None:
    """The environment for a tool that is started as its own process by a program that answers for one particular
    copy of the ledger at a time (the hosted app: every request has its own copy).

    Which ledger the tool reads is its --db argument. Which record of the daily job's runs it reads
    (tools/schedule.py status, and tools/today.py through it) it takes from PLUTUS_HEARTBEAT. A caller with a
    record of its own gives it here, and it reaches that one process and what that process starts, nothing else.
    It is never written into os.environ: that is one table for the whole program, so of two requests answered
    at the same time one would read the other's value. None, when no record is given, is what subprocess.run
    takes as "the same environment as this program": the programs with one ledger stay as they were."""
    return None if heartbeat is None else {**os.environ, "PLUTUS_HEARTBEAT": str(heartbeat)}


def connect(explicit: str | None = None, *, must_exist: bool = True) -> sqlite3.Connection:
    path = db_path(explicit)
    if must_exist and not path.exists():
        fail(f"ledger not found at {path}; run tools/db_init.py first")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")   # wait for another tool to finish instead of failing at once
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text())
    conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('base_currency', 'EUR')")
    conn.commit()


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> str:
    return date.today().isoformat()


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def base_currency(conn: sqlite3.Connection) -> str:
    return get_setting(conn, "base_currency", "EUR")


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def start_source(conn: sqlite3.Connection, kind: str, tool: str, ref: str | None = None,
                 file_hash: str | None = None, account_id: int | None = None,
                 note: str | None = None) -> int:
    """Open an import_log row and return its id (the source_id to put on every data row)."""
    cur = conn.execute(
        "INSERT INTO import_log(kind, tool, ref, file_hash, account_id, started_at, note) "
        "VALUES (?,?,?,?,?,?,?)",
        (kind, tool, ref, file_hash, account_id, now_utc(), note),
    )
    return cur.lastrowid


def finish_source(conn: sqlite3.Connection, source_id: int, row_count: int,
                  status: str = "ok", note: str | None = None) -> None:
    conn.execute(
        "UPDATE import_log SET row_count = ?, status = ?, note = COALESCE(?, note) WHERE id = ?",
        (row_count, status, note, source_id),
    )


def already_imported(conn: sqlite3.Connection, file_hash: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM import_log WHERE file_hash = ? AND status != 'failed'", (file_hash,)
    ).fetchone()


def dedupe_key(*parts) -> str:
    """Stable key for a transaction so re-importing overlapping statements never duplicates rows."""
    raw = "|".join("" if p is None else str(p).strip() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ---------- CLI conventions ----------

class ToolParser(argparse.ArgumentParser):
    """An argument parser whose refusal is a tool result like any other: one JSON object with ok false on stdout.
    Without this a missing or misspelled argument printed only usage text on stderr, and whoever called the tool
    (the app, the MCP server, the daily job) saw "no result" instead of the reason. The exit code stays 2, as
    argparse has it, and subcommands made from this parser behave the same."""

    def error(self, message: str) -> None:
        fail(f"wrong arguments: {message}", code=2, usage=" ".join(self.format_usage().split()),
             help=f"{self.prog} --help")


def base_parser(description: str) -> argparse.ArgumentParser:
    p = ToolParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", help="path to the ledger (default: data/ledger.db or $PLUTUS_DB)")
    return p


class _Encoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, Decimal):
            return str(o)
        if isinstance(o, (date, datetime)):
            return o.isoformat()
        if isinstance(o, sqlite3.Row):
            return dict(o)
        return super().default(o)


RUN_LOG = ROOT / ".tmp" / "run_log.jsonl"


def emit(payload: dict) -> None:
    """Print the tool result as JSON on stdout. Decimals become strings so no precision is lost.

    The same result is appended to .tmp/run_log.jsonl (or $PLUTUS_RUN_LOG) so that
    tools/verify_answer.py can check that every number in an answer came from a tool.
    """
    payload.setdefault("ok", True)
    payload.setdefault("tool", Path(sys.argv[0]).name)
    text = json.dumps(payload, cls=_Encoder, indent=2, ensure_ascii=False)
    print(text)
    try:
        log = Path(os.environ.get("PLUTUS_RUN_LOG") or RUN_LOG)
        log.parent.mkdir(parents=True, exist_ok=True)
        fresh = not log.exists()
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now_utc(), "argv": _safe_argv(sys.argv[1:]), "result": json.loads(text)},
                               ensure_ascii=False) + "\n")
        if fresh:
            os.chmod(log, 0o600)
    except OSError:
        pass  # logging must never break a tool


_IBAN_LIKE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{10,30}$")


def _safe_argv(argv: list[str]) -> list[str]:
    """Arguments as logged: an account reference (IBAN-shaped, or the value after --ext-ref) is masked."""
    out, mask_next = [], False
    for a in argv:
        compact = a.replace(" ", "").upper()
        if mask_next or _IBAN_LIKE.match(compact) or (compact.isdigit() and len(compact) >= 9):
            out.append(mask_ref(a))
        else:
            out.append(a)
        mask_next = a == "--ext-ref"
    return out


def mask_ref(ref: str | None) -> str | None:
    """Mask an IBAN / account number for output: keep the last 4 characters."""
    if not ref:
        return ref
    ref = ref.replace(" ", "")
    return ("*" * max(len(ref) - 4, 0)) + ref[-4:]


def fail(message: str, code: int = 1, **extra) -> None:
    print(json.dumps({"ok": False, "error": message, **extra}, cls=_Encoder, indent=2), file=sys.stdout)
    sys.exit(code)
