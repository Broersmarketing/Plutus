#!/usr/bin/env python3
"""Why you hold something, in your own words at the time, and what would make you look again.

Usage:
  python tools/holding_note.py add --holding WLD --why "cheap world index for the long term" [--watch "..."]
                               [--revisit YYYY-MM-DD] [--price-below X] [--price-above X] [--weight-above 0.15]
                               [--currency EUR] [--as-of YYYY-MM-DD] [--confirm]
  python tools/holding_note.py delete --id N [--confirm]
  python tools/holding_note.py list [--holding WLD] [--all]
  python tools/holding_note.py check [--as-of YYYY-MM-DD]
  (every subcommand also takes --db PATH)

Memory fades towards whatever happened afterwards. A note keeps what you thought before you knew the outcome, so
it is never overwritten: a new note on a holding is added next to the old ones, and the latest one counts.
add      shows the note, with the price on that day, and --confirm stores it. --why is required (at most 500
         characters) and --watch is what would change your mind (at most 200). A note holding something shaped like
         an account number is refused. A holding you do not own yet may have a note: an idea you are watching.
check    the latest note of each holding against the facts on the date: the revisit date has come, the price went
         below or above your level (in the instrument's own currency), the share of the portfolio went above your
         limit (counting what sits inside funds), or a holding you owned directly when you wrote the note is gone
         (per ISIN, so a move to another listing is not "gone"; what still sits inside a fund is said). Each trigger
         is a reason to reread your own note. It says nothing about buying or selling. A level that cannot be checked
         properly (no or an old price, or a position without a value, which distorts every share) is under not_checked
         and makes complete false. change_since_note is the price change since the note, without dividends or currency.
Output: JSON. Triggers hold no note text, so a Radar can say that a note is due without repeating it.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402
from tools.lib.valuation import ZERO, D  # noqa: E402
from tools.txn_note import ID_LIMIT, holds_account_number  # noqa: E402

WHY_MAX, WATCH_MAX = 500, 200
SHARE_Q = Decimal("0.0001")


def _has_table(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'holding_notes'").fetchone() is not None


def _price(conn, instrument, day: str) -> tuple[Decimal, str] | None:
    """Latest price on or before `day` in units of the instrument's currency."""
    r = conn.execute("SELECT close, date FROM prices WHERE instrument_id = ? AND date <= ? ORDER BY date DESC LIMIT 1",
                     (instrument["id"], day)).fetchone()
    return (D(r["close"]) * D(instrument["quote_factor"]), r["date"]) if r else None


def _positive(text: str | None, flag: str) -> str | None:
    if text is None:
        return None
    value = ru.cli_decimal(text, flag)
    if not value.is_finite() or value <= ZERO or value > Decimal("1e12"):
        db.fail(f"{flag} must be a number above zero, got {text!r}")
    return str(value)


def _clean(text: str | None, limit: int, flag: str) -> str | None:
    value = " ".join((text or "").split()) or None
    if value and len(value) > limit:
        db.fail(f"{flag} is {len(value)} characters; keep it to {limit}")
    if value and holds_account_number(value):
        db.fail(f"{flag} holds something shaped like an IBAN or account number; leave the number out")
    return value


def _listings(conn, instrument) -> set[int]:
    """Every listing of one security: the same ISIN may trade in several currencies."""
    if not instrument["isin"]:
        return {instrument["id"]}
    return {r["id"] for r in conn.execute("SELECT id FROM instruments WHERE upper(isin) = upper(?)", (instrument["isin"],))}


def _holds(conn, instrument, day: str) -> bool:
    ids = _listings(conn, instrument)
    return any(ln["type"] == "position" and ln["instrument_id"] in ids for ln in valuation.holdings(conn, day))


