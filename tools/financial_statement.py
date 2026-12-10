#!/usr/bin/env python3
"""A personal financial statement: what you own and owe on one date, for a lender or an adviser.

Usage: python tools/financial_statement.py [--as-of YYYY-MM-DD] [--name "A. Owner"] [--with-holdings] [--months 12]
                                           [--pdf] [--xlsx] [--out-dir DIR] [--db PATH]

One page of facts from the ledger: assets by group, debts with their rate and monthly payment, net worth, and
average monthly income and spending over complete months. Every line says what its value rests on: a statement
import, a live connection, a market price, or for something entered by hand the method (a statement, an official
valuation, an appraisal, your own estimate, an index estimate, the purchase price). Values resting on an estimate
are totalled apart, what is out of date is named, and what could not be valued is listed and makes complete false.
Pensions are a group of their own: they are not money you can reach. Investments are shown per asset class in the
files; --with-holdings lists each one (the JSON result always has every line, for the agent). Accounts are shown by
name, never by number. A debt that cannot be valued keeps its row, with its terms and "not valued".
It is drawn up by the owner from their own records and says so: not audited, not a bank statement, no substitute
for the documents a lender asks for. --pdf / --xlsx also write it to outputs/ (or --out-dir). Output: JSON.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, output_delivery as delivery, valuation  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402
from tools.tax_year_pack import group_of, run_tool  # noqa: E402

DISCLAIMER = ("Drawn up by the account holder from their own records. Not audited and not a bank statement: it does "
              "not replace the documents a lender or adviser asks for. Values resting on an estimate are marked.")
ESTIMATED_METHODS = {"user_estimate", "index_adjusted", "purchase_price"}
METHOD_TEXT = {"user_estimate": "own estimate", "index_adjusted": "index estimate", "purchase_price": "purchase price",
               "official_valuation": "official valuation", "appraisal": "appraisal", "statement": "statement"}
GROUPS = {"bank_and_savings": "Bank and savings", "cash_at_brokers_and_exchanges": "Cash at brokers and exchanges",
          "investments": "Investments", "pension": "Pension (locked)", "other_assets": "Other assets"}
KIND_TEXT = {"etf": "ETFs", "fund": "Funds", "equity": "Shares", "bond": "Bonds", "crypto": "Crypto",
             "commodity": "Commodities", "option": "Options"}


def basis_of(ln: dict) -> tuple[str, bool]:
    """(what the value rests on, whether that is an estimate)."""
    if ln["type"] == "manual":
        method = ln.get("valuation_method")
        return METHOD_TEXT.get(method, method or "no valuation"), method not in METHOD_TEXT or method in ESTIMATED_METHODS
    if ln["sync_method"] == "manual":
        return "entered by hand", True
    route = "live connection" if ln["sync_method"] == "api" else "statement import"
    if ln["type"] == "position":
        return f"{route}, market price of {ln['price_date']}" if ln.get("price_date") else route, False
    return route, False


def _group(ln: dict) -> tuple[str, str]:
    """Like the tax pack's groups, except that a pension is not cash and a hand-kept account is not at a broker."""
    if not ln["is_liability"] and "pension" in (ln["account_kind"], ln["asset_class"], ln.get("tax_wrapper")):
        return "pension", ln["asset_class"]
    if ln["type"] == "cash" and ln["account_kind"] == "manual":
        return "other_assets", "cash"
    return group_of(ln)


def _named(text: str | None) -> str | None:
    return delivery.mask_account_numbers(text) if text else text


def _debt_terms(conn, as_of: str, lines: list[dict]) -> tuple[list[dict], Decimal, list[str]]:
    """Every debt on the date with its terms, also one that cannot be valued; what they cost a month; which have no
    payment recorded. A loan paid off (a balance of zero, or past its end) costs nothing and asks for nothing."""
    base = db.base_currency(conn)
    rows, total, missing = [], ZERO, []
    for ln in lines:
        if not ln["is_liability"] or (ln["value_base"] is not None and ln["value_base"] > ZERO):
            continue
        item = _named(ln["label"] if ln["type"] == "manual" else f"{ln['institution']} / {ln['account']}")
        t = None
        if ln["type"] == "manual":
            t = conn.execute("SELECT interest_rate, monthly_payment, end_date FROM manual_assets WHERE id = ?",
                             (ln["manual_asset_id"],)).fetchone()
        value = abs(ln["value_base"]) if ln["value_base"] is not None else None
        basis, estimated = basis_of(ln)
        open_debt = (value is None or value > ZERO) and not (t and t["end_date"] and t["end_date"] < as_of)
        if t and t["monthly_payment"] and open_debt:
            conv = valuation.convert(conn, D(t["monthly_payment"]), ln["currency"], base, as_of)
            if conv:
                total += conv[0]
            else:
                missing.append(item)
        elif open_debt and ln["asset_class"] in ("mortgage", "loan"):
            missing.append(item)
        rows.append({"group": "debts", "kind": ln["asset_class"], "item": item, "currency": ln["currency"],
                     "value": value, "data_date": ln["data_date"], "basis": basis if value is not None else "not valued",
                     "estimated": estimated, "out_of_date": bool(ln["stale"]),
                     "interest_rate": t["interest_rate"] if t else None,
                     "monthly_payment": t["monthly_payment"] if t else None, "end_date": t["end_date"] if t else None})
    return rows, total, missing


