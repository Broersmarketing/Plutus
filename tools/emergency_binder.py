#!/usr/bin/env python3
"""The "in case of emergency" binder: one PDF that tells a partner or executor where everything is.

Usage:
  python tools/emergency_binder.py note add --section "Where the papers are" --title "Mortgage deed"
                                            --text "Blue folder, top drawer of the desk"
  python tools/emergency_binder.py note list
  python tools/emergency_binder.py note delete --section "..." --title "..."
  python tools/emergency_binder.py build [--with-amounts] [--out PATH] [--as-of YYYY-MM-DD]
  (every subcommand also takes --db PATH)

build writes outputs/emergency-binder.pdf with: every institution and account (kind, how its data arrives,
the last four characters of its reference), every manual asset and debt, your notes per section, and a closing page on what
this file is. By default it holds NO amounts: it is a map, not a statement, so a copy in a drawer leaks
little. --with-amounts adds the value of each account and asset on the date, from the shared valuation.
Notes are your own words: who to call, where the will is, which adviser knows the file. A note that
contains something shaped like a full IBAN or account number is refused, and so is a build that would
print one: the binder points to where a number can be found, it does not carry it.
It is not a will and has no legal force; for inheritance, ask a notary.
Output: JSON with the path written and what the binder holds.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, output_delivery as delivery, valuation  # noqa: E402

TOOLS = Path(__file__).resolve().parent
ROUTE = {"file": "statement export", "api": "live connection", "manual": "entered by hand"}
CLOSING = ("This binder is a map of where things are, made from a private ledger on the owner's computer. It is "
           "not a will, not a statement of account and has no legal force. For inheritance, ask a notary; for "
           "tax, a tax adviser. Balances change daily: ask each institution for the figures on the date that matters.")


PHONE = re.compile(r"(?<![\w])(?:\+|00)\d[\d ()\-]{6,18}\d")
INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
LONG_NUMBER = re.compile(r"(?<!\d)\d(?:[ \u00a0./\-\t]{0,3}\d){11,}(?!\d)")


def account_number_in(text: str) -> bool:
    """True when the text holds something shaped like a full account or card number. Stricter than the
    message guard: any 12 or more digits in a row count, whatever sits between them. A phone number written
    with + or 00 in front is left alone: "who to call" is what the notes are for."""
    text = PHONE.sub(" phone ", INVISIBLE.sub("", " ".join((text or "").split())))
    return bool(delivery.find_account_numbers(text) or LONG_NUMBER.search(text))


def notes(conn) -> list:
    return conn.execute("SELECT * FROM binder_notes ORDER BY section, title").fetchall()


def cmd_note(conn, args) -> dict:
    if args.action == "list":
        return {"notes": [{"section": n["section"], "title": n["title"], "text": n["body"]} for n in notes(conn)]}
    section, title = args.section.strip(), args.title.strip()
    if not section or not title:
        db.fail("--section and --title cannot be empty")
    if args.action == "delete":
        n = conn.execute("DELETE FROM binder_notes WHERE section = ? AND title = ?", (section, title)).rowcount
        conn.commit()
        if not n:
            db.fail(f"no note {title!r} in section {section!r}")
        return {"action": "deleted", "section": section, "title": title}
    text = (args.text or "").strip()
    if not text:
        db.fail("--text cannot be empty")
    if any(account_number_in(x) for x in (section, title, text)):
        db.fail("the note contains something shaped like a full account number; say where the number can be "
                "found instead of writing it down (a phone number is fine when it starts with + or 00)")
    conn.execute("INSERT INTO binder_notes(section, title, body, created_at) VALUES (?,?,?,?) "
                 "ON CONFLICT(section, title) DO UPDATE SET body = excluded.body",
                 (section, title, text, db.now_utc()))
    conn.commit()
    return {"action": "saved", "section": section, "title": title}


def cmd_build(conn, args) -> dict:
    as_of = core.parse_date(args.as_of, "--as-of")
    base = db.base_currency(conn)
    values: dict[tuple, object] = {}
    partly: set[tuple] = set()
    if args.with_amounts:
        for ln in valuation.holdings(conn, as_of):
            key = ("manual", ln["manual_asset_id"]) if ln["type"] == "manual" else ("account", ln["account_id"])
            if ln["value_base"] is None:
                partly.add(key)
            else:                         # signed, as in net_worth.py: a debt or an overdraft is negative
                values[key] = values.get(key, valuation.ZERO) + ln["value_base"]
    amount = lambda key: ((f"{base} {values[key]:,.2f}" + (" (part not valued)" if key in partly else ""))  # noqa: E731
                          if key in values else "not valued")

    def reference(ref: str | None) -> str:
        """Last four characters of a long reference; a short one would be shown whole, so it is not shown."""
        compact = (ref or "").replace(" ", "")
        return db.mask_ref(compact) if len(compact) >= 8 else ("on the statements" if compact else "")
    accounts = conn.execute(
        "SELECT a.*, i.name AS institution, i.kind AS inst_kind, i.country FROM accounts a "
        "JOIN institutions i ON i.id = a.institution_id WHERE a.closed_at IS NULL OR a.closed_at > ? "
        "ORDER BY i.name, a.name", (as_of,)).fetchall()
    acc_rows = [[a["institution"], a["name"], a["kind"].replace("_", " "), reference(a["ext_ref"]),
                 ROUTE[a["sync_method"]]] + ([amount(("account", a["id"]))] if args.with_amounts else [])
                for a in accounts]
    assets = conn.execute("SELECT * FROM manual_assets WHERE closed_at IS NULL OR closed_at > ? "
                          "ORDER BY is_liability, name", (as_of,)).fetchall()
    asset_rows = [[m["name"], m["kind"].replace("_", " "), "debt" if m["is_liability"] else "asset",
                   m["end_date"] or ""] + ([amount(("manual", m["id"]))] if args.with_amounts else [])
                  for m in assets]
    extra = [{"header": f"Value on {as_of}"}] if args.with_amounts else []
    sections = [
        {"heading": "Accounts", "paragraphs": [
            "Every bank, broker and exchange account in the ledger. The reference shows only the last four "
            "characters: the full number is on the institution's own statements."],
         "tables": [{"columns": [{"header": "Institution"}, {"header": "Account"}, {"header": "Kind"},
                                 {"header": "Reference"}, {"header": "Data arrives by"}] + extra,
                     "rows": acc_rows}]},
        {"heading": "Other assets and debts",
         "tables": [{"columns": [{"header": "Name"}, {"header": "Kind"}, {"header": "Asset or debt"},
                                 {"header": "Loan ends"}] + extra, "rows": asset_rows}]},
    ]
    by_section: dict[str, list] = {}
    for n in notes(conn):
        by_section.setdefault(n["section"], []).append(f"{n['title']}: {n['body']}")
    sections += [{"heading": name, "bullets": items} for name, items in by_section.items()]
    if not by_section:
        sections.append({"heading": "Notes", "paragraphs": [
            "No notes yet. Add where the papers are, who to call and which adviser knows the file: "
            "emergency_binder.py note add --section ... --title ... --text ..."]})
    sections.append({"heading": "What this is", "paragraphs": [CLOSING]})
    spec = {"title": "In case of emergency", "subtitle": "Where everything is", "as_of": as_of,
            "filename": "emergency-binder.pdf", "sections": sections, "footnotes": [CLOSING]}
    text = json.dumps(spec, cls=db._Encoder, ensure_ascii=False)
    cells = [str(c) for row in acc_rows + asset_rows for c in row[:4]] + [x for v in by_section.values() for x in v] \
        + list(by_section)
    if any(account_number_in(c) for c in cells):
        db.fail("the binder would contain something shaped like a full account number (in an institution, "
                "account or asset name, or a note); rename it and build again")
    try:
        res = subprocess.run([sys.executable, str(TOOLS / "build_pdf.py"), "--spec", "-", "--generated-on", as_of]
                             + (["--out", args.out] if args.out else []), input=text, capture_output=True,
                             text=True, timeout=120)
        out = json.loads(res.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as e:
        db.fail(f"the PDF could not be built: {type(e).__name__}")
    if not out.get("ok"):
        db.fail(f"the PDF could not be built: {out.get('error')}")
    return {"path": out["path"], "pages": out.get("pages"), "as_of": as_of, "with_amounts": args.with_amounts,
            "warnings": out.get("warnings", []),
            "accounts": len(acc_rows), "assets_and_debts": len(asset_rows),
            "notes": sum(len(v) for v in by_section.values()), "note_sections": sorted(by_section),
            "reminder": "This file names your institutions. Keep the printed copy where the people who need it "
                        "can find it, and nowhere else." + (" It holds amounts: treat it like a statement."
                                                            if args.with_amounts else "")}


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("note", help="add, list or delete a note")
    s.add_argument("action", choices=("add", "list", "delete"))
    core.add_common(s, as_of=False)
    s.add_argument("--section", default="")
    s.add_argument("--title", default="")
    s.add_argument("--text")
    s = sub.add_parser("build", help="write the PDF")
    core.add_common(s)
    s.add_argument("--with-amounts", action="store_true", help="add the value of each account and asset")
    s.add_argument("--out", help="output file (default: outputs/emergency-binder.pdf)")
    args = p.parse_args()
    conn = db.connect(args.db)
    db.init_schema(conn)          # creates the binder_notes table in a ledger made before this tool existed
    db.emit(cmd_note(conn, args) if args.cmd == "note" else cmd_build(conn, args))


if __name__ == "__main__":
    main()
