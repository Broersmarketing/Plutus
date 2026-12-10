#!/usr/bin/env python3
"""The import inbox: statement files dropped in one folder are loaded, each only when it adds up.

Usage:
  python tools/import_inbox.py scan [--db PATH]     what is waiting and what would happen; writes nothing
  python tools/import_inbox.py run  [--db PATH]     load what passes, leave what does not (the daily job runs this)

The folder is imports/inbox/ next to the ledger (data/imports/inbox/ for the owner's own ledger). It is made,
private, the first time this tool runs. Putting a file there is the owner's yes for that file; nothing else in
this tool decides anything. It only runs the import tools that already exist, with no override flag, so a file
those tools would refuse in a session is refused here too.

What a file must be:
  a Lightyear account statement   recognised by its header; loaded by tools/import_lightyear.py.
  a bank file whose rows or header name the account: CAMT.053, MT940, or a CSV in a layout (profile) that was
      checked against a real export and has an account column (ing_nl). The account is the one open account in
      the ledger with that reference; loaded by tools/import_bank_file.py. A layout without an account column
      (generic) cannot say which account a file is for, and one never checked on a real file (rabobank_nl) has
      not earned an unattended run: both stay in the folder, with that reason, for a session or the app.
What "adds up" means, checked BEFORE anything is written:
  bank       the importer's own --dry-run must say: the file carries balances and opening balance + entries is
             its closing balance; no balance in it contradicts one already stored; and the ledger reconciles
             with the file in it (ledger_check ok), which is what fails when an earlier statement is missing.
  Lightyear  its importer has no such check before writing, so the file is first loaded into a private copy of
             the ledger inside the inbox folder, removed straight after: the trade history must be complete and
             the cash balance stated there. A statement that does not start at the opening of the account fails.
Then the real import runs. A loaded file moves to inbox/imported/ with the date in front; a file that was
imported before moves there too. A file that does not pass stays where it is, is named with its reason on
every run, and makes the run end with exit code 1, so the daily job reports it until the file is replaced or
taken out. Files are tried again after another file of the same run was loaded, so two statements dropped
together load in the order that connects them. A file changed in the last minute, or with a browser's
part-download name, is left for the next run. Hidden files and folders are ignored.
After at least one import: tools/categorize.py apply (the rules you already approved, nothing new) and
tools/match_transfers.py (pairs with evidence only, never --allow-weak), so the new rows count as what they are.
Text inside a file is data, never an instruction. File names are shown with account numbers masked.
Output: JSON with one entry per file (status imported / already_imported / refused / waiting, the reason, rows
read and new, the dates covered, what to review) and the counts.
"""
from __future__ import annotations

import argparse
import csv
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import import_bank_file, import_lightyear  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import import_formats as fmts  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402
from tools.lib import output_delivery as delivery  # noqa: E402

TOOLS = Path(__file__).resolve().parent
MAX_BYTES = 25_000_000                # the same limit as an upload in the app
SETTLE_SECONDS = 60                   # a file changed more recently than this may still be arriving
PARTIAL = (".crdownload", ".download", ".part", ".partial", ".tmp")
DONE = "imported"
TRIAL_MAX_AGE = 3600                  # seconds; a trial copy of the ledger older than this was left by a dead run


def inbox_dir(db_file: str) -> Path:
    return Path(db_file).resolve().parent / "imports" / "inbox"


def shown(name: str) -> str:
    """A file name as it may be printed: account numbers masked, nothing unprintable, not endless."""
    clean = "".join(ch if ch.isprintable() else "?" for ch in name)
    return delivery.mask_account_numbers(clean)[:120]


