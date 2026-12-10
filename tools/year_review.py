#!/usr/bin/env python3
"""Year in review: one calendar year (or the current year to date) summed up from the other tools' logic.

Usage: python tools/year_review.py [--year YYYY] [--as-of YYYY-MM-DD] [--db PATH]

--year defaults to the last complete calendar year before --as-of (default: today). The year of --as-of
itself is allowed and is then labelled "year to date", ending on --as-of. A later year is refused.

Nothing is calculated here that another tool does not already define:
  net_worth        tools/net_worth_change.py from the last day of the year before to the end date: the
                   change in net worth split into parts that add up to it exactly
  cash_flow        the summary logic of tools/cashflow.py (tools/lib/cashflow_core.py) over the months of
                   the year: income, spending, kept (income minus spending), savings rate
  top_spending_categories / top_income_categories   from the same cash-flow record
  months, largest_months   the same figures per month; the largest months by spending, income and kept
  net_worth_by_month_end   valuation.holdings/summarize on each month end (for the line on the page)
  investment_income        tools/income.py --year: dividends, interest, tax withheld
  budgets          tools/budget.py status for every month of the year: kept or exceeded, per budget
  radars           the radar_runs table: runs, findings and alerts per Radar inside the year
Every block names its source and carries its dates. What is missing (no data at the start of the year,
months without bank data, uncategorised spending, unconverted currency, stale data) is listed in `gaps`
at the top, and every block that depends on it has complete: false. This describes the past only; it
contains no forecast.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from argparse import Namespace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import budget as budget_tool  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402

TOOLS = Path(__file__).resolve().parent
SHARE_Q = Decimal("0.0001")
TOP_N = 8
LARGEST_N = 3


# ---------- helpers ----------

def run_tool(script: str, args: list[str], db_file: str) -> dict:
    """Run a sibling tool and return its JSON, or {'ok': False, 'error': ...} when it is missing or fails."""
    path = TOOLS / script
    if not path.exists():
        return {"ok": False, "error": f"tools/{script} is not installed"}
    try:
        res = subprocess.run([sys.executable, str(path), "--db", db_file, *args], capture_output=True,
                             text=True, timeout=180, env=dict(os.environ))
        out = json.loads(res.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        return {"ok": False, "error": f"tools/{script} failed: {type(exc).__name__}"}
    if not isinstance(out, dict) or not out.get("ok", False):
        return {"ok": False, "error": (out or {}).get("error", f"tools/{script} reported an error")}
    return out


def share(part: Decimal, whole: Decimal) -> Decimal | None:
    return (part / whole).quantize(SHARE_Q) if whole > ZERO else None


def period_for(year: int | None, as_of: str) -> dict:
    """The year asked for, its end date and its label. Fails on a year after --as-of."""
    ay = int(as_of[:4])
    if year is None:
        year = ay if as_of >= f"{ay}-12-31" else ay - 1
    if year < 1900:
        db.fail(f"--year {year} is not a plausible year")
    if year > ay:
        db.fail(f"--year {year} is after --as-of {as_of}: a year that has not started cannot be reviewed")
    ytd = as_of < f"{year}-12-31"
    end = as_of if ytd else f"{year}-12-31"
    return {"year": year, "from": f"{year}-01-01", "to": end, "start_of": f"{year - 1}-12-31",
            "year_to_date": ytd,
            "label": f"{year} year to date, through {end}" if ytd else f"{year}, the whole calendar year",
            "months": core.month_range(f"{year}-01", core.month_of(end))}


def first_data_date(conn) -> str | None:
    return conn.execute(
        "SELECT MIN(d) AS d FROM (SELECT MIN(as_of) AS d FROM balances UNION ALL SELECT MIN(as_of) FROM positions "
        "UNION ALL SELECT MIN(as_of) FROM valuations UNION ALL SELECT MIN(booked_date) FROM transactions)"
    ).fetchone()["d"]


def coverage(flows: dict, months: list[str], end: str) -> dict[str, bool]:
    """Per month: does the bank data cover it? Same rules as cashflow_core.spending_window (a first month
    the history only partly covers, and months after the data ends, are unknown rather than zero)."""
    first, through = flows["bank_first_date"], flows["bank_through"]
    out = {}
    for m in months:
        if not first:
            out[m] = False
            continue
        first_month = core.month_of(first)
        if int(first[8:10]) > core.FIRST_MONTH_DAY:
            first_month = core.add_months(first_month, 1)
        stop = min(core.month_end(m), end)
        grace = (date.fromisoformat(through) + timedelta(days=core.DATA_GRACE_DAYS)).isoformat()
        out[m] = m >= first_month and grace >= stop
    return out


# ---------- blocks ----------

def net_worth_block(conn, db_file: str, per: dict, gaps: list[dict]) -> dict:
    r = run_tool("net_worth_change.py", ["--from", per["start_of"], "--to", per["to"]], db_file)
    src = "tools/net_worth_change.py"
    if not r.get("ok"):
        gaps.append({"code": "net_worth_change_failed", "severity": "incomplete", "affects": ["net_worth"],
                     "detail": f"The change in net worth is not available: {r.get('error')}."})
        return {"ok": False, "source": src, "from": per["start_of"], "to": per["to"], "error": r.get("error"),
                "complete": False}
    ird = dict(r.get("investment_result_detail") or {})
    ird.pop("accounts", None)
    block = {"ok": True, "source": src, "from": r["from"], "to": r["to"],
             "net_worth_from": r["net_worth_from"], "net_worth_to": r["net_worth_to"], "change": r["change"],
             "parts": r["parts"], "income_minus_spending_detail": r.get("income_minus_spending_detail"),
             "investment_result_detail": ird, "manual_assets": r.get("manual_assets", []),
             "warnings": r.get("warnings", []), "complete": bool(r.get("complete"))}
    if not block["complete"]:
        gaps.append({"code": "net_worth_change_incomplete", "severity": "incomplete", "affects": ["net_worth"],
                     "detail": "net_worth_change.py reports its result as incomplete: "
                               + (" ".join(block["warnings"]) or "see its warnings.")})
    first = first_data_date(conn)
    if first is None or first > per["start_of"]:
        block["complete"] = False
        gaps.append({"code": "no_data_at_year_start", "severity": "incomplete",
                     "affects": ["net_worth", "net_worth_by_month_end"],
                     "detail": (f"The ledger's first data is from {first}, after {per['start_of']}: " if first else
                                "The ledger holds no data at all: ")
                               + f"the net worth on {per['start_of']} is not known, so what the accounts held "
                                 "when they were added counts as 'newly added', not as a change."})
    snaps = {}
    for key in ("start_of", "to"):
        d = per[key]
        try:
            row = conn.execute("SELECT net_worth FROM snapshots WHERE as_of = ?", (d,)).fetchone()
        except sqlite3.OperationalError:
            row = None
        recomputed = D(r["net_worth_from"] if key == "start_of" else r["net_worth_to"])
        if row is None:
            snaps[d] = {"stored": None, "note": "no stored snapshot; recomputed from the ledger"}
            gaps.append({"code": "no_snapshot", "severity": "note", "affects": [],
                         "detail": f"No stored net-worth snapshot on {d}. The figure for that date is recomputed "
                                   "from the balances, positions and valuations on or before it."})
        else:
            stored = q2(D(row["net_worth"]))
            snaps[d] = {"stored": stored, "recomputed": q2(recomputed),
                        "differs_by": q2(recomputed - stored)}
            if stored != q2(recomputed):
                gaps.append({"code": "snapshot_differs", "severity": "note", "affects": [],
                             "detail": f"The snapshot stored on {d} says {stored}; recomputed now it is "
                                       f"{q2(recomputed)}. Data for that date was added or changed after the "
                                       "snapshot was taken; this review uses the recomputed figure."})
    block["snapshots"] = snaps
    return block


def month_end_points(conn, per: dict) -> dict:
    base = db.base_currency(conn)
    dates = [per["start_of"]] + [min(core.month_end(m), per["to"]) for m in per["months"]]
    pts = []
    for d in dates:
        s = valuation.summarize(valuation.holdings(conn, d), base, d)
        pts.append({"as_of": d, "assets": s["assets"], "liabilities": s["liabilities"],
                    "net_worth": s["net_worth"], "complete": s["complete"]})
    return {"source": "valuation.holdings / valuation.summarize on each month end",
            "period": {"from": per["start_of"], "to": per["to"]}, "as_of": per["to"], "points": pts,
            "complete": all(p["complete"] for p in pts)}


def cash_blocks(conn, per: dict, gaps: list[dict]) -> tuple[dict, dict, dict, list, dict, dict]:
    end = per["to"]
    flows = core.monthly_flows(conn, end)
    records = [flows["months"].get(m) or core.blank(m) for m in per["months"]]
    total = core.render(core.combine(records, "total"))
    cover = coverage(flows, per["months"], end)
    missing = [m for m in per["months"] if not cover[m]]
    unconv = [u for u in flows["unconverted"] if per["from"] <= u["booked_date"] <= end]
    src = "tools/cashflow.py summary (tools/lib/cashflow_core.py)"
    complete = not missing and not unconv
    if missing:
        gaps.append({"code": "months_without_bank_data", "severity": "incomplete", "months": missing,
                     "affects": ["cash_flow", "top_spending_categories", "top_income_categories", "months",
                                 "largest_months", "budgets"],
                     "detail": f"No bank data covers {', '.join(missing)} (bank data runs "
                               f"{flows['bank_first_date'] or 'nowhere'} to {flows['bank_through'] or 'nowhere'}). "
                               "Income and spending there are unknown, not zero."})
    if unconv:
        gaps.append({"code": "unconverted_transactions", "severity": "incomplete", "count": len(unconv),
                     "affects": ["cash_flow", "top_spending_categories", "top_income_categories", "months",
                                 "largest_months"],
                     "detail": f"{len(unconv)} transaction(s) in the year have no exchange rate and are left out."})
    unc = total["uncategorised"]
    unc_share = share(D(unc["spending"]), D(total["spending"]))
    if unc["count"]:
        gaps.append({"code": "uncategorised", "severity": "incomplete", "count": unc["count"],
                     "affects": ["top_spending_categories", "top_income_categories"],
                     "detail": f"{unc['count']} transaction(s) have no category: {unc['spending']} of the "
                               f"{total['spending']} spending and {unc['income']} of the {total['income']} income. Totals count them by sign; the category split "
                               "is incomplete. categorize.py uncategorised lists them."})
    dates = {"period": {"from": per["months"][0], "to": per["months"][-1]}, "as_of": end,
             "data_through": flows["bank_through"]}
    cash = {"source": src, **dates, "income": total["income"], "spending": total["spending"],
            "kept": total["net"], "savings_rate": total["savings_rate"],
            "uncategorised": {**unc, "share_of_spending": unc_share},
            "transfers": total["transfers"], "months_counted": len(records), "months_without_data": missing,
            "complete": complete,
            "definitions": {"kept": "income minus spending (cash flow, not the change in net worth)",
                            "savings_rate": "(income - spending) / income, as a fraction"}}

    def top(by_cat: dict, whole: str) -> list[dict]:
        rows = [{"category": k, "amount": v, "share": share(D(v), D(whole)),
                 "uncategorised": k == core.UNCATEGORISED} for k, v in by_cat.items()]
        return rows[:TOP_N]
    top_sp = {"source": src, **dates, "total": total["spending"], "items": top(total["spending_by_category"],
              total["spending"]), "categories": len(total["spending_by_category"]),
              "complete": complete and not unc["count"]}
    top_in = {"source": src, **dates, "total": total["income"], "items": top(total["income_by_category"],
              total["income"]), "categories": len(total["income_by_category"]),
              "complete": complete and not unc["count"]}
    months = []
    for rec in records:
        r = core.render_month(rec, end)
        months.append({"month": r["month"], "as_of": min(core.month_end(r["month"]), end), "partial": r["partial"],
                       "covered": cover[r["month"]], "income": r["income"], "spending": r["spending"],
                       "kept": r["net"], "savings_rate": r["savings_rate"],
                       "uncategorised_spending": r["uncategorised"]["spending"],
                       "spending_by_category": r["spending_by_category"]})
    known = [m for m in months if m["covered"]]
    pick = lambda key, rev: [{"month": m["month"], "as_of": m["as_of"], key: m[key], "partial": m["partial"]}  # noqa: E731
                             for m in sorted(known, key=lambda m: (D(m[key]), m["month"]), reverse=rev)]
    largest = {"source": src, **dates,
               "spending": pick("spending", True)[:LARGEST_N], "income": pick("income", True)[:LARGEST_N],
               "kept_most": pick("kept", True)[:1], "kept_least": pick("kept", False)[:1],
               "months_compared": [m["month"] for m in known], "complete": complete,
               "note": "Only months the bank data covers are compared."}
    return cash, top_sp, top_in, months, largest, cover


def budget_block(conn, per: dict, cover: dict[str, bool]) -> dict:
    src = "tools/budget.py status"
    try:
        stored = budget_tool.budgets(conn)
    except sqlite3.OperationalError:
        stored = []
    if not stored:
        return {"available": False, "source": src, "as_of": per["to"],
                "note": "No budgets are stored, so there is nothing to keep or exceed. budget.py set adds one."}
    set_on = {b["category"]: b["created_at"][:10] for b in stored}
    months, per_budget, problems = [], {}, []
    for m in per["months"]:
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                st = budget_tool.cmd_status(conn, Namespace(as_of=per["to"], month=m, income_months=3))
        except SystemExit:
            try:
                problems.append(f"{m}: {json.loads(buf.getvalue()).get('error')}")
            except ValueError:
                problems.append(f"{m}: budget.py status failed")
            continue
        known = cover.get(m, False)
        rows = []
        for r in st["budgets"]:
            status = "unknown" if not known else ("exceeded" if r["over_budget"] else "kept")
            rows.append({"category": r["category"], "monthly_limit": r["monthly_limit"], "spent": r["spent"],
                         "over_by": r["over_by"], "used": r["used"], "status": status,
                         "before_limit_was_set": core.month_end(m) < set_on.get(r["category"], "")})
            pb = per_budget.setdefault(r["category"], {"category": r["category"], "monthly_limit": r["monthly_limit"],
                                                       "limit_set_on": set_on.get(r["category"]), "kept": 0,
                                                       "exceeded": 0, "unknown": 0, "largest_overrun": None})
            pb[status] += 1
            if status == "exceeded" and (pb["largest_overrun"] is None or
                                         D(r["over_by"]) > D(pb["largest_overrun"]["over_by"])):
                pb["largest_overrun"] = {"month": m, "over_by": r["over_by"]}
        months.append({"month": m, "as_of": st["as_of"], "month_complete": st["month_complete"],
                       "covered": known, "budgets": rows})
    return {"available": True, "source": src, "as_of": per["to"], "months": months,
            "per_budget": sorted(per_budget.values(), key=lambda b: b["category"]),
            "complete": not problems and all(m["covered"] for m in months), "problems": problems,
            "notes": ["Every month is measured against the limit stored now: the ledger keeps no history of "
                      "earlier limits. Months before a limit was set are marked as such.",
                      "A month that is not finished counts as kept or exceeded so far.",
                      "'unknown' means no bank data covers that month."]}


def radar_block(conn, per: dict) -> dict:
    src = "radar_runs table (tools/radar_run.py)"
    try:
        rows = conn.execute(
            "SELECT slug, as_of, triggered, alerted FROM radar_runs WHERE as_of >= ? AND as_of <= ? "
            "ORDER BY as_of, id", (per["from"], per["to"])).fetchall()
        first = conn.execute("SELECT MIN(as_of) AS d FROM radar_runs").fetchone()["d"]
    except sqlite3.OperationalError:
        return {"available": False, "source": src, "as_of": per["to"], "note": "The ledger has no radar_runs table."}
    out: dict[str, dict] = {}
    for r in rows:
        x = out.setdefault(r["slug"], {"slug": r["slug"], "runs": 0, "found_something": 0, "alerts_sent": 0,
                                       "first_run": r["as_of"], "last_run": r["as_of"],
                                       "first_found": None, "last_found": None})
        x["runs"] += 1
        x["last_run"] = r["as_of"]
        if r["triggered"]:
            x["found_something"] += 1
            x["first_found"] = x["first_found"] or r["as_of"]
            x["last_found"] = r["as_of"]
        if r["alerted"]:
            x["alerts_sent"] += 1
    per_radar = sorted(out.values(), key=lambda x: (-x["found_something"], x["slug"]))
    notes = []
    if not rows:
        notes.append("No Radar ran inside this period.")
    elif first and first > per["from"]:
        notes.append(f"Radar history starts on {first}; earlier in the year nothing was recorded.")
    return {"available": True, "source": src, "period": {"from": per["from"], "to": per["to"]},
            "as_of": per["to"], "first_run_ever": first, "runs": len(rows),
            "found_something": sum(x["found_something"] for x in per_radar),
            "alerts_sent": sum(x["alerts_sent"] for x in per_radar), "per_radar": per_radar, "notes": notes}


def income_block(db_file: str, per: dict, gaps: list[dict]) -> dict:
    src = "tools/income.py --year"
    r = run_tool("income.py", ["--year", str(per["year"]), "--as-of", per["to"]], db_file)
    if not r.get("ok"):
        gaps.append({"code": "income_failed", "severity": "incomplete", "affects": ["investment_income"],
                     "detail": f"Dividends and interest are not available: {r.get('error')}."})
        return {"ok": False, "source": src, "as_of": per["to"], "error": r.get("error"), "complete": False}
    year = next((y for y in r.get("by_year", []) if y["year"] == str(per["year"])), None)
    if not r.get("complete", True):
        gaps.append({"code": "income_unconverted", "severity": "incomplete", "affects": ["investment_income"],
                     "detail": f"{len(r.get('unconverted', []))} dividend, interest or tax transaction(s) have no "
                               "exchange rate and are left out of investment income."})
    return {"ok": True, "source": src, "period": {"from": per["from"], "to": per["to"]}, "as_of": per["to"],
            "first_date": r.get("first_date"), "last_date": r.get("last_date"), "totals": r["totals"],
            "payments": year["payments"] if year else 0, "by_holding": r.get("by_holding", []),
            "by_country": r.get("by_country", []), "complete": bool(r.get("complete", True)),
            "note": "What the accounts received and what was withheld. This is not a tax calculation."}


def review(conn, db_file: str, year: int | None, as_of: str) -> dict:
    """The whole review as one dict (also used by tools/build_dashboard.py --year-review)."""
    per = period_for(year, as_of)
    gaps: list[dict] = []
    nw = net_worth_block(conn, db_file, per, gaps)
    points = month_end_points(conn, per)
    if not points["complete"]:
        gaps.append({"code": "unvalued_on_a_month_end", "severity": "incomplete", "affects": ["net_worth_by_month_end"],
                     "detail": "On at least one month end something could not be valued (a missing price or "
                               "exchange rate); that point leaves it out."})
    cash, top_sp, top_in, months, largest, cover = cash_blocks(conn, per, gaps)
    if nw.get("ok") and any("Stale" in w for w in nw.get("warnings", [])):
        gaps.append({"code": "stale_at_year_end", "severity": "incomplete", "affects": ["net_worth"],
                     "detail": next(w for w in nw["warnings"] if "Stale" in w)})
    inc = income_block(db_file, per, gaps)
    bud = budget_block(conn, per, cover)
    rad = radar_block(conn, per)
    if bud.get("problems"):
        gaps.append({"code": "budget_months_not_measured", "severity": "incomplete", "affects": ["budgets"],
                     "detail": "budget.py status failed for some months: " + "; ".join(bud["problems"])})
    if per["year_to_date"]:
        gaps.append({"code": "year_to_date", "severity": "note", "affects": [],
                     "detail": f"{per['year']} is not finished: every figure runs to {per['to']} only."})
    # one gap per code is enough (no_snapshot can come twice)
    seen, uniq = set(), []
    for g in gaps:
        k = (g["code"], g["detail"])
        if k not in seen:
            seen.add(k)
            uniq.append(g)
    order = {"incomplete": 0, "note": 1}
    uniq.sort(key=lambda g: order.get(g["severity"], 2))
    month_block = {"source": cash["source"], "as_of": per["to"], "items": months, "complete": cash["complete"]}
    blocks = {"net_worth": nw, "net_worth_by_month_end": points, "cash_flow": cash,
              "top_spending_categories": top_sp, "top_income_categories": top_in, "months": month_block,
              "largest_months": largest, "investment_income": inc, "budgets": bud}
    # a gap that makes figures incomplete marks every block it names, whichever check found it
    for g in uniq:
        if g["severity"] != "incomplete":
            continue
        for name in g["affects"]:
            b = blocks[name]
            if b.get("available", True):          # a block with nothing in it has no figure to doubt
                b["complete"] = False
    incomplete = sorted(k for k, b in blocks.items() if b.get("complete") is False)
    return {
        "year": per["year"], "label": per["label"], "year_to_date": per["year_to_date"],
        "period": {"from": per["from"], "to": per["to"], "net_worth_measured_from": per["start_of"]},
        "as_of": per["to"], "base_currency": db.base_currency(conn),
        "gaps": uniq, "complete": not incomplete, "incomplete_blocks": incomplete,
        **{k: blocks[k] for k in ("net_worth", "cash_flow", "top_spending_categories", "top_income_categories")},
        "months": month_block,
        "largest_months": largest, "net_worth_by_month_end": points, "investment_income": inc,
        "budgets": bud, "radars": rad,
        "notes": ["Net worth is measured from the end of " + per["start_of"] + " to the end of " + per["to"] + ".",
                  "Everything here describes the past. Nothing is a forecast.",
                  "Each block names the tool whose definitions it uses; the same question asked of that tool "
                  "gives the same figure."],
    }


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--year", type=int, help="calendar year (default: the last complete one)")
    p.add_argument("--as-of", default=db.today(), help="today's date for the review (default: today)")
    args = p.parse_args()
    as_of = core.parse_date(args.as_of, "--as-of")
    conn = db.connect(args.db)
    db.emit(review(conn, str(db.db_path(args.db)), args.year, as_of))


if __name__ == "__main__":
    main()
