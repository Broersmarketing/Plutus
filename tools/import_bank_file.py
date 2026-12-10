#!/usr/bin/env python3
"""Import a bank export file into one account: CAMT.053 XML, MT940, or CSV through a named profile.

Usage:
  python tools/import_bank_file.py --account REF --file PATH [--format auto|camt053|mt940|csv]
        [--profile generic] [--profiles-file PATH] [--dry-run] [--allow-account-mismatch] [--db PATH]
  python tools/import_bank_file.py --list-profiles [--db PATH]

REF is an account id, 'Institution/Name', an account name or the full IBAN (see tools/account.py list).
CSV layouts are described by profiles in tools/lib/import_profiles.json; 'generic' is the documented
default (header: date,amount,value_date,currency,description,counterparty,counterparty_iban,reference,
balance). Profiles marked "verified": false were never checked against a real export.

What it does:
  * Only booked entries are read. Amounts are stored signed (+ in, - out) with kind 'cash'.
  * The same file (sha256) is never imported twice; a second run is a no-op that says so.
  * Each entry gets a dedupe_key (bank reference when present, else a hash of account, date, amount,
    counterparty, description and an occurrence counter within that day), so overlapping exports do
    not duplicate rows and two identical same-day payments are both kept.
  * Opening and closing balances carried by the file are stored in balances, and the tool reports
    whether opening + entries = closing (file) and whether the ledger now reconciles (ledger_check).
  * --dry-run parses and reports everything but writes nothing. Any unreadable row stops the import.
Output: JSON with rows_read / rows_inserted / rows_skipped_duplicate and the reconciliation result.
"""
from __future__ import annotations

import argparse
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import import_formats as fmts  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

TOOL = "import_bank_file.py"
ZERO = Decimal("0")


def _matches(file_ref: str | None, own: str) -> bool:
    """True when the statement's account reference is (or contains) the account's own reference."""
    return bool(file_ref) and own in iu.norm_ref(file_ref).replace("/", "")


