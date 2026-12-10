#!/usr/bin/env python3
"""The facts of one calendar year, gathered for a tax adviser or for filling in a return yourself.

Usage: python tools/tax_year_pack.py --year 2026 [--xlsx] [--pdf] [--out-dir DIR] [--as-of YYYY-MM-DD] [--db PATH]

What it gathers, each figure with the date of its data:
  values     what you owned and owed at the start of 1 January (the end of 31 December of the year before)
             and at the end of 31 December, grouped as: bank and savings, cash at brokers and exchanges,
             investments per asset class, other assets per kind, debts per kind. Every line is listed too.
  income     dividends and interest received in the year, tax withheld, dividends per country
             (tools/income.py)
  realised   proceeds, cost and gain of sales in the year, first-in-first-out (tools/build_tax_lots.py)
  result     for the investment accounts: value at the start and at the end, money put in or taken out,
             and the gain in between, realised or not (tools/performance.py)
  costs      fees and taxes booked on investment accounts (tools/fees.py)
  notes      the transactions of the year you gave a purpose (gift, loan, inheritance, down payment, ...)
             with your note, and the total per purpose (tools/txn_note.py list)
  broker     with --lightyear-gains FILE: Lightyear's own capital gains statement for the year, sale by sale,
             next to the ledger's figures (tools/check_lightyear_gains.py)
For a year that is not finished the end date is today and the pack says it is partial.
What it is NOT: a tax calculation. It does not decide in which box an asset or a debt falls, applies no
rate, allowance or assumed return, and does not choose between the assumed-return and the actual-return
route. First-in-first-out is one bookkeeping method; your adviser may need another. Give this pack to a
tax adviser, or use it next to the tax office's own instructions.
--xlsx / --pdf also write the pack as a file in outputs/ (or --out-dir). Output: JSON.
"""
from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib.valuation import ZERO, q2  # noqa: E402

TOOLS = Path(__file__).resolve().parent
DISCLAIMER = ("This pack lists what the ledger holds. It is not a tax calculation: it does not decide which box "
              "an asset or debt belongs in and applies no rate, allowance or assumed return. Take it to a tax "
              "adviser.")


