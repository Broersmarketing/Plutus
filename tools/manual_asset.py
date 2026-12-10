#!/usr/bin/env python3
"""Manual assets and liabilities: things no bank or broker reports (home, car, private stake, pension, mortgage, loan).

Usage:
  python tools/manual_asset.py add --name Home --kind property [--currency EUR]
         [--value 420000 --as-of YYYY-MM-DD --method user_estimate --note "where the value came from"]
         [--acquired-date YYYY-MM-DD] [--acquired-cost 350000] [--notes "free text"]
         [--interest-rate 0.0385] [--monthly-payment 1050] [--end-date YYYY-MM-DD] [--linked-to Home]
  python tools/manual_asset.py revalue --asset Home --value 430000 --method official_valuation
         --note "municipal valuation letter 2026" [--as-of YYYY-MM-DD] [--replace]
  python tools/manual_asset.py update --asset "Home mortgage" [--interest-rate ..] [--monthly-payment ..]
         [--end-date ..] [--linked-to ..] [--acquired-date ..] [--acquired-cost ..] [--notes ..] [--rename ..]
  python tools/manual_asset.py list [--as-of YYYY-MM-DD] [--include-closed]
  python tools/manual_asset.py history --asset Home
  python tools/manual_asset.py close --asset Car --date YYYY-MM-DD [--note "sold"]

Kinds: property, vehicle, private_investment, collectible, pension, cash, other (assets) and mortgage, loan
(liabilities). A liability's value is the amount still owed, entered as a positive number. Every valuation
needs a method (user_estimate, official_valuation, appraisal, statement, purchase_price, index_adjusted,
market_listing, other) and a note saying where the number came from. A valuation for a date that already
has a different value is refused unless --replace. `close` keeps the history and removes the item from
net worth from that date on. In `list`, valued_on/method are the value in use (possibly an index_adjusted
estimate from tools/house_index.py); real_valuation_date and age_days refer to the latest valuation that is not
an index estimate, so an estimate never makes an old valuation look fresh (age_days is null when there is none).
Output: JSON; values in the reporting currency come from the shared valuation code.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "manual_asset.py"
ASSET_KINDS = ("property", "vehicle", "private_investment", "collectible", "pension", "cash", "other")
LIABILITY_KINDS = ("mortgage", "loan")
METHODS = ("user_estimate", "official_valuation", "appraisal", "statement", "purchase_price",
           "index_adjusted", "market_listing", "other")
STALE_DAYS = 365  # same threshold as valuation.holdings


def resolve_asset(conn, key: str):
    key = key.strip()
    row = conn.execute("SELECT * FROM manual_assets WHERE lower(name) = lower(?)", (key,)).fetchone()
    if row is None and key.isdigit():
        row = conn.execute("SELECT * FROM manual_assets WHERE id = ?", (int(key),)).fetchone()
    if row is None:
        names = [r["name"] for r in conn.execute("SELECT name FROM manual_assets ORDER BY name")]
        db.fail(f"no manual asset called {key!r}", known=names)
    return row


def money(text: str, label: str) -> Decimal:
    v = ru.cli_decimal(text, label)
    if v < 0:
        db.fail(f"{label} cannot be negative (a liability is entered as the positive amount owed)")
    return v


def asset_dict(conn, row) -> dict:
    linked = None
    if row["linked_asset_id"]:
        linked = conn.execute("SELECT name FROM manual_assets WHERE id = ?", (row["linked_asset_id"],)).fetchone()
    return {"id": row["id"], "name": row["name"], "kind": row["kind"], "currency": row["currency"],
            "is_liability": bool(row["is_liability"]), "acquired_date": row["acquired_date"],
            "acquired_cost": row["acquired_cost"], "interest_rate": row["interest_rate"],
            "monthly_payment": row["monthly_payment"], "end_date": row["end_date"],
            "linked_to": linked["name"] if linked else None, "notes": row["notes"],
            "closed_at": row["closed_at"]}


def write_valuation(conn, asset, as_of: str, value: Decimal, method: str, note: str, replace: bool) -> dict:
    """Insert or replace one dated valuation. Returns what happened and the change against the previous one."""
    if not note or not note.strip():
        db.fail("--note is required: say where the value came from (letter, statement, listing, own estimate)")
    note = note.strip()
    same_day = conn.execute("SELECT * FROM valuations WHERE manual_asset_id = ? AND as_of = ?",
                            (asset["id"], as_of)).fetchone()
    prev = conn.execute("SELECT * FROM valuations WHERE manual_asset_id = ? AND as_of < ? "
                        "ORDER BY as_of DESC LIMIT 1", (asset["id"], as_of)).fetchone()
    source_id = None
    if same_day is not None:
        identical = (Decimal(same_day["value"]) == value and same_day["method"] == method
                     and (same_day["source_note"] or "") == note)
        if identical:
            status, source_id = "unchanged", same_day["source_id"]
        elif not replace:
            db.fail(f"{asset['name']} already has a valuation on {as_of} ({same_day['value']} "
                    f"{asset['currency']}, {same_day['method']}); pass --replace to overwrite it")
        else:
            source_id = db.start_source(conn, "manual", TOOL, f"revalue {asset['name']} {as_of}",
                                        note=f"replaced {same_day['value']} ({same_day['method']})")
            conn.execute("UPDATE valuations SET value = ?, method = ?, source_note = ?, source_id = ? WHERE id = ?",
                         (ru.dec_str(value), method, note, source_id, same_day["id"]))
            db.finish_source(conn, source_id, 1)
            status = "replaced"
    else:
        source_id = db.start_source(conn, "manual", TOOL, f"revalue {asset['name']} {as_of}", note=note)
        conn.execute("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_note, source_id) "
                     "VALUES (?,?,?,?,?,?)", (asset["id"], as_of, ru.dec_str(value), method, note, source_id))
        db.finish_source(conn, source_id, 1)
        status = "added"
    out = {"status": status, "as_of": as_of, "value": valuation.q2(value), "currency": asset["currency"],
           "method": method, "note": note, "source_id": source_id,
           "previous": None, "change": None, "change_pct": None}
    if prev is not None:
        pv = Decimal(prev["value"])
        out["previous"] = {"as_of": prev["as_of"], "value": valuation.q2(pv), "method": prev["method"]}
        out["change"] = valuation.q2(value - pv)
        if pv != 0:
            out["change_pct"] = str(((value - pv) / pv * 100).quantize(Decimal("0.01")))
    return out


def cmd_add(conn, args) -> dict:
    name = args.name.strip()
    if not name:
        db.fail("--name cannot be empty")
    existing = conn.execute("SELECT * FROM manual_assets WHERE lower(name) = lower(?)", (name,)).fetchone()
    if existing is not None:
        return {"action": "add", "created": False, "asset": asset_dict(conn, existing),
                "note": "an item with this name already exists; nothing changed "
                        "(use revalue for a new value, update to change details)"}
    currency = ru.parse_currency(args.currency) if args.currency else db.base_currency(conn)
    liability = args.kind in LIABILITY_KINDS
    warnings = []
    if not liability and (args.interest_rate or args.monthly_payment or args.end_date):
        db.fail("--interest-rate, --monthly-payment and --end-date apply to a mortgage or loan only")
    linked_id = resolve_asset(conn, args.linked_to)["id"] if args.linked_to else None
    if args.value is None and (args.method or args.note or args.as_of):
        db.fail("--as-of, --method and --note describe a valuation: pass --value too")
    if args.value is not None and not (args.method and args.note):
        db.fail("a first value needs --method and --note (where the number came from)")
    fields = {
        "name": name, "kind": args.kind, "currency": currency, "is_liability": int(liability),
        "acquired_date": ru.parse_date(args.acquired_date, "--acquired-date") if args.acquired_date else None,
        "acquired_cost": ru.dec_str(money(args.acquired_cost, "--acquired-cost")) if args.acquired_cost else None,
        "interest_rate": _rate(args.interest_rate) if args.interest_rate else None,
        "monthly_payment": ru.dec_str(money(args.monthly_payment, "--monthly-payment")) if args.monthly_payment else None,
        "end_date": ru.parse_date(args.end_date, "--end-date") if args.end_date else None,
        "linked_asset_id": linked_id, "notes": args.notes, "created_at": db.now_utc(),
    }
    as_of = value = None
    if args.value is not None:  # validate before anything is written
        value = money(args.value, "--value")
        as_of = ru.parse_date(args.as_of, "--as-of") if args.as_of else db.today()
    cur = conn.execute(f"INSERT INTO manual_assets({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                       list(fields.values()))
    asset = conn.execute("SELECT * FROM manual_assets WHERE id = ?", (cur.lastrowid,)).fetchone()
    val = None
    if value is not None:
        val = write_valuation(conn, asset, as_of, value, args.method, args.note, replace=False)
        if as_of > db.today():
            warnings.append("--as-of is in the future: the item stays unvalued until that date")
    else:
        ru.audit(conn, TOOL, f"add {name} (no value yet)")
        warnings.append("no value given: net worth is incomplete until you run revalue for this item")
    conn.commit()
    return {"action": "add", "created": True, "asset": asset_dict(conn, asset), "valuation": val,
            "warnings": warnings}


def _rate(text: str) -> str:
    r = ru.cli_decimal(text, "--interest-rate")
    if r < 0 or r >= 1:
        db.fail("--interest-rate is a fraction per year: 0.0385 means 3.85%")
    return ru.dec_str(r)


def cmd_revalue(conn, args) -> dict:
    asset = resolve_asset(conn, args.asset)
    as_of = ru.parse_date(args.as_of, "--as-of") if args.as_of else db.today()
    warnings = []
    if asset["closed_at"] and as_of >= asset["closed_at"]:
        db.fail(f"{asset['name']} was closed on {asset['closed_at']}; a later valuation would not count")
    if as_of > db.today():
        warnings.append("--as-of is in the future: this value is ignored until that date")
    val = write_valuation(conn, asset, as_of, money(args.value, "--value"), args.method, args.note, args.replace)
    conn.commit()
    newer = conn.execute("SELECT COUNT(*) AS n FROM valuations WHERE manual_asset_id = ? AND as_of > ?",
                         (asset["id"], as_of)).fetchone()["n"]
    if newer:
        warnings.append(f"{newer} later valuation(s) exist; the latest one is still the current value")
    return {"action": "revalue", "asset": asset["name"], "asset_id": asset["id"],
            "is_liability": bool(asset["is_liability"]), **val, "warnings": warnings}


def cmd_update(conn, args) -> dict:
    asset = resolve_asset(conn, args.asset)
    new: dict = {}
    if args.rename:
        new["name"] = args.rename.strip()
    if args.acquired_date is not None:
        new["acquired_date"] = ru.parse_date(args.acquired_date, "--acquired-date") if args.acquired_date else None
    if args.acquired_cost is not None:
        new["acquired_cost"] = ru.dec_str(money(args.acquired_cost, "--acquired-cost")) if args.acquired_cost else None
    if args.interest_rate is not None:
        new["interest_rate"] = _rate(args.interest_rate) if args.interest_rate else None
    if args.monthly_payment is not None:
        new["monthly_payment"] = ru.dec_str(money(args.monthly_payment, "--monthly-payment")) if args.monthly_payment else None
    if args.end_date is not None:
        new["end_date"] = ru.parse_date(args.end_date, "--end-date") if args.end_date else None
    if args.linked_to is not None:
        new["linked_asset_id"] = resolve_asset(conn, args.linked_to)["id"] if args.linked_to else None
        if new["linked_asset_id"] == asset["id"]:
            db.fail("an item cannot be linked to itself")
    if args.notes is not None:
        new["notes"] = args.notes or None
    if not asset["is_liability"] and any(new.get(k) for k in ("interest_rate", "monthly_payment", "end_date")):
        db.fail("--interest-rate, --monthly-payment and --end-date apply to a mortgage or loan only")
    changed = {k: {"from": asset[k], "to": v} for k, v in new.items() if asset[k] != v}
    if not new:
        db.fail("nothing to update: pass at least one field")
    if changed:
        if "name" in changed and conn.execute("SELECT 1 FROM manual_assets WHERE lower(name) = lower(?) AND id != ?",
                                              (new["name"], asset["id"])).fetchone():
            db.fail(f"another item is already called {new['name']!r}")
        conn.execute(f"UPDATE manual_assets SET {', '.join(k + ' = ?' for k in changed)} WHERE id = ?",
                     [new[k] for k in changed] + [asset["id"]])
        ru.audit(conn, TOOL, f"update {asset['name']}: {', '.join(sorted(changed))}")
        conn.commit()
    asset = conn.execute("SELECT * FROM manual_assets WHERE id = ?", (asset["id"],)).fetchone()
    return {"action": "update", "updated": bool(changed), "changed": changed, "asset": asset_dict(conn, asset)}


def cmd_list(conn, args) -> dict:
    as_of = ru.parse_date(args.as_of, "--as-of")
    base = db.base_currency(conn)
    valued = {ln["manual_asset_id"]: ln for ln in valuation.holdings(conn, as_of) if ln["type"] == "manual"}
    items = []
    assets = liabilities = Decimal("0")
    unvalued = []
    for row in conn.execute("SELECT * FROM manual_assets ORDER BY is_liability, name").fetchall():
        ln = valued.get(row["id"])
        if ln is None and not args.include_closed:
            continue
        d = asset_dict(conn, row)
        d.update({"status": "open" if ln else "closed", "value": None, "value_base": None, "valued_on": None,
                  "method": None, "note": None, "real_valuation_date": None, "age_days": None, "stale": False,
                  "missing": []})
        if ln:
            d.update({"value": abs(ln["value_local"]) if ln["value_local"] is not None else None,
                      "value_base": ln["value_base"], "valued_on": ln["data_date"],
                      "method": ln["valuation_method"], "real_valuation_date": ln.get("real_valuation_date"),
                      "stale": ln["stale"], "missing": ln["missing"]})
            if d["real_valuation_date"]:   # age of the latest REAL valuation: an index estimate does not count
                d["age_days"] = ru.days_between(d["real_valuation_date"], as_of)
            if ln["data_date"]:
                d["note"] = conn.execute("SELECT source_note FROM valuations WHERE manual_asset_id = ? AND as_of = ?",
                                         (row["id"], ln["data_date"])).fetchone()["source_note"]
            if ln["value_base"] is None:
                unvalued.append({"name": row["name"], "missing": ln["missing"]})
            elif ln["value_base"] < 0:
                liabilities += -ln["value_base"]
            else:
                assets += ln["value_base"]
        items.append(d)
    return {"action": "list", "as_of": as_of, "base_currency": base, "count": len(items), "items": items,
            "total_assets": valuation.q2(assets), "total_liabilities": valuation.q2(liabilities),
            "net": valuation.q2(assets - liabilities), "unvalued": unvalued,
            "stale": [i["name"] for i in items if i["stale"]], "stale_after_days": STALE_DAYS}


def cmd_history(conn, args) -> dict:
    asset = resolve_asset(conn, args.asset)
    rows = conn.execute("SELECT * FROM valuations WHERE manual_asset_id = ? ORDER BY as_of", (asset["id"],)).fetchall()
    hist, prev = [], None
    for r in rows:
        v = Decimal(r["value"])
        hist.append({"as_of": r["as_of"], "value": valuation.q2(v), "method": r["method"],
                     "note": r["source_note"], "source_id": r["source_id"],
                     "change": valuation.q2(v - prev) if prev is not None else None,
                     "change_pct": str(((v - prev) / prev * 100).quantize(Decimal("0.01")))
                     if prev not in (None, Decimal("0")) else None})
        prev = v
    out = {"action": "history", "asset": asset_dict(conn, asset), "currency": asset["currency"],
           "count": len(hist), "valuations": hist, "since_acquisition": None}
    if hist and asset["acquired_cost"] and not asset["is_liability"]:
        cost = Decimal(asset["acquired_cost"])
        out["since_acquisition"] = {"acquired_date": asset["acquired_date"], "acquired_cost": valuation.q2(cost),
                                    "latest_value": hist[-1]["value"], "latest_as_of": hist[-1]["as_of"],
                                    "change": valuation.q2(hist[-1]["value"] - cost)}
    return out


def cmd_close(conn, args) -> dict:
    asset = resolve_asset(conn, args.asset)
    day = ru.parse_date(args.date, "--date") if args.date else db.today()
    if asset["closed_at"] == day:
        return {"action": "close", "changed": False, "asset": asset_dict(conn, asset)}
    if asset["closed_at"]:
        db.fail(f"{asset['name']} is already closed on {asset['closed_at']}")
    notes = asset["notes"]
    if args.note:
        notes = f"{notes}\n" if notes else ""
        notes += f"Closed {day}: {args.note.strip()}"
    conn.execute("UPDATE manual_assets SET closed_at = ?, notes = ? WHERE id = ?", (day, notes, asset["id"]))
    ru.audit(conn, TOOL, f"close {asset['name']} on {day}", note=args.note)
    conn.commit()
    asset = conn.execute("SELECT * FROM manual_assets WHERE id = ?", (asset["id"],)).fetchone()
    linked = [r["name"] for r in conn.execute(
        "SELECT name FROM manual_assets WHERE linked_asset_id = ? AND closed_at IS NULL", (asset["id"],))]
    return {"action": "close", "changed": True, "asset": asset_dict(conn, asset),
            "warnings": [f"still open and linked to this item: {', '.join(linked)}"] if linked else []}


def main() -> None:
    p = db.base_parser(__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("add", help="register an asset or liability (safe to repeat)")
    sp.add_argument("--name", required=True)
    sp.add_argument("--kind", required=True, choices=ASSET_KINDS + LIABILITY_KINDS)
    sp.add_argument("--currency", help="default: the reporting currency")
    sp.add_argument("--value", help="first valuation (amount owed for a liability)")
    sp.add_argument("--as-of", help="date of that value (default: today)")
    sp.add_argument("--method", choices=METHODS)
    sp.add_argument("--note", help="where the value came from")
    sp.add_argument("--notes", help="free text about the item itself")

    sp = sub.add_parser("revalue", help="record a new dated value")
    sp.add_argument("--asset", required=True, help="name or id")
    sp.add_argument("--value", required=True)
    sp.add_argument("--as-of", help="date of the value (default: today)")
    sp.add_argument("--method", required=True, choices=METHODS)
    sp.add_argument("--note", required=True, help="where the value came from")
    sp.add_argument("--replace", action="store_true", help="overwrite an existing valuation on that date")

    sp = sub.add_parser("update", help='change details; pass "" to clear a field')
    sp.add_argument("--asset", required=True, help="name or id")
    sp.add_argument("--rename")
    sp.add_argument("--notes")

    for name in ("add", "update"):
        s = sub.choices[name]
        s.add_argument("--acquired-date")
        s.add_argument("--acquired-cost")
        s.add_argument("--interest-rate", help="liabilities: yearly rate as a fraction (0.0385)")
        s.add_argument("--monthly-payment", help="liabilities")
        s.add_argument("--end-date", help="liabilities: end of term")
        s.add_argument("--linked-to", help="name of the related item, e.g. the property a mortgage is on")

    sp = sub.add_parser("list", help="all open items with their latest value")
    sp.add_argument("--as-of", default=db.today())
    sp.add_argument("--include-closed", action="store_true")
    sp = sub.add_parser("history", help="every valuation of one item")
    sp.add_argument("--asset", required=True)
    sp = sub.add_parser("close", help="sold, repaid or written off: stop counting it from a date")
    sp.add_argument("--asset", required=True)
    sp.add_argument("--date", help="default: today")
    sp.add_argument("--note")
    for s in sub.choices.values():
        ru.add_db_arg(s)

    args = p.parse_args()
    conn = db.connect(args.db)
    handler = {"add": cmd_add, "revalue": cmd_revalue, "update": cmd_update, "list": cmd_list,
               "history": cmd_history, "close": cmd_close}[args.command]
    db.emit(handler(conn, args))


if __name__ == "__main__":
    main()