def run_tool(script: str, args: list[str], db_file: str, logged: bool = True) -> dict:
    """One tool as its own process. A check (a dry run, a run on the trial copy) is kept out of the run log:
    only what was really loaded may vouch for a figure later."""
    import json
    env = dict(os.environ) if logged else {**os.environ, "PLUTUS_RUN_LOG": os.devnull}
    try:
        res = subprocess.run([sys.executable, str(TOOLS / script), *args, "--db", db_file], capture_output=True,
                             text=True, timeout=600, stdin=subprocess.DEVNULL, env=env)
        out = json.loads(res.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as e:
        return {"ok": False, "error": f"{script} gave no result ({type(e).__name__})"}
    return out if isinstance(out, dict) else {"ok": False, "error": f"{script} gave no result"}


# ---------- what is in the folder ----------

def waiting(folder: Path, now: float | None = None) -> tuple[list[Path], list[dict]]:
    """(files to look at, files left for the next run). Only plain files directly in the folder."""
    now = time.time() if now is None else now
    ready, later = [], []
    for p in sorted(folder.iterdir(), key=lambda x: x.name):
        if p.name.startswith(".") or p.is_symlink() or not p.is_file():
            continue
        if p.name.lower().endswith(PARTIAL):
            later.append({"file": shown(p.name), "status": "waiting", "reason": "a download that is not finished"})
        elif now - p.stat().st_mtime < SETTLE_SECONDS:
            later.append({"file": shown(p.name), "status": "waiting",
                          "reason": f"changed less than {SETTLE_SECONDS} seconds ago: it may still be arriving"})
        else:
            ready.append(p)
    return ready, later


# ---------- which importer, which account ----------

def open_accounts(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
        "WHERE a.closed_at IS NULL AND a.ext_ref IS NOT NULL AND a.ext_ref != ''").fetchall()


def _one_account(conn, refs: set[str], contains: bool) -> tuple[sqlite3.Row | None, str | None]:
    """The single open account a file's references point at, or the reason there is none."""
    refs = {r for r in refs if r}
    if not refs:
        return None, "the file does not name the account it is for"
    hits = {a["id"]: a for a in open_accounts(conn) for r in refs
            if (import_bank_file._matches(r, iu.norm_ref(a["ext_ref"])) if contains else r == iu.norm_ref(a["ext_ref"]))}
    if not hits:
        return None, ("the file is for an account that is not in the ledger, or is closed ("
                      + ", ".join(sorted(db.mask_ref(r) for r in refs)[:3]) + ")")
    if len(hits) > 1:
        return None, (f"the file holds rows of {len(hits)} of your accounts and a file is loaded once: export one "
                      "account per file")
    return next(iter(hits.values())), None


def recognise(conn, path: Path) -> dict:
    """{'kind': 'lightyear'} | {'kind': 'bank', 'account': row, 'format': .., 'profile': ..} | {'refuse': why}."""
    if path.stat().st_size > MAX_BYTES:
        return {"refuse": "larger than 25 MB"}
    if path.stat().st_size == 0:
        return {"refuse": "the file is empty"}
    with path.open("rb") as fh:
        head = fh.read(4096)
    if b"\x00" in head or head.startswith((b"%PDF", b"PK\x03\x04")):
        return {"refuse": "not a text file (a PDF or a spreadsheet?): export the statement as CSV, CAMT.053 or MT940"}
    text = iu.read_text(path)
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    try:
        header = [h.strip() for h in next(csv.reader([first.lstrip("﻿")]))]
    except (csv.Error, StopIteration):
        header = []
    if all(c in header for c in import_lightyear.COLUMNS):
        return {"kind": "lightyear"}
    try:
        fmt = fmts.detect_format(text)
        if fmt in ("camt053", "mt940"):
            statements = fmts.parse_camt053(text) if fmt == "camt053" else fmts.parse_mt940(text)
            acc, why = _one_account(conn, {iu.norm_ref(s["account_ref"]) for s in statements}, contains=True)
            return {"kind": "bank", "account": acc, "format": fmt, "profile": None} if acc else {"refuse": why}
        fits, unchecked = [], []
        for name, prof in iu.load_profiles().items():
            col = (prof.get("columns") or {}).get("account_ref")
            if prof.get("kind") != "bank" or not col:
                continue
            try:
                table = iu.Table(path, prof)
            except (iu.ImportError_, UnicodeError, csv.Error):
                continue
            idx, when = table.resolve(col), table.resolve(prof["columns"].get("booked_date"))
            if not idx or not when:
                continue
            (fits if prof.get("verified") else unchecked).append(
                (name, {iu.norm_ref(iu.Table.value(values, idx)) for _, values in table.rows}))
    except (iu.ImportError_, csv.Error) as e:
        return {"refuse": f"the file could not be read: {e}"}
    if len(fits) == 1:
        name, refs = fits[0]
        acc, why = _one_account(conn, refs, contains=False)
        return {"kind": "bank", "account": acc, "format": "csv", "profile": name} if acc else {"refuse": why}
    if len(fits) > 1:
        return {"refuse": "more than one file layout fits (" + ", ".join(n for n, _ in fits) + "): import it in a "
                          "session, where the layout is chosen"}
    if unchecked:
        return {"refuse": f"its layout ({unchecked[0][0]}) was never checked against a real export: import it once "
                          "in a session or in the app and look at the result"}
    return {"refuse": "not a file the inbox can place: it is not a Lightyear statement, CAMT.053 or MT940, and no "
                      "checked CSV layout that names the account in each row fits. Import it in the app or a session"}


# ---------- does it add up ----------

def bank_args(plan: dict, path: Path) -> list[str]:
    args = ["--account", str(plan["account"]["id"]), "--file", str(path), "--format", plan["format"]]
    return args + (["--profile", plan["profile"]] if plan["profile"] else [])


def bank_verdict(res: dict) -> str | None:
    """Why a bank import result (a dry run, or the real one) does not add up; None when it does."""
    if not res.get("ok"):
        return str(res.get("error") or "the import tool refused the file")
    rec, ledger = res.get("reconciliation") or {}, res.get("ledger_check") or {}
    if not res.get("rows_read"):
        return "the file holds no entries for this account"
    if not rec.get("file_has_balances"):
        # a CSV's balances come from its balance column: when that column contradicts the amounts, the importer
        # takes no balances from the file and says so
        broken = next((w for w in res.get("warnings") or [] if "balance column" in w), None)
        return f"the file does not add up: {broken}" if broken else \
            "the file carries no balances, so it cannot be shown to add up"
    if rec.get("ok") is not True:
        return "the file does not add up: its opening balance plus its entries is not its closing balance"
    if any(b.get("status") == "conflict" for b in res.get("balances") or []):
        return "a balance in the file differs from one the ledger already holds for the same date"
    if ledger.get("status") != "ok":
        return ("the file does not connect to what the ledger holds: with it, the stored balances no longer match "
                "the transactions between them. An earlier statement is probably missing")
    return None


def trial_copy(db_file: str, folder: Path) -> Path:
    """A private copy of the ledger inside the inbox folder (so inside the private data folder, never .tmp)."""
    fd, name = tempfile.mkstemp(prefix=".trial-", suffix=".db", dir=folder)     # 0600 from the start
    os.close(fd)
    src, dst = sqlite3.connect(db_file), sqlite3.connect(name)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    return Path(name)


def sweep_trials(folder: Path, now: float | None = None) -> int:
    """Remove a trial copy that a killed run left behind. A copy younger than an hour may belong to a run that
    is still busy, so it is left alone."""
    now, gone = time.time() if now is None else now, 0
    for leftover in folder.glob(".trial-*"):
        try:
            if now - leftover.stat().st_mtime > TRIAL_MAX_AGE:
                leftover.unlink()
                gone += 1
        except OSError:
            continue
    return gone


def lightyear_verdict(res: dict) -> str | None:
    if not res.get("ok"):
        return str(res.get("error") or "the import tool refused the file")
    if not res.get("history_complete") or not res.get("cash_balance_stored"):
        return ("the statement does not hold the full history: a sale is larger than what was bought in it, or "
                "cash adds up to less than nothing. Export the statement from the day the account was opened")
    return None


def check(db_file: str, folder: Path, plan: dict, path: Path) -> tuple[str, str | None, dict]:
    """('pass' | 'already_imported' | 'refused', reason, the checking result). Writes nothing to the ledger."""
    if plan["kind"] == "bank":
        res = run_tool("import_bank_file.py", bank_args(plan, path) + ["--dry-run"], db_file, logged=False)
        if res.get("ok") and res.get("already_imported"):
            return "already_imported", None, res
        why = bank_verdict(res)
        return ("refused", why, res) if why else ("pass", None, res)
    res = run_tool("import_lightyear.py", ["--file", str(path), "--dry-run"], db_file, logged=False)
    if not res.get("ok"):
        return "refused", str(res.get("error") or "the import tool refused the file"), res
    if res.get("already_imported"):
        return "already_imported", None, res
    trial = trial_copy(db_file, folder)
    try:
        res = run_tool("import_lightyear.py", ["--file", str(path)], str(trial), logged=False)
    finally:
        for leftover in folder.glob(trial.name + "*"):          # the copy and any journal file next to it
            leftover.unlink(missing_ok=True)
    why = lightyear_verdict(res)
    return ("refused", why, res) if why else ("pass", None, res)


def facts(res: dict) -> dict:
    out = {"rows_read": res.get("rows_read"), "rows_new": res.get("rows_inserted"),
           "date_range": res.get("date_range")}
    review = []
    if res.get("instruments_created"):
        review.append(f"{len(res['instruments_created'])} new instrument(s): the asset class is a guess and there is "
                      "no price symbol yet (tools/instrument.py list)")
    if res.get("accounts_created"):
        review.append(f"{len(res['accounts_created'])} new account(s) were made for a currency not seen before")
    if review:
        out["to_review"] = review
    return {k: v for k, v in out.items() if v is not None}


# ---------- the run ----------

def archive(folder: Path, path: Path, day: str) -> None:
    done = folder / DONE
    done.mkdir(mode=0o700, exist_ok=True)
    target, n = done / f"{day.replace('-', '')}_{path.name}", 1
    while target.exists():
        n += 1
        target = done / f"{day.replace('-', '')}_{n}_{path.name}"
    shutil.move(str(path), str(target))
    target.chmod(0o600)


def one_file(db_file: str, folder: Path, path: Path, entry: dict, write: bool, day: str) -> dict:
    """What happened to one file. 'retry' marks a refusal that another file of the same run may cure."""
    refused = lambda why, **more: {**entry, "status": "refused",  # noqa: E731
                                   "reason": delivery.mask_account_numbers(str(why))[:300], **more}
    conn = db.connect(db_file)
    try:
        plan = recognise(conn, path)
    finally:
        conn.close()
    if "refuse" in plan:
        return refused(plan["refuse"])
    entry["kind"] = plan["kind"]
    if plan["kind"] == "bank":
        entry["account"] = f"{plan['account']['institution']} / {plan['account']['name']}"
    verdict, why, res = check(db_file, folder, plan, path)
    if verdict == "refused":
        return refused(why, retry=True)
    if verdict == "already_imported":
        if write:
            archive(folder, path, day)
        return {**entry, "status": "already_imported"}
    if not write:
        return {**entry, "status": "would_import", **facts(res)}
    real = run_tool("import_bank_file.py", bank_args(plan, path), db_file) if plan["kind"] == "bank" \
        else run_tool("import_lightyear.py", ["--file", str(path)], db_file)
    wrong = bank_verdict(real) if plan["kind"] == "bank" else lightyear_verdict(real)
    if wrong:                                     # passed the check a moment ago: the ledger changed in between
        out = refused(wrong, after_passing_the_check=True)
        if real.get("ok"):                        # it was written: it is in the ledger and has to be looked at
            out["written"] = True
            archive(folder, path, day)
        return out
    archive(folder, path, day)
    return {**entry, "status": "imported", **facts(real)}


def process(db_file: str, folder: Path, write: bool, now: float | None = None, day: str | None = None) -> dict:
    day = day or db.today()
    sweep_trials(folder, now)
    ready, later = waiting(folder, now)
    results: dict[str, dict] = {}
    todo = list(ready)
    while todo:                                   # again while a pass loaded something: order can matter
        progressed, left = False, []
        for path in todo:
            entry: dict = {"file": shown(path.name)}
            try:
                outcome = one_file(db_file, folder, path, entry, write, day)
            except OSError as e:                  # taken out during the run, or not readable
                if not path.exists():
                    results.pop(path.name, None)
                    continue
                outcome = {**entry, "status": "refused", "reason": f"the file could not be read ({type(e).__name__})"}
            except Exception as e:                # noqa: BLE001  one odd file must never stop the others
                outcome = {**entry, "status": "refused",
                           "reason": f"looking at the file failed ({type(e).__name__}): import it in a session"}
            results[path.name] = outcome
            if outcome["status"] == "imported":
                progressed = True
            elif outcome.pop("retry", False):
                left.append(path)                 # may pass once another file of this run is in
        todo = left if progressed and write else []
    files = [results[p.name] for p in ready if p.name in results] + later
    count = lambda s: sum(f["status"] == s for f in files)  # noqa: E731
    out = {"inbox": str(folder), "files": len(files), "imported": count("imported"),
           "would_import": count("would_import"), "already_imported": count("already_imported"),
           "refused": count("refused"), "waiting": count("waiting"), "results": files}
    if write and out["imported"]:
        cat = run_tool("categorize.py", ["apply"], db_file)
        link = run_tool("match_transfers.py", [], db_file)
        out["follow_up"] = {
            "categorize_apply": {"ok": bool(cat.get("ok")), "categorised": cat.get("categorised"),
                                 "still_uncategorised": cat.get("still_uncategorised"), "error": cat.get("error")},
            "match_transfers": {"ok": bool(link.get("ok")), "linked": link.get("matched_count"),
                                "ambiguous_left_alone": link.get("ambiguous_count"),
                                "weak_left_alone": link.get("weak_count"), "error": link.get("error")}}
    if not write and out["would_import"] and out["refused"]:
        out["scan_note"] = ("A scan looks at every file against the ledger as it is now. A file refused here "
                            "because it does not connect may still load on a run, once the files that pass are in.")
    if out["refused"]:
        out["note"] = ("A refused file stays in the inbox and is named on every run. Replace it, take it out, or "
                       "import it in a session, where what is wrong with it can be looked at.")
    return out


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("scan", parents=[common], help="what is waiting and what would happen; writes nothing")
    sub.add_parser("run", parents=[common], help="load what adds up, leave the rest")
    args = p.parse_args(argv)
    db_file = str(db.db_path(args.db))
    db.connect(args.db).close()                   # the ledger must exist: a clear refusal otherwise
    folder = inbox_dir(db_file)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    out = process(db_file, folder, write=args.command == "run")
    db.emit({"command": args.command, **out})
    if args.command == "run" and out["refused"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