def run_tool(script: str, args: list[str], db_file: str, stdin: str | None = None) -> dict:
    try:
        res = subprocess.run([sys.executable, str(TOOLS / script), *args] + (["--db", db_file] if db_file else []),
                             capture_output=True, text=True, timeout=300, input=stdin,
                             stdin=None if stdin is not None else subprocess.DEVNULL)
        out = json.loads(res.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
        return {"ok": False, "error": f"{script} failed: {type(exc).__name__}"}
    return out if isinstance(out, dict) else {"ok": False, "error": f"{script} gave no result"}


def group_of(ln: dict) -> tuple[str, str]:
    """(group, row label) of one holding line."""
    if ln["is_liability"]:
        return "debts", ln["asset_class"]
    if ln["type"] == "position":
        return "investments", ln["asset_class"]
    if ln["type"] == "cash":
        return ("bank_and_savings", ln["account_kind"]) if ln["account_kind"] in core.LIQUID_KINDS \
            else ("cash_at_brokers_and_exchanges", ln["account_kind"])
    return "other_assets", ln["asset_class"]


def values_on(conn, day: str) -> dict:
    lines = valuation.holdings(conn, day)
    summary = valuation.summarize(lines, db.base_currency(conn), day)
    groups: dict[str, dict[str, Decimal]] = {}
    detail = []
    oldest: dict[tuple, str] = {}
    for ln in lines:
        g, row = group_of(ln)
        v = ln["value_base"]
        # the sign decides, as in net_worth.py: an overdrawn account is a debt, a card in credit an asset
        if v is not None and v < ZERO and g != "debts":
            g, row = "debts", f"{row} (overdrawn)"
        elif v is not None and v > ZERO and g == "debts":
            g, row = "other_assets", f"{row} (in credit)"
        if v is not None and ln["data_date"]:
            oldest[(g, row)] = min(oldest.get((g, row), ln["data_date"]), ln["data_date"])
        label = ln["label"] if ln["type"] != "cash" else f"{ln['institution']} / {ln['account']}"
        detail.append({"group": g, "kind": row, "holding": label,
                       "account": f"{ln['institution']} / {ln['account']}" if ln["type"] != "manual" else None,
                       "quantity": ln["quantity"], "currency": ln["currency"],
                       "value": abs(v) if v is not None else None,
                       "data_date": ln["data_date"], "price_date": ln.get("price_date"),
                       "out_of_date": bool(ln["stale"]), "missing": ln["missing"]})
        if v is not None:
            groups.setdefault(g, {})
            groups[g][row] = groups[g].get(row, ZERO) + abs(v)
    return {"date": day, "has_data": bool(lines),
            "oldest_data": {f"{g}|{k}": d for (g, k), d in oldest.items()},
            "groups": {g: {"total": q2(sum(rows.values(), ZERO)),
                           "by_kind": {k: q2(x) for k, x in sorted(rows.items(), key=lambda kv: (-kv[1], kv[0]))}}
                       for g, rows in sorted(groups.items())},
            "assets": summary["assets"], "liabilities": summary["liabilities"], "net_worth": summary["net_worth"],
            "lines": sorted(detail, key=lambda d: (d["group"], d["kind"], d["holding"])),
            "unvalued": summary["unvalued"], "out_of_date": summary["stale"], "complete": summary["complete"]}


def xlsx_spec(pack: dict) -> dict:
    y, ccy = pack["year"], pack["base_currency"]
    money = {"header": f"Value ({ccy})", "type": "money", "currency": ccy}
    sheets = []
    rows = []
    for key in ("start", "end"):
        v = pack["values"][key]
        for g, body in v["groups"].items():
            for kind, amount in body["by_kind"].items():
                rows.append([v["date"], g.replace("_", " "), kind.replace("_", " "), amount])
    sheets.append({"name": "Values", "title": f"What you owned and owed, {y}", "notes": [DISCLAIMER],
                   "columns": [{"header": "Date", "type": "date"}, {"header": "Group"}, {"header": "Kind"}, money],
                   "rows": rows})
    for key in ("start", "end"):
        v = pack["values"][key]
        sheets.append({"name": f"Lines {v['date']}", "title": f"Every holding on {v['date']}",
                       "columns": [{"header": "Group"}, {"header": "Kind"}, {"header": "Holding"}, {"header": "Account"},
                                   {"header": "Quantity", "type": "number"}, {"header": "Currency"}, money,
                                   {"header": "Data date", "type": "date"}, {"header": "Out of date"},
                                   {"header": "Missing"}],
                       "rows": [[ln["group"].replace("_", " "), ln["kind"], ln["holding"], ln["account"],
                                 ln["quantity"], ln["currency"], ln["value"], ln["data_date"],
                                 "yes" if ln["out_of_date"] else "no", ", ".join(ln["missing"]) or None]
                                for ln in v["lines"]]})
    inc = pack["income"]
    if inc.get("ok"):
        t = inc["totals"]
        sheets.append({"name": "Income", "title": f"Dividends and interest received in {y}",
                       "columns": [{"header": "Item"}, {"header": f"Amount ({ccy})", "type": "money", "currency": ccy}],
                       "rows": [["Dividends", t["dividends"]], ["Interest", t["interest"]],
                                ["Tax withheld on investment accounts", t["tax_withheld"]]]
                       + [[f"Dividends from {c['country']}", c["dividends"]] for c in inc["by_country"]]})
    rea = pack["realised"]
    if rea.get("ok"):
        sheets.append({"name": "Realised", "title": f"Sales in {y} (first in, first out)",
                       "notes": ["Amounts are in each account's own currency."],
                       "columns": [{"header": "Date", "type": "date"}, {"header": "Holding"},
                                   {"header": "Quantity", "type": "number"}, {"header": "Proceeds", "type": "number"},
                                   {"header": "Cost", "type": "number"}, {"header": "Gain", "type": "number"}],
                       "rows": [[s["date"], s.get("symbol") or s.get("instrument"), s["quantity"], s["proceeds"],
                                 s["cost"], s["gain"]] for s in rea["realised"]]})
    tn = pack["notes"]
    if tn.get("ok") and tn["count"]:
        sheets.append({"name": "Notes", "title": f"Transactions you gave a purpose, {y}",
                       "notes": ["Purposes and notes are your own words. Amounts are in each account's currency."],
                       "columns": [{"header": "Date", "type": "date"}, {"header": "Purpose"}, {"header": "Note"},
                                   {"header": "Amount", "type": "number"}, {"header": "Currency"},
                                   {"header": "Account"}, {"header": "Counterparty"}],
                       "rows": [[n["date"], n["purpose"].replace("_", " "), n["note"], n["amount"], n["currency"],
                                 n["account"], n["counterparty"]] for n in tn["notes"]]})
    bg = pack.get("broker_gains")
    if bg and bg.get("ok"):
        sheets.append({"name": "Lightyear gains", "title": f"Lightyear's capital gains statement, sales in {y}",
                       "notes": [f"Lightyear's figures ({bg.get('method_in_file') or 'method not named'}), in EUR, "
                                 "next to the ledger's. Lightyear's proceeds are before the sale fee."],
                       "columns": [{"header": "Date", "type": "date"}, {"header": "Holding"},
                                   {"header": "Quantity", "type": "number"},
                                   {"header": "Proceeds (Lightyear)", "type": "money", "currency": "EUR"},
                                   {"header": "Cost (Lightyear)", "type": "money", "currency": "EUR"},
                                   {"header": "Gain (Lightyear)", "type": "money", "currency": "EUR"},
                                   {"header": "Fee (Lightyear)", "type": "money", "currency": "EUR"},
                                   {"header": "Average cost (ledger)", "type": "money", "currency": "EUR"},
                                   {"header": "FIFO gain (ledger)", "type": "money", "currency": "EUR"},
                                   {"header": "Cost check"}],
                       "rows": [[s["date"], s["ticker"], s["quantity"], s["proceeds"]["lightyear"],
                                 s["cost"]["lightyear"] if s["cost"] else None, s["lightyear_gain"],
                                 s["lightyear_fee"], s["ledger_average_cost"], s["ledger_fifo_gain"],
                                 s["cost"]["check"] if s["cost"] else None] for s in bg["sales"]]})
    return {"title": f"Tax year pack {y}", "filename": f"tax-year-pack-{y}.xlsx", "sheets": sheets,
            "sources": [{"item": "Values", "as_of": pack["values"]["end"]["date"], "origin": "valuation.holdings"},
                        {"item": "Income", "as_of": pack["period"]["to"], "origin": "tools/income.py"},
                        {"item": "Realised", "as_of": pack["period"]["to"], "origin": "tools/build_tax_lots.py (FIFO)"}]}


def pdf_spec(pack: dict) -> dict:
    y, ccy = pack["year"], pack["base_currency"]
    sections = [{"heading": "What this is", "paragraphs": [DISCLAIMER] + (
        [f"The year is not finished: figures run to {pack['period']['to']}."] if pack["partial"] else [])}]
    for key, title in (("start", "At the start of 1 January"), ("end", "At the end of the period")):
        v = pack["values"][key]
        rows = [[g.replace("_", " "), kind.replace("_", " "), amount, v["oldest_data"].get(f"{g}|{kind}", "")]
                for g, body in v["groups"].items() for kind, amount in body["by_kind"].items()]
        remarks = []
        if not v["has_data"]:
            remarks.append("The ledger holds nothing on this date: it starts later. These are not zeros you owned.")
        if not v["complete"]:
            remarks.append("Not everything could be valued on this date: "
                           + "; ".join(u["label"] for u in v["unvalued"]) + ".")
        if v["out_of_date"]:
            remarks.append("Out of date on this date (the figure is from the data date shown): "
                           + "; ".join(f"{x['label']} ({x['data_date']})" for x in v["out_of_date"]) + ".")
        sections.append({"heading": f"{title} ({v['date']})", "tables": [{
            "columns": [{"header": "Group"}, {"header": "Kind"}, {"header": f"Value ({ccy})", "type": "money"},
                        {"header": "Oldest data used"}],
            "rows": rows}], "paragraphs": remarks})
    inc = pack["income"]
    if inc.get("ok"):
        t = inc["totals"]
        sections.append({"heading": f"Income received in {y}", "key_figures": [
            {"label": "Dividends", "value": f"{ccy} {t['dividends']}"},
            {"label": "Interest", "value": f"{ccy} {t['interest']}"},
            {"label": "Tax withheld", "value": f"{ccy} {t['tax_withheld']}"}]})
    rea = pack["realised"]
    if rea.get("ok") and rea["realised_totals"]:
        sections.append({"heading": f"Sales in {y} (first in, first out)", "tables": [{
            "columns": [{"header": "Currency"}, {"header": "Sales", "type": "number"},
                        {"header": "Proceeds", "type": "money"}, {"header": "Cost", "type": "money"},
                        {"header": "Gain", "type": "money"}],
            "rows": [[r["currency"], r["sales"], r["proceeds"], r["cost"], r["gain"]] for r in rea["realised_totals"]]}]})
    tn = pack["notes"]
    if tn.get("ok") and tn["count"]:
        sections.append({"heading": f"Transactions you gave a purpose, {y}", "tables": [{
            "columns": [{"header": "Date"}, {"header": "Purpose"}, {"header": "Note"},
                        {"header": f"Amount ({ccy})", "type": "money"}],
            "rows": [[n["date"], n["purpose"].replace("_", " "), n["note"] or "",
                      n["amount_base"] if n["amount_base"] is not None else f"{n['amount']} {n['currency']}"]
                     for n in tn["notes"]]}],
            "paragraphs": ["The purpose and the note are the owner's own words, recorded with tools/txn_note.py."]
            + (["An amount shown with its own currency could not be converted: no exchange rate for its date."]
               if any(n["amount_base"] is None for n in tn["notes"]) else [])})
    bg = pack.get("broker_gains")
    if bg and bg.get("ok"):
        t = bg["statement_totals_by_year"].get(y)
        c = bg["checks"]
        sections.append({"heading": f"Lightyear's own capital gains statement, {y}", "key_figures": [
            {"label": "Sales", "value": str(t["sales"] if t else 0)},
            {"label": "Proceeds", "value": f"EUR {t['proceeds']}" if t else "-"},
            {"label": "Cost basis", "value": f"EUR {t['cost']}" if t else "-"},
            {"label": "Capital gain", "value": f"EUR {t['gain']}" if t else "-"}],
            "paragraphs": [
                f"Method in the file: {bg.get('method_in_file') or 'not named'}. These are Lightyear's figures.",
                f"Checked against the ledger: {bg['matched']} sale(s) found; cost basis equal {c['cost']['equal']}, "
                f"close {c['cost']['close']}, differs {c['cost']['differs']}, unknown {c['cost']['unknown']}."]
            + [f"Open point: {p}" for p in bg["problems"]]})
    return {"title": f"Tax year pack {y}", "subtitle": "Facts from the ledger for a tax adviser",
            "as_of": pack["period"]["to"], "filename": f"tax-year-pack-{y}.pdf", "sections": sections,
            "footnotes": [DISCLAIMER]}


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--year", type=int, required=True)
    p.add_argument("--xlsx", action="store_true", help="also write an Excel workbook")
    p.add_argument("--pdf", action="store_true", help="also write a PDF")
    p.add_argument("--out-dir", help="folder for the files (default: outputs/)")
    p.add_argument("--as-of", help="treat this date as today (default: today)")
    p.add_argument("--lightyear-gains", metavar="FILE",
                   help="Lightyear's capital gains statement CSV, added to the pack with its check against the ledger")
    args = p.parse_args()
    today = core.parse_date(args.as_of, "--as-of") if args.as_of else db.today()
    if not 1990 <= args.year <= int(today[:4]):
        db.fail(f"--year must be between 1990 and {today[:4]}")
    conn = db.connect(args.db)
    db_file = str(db.db_path(args.db))
    start, year_end = f"{args.year - 1}-12-31", f"{args.year}-12-31"
    end = min(year_end, today)
    y = str(args.year)
    pack = {
        "year": args.year, "base_currency": db.base_currency(conn),
        "period": {"from": f"{y}-01-01", "to": end}, "partial": end < year_end,
        "values": {"start": values_on(conn, start), "end": values_on(conn, end)},
        "income": run_tool("income.py", ["--year", y, "--as-of", end], db_file),
        "realised": run_tool("build_tax_lots.py", ["--year", y, "--as-of", end, "--dry-run"], db_file),
        "result": run_tool("performance.py", ["--from", start, "--to", end], db_file),
        "costs": run_tool("fees.py", ["--as-of", end], db_file),
        "notes": run_tool("txn_note.py", ["list", "--from", f"{y}-01-01", "--to", end], db_file),
    }
    for key, keep in (("income", ("ok", "error", "totals", "by_year", "by_country", "by_holding", "complete", "notes")),
                      ("notes", ("ok", "error", "count", "notes", "by_purpose", "unconverted", "orphaned",
                                "now_a_transfer", "complete")),
                      ("realised", ("ok", "error", "method", "realised", "realised_totals", "problems", "complete")),
                      ("result", ("ok", "error", "from", "to", "start_value", "end_value", "net_external_flows",
                                  "gain", "complete", "warnings")),
                      ("costs", ("ok", "error", "by_year", "complete"))):
        pack[key] = {k: pack[key][k] for k in keep if k in pack[key]}
    if pack["costs"].get("ok"):
        pack["costs"]["by_year"] = [r for r in pack["costs"]["by_year"] if str(r["year"]) == y]
    if not pack["values"]["start"]["has_data"] and not pack["values"]["end"]["has_data"]:
        db.fail(f"the ledger holds nothing on or before {end}: there is no pack to make for {args.year}")
    problems = [f"{k}: {pack[k].get('error')}" for k in ("income", "realised", "result", "costs", "notes")
                if not pack[k].get("ok")]
    if not pack["values"]["start"]["has_data"]:
        problems.append(f"the ledger holds nothing on {start}: the start values are unknown, not zero")
    if pack["notes"].get("unconverted"):
        problems.append(f"{len(pack['notes']['unconverted'])} noted transaction(s) could not be converted to "
                        f"{pack['base_currency']}: see notes.unconverted")
    if pack["notes"].get("orphaned"):
        problems.append(f"{len(pack['notes']['orphaned'])} note(s) point to a transaction that no longer exists: "
                        "see notes.orphaned")
    if pack["notes"].get("now_a_transfer"):
        problems.append(f"{len(pack['notes']['now_a_transfer'])} noted transaction(s) were later linked as a move "
                        "between your own accounts, so their purpose may be wrong: see notes.now_a_transfer")
    for key in ("start", "end"):
        if pack["values"][key]["out_of_date"]:
            problems.append(f"{len(pack['values'][key]['out_of_date'])} holding(s) are out of date on "
                            f"{pack['values'][key]['date']}: see values.{key}.out_of_date")
    if args.lightyear_gains:
        bg = run_tool("check_lightyear_gains.py", ["--file", args.lightyear_gains, "--year", y], db_file)
        keep = ("ok", "error", "file", "method_in_file", "period", "matched", "not_in_ledger", "not_in_file",
                "checks", "sales", "statement_totals_by_year", "matched_totals", "complete", "problems", "notes")
        pack["broker_gains"] = {k: bg[k] for k in keep if k in bg}
        if not bg.get("ok"):
            problems.append(f"broker_gains: {bg.get('error')}")
        elif not bg.get("complete"):
            problems.append("broker_gains: Lightyear's statement and the ledger do not fully agree: see "
                            "broker_gains.problems")
    pack["complete"] = (not problems and pack["values"]["start"]["complete"] and pack["values"]["end"]["complete"]
                        and all(pack[k].get("complete", True) for k in ("income", "realised", "result", "notes")))
    pack["problems"] = problems
    pack["not_a_tax_calculation"] = DISCLAIMER
    files = {}
    out_args = lambda name: (["--out", str(Path(args.out_dir) / name)] if args.out_dir else [])  # noqa: E731
    if args.xlsx:
        spec = xlsx_spec(pack)
        r = run_tool("build_xlsx.py", ["--spec", "-", *out_args(spec["filename"])], "",
                     stdin=json.dumps(spec, cls=db._Encoder))
        files["xlsx"] = r.get("path") if r.get("ok") else {"error": r.get("error")}
    if args.pdf:
        spec = pdf_spec(pack)
        r = run_tool("build_pdf.py", ["--spec", "-", "--generated-on", today, *out_args(spec["filename"])], "",
                     stdin=json.dumps(spec, cls=db._Encoder))
        files["pdf"] = r.get("path") if r.get("ok") else {"error": r.get("error")}
    pack["files"] = files
    db.emit(pack)


if __name__ == "__main__":
    main()