def cmd_add(conn, args) -> dict:
    inst = ru.resolve_instrument(conn, args.holding, args.currency)
    day = core.parse_date(args.as_of, "--as-of")
    why = _clean(args.why, WHY_MAX, "--why")
    if not why:
        db.fail("--why must say why, in your own words")
    watch = _clean(args.watch, WATCH_MAX, "--watch")
    revisit = core.parse_date(args.revisit, "--revisit") if args.revisit else None
    below, above = _positive(args.price_below, "--price-below"), _positive(args.price_above, "--price-above")
    if below and above and D(below) >= D(above):
        db.fail("--price-below must be under --price-above")
    weight = _positive(args.weight_above, "--weight-above")
    if weight and D(weight) >= 1:
        db.fail("--weight-above must be a fraction under 1, such as 0.15")
    price = _price(conn, inst, day)
    note = {"holding": inst["symbol"] or inst["name"], "name": inst["name"], "written_on": day, "why": why,
            "watch_for": watch, "revisit_on": revisit, "price_below": below, "price_above": above,
            "weight_above": weight, "price_then": str(price[0]) if price else None,
            "price_then_date": price[1] if price else None, "currency": inst["currency"],
            "held_then": _holds(conn, inst, day)}
    out = {"note": note, "stored": False}
    same = conn.execute("SELECT id FROM holding_notes WHERE instrument_id = ? AND written_on = ? AND why = ? "
                        "AND watch_for IS ? AND revisit_on IS ? AND price_below IS ? AND price_above IS ? "
                        "AND weight_above IS ?", (inst["id"], day, why, watch, revisit, below, above, weight)
                        ).fetchone() if _has_table(conn) else None
    if same:
        out["notes"] = ["This note is already stored; nothing changed."]
        out["id"] = same["id"]
    elif not args.confirm:
        out["notes"] = ["Preview only: nothing was written. Add --confirm after the owner's yes."]
    else:
        db.init_schema(conn)          # creates holding_notes in a ledger made before this tool existed
        cur = conn.execute(
            "INSERT INTO holding_notes(instrument_id, written_on, why, watch_for, revisit_on, price_below, price_above, "
            "weight_above, price_then, price_then_date, held_then, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (inst["id"], day, why, watch, revisit, below, above, weight, note["price_then"], note["price_then_date"],
             int(note["held_then"]), db.now_utc()))
        conn.commit()
        out.update(stored=True, id=cur.lastrowid)
    return out


def cmd_delete(conn, args) -> dict:
    row = None
    if 0 < args.id < ID_LIMIT and _has_table(conn):
        row = conn.execute("SELECT n.id, n.written_on, n.why, i.symbol, i.name FROM holding_notes n "
                           "JOIN instruments i ON i.id = n.instrument_id WHERE n.id = ?", (args.id,)).fetchone()
    if row is None:
        db.fail(f"no holding note with id {args.id}")
    out = {"before": dict(row), "deleted": False}
    if not args.confirm:
        out["notes"] = ["Preview only: nothing was removed. Add --confirm after the owner's yes."]
        return out
    conn.execute("DELETE FROM holding_notes WHERE id = ?", (args.id,))
    conn.commit()
    out["deleted"] = True
    return out


def _rows(conn, upto: str | None = None) -> list:
    if not _has_table(conn):
        return []
    return conn.execute("SELECT n.*, i.symbol, i.name, i.isin, i.currency, i.quote_factor, i.asset_class "
                        "FROM holding_notes n "
                        "JOIN instruments i ON i.id = n.instrument_id " + ("WHERE n.written_on <= ? " if upto else "")
                        + "ORDER BY n.instrument_id, n.written_on, n.id", (upto,) if upto else ()).fetchall()


def _public(r) -> dict:
    return {"id": r["id"], "holding": r["symbol"] or r["name"], "name": r["name"], "isin": r["isin"],
            "written_on": r["written_on"], "why": r["why"], "watch_for": r["watch_for"], "revisit_on": r["revisit_on"],
            "price_below": r["price_below"], "price_above": r["price_above"], "weight_above": r["weight_above"],
            "price_then": r["price_then"], "price_then_date": r["price_then_date"], "currency": r["currency"],
            "held_then": bool(r["held_then"])}


def cmd_list(conn, args) -> dict:
    rows = _rows(conn)
    if args.holding:
        wanted = {r["id"] for r in ru.find_instruments(conn, args.holding, args.currency)}
        if not wanted:
            db.fail(f"no instrument matches {args.holding!r}")
        rows = [r for r in rows if r["instrument_id"] in wanted]
    if not args.all:
        rows = list({r["instrument_id"]: r for r in rows}.values())      # rows are in date order: the last one stays
    return {"notes": [_public(r) for r in rows], "count": len(rows), "only_latest_per_holding": not args.all}