def build(conn, as_of: str, name: str | None, months: int, db_file: str) -> dict:
    lines = valuation.holdings(conn, as_of)
    if not lines:
        db.fail(f"the ledger holds nothing on {as_of}: there is no statement to make")
    summary = valuation.summarize(lines, db.base_currency(conn), as_of)
    debts, payments, no_payment = _debt_terms(conn, as_of, lines)
    assets = []
    for ln in lines:
        v = ln["value_base"]
        if v is None or (ln["is_liability"] and v <= ZERO):
            continue
        group, kind = _group(ln)
        if v < ZERO:                             # as net_worth.py: the sign decides
            debts.append({"group": "debts", "kind": f"{kind} (overdrawn)", "currency": ln["currency"], "value": abs(v),
                          "item": _named(f"{ln['institution']} / {ln['account']}" if ln["type"] != "manual"
                                         else ln["label"]),
                          "data_date": ln["data_date"], "basis": basis_of(ln)[0], "estimated": basis_of(ln)[1],
                          "out_of_date": bool(ln["stale"]), "interest_rate": None, "monthly_payment": None,
                          "end_date": None})
            continue
        if group == "debts":
            group, kind = "other_assets", f"{kind} (in credit)"
        basis, estimated = basis_of(ln)
        dated = min((d for d in (ln["data_date"], ln.get("price_date")) if d), default=None)   # the older one counts
        row = {"group": group, "kind": kind,
               "item": _named(ln["label"] if ln["type"] != "cash" else f"{ln['institution']} / {ln['account']}"),
               "account": _named(f"{ln['institution']} / {ln['account']}") if ln["type"] != "manual" else None,
               "quantity": ln["quantity"], "currency": ln["currency"], "value": abs(v), "data_date": dated,
               "basis": basis, "estimated": estimated, "out_of_date": bool(ln["stale"])}
        assets.append(row)
    groups = {}
    for a in assets:
        g = groups.setdefault(a["group"], {"total": ZERO, "by_kind": {}})
        g["total"] += a["value"]
        g["by_kind"][a["kind"]] = g["by_kind"].get(a["kind"], ZERO) + a["value"]
    flows = run_tool("cashflow.py", ["summary", "--months", str(months), "--as-of", as_of], db_file)
    income = {"ok": flows.get("ok", False), "error": flows.get("error")}
    if flows.get("ok"):
        t = flows["total"]
        income.update(average_monthly_income=t["average_monthly_income"],
                      average_monthly_spending=t["average_monthly_spending"],
                      months_averaged=t["average_months"], months_left_out=t["average_months_left_out"],
                      data_through=flows["data_through"], complete=flows["complete"])
    estimated_total = q2(sum((a["value"] for a in assets if a["estimated"]), ZERO))
    problems = []
    if summary["unvalued"]:
        problems.append(f"{len(summary['unvalued'])} item(s) could not be valued and are in no total")
    if not income["ok"]:
        problems.append(f"income and spending are not known: {income['error']}")
    elif not income.get("months_averaged"):
        problems.append("no complete month with bank data: average income and spending are not known")
    elif not income["complete"]:
        problems.append("some income or spending could not be converted: the averages leave it out")
    if no_payment:
        problems.append(f"no monthly payment is recorded for {len(no_payment)} debt(s)")
    out_of_date = [{"item": x["item"], "data_date": x["data_date"]} for x in (*assets, *debts) if x["out_of_date"]]
    unvalued = [{**u, "label": _named(u["label"]), "account": _named(u["account"])} for u in summary["unvalued"]]
    return {"as_of": as_of, "name": name, "base_currency": summary["base_currency"], "assets": summary["assets"],
            "liabilities": summary["liabilities"], "net_worth": summary["net_worth"],
            "asset_groups": {k: {"total": q2(v["total"]), "by_kind": {kk: q2(x) for kk, x in sorted(v["by_kind"].items())}}
                             for k, v in sorted(groups.items())},
            "asset_lines": sorted(assets, key=lambda a: (a["group"], -a["value"], a["item"])),
            "debt_lines": sorted(debts, key=lambda d: (-(d["value"] if d["value"] is not None else ZERO), d["item"])),
            "assets_resting_on_an_estimate": estimated_total,
            "assets_not_resting_on_an_estimate": q2(summary["assets"] - estimated_total),
            "monthly_debt_payments": q2(payments), "debts_without_monthly_payment": no_payment,
            "income_and_spending": income, "out_of_date": out_of_date, "unvalued": unvalued,
            "complete": not problems, "problems": problems, "about": DISCLAIMER}


