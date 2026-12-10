#!/usr/bin/env python3
"""Manage institutions and accounts in the ledger. Account references are always masked in output.

Usage:
  python tools/account.py add-institution --name NAME --kind bank|broker|exchange|wallet|pension|manual [--country NL]
  python tools/account.py add-account --institution NAME_OR_ID --name NAME
        --kind checking|savings|brokerage|pension|crypto|credit_card|loan|mortgage|manual
        [--currency EUR] [--ext-ref IBAN_OR_NUMBER] [--liability] [--sync-method file|api|manual]
        [--tax-wrapper taxable] [--stale-after-days 35]
  python tools/account.py list [--include-closed]
  python tools/account.py set-balance --account REF --date YYYY-MM-DD --amount 1234.56
  python tools/account.py opening-balance --account REF --date YYYY-MM-DD --amount 1234.56 [--replace]
  python tools/account.py close --account REF [--date YYYY-MM-DD]
  (every subcommand also takes --db PATH)

REF is an account id, 'Institution/Name', an account name, or the full IBAN / account number.
Amounts use '.' as the decimal separator. For liability accounts (credit card, loan, mortgage) give
the amount OWED as a positive number.
set-balance records a statement balance for a date (replacing an earlier value for that date).
opening-balance inserts the one 'opening_balance' transaction of an account and the matching balance,
so later imports can be reconciled from that date onward. Use the day before the first imported entry.
"""
from __future__ import annotations

import argparse
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

TOOL = "account.py"
INSTITUTION_KINDS = ["bank", "broker", "exchange", "wallet", "pension", "manual"]
ACCOUNT_KINDS = ["checking", "savings", "brokerage", "pension", "crypto", "credit_card", "loan", "mortgage",
                 "manual"]
LIABILITY_KINDS = {"credit_card", "loan", "mortgage"}


def _date(text: str) -> str:
    try:
        return iu.iso_date(text)
    except ValueError as e:
        db.fail(str(e))


def _amount(text: str) -> Decimal:
    try:
        return iu.parse_decimal(text)
    except ValueError as e:
        db.fail(f"--amount: {e}")


def add_institution(conn, args) -> dict:
    name = iu.clean(args.name)
    if not name:
        db.fail("--name is empty")
    row = conn.execute("SELECT * FROM institutions WHERE lower(name) = lower(?)", (name,)).fetchone()
    if row:
        return {"created": False, "institution": dict(row),
                "note": "an institution with this name already exists; nothing changed"}
    cur = conn.execute("INSERT INTO institutions(name, kind, country, created_at) VALUES (?,?,?,?)",
                       (name, args.kind, (args.country or "").upper() or None, db.now_utc()))
    row = conn.execute("SELECT * FROM institutions WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"created": True, "institution": dict(row)}


def add_account(conn, args) -> dict:
    ref = str(args.institution).strip()
    inst = conn.execute("SELECT * FROM institutions WHERE id = ?" if ref.isdigit()
                        else "SELECT * FROM institutions WHERE lower(name) = lower(?)", (ref,)).fetchone()
    if inst is None:
        db.fail(f"no institution {ref!r}; add it first with: account.py add-institution")
    name = iu.clean(args.name)
    if not name:
        db.fail("--name is empty")
    currency = args.currency.upper()
    if len(currency) != 3 or not currency.isalpha():
        db.fail(f"--currency must be a 3-letter code, got {args.currency!r}")
    if args.stale_after_days < 1:
        db.fail("--stale-after-days must be at least 1")
    existing = conn.execute("SELECT id FROM accounts WHERE institution_id = ? AND lower(name) = lower(?)",
                            (inst["id"], name)).fetchone()
    if existing:
        return {"created": False, "account": iu.account_brief(iu.resolve_account(conn, str(existing["id"]))),
                "note": "this institution already has an account with this name; nothing changed"}
    ext_ref = iu.norm_ref(args.ext_ref) or None
    if ext_ref:
        clash = [r for r in conn.execute("SELECT id, ext_ref FROM accounts WHERE ext_ref IS NOT NULL")
                 if iu.norm_ref(r["ext_ref"]) == ext_ref]
        if clash:
            db.fail(f"account {clash[0]['id']} already uses reference {db.mask_ref(ext_ref)}")
    liability = 1 if (args.liability or args.kind in LIABILITY_KINDS) else 0
    cur = conn.execute(
        "INSERT INTO accounts(institution_id, name, kind, currency, ext_ref, is_liability, sync_method, "
        "tax_wrapper, stale_after_days, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (inst["id"], name, args.kind, currency, ext_ref, liability, args.sync_method, args.tax_wrapper,
         args.stale_after_days, db.now_utc()))
    return {"created": True, "account": iu.account_brief(iu.resolve_account(conn, str(cur.lastrowid)))}