def cmd_check(conn, args) -> dict:
    as_of = core.parse_date(args.as_of, "--as-of")
    latest = {r["instrument_id"]: r for r in _rows(conn, as_of)}
    lines = valuation.holdings(conn, as_of)
    exps, _ = pc.exposures(conn, lines, as_of, look_through=True)
    shares = {h["key"]: h["share_of_portfolio"] for h in pc.combined_holdings(exps)}
    portfolio = pc.total(exps, "portfolio")
    held_ids = {ln["instrument_id"] for ln in lines if ln["type"] == "position"}
    direct: dict[int, Decimal] = {}           # a fund looked through is its contents: its own share is its own value
    for ln in lines:
        if ln["type"] == "position" and ln["value_base"] is not None:
            direct[ln["instrument_id"]] = direct.get(ln["instrument_id"], ZERO) + ln["value_base"]
    no_value = sorted({ln["label"] for ln in lines if ln["type"] == "position" and ln["value_base"] is None})
    notes_out, triggers, not_checked = [], [], []
    for iid, r in latest.items():
        label = r["symbol"] or r["name"]

        def fire(kind: str, text: str, **more) -> None:
            triggers.append({"key": f"{r['id']}:{kind}", "note_id": r["id"], "holding": label, "kind": kind,
                             "written_on": r["written_on"], "text": f"{label}: {text}", **more})

        price = _price(conn, {"id": iid, "quote_factor": r["quote_factor"]}, as_of)
        now, day = price if price else (None, None)
        old_price = (day is not None
                     and (date.fromisoformat(as_of) - date.fromisoformat(day)).days > valuation.PRICE_STALE_DAYS)
        ids = _listings(conn, {"id": iid, "isin": r["isin"]})
        held = bool(ids & held_ids)
        worth = sum((direct.get(i, ZERO) for i in ids), ZERO)
        share = (pc.share(worth, portfolio) if r["asset_class"] in pc.FUND_CLASSES and worth
                 else shares.get((r["isin"] or r["name"]).upper()))
        change = None
        if now is not None and r["price_then"] and D(r["price_then"]) > ZERO:
            change = (now / D(r["price_then"]) - 1).quantize(SHARE_Q)
        if r["revisit_on"] and r["revisit_on"] <= as_of:
            fire("revisit_due", f"you wanted to look at your note again on {r['revisit_on']}")
        for flag, kind, crossed in (("price_below", "price_below", lambda p, x: p < x),
                                    ("price_above", "price_above", lambda p, x: p > x)):
            if r[flag]:
                if now is None:
                    not_checked.append({"note_id": r["id"], "holding": label, "what": flag, "reason": "no price"})
                else:
                    if old_price:
                        not_checked.append({"note_id": r["id"], "holding": label, "what": flag,
                                            "reason": f"the last price is from {day}"})
                    if crossed(now, D(r[flag])):
                        fire(kind, f"the price of {now} {r['currency']} on {day} is past your level of {r[flag]}",
                             price=now, price_date=day, level=r[flag])
        if r["weight_above"]:
            if no_value and held:
                not_checked.append({"note_id": r["id"], "holding": label, "what": "weight_above",
                                    "reason": f"{len(no_value)} position(s) have no value, which distorts every share"})
            elif share is None and held:
                not_checked.append({"note_id": r["id"], "holding": label, "what": "weight_above",
                                    "reason": "its share of the portfolio could not be worked out"})
            elif share is not None and share > D(r["weight_above"]):
                fire("weight_above", f"it is {share} of the portfolio, above your limit of {r['weight_above']}",
                     share_of_portfolio=share, level=r["weight_above"])
        if r["held_then"] and not held:
            fire("no_longer_held", f"you held it when you wrote your note on {r['written_on']}, and no longer do"
                                   + (" directly: it still sits inside a fund" if share else ""))
        notes_out.append({**_public(r), "price_now": now, "price_date": day, "price_is_old": old_price,
                          "change_since_note": change, "held_now": held, "share_of_portfolio": share})
    triggers.sort(key=lambda t: t["key"])
    return {"as_of": as_of, "notes": notes_out, "count": len(notes_out), "triggers": triggers,
            "trigger_count": len(triggers), "not_checked": not_checked, "positions_without_value": no_value,
            "complete": not not_checked,
            "definitions": {"change_since_note": "price on the date / price on the note's date - 1: the price only",
                            "share_of_portfolio": "fraction of all positions, counting what sits inside funds"},
            "about": "Each trigger is a reason to reread your own note. It does not say to buy or sell."}


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("add", help="write down why (preview without --confirm)")
    core.add_common(s)
    s.add_argument("--holding", required=True, help="symbol or ISIN")
    s.add_argument("--currency", help="the listing, when there are several")
    s.add_argument("--why", required=True)
    s.add_argument("--watch", help="what would change your mind")
    s.add_argument("--revisit", metavar="YYYY-MM-DD")
    s.add_argument("--price-below")
    s.add_argument("--price-above")
    s.add_argument("--weight-above", help="a fraction of the portfolio, such as 0.15")
    s.add_argument("--confirm", action="store_true", help="store it (without it: preview only)")
    s = sub.add_parser("delete", help="remove a note (preview without --confirm)")
    core.add_common(s, as_of=False)
    s.add_argument("--id", type=int, required=True)
    s.add_argument("--confirm", action="store_true", help="remove it (without it: preview only)")
    s = sub.add_parser("list", help="the notes, latest per holding")
    core.add_common(s, as_of=False)
    s.add_argument("--holding")
    s.add_argument("--currency")
    s.add_argument("--all", action="store_true", help="also the older notes")
    s = sub.add_parser("check", help="the latest notes against the facts on a date")
    core.add_common(s)
    args = p.parse_args()
    conn = db.connect(args.db)
    db.emit({"add": cmd_add, "delete": cmd_delete, "list": cmd_list, "check": cmd_check}[args.cmd](conn, args))


if __name__ == "__main__":
    main()