def _asset_rows(st: dict, with_holdings: bool) -> list[list]:
    rows = []
    for a in st["asset_lines"]:
        if a["group"] == "investments" and not with_holdings:
            continue
        marks = ", an estimate" * (a["estimated"] and "estimate" not in a["basis"]) + ", out of date" * a["out_of_date"]
        rows.append([GROUPS.get(a["group"], a["group"]), a["item"], f"{a['basis']}{marks}", a["data_date"] or "",
                     a["value"]])
    if not with_holdings:
        inv = st["asset_groups"].get("investments", {"by_kind": {}})["by_kind"]
        lines = [a for a in st["asset_lines"] if a["group"] == "investments"]
        for kind, value in inv.items():
            of_kind = [a for a in lines if a["kind"] == kind]
            oldest = min((a["data_date"] for a in of_kind if a["data_date"]), default="")
            mark = ", some out of date" if any(a["out_of_date"] for a in of_kind) else ""
            rows.append(["Investments", KIND_TEXT.get(kind, kind.replace("_", " ").capitalize()),
                         f"{len(of_kind)} holding(s) at market price{mark}", oldest, value])
    return sorted(rows, key=lambda r: r[0])


def _debt_rows(st: dict) -> list[list]:
    def terms(d: dict) -> str:
        parts = []
        if d["interest_rate"]:
            parts.append(f"{D(d['interest_rate']) * 100:.2f}%")
        if d["monthly_payment"]:
            parts.append(f"{d['currency']} {D(d['monthly_payment']):,.2f} a month")
        if d["end_date"]:
            parts.append(f"until {d['end_date']}")
        return ", ".join(parts)
    return [[d["item"], terms(d), d["basis"], d["data_date"] or "",
             d["value"] if d["value"] is not None else "not valued"] for d in st["debt_lines"]]


def _income_remarks(st: dict) -> list[str]:
    inc = st["income_and_spending"]
    out = []
    if inc.get("months_averaged"):
        out.append(f"Averaged over {inc['months_averaged']} complete month(s) of bank data, to {inc['data_through']}.")
    if D(st["monthly_debt_payments"]) > ZERO:
        out.append("Debt payments made from an account in these records may already be in the average spending: do "
                   "not add the two up.")
    return out


def _remarks(st: dict) -> list[str]:
    return ([*st["problems"]] + [f"Out of date: {x['item']} ({x['data_date']})." for x in st["out_of_date"]]
            + [f"Not valued: {u['label']}." for u in st["unvalued"]])


def pdf_spec(st: dict, with_holdings: bool) -> dict:
    ccy = st["base_currency"]
    inc = st["income_and_spending"]
    show = lambda amount: f"{ccy} {D(amount):,.2f}"  # noqa: E731
    sections = [{"heading": "Summary", "paragraphs": [DISCLAIMER], "key_figures": [
        {"label": "Assets", "value": show(st["assets"])}, {"label": "Debts", "value": show(st["liabilities"])},
        {"label": "Net worth", "value": show(st["net_worth"])},
        {"label": "Of the assets, resting on an estimate", "value": show(st["assets_resting_on_an_estimate"])}]}]
    sections.append({"heading": "Assets", "tables": [{
        "columns": [{"header": "Group"}, {"header": "Item"}, {"header": "Value rests on"}, {"header": "Data date"},
                    {"header": f"Value ({ccy})", "type": "money"}], "rows": _asset_rows(st, with_holdings)}]})
    sections.append({"heading": "Debts", "paragraphs": [] if st["debt_lines"] else ["None recorded."],
                     "tables": [{"columns": [{"header": "Item"}, {"header": "Terms"}, {"header": "Value rests on"},
                                             {"header": "Data date"}, {"header": f"Balance ({ccy})", "type": "money"}],
                                 "rows": _debt_rows(st)}]
                     if st["debt_lines"] else []})
    figures = [{"label": "Monthly payments on debts", "value": show(st["monthly_debt_payments"])}]
    if inc.get("months_averaged"):
        figures[:0] = [{"label": "Average monthly income", "value": show(inc["average_monthly_income"])},
                       {"label": "Average monthly spending", "value": show(inc["average_monthly_spending"])}]
    sections.append({"heading": "Income and spending", "key_figures": figures,
                     "paragraphs": _income_remarks(st)})
    remarks = _remarks(st)
    if remarks:
        sections.append({"heading": "What this does not cover", "bullets": remarks})
    return {"title": "Personal financial statement", "subtitle": st["name"] or "Drawn up by the account holder",
            "as_of": st["as_of"], "filename": f"financial-statement-{st['as_of']}.pdf", "sections": sections}