def list_accounts(conn, args) -> dict:
    rows = conn.execute(
        "SELECT a.*, i.name AS institution, "
        "(SELECT MAX(as_of) FROM balances b WHERE b.account_id = a.id) AS last_balance_date, "
        "(SELECT MAX(booked_date) FROM transactions t WHERE t.account_id = a.id) AS last_transaction_date, "
        "(SELECT COUNT(*) FROM transactions t WHERE t.account_id = a.id) AS transactions, "
        "(SELECT MAX(as_of) FROM positions p WHERE p.account_id = a.id) AS last_position_date "
        "FROM accounts a JOIN institutions i ON i.id = a.institution_id ORDER BY i.name, a.name").fetchall()
    accounts = []
    for r in rows:
        if r["closed_at"] and not args.include_closed:
            continue
        bal = conn.execute("SELECT amount FROM balances WHERE account_id = ? AND as_of = ?",
                           (r["id"], r["last_balance_date"])).fetchone()
        accounts.append({
            **iu.account_brief(r), "sync_method": r["sync_method"], "tax_wrapper": r["tax_wrapper"],
            "stale_after_days": r["stale_after_days"], "closed_at": r["closed_at"],
            "last_balance": iu.q2(Decimal(bal["amount"])) if bal else None,
            "last_balance_date": r["last_balance_date"], "transactions": r["transactions"],
            "last_transaction_date": r["last_transaction_date"], "last_position_date": r["last_position_date"]})
    institutions = [dict(r) for r in conn.execute("SELECT id, name, kind, country FROM institutions ORDER BY name")]
    return {"institutions": institutions, "accounts": accounts, "count": len(accounts)}


def set_balance(conn, args) -> dict:
    acc = iu.resolve_account(conn, args.account)
    as_of, amount = _date(args.date), _amount(args.amount)
    src = db.start_source(conn, "manual", TOOL, f"set-balance {as_of}", account_id=acc["id"])
    res = iu.put_balance(conn, acc["id"], as_of, amount, src, overwrite=True)
    db.finish_source(conn, src, 0 if res["status"] == "unchanged" else 1)
    out = {"account": iu.account_brief(acc), "balance": res, "currency": acc["currency"], "source_id": src}
    if acc["is_liability"]:
        out["note"] = "liability account: the amount is stored as the amount owed"
    return out


def opening_balance(conn, args) -> dict:
    acc = iu.resolve_account(conn, args.account)
    as_of, amount = _date(args.date), _amount(args.amount)
    sign = iu.balance_sign(acc)
    tx_amount = iu.money(sign * amount)               # cash effect: negative for an amount owed
    key = db.dedupe_key("opening_balance", acc["id"])
    existing = conn.execute("SELECT * FROM transactions WHERE account_id = ? AND kind = 'opening_balance'",
                            (acc["id"],)).fetchone()
    base = {"account": iu.account_brief(acc), "currency": acc["currency"]}
    if existing:
        same = existing["booked_date"] == as_of and Decimal(existing["amount"]) == Decimal(tx_amount)
        if same:
            return {**base, "created": False, "transaction_id": existing["id"],
                    "note": "this opening balance is already recorded; nothing changed"}
        if not args.replace:
            db.fail(f"account already has an opening balance on {existing['booked_date']} "
                    f"({iu.q2(sign * Decimal(existing['amount']))}); pass --replace to change it",
                    transaction_id=existing["id"])
    src = db.start_source(conn, "manual", TOOL, f"opening-balance {as_of}", account_id=acc["id"])
    replaced = None
    if existing:
        replaced = {"date": existing["booked_date"], "amount": iu.q2(sign * Decimal(existing["amount"]))}
        conn.execute("DELETE FROM transactions WHERE id = ?", (existing["id"],))
        if existing["booked_date"] != as_of:   # the balance stored with the old opening date is no longer true
            conn.execute("DELETE FROM balances WHERE account_id = ? AND as_of = ? AND source_id = ?",
                         (acc["id"], existing["booked_date"], existing["source_id"]))
    row = {"account_id": acc["id"], "booked_date": as_of, "amount": tx_amount, "currency": acc["currency"],
           "kind": "opening_balance", "description": "Opening balance", "source_id": src, "dedupe_key": key}
    iu.insert_transaction(conn, row)
    tx_id = conn.execute("SELECT id FROM transactions WHERE dedupe_key = ?", (key,)).fetchone()["id"]
    # The stored balance is the end-of-day balance: the opening amount plus anything else booked up to that day.
    total = sum((Decimal(r["amount"]) for r in conn.execute(
        "SELECT amount FROM transactions WHERE account_id = ? AND booked_date <= ?", (acc["id"], as_of))),
        Decimal("0"))
    bal = iu.put_balance(conn, acc["id"], as_of, sign * total, src, overwrite=True)
    earlier = conn.execute("SELECT COUNT(*) AS n FROM transactions WHERE account_id = ? AND booked_date < ?",
                           (acc["id"], as_of)).fetchone()["n"]
    db.finish_source(conn, src, 1)
    out = {**base, "created": True, "transaction_id": tx_id, "date": as_of, "amount": iu.q2(amount),
           "balance": bal, "source_id": src}
    if replaced:
        out["replaced"] = replaced
    if earlier:
        out["warning"] = (f"{earlier} transaction(s) are booked before {as_of}; an opening balance belongs "
                          "before the first transaction, so the balance above includes them")
    return out