def opening_as_of(opening_date: str, booked: list[str], closing_date: str | None) -> str | None:
    """Date on which to store a statement's opening balance as an END-of-day balance.

    Banks date the opening balance either on the previous day or on the first day of the statement.
    If it is dated before the first entry it is already an end-of-day balance. Otherwise it is the
    balance at the start of that day, which is the end of the day before the first entry.
    Returns None when there is nothing to store apart from the closing balance.
    """
    if not booked:
        return opening_date if closing_date is None or opening_date < closing_date else None
    first = min(booked)
    return opening_date if opening_date < first else iu.day_before(first)


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--account", help="account to import into")
    p.add_argument("--file", help="path of the export file")
    p.add_argument("--format", default="auto", choices=["auto", "camt053", "mt940", "csv"])
    p.add_argument("--profile", default="generic", help="CSV profile name (default: generic)")
    p.add_argument("--profiles-file", help="alternative profiles JSON (default: tools/lib/import_profiles.json)")
    p.add_argument("--dry-run", action="store_true", help="parse and report, write nothing")
    p.add_argument("--allow-unreconciled", action="store_true",
                   help="load a file even when its own opening balance + entries does not equal its closing balance")
    p.add_argument("--allow-account-mismatch", action="store_true",
                   help="import even when the file names a different account number")
    p.add_argument("--list-profiles", action="store_true", help="show the available CSV profiles")
    args = p.parse_args()

    try:
        if args.list_profiles:
            db.emit({"profiles": iu.describe_profiles(("bank",), args.profiles_file)})
            return
        if not args.account or not args.file:
            db.fail("--account and --file are required")
        conn = db.connect(args.db)
        acc = iu.resolve_account(conn, args.account)
        path = Path(args.file)
        if not path.is_file():
            db.fail(f"file not found: {path}")
        out: dict = {"file": path.name, "account": iu.account_brief(acc), "dry_run": args.dry_run}
        if acc["closed_at"]:
            db.fail(f"account {acc['id']} was closed on {acc['closed_at']}")

        file_hash = db.file_sha256(path)
        prior = db.already_imported(conn, file_hash)
        if prior:
            db.emit({**out, "already_imported": True, "import_id": prior["id"],
                     "imported_at": prior["started_at"], "imported_into_account_id": prior["account_id"],
                     "rows_read": 0, "rows_inserted": 0, "rows_skipped_duplicate": 0,
                     "note": "this exact file was imported before; nothing was changed"})
            return

        warnings: list[str] = []
        text = iu.read_text(path)
        fmt = fmts.detect_format(text) if args.format == "auto" else args.format
        own = iu.norm_ref(acc["ext_ref"])
        if fmt == "camt053":
            statements = fmts.parse_camt053(text)
        elif fmt == "mt940":
            statements = fmts.parse_mt940(text)
        else:
            profile = iu.get_profile(args.profile, "bank", args.profiles_file)
            out["profile"] = args.profile
            if not profile.get("verified"):
                warnings.append(f"profile '{args.profile}' is unverified: it was never checked against a "
                                "real export. Check the reconciliation result and a few rows by hand.")
            statements = fmts.parse_bank_csv(path, profile, acc["ext_ref"])
        out["format"] = fmt

        # the file must belong to this account
        if fmt != "csv" and own:
            named = [s for s in statements if s["account_ref"]]
            mine = [s for s in statements if _matches(s["account_ref"], own)]
            if named and not mine and not args.allow_account_mismatch:
                db.fail("the file is for a different account than the one given",
                        file_account=sorted({db.mask_ref(iu.norm_ref(s["account_ref"])) for s in named}),
                        account=db.mask_ref(own),
                        hint="pass the right --account, or --allow-account-mismatch if you are sure")
            if mine and len(mine) < len(statements) and not args.allow_account_mismatch:
                out["statements_for_other_accounts"] = len(statements) - len(mine)
                statements = mine
        elif fmt != "csv" and any(s["account_ref"] for s in statements):
            warnings.append("the account has no reference (IBAN) stored, so the file could not be checked "
                            "against it")
        other_rows = sum(s["other_account_rows"] for s in statements)
        for s in statements:
            warnings.extend(s["warnings"])
            for e in s["entries"]:
                if e["currency"] and e["currency"] != acc["currency"]:
                    db.fail(f"{e['where']}: entry is in {e['currency']} but the account is in "
                            f"{acc['currency']}; nothing was imported")
            for b in (s["opening"], s["closing"]):
                if b and b.get("currency") and b["currency"] != acc["currency"]:
                    db.fail(f"statement balance is in {b['currency']} but the account is in "
                            f"{acc['currency']}; nothing was imported")

        rows = []
        for s in statements:
            for e in s["entries"]:
                rows.append({"account_id": acc["id"], "booked_date": e["booked_date"],
                             "value_date": e["value_date"], "amount": iu.money(e["amount"]),
                             "currency": acc["currency"], "kind": "cash", "description": e["description"],
                             "counterparty": e["counterparty"], "counterparty_iban": e["counterparty_iban"],
                             "ext_id": e["ext_id"]})
        iu.assign_dedupe_keys(acc["id"], rows)

        src = db.start_source(conn, "file", TOOL, path.name, file_hash, acc["id"], note=f"format {fmt}")
        inserted = 0
        for r in rows:
            r["source_id"] = src
            inserted += iu.insert_transaction(conn, r)

        sign = iu.balance_sign(acc)
        stored, stmt_reports = [], []
        for s in statements:
            total = sum((e["amount"] for e in s["entries"]), ZERO)
            booked = [e["booked_date"] for e in s["entries"]]
            rep = {"statement": s["statement_id"], "entries": len(s["entries"]),
                   "entries_sum": iu.q2(total), "from": min(booked) if booked else None,
                   "to": max(booked) if booked else None,
                   "opening_balance": iu.q2(s["opening"]["amount"]) if s["opening"] else None,
                   "closing_balance": iu.q2(s["closing"]["amount"]) if s["closing"] else None,
                   "closing_date": s["closing"]["date"] if s["closing"] else None}
            if s["opening"] and s["closing"]:
                expected = s["opening"]["amount"] + total
                rep.update(expected_closing=iu.q2(expected),
                           difference=iu.q2(s["closing"]["amount"]) - iu.q2(expected),
                           reconciled=iu.q2(s["closing"]["amount"]) == iu.q2(expected))
            else:
                rep["reconciled"] = None
            if s["opening"]:
                closing_date = s["closing"]["date"] if s["closing"] else None
                as_of = opening_as_of(s["opening"]["date"], booked, closing_date)
                if as_of:
                    stored.append({"role": "opening", **iu.put_balance(
                        conn, acc["id"], as_of, sign * s["opening"]["amount"], src)})
            if s["closing"]:
                as_of = max([s["closing"]["date"]] + booked)
                stored.append({"role": "closing", **iu.put_balance(
                    conn, acc["id"], as_of, sign * s["closing"]["amount"], src)})
            stmt_reports.append(rep)

        checked = [r["reconciled"] for r in stmt_reports if r["reconciled"] is not None]
        file_ok = all(checked) if checked else None
        if file_ok is False:
            warnings.append("opening balance + entries does not equal the closing balance in the file: "
                            "the export is incomplete or was read wrongly")
        if any(b["status"] == "conflict" for b in stored):
            warnings.append("a balance in the file differs from one already stored for the same date; the "
                            "stored one was kept (see balances). Correct it with account.py set-balance.")
        for label, n in (("not booked (pending) entries were skipped", sum(s["not_booked"] for s in statements)),
                         ("batch entries were stored as one transaction each",
                          sum(s["batch_entries"] for s in statements)),
                         ("rows of other accounts in the file were skipped", other_rows)):
            if n:
                warnings.append(f"{n} {label}")
        if not rows:
            warnings.append("the file contains no entries for this account")

        if file_ok is False and not args.allow_unreconciled and not args.dry_run:
            conn.rollback()
            db.fail("the file does not reconcile with itself (opening balance + entries is not the closing "
                    "balance), so it was read wrongly or is incomplete; nothing was written. Check the profile, "
                    "or pass --allow-unreconciled to load it anyway.",
                    reconciliation={"file_has_balances": True, "ok": False, "statements": stmt_reports})
        ledger = iu.cash_reconciliation(conn, acc)
        month_ends = iu.fill_month_end_balances(conn, acc, src) if ledger["status"] == "ok" else 0
        db.finish_source(conn, src, inserted, note=None if file_ok is not False
                         else f"format {fmt}; file balances do not reconcile")
        dates = [r["booked_date"] for r in rows]
        out.update({
            "already_imported": False, "import_id": None if args.dry_run else src,
            "rows_read": len(rows), "rows_inserted": inserted, "rows_skipped_duplicate": len(rows) - inserted,
            "rows_other_account": other_rows,
            "date_range": {"from": min(dates), "to": max(dates)} if dates else None,
            "currency": acc["currency"],
            "reconciliation": {"file_has_balances": bool(checked), "ok": file_ok, "statements": stmt_reports},
            "balances": stored, "month_end_balances_derived": month_ends,
            "ledger_check": {"status": ledger["status"], "differences": ledger["differences"],
                             "notes": ledger["notes"]},
            "warnings": warnings})
        if args.dry_run:
            conn.rollback()
            out["note"] = "dry run: nothing was written"
        else:
            conn.commit()
        db.emit(out)
    except iu.ImportError_ as e:
        db.fail(str(e), **({"errors": e.errors} if hasattr(e, "errors") else {}))


if __name__ == "__main__":
    main()