def xlsx_spec(st: dict, with_holdings: bool) -> dict:
    ccy = st["base_currency"]
    money = {"header": f"Value ({ccy})", "type": "money", "currency": ccy}
    inc = st["income_and_spending"]
    summary = [["Assets", st["assets"]], ["Debts", st["liabilities"]], ["Net worth", st["net_worth"]],
               ["Of the assets, resting on an estimate", st["assets_resting_on_an_estimate"]],
               ["Monthly payments on debts", st["monthly_debt_payments"]]]
    if inc.get("months_averaged"):
        summary[3:3] = [["Average monthly income", inc["average_monthly_income"]],
                        ["Average monthly spending", inc["average_monthly_spending"]]]
    sheets = [{"name": "Summary", "title": f"Personal financial statement on {st['as_of']}"
                                           + (f": {st['name']}" if st["name"] else ""),
               "notes": [DISCLAIMER, *_income_remarks(st), *_remarks(st)],
               "columns": [{"header": "Item"}, {"header": f"Amount ({ccy})", "type": "money", "currency": ccy}],
               "rows": summary},
              {"name": "Assets", "title": f"Assets on {st['as_of']}", "notes": [DISCLAIMER],
               "columns": [{"header": "Group"}, {"header": "Item"}, {"header": "Value rests on"},
                           {"header": "Data date"}, money],
               "rows": _asset_rows(st, with_holdings)},
              {"name": "Debts", "title": f"Debts on {st['as_of']}", "columns": [
                  {"header": "Item"}, {"header": "Terms"}, {"header": "Value rests on"}, {"header": "Data date"}, money],
               "rows": _debt_rows(st)}]
    return {"title": "Personal financial statement", "filename": f"financial-statement-{st['as_of']}.xlsx", "sheets": sheets,
            "sources": [{"item": "Values", "as_of": st["as_of"], "origin": "valuation.holdings"}]}


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today(), help="date of the statement (default: today)")
    p.add_argument("--name", help="whose statement this is, printed at the top")
    p.add_argument("--months", type=int, default=12, help="months of income and spending to average (default 12)")
    p.add_argument("--with-holdings", action="store_true", help="list each investment instead of per asset class")
    p.add_argument("--pdf", action="store_true", help="also write a PDF")
    p.add_argument("--xlsx", action="store_true", help="also write an Excel workbook")
    p.add_argument("--out-dir", help="folder for the files (default: outputs/)")
    args = p.parse_args()
    as_of = core.parse_date(args.as_of, "--as-of")
    if not 1 <= args.months <= 60:
        db.fail("--months must be between 1 and 60")
    name = " ".join((args.name or "").split()) or None
    if name and len(name) > 100:
        db.fail("--name must be at most 100 characters")
    conn = db.connect(args.db)
    db_file = str(db.db_path(args.db))
    st = build(conn, as_of, name, args.months, db_file)
    files = {}
    out_args = lambda fn: (["--out", str(Path(args.out_dir) / fn)] if args.out_dir else [])  # noqa: E731
    for flag, tool, spec_of, extra in ((args.pdf, "build_pdf.py", pdf_spec, []),
                                       (args.xlsx, "build_xlsx.py", xlsx_spec, [])):
        if flag:
            spec = spec_of(st, args.with_holdings)
            r = run_tool(tool, ["--spec", "-", *extra, *out_args(spec["filename"])], "",
                         stdin=json.dumps(spec, cls=db._Encoder))
            files[tool] = r.get("path") if r.get("ok") else {"error": r.get("error")}
    st["files"] = files
    db.emit(st)


if __name__ == "__main__":
    main()