def close_account(conn, args) -> dict:
    acc = iu.resolve_account(conn, args.account)
    on = _date(args.date) if args.date else db.today()
    if acc["closed_at"]:
        return {"account": iu.account_brief(acc), "closed": False, "closed_at": acc["closed_at"],
                "note": "the account was already closed; nothing changed"}
    conn.execute("UPDATE accounts SET closed_at = ? WHERE id = ?", (on, acc["id"]))
    out = {"account": iu.account_brief(acc), "closed": True, "closed_at": on}
    bal = conn.execute("SELECT as_of, amount FROM balances WHERE account_id = ? ORDER BY as_of DESC LIMIT 1",
                       (acc["id"],)).fetchone()
    if bal and Decimal(bal["amount"]) != 0:
        out["warning"] = (f"the last stored balance ({bal['as_of']}) is {iu.q2(Decimal(bal['amount']))}, "
                          "not zero; it is left out of net worth from the closing date")
    return out


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    common = argparse.ArgumentParser(add_help=False)   # lets --db be given before or after the subcommand
    common.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("add-institution", parents=[common])
    s.add_argument("--name", required=True)
    s.add_argument("--kind", required=True, choices=INSTITUTION_KINDS)
    s.add_argument("--country", help="ISO country code, e.g. NL")
    s.set_defaults(func=add_institution)

    s = sub.add_parser("add-account", parents=[common])
    s.add_argument("--institution", required=True, help="institution name or id")
    s.add_argument("--name", required=True)
    s.add_argument("--kind", required=True, choices=ACCOUNT_KINDS)
    s.add_argument("--currency", default="EUR")
    s.add_argument("--ext-ref", help="IBAN, account number or wallet address (masked in every output)")
    s.add_argument("--liability", action="store_true", help="force liability (automatic for card/loan/mortgage)")
    s.add_argument("--sync-method", default="file", choices=["file", "api", "manual"])
    s.add_argument("--tax-wrapper", help="e.g. taxable, pension")
    s.add_argument("--stale-after-days", type=int, default=35)
    s.set_defaults(func=add_account)

    s = sub.add_parser("list", parents=[common])
    s.add_argument("--include-closed", action="store_true")
    s.set_defaults(func=list_accounts)

    for name, func in (("set-balance", set_balance), ("opening-balance", opening_balance)):
        s = sub.add_parser(name, parents=[common])
        s.add_argument("--account", required=True, help="id, 'Institution/Name', name or full reference")
        s.add_argument("--date", required=True, help="YYYY-MM-DD")
        s.add_argument("--amount", required=True, help="decimal with '.', e.g. 1234.56")
        if name == "opening-balance":
            s.add_argument("--replace", action="store_true", help="replace an existing opening balance")
        s.set_defaults(func=func)

    s = sub.add_parser("close", parents=[common])
    s.add_argument("--account", required=True)
    s.add_argument("--date", help="closing date (default: today)")
    s.set_defaults(func=close_account)

    args = p.parse_args()
    conn = db.connect(args.db)
    out = args.func(conn, args)
    conn.commit()
    db.emit({"command": args.command, **out})


if __name__ == "__main__":
    main()
