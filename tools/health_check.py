#!/usr/bin/env python3
"""Blind spots ("what am I missing?"): one pass over the existing checks, every finding with its euro size.

Usage: python tools/health_check.py [--as-of YYYY-MM-DD] [--level full|totals] [--db PATH]

Runs these tools one after the other, each as its own process exactly as a Radar does (tools/radar_run.py run_tool), and turns
their results into findings. Nothing is valued here: every amount is a tool's figure, or the difference
between a tool's figure and the owner's own limit.
  concentration      allocation.py concentration  a holding above the owner's position limit (targets,
                                                  dimension position): euro = total_value - limit x portfolio
  idle_cash          cashflow.py runway           liquid cash beyond the cash_months target (its max when set,
                                                  else its target): euro = liquid_cash - months x average spending
  cash_below_minimum cashflow.py runway           liquid cash short of the cash_months min
  fund_overlap       allocation.py overlap        value held by more than one route (directly and in a fund)
  drift              drift.py                     a bucket outside its band: euro = amount_to_band
  fees               fees.py                      fees booked in the calendar year of --as-of (so far)
  fund_costs         fund_costs.py report         what the funds cost in a year, inside the fund: euro = value x rate
  recurring          cashflow.py recurring        all active recurring charges: euro = their annual cost
  recurring_price_change  cashflow.py recurring   a charge whose amount changed in the last 365 days:
                                                  euro = the change x charges per year
  uncategorised      cashflow.py summary --months 12   spending without a category in those months
  stale_valuation    manual_asset.py list         a manual asset or debt whose last REAL valuation is over a
                                                  year old (an index estimate does not count): euro = its value
  over_budget        budget.py status             a budget of the month of --as-of already overspent
A check whose inputs are missing (no position limit, no allocation targets, no cash target, no budgets, no
fund holdings) is listed under not_checked with the reason; a tool that fails is listed there too and makes
complete false. Nothing is skipped silently.
data_gaps comes first: what data_quality.py reports as stale or missing (stale accounts and prices, missing
prices and rates, ...) and every tool result above that has complete = false. Uncategorised transactions,
and an old manual valuation that is a stale_valuation finding, have a euro size there and are not repeated.
findings are sorted by euro, largest first. Each has euro, what, description (one plain line), tool,
field (where in that tool's JSON the figure is), basis (the figures the euro amount is made of), as_of (the
date of the data behind it) and figures. The descriptions state the gap only; nothing here says what to buy
or sell.
--level totals leaves out every name of an account, institution, instrument, counterparty or manual asset
(used by tools/mcp_server.py at its default scope); budget categories, which the owner typed, stay. The
findings about single holdings or charges (concentration, fund_overlap, fees, recurring,
recurring_price_change) are then only counted, under withheld_at_this_level, with no amount, share or date.
On a ledger without any account or manual item, data_gaps holds no_data and complete is false: an empty
answer is never "nothing is missing".
Output: JSON.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import radar_run  # noqa: E402
from tools.lib import cashflow_core as cfc  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib.valuation import q2  # noqa: E402

ZERO = Decimal("0")
INDEX_ESTIMATE = "index_adjusted"      # tools/house_index.py: an estimate, never a real valuation
# check name -> (tool, arguments, takes --as-of)
RUNS = {
    "data_quality": ("data_quality.py", [], True),
    "targets": ("goals_targets.py", ["target", "list"], False),
    "concentration": ("allocation.py", ["concentration"], True),
    "overlap": ("allocation.py", ["overlap"], True),
    "drift": ("drift.py", [], True),
    "fees": ("fees.py", [], True),
    "fund_costs": ("fund_costs.py", ["report"], True),
    "recurring": ("cashflow.py", ["recurring"], True),
    "runway": ("cashflow.py", ["runway"], True),
    "summary": ("cashflow.py", ["summary", "--months", "12"], True),
    "manual": ("manual_asset.py", ["list"], True),
    "budget": ("budget.py", ["status"], True),
}


def D(value) -> Decimal:
    return Decimal(str(value))


def money(value, ccy: str = "EUR", signed: bool = False) -> str:
    v = D(value)
    return f"{ccy} {v:+,.2f}" if signed else f"{ccy} {v:,.2f}"


def pct(fraction) -> str:
    return f"{D(fraction) * 100:.1f}%"


def label(r: dict) -> str:
    """'Acme Corp (ACME)', or just the name or key when there is no separate symbol."""
    name, sym = r.get("name") or r.get("key"), r.get("symbol")
    return f"{name} ({sym})" if sym and sym != name else str(name or sym)


def data_date(res: dict) -> str:
    """The date of the data behind a portfolio result: the oldest price among its stale positions, else as_of.
    (Stale cash or manual lines do not change a share of the portfolio, so they are not counted here.)"""
    dates = [s["price_date"] for s in res.get("stale") or [] if isinstance(s, dict) and s.get("price_date")]
    return min(dates) if dates else res.get("as_of")


def run_all(db_file: str, as_of: str, runner=radar_run.run_tool) -> dict[str, tuple[dict | None, str | None]]:
    """Every tool in RUNS, one after the other (so their lines in the run log never interleave).
    Returns {check: (result, error)}."""
    out = {}
    for name, (tool, args, dated) in RUNS.items():
        out[name] = runner(tool, [*args, "--db", db_file] + (["--as-of", as_of] if dated else []))
    return out


# At --level totals these findings are about single holdings or charges (the MCP tools behind them are
# full-scope only): they are reduced to a count, without any amount, share, price or date.
WITHHELD_AT_TOTALS = {
    "concentration": "{n} holding(s) above your position limit",
    "fund_overlap": "{n} holding(s) held by more than one route (directly and in funds, or in several funds)",
    "fees": "fees were booked on investment accounts this year",
    "recurring": "{n} active recurring charge(s)",
    "recurring_price_change": "{n} recurring charge(s) changed price in the last 365 days",
}


class Report:
    def __init__(self, as_of: str, named: bool):
        self.as_of, self.named = as_of, named
        self.findings: list[dict] = []
        self.not_checked: list[dict] = []
        self.gaps: list[dict] = []
        self.ccy = "EUR"
        self.stale_assets: set[str] = set()     # manual items reported as stale_valuation findings
        self.withheld: dict[str, int] = {}

    def add(self, what: str, euro: Decimal, tool: str, field: str, basis: str, as_of: str | None,
            description: str, subject: str | None = None, figures: dict | None = None) -> None:
        f = {"euro": q2(euro), "what": what, "description": description, "tool": tool, "field": field,
             "basis": basis, "as_of": as_of or self.as_of, "figures": figures or {}}
        if not self.named and what in WITHHELD_AT_TOTALS:
            n = {"fund_overlap": "holdings", "recurring": "active_count"}.get(what)
            self.withheld[what] = self.withheld.get(what, 0) + (int(f["figures"][n]) if n else 1)
            return
        if self.named and subject:
            f["subject"] = subject
        self.findings.append(f)

    def skip(self, what: str, tool: str, reason: str) -> None:
        self.not_checked.append({"what": what, "tool": tool, "reason": reason})

    def incomplete(self, tool: str, result: dict) -> None:
        if isinstance(result, dict) and result.get("complete") is False:
            n = len(result.get("unvalued") or []) + len(result.get("unconverted") or [])
            self.gaps.append({"code": "incomplete", "severity": "high", "tool": tool,
                              "data_date": result.get("data_through") or data_date(result),
                              "detail": f"{tool} reports its result as incomplete"
                                        + (f" ({n} item(s) could not be valued or converted)" if n else
                                           " (data missing for part of the period)")
                                        + "; findings based on it leave that part out",
                              "how_to_fix": "see tools/data_quality.py for what is missing"})


# ---------- one function per check ----------

def check_concentration(rep: Report, res: dict, targets: dict | None) -> None:
    tool = "allocation.py concentration"
    owner = {}
    for t in (targets or {}).get("targets", []):
        if t["dimension"] == "position" and t.get("max") is not None:
            owner[str(t["bucket"]).upper()] = D(t["max"])
    if not owner:
        rep.skip("concentration", tool, "no position limit is set (goals_targets.py target set --dimension "
                                        "position --bucket '*' --max 0.10)")
        return
    port = D(res["portfolio_value"])
    for h in res.get("positions_above_threshold", []):
        mine = any(k and str(k).upper() in owner for k in (h.get("symbol"), h.get("key"))) or "*" in owner
        if not mine:
            continue                          # only the default 10% applied: not the owner's own limit
        limit = D(h["threshold"])
        euro = D(h["total_value"]) - limit * port
        who = label(h) if rep.named else "A holding"
        how = ", counting what funds hold" if h.get("via_funds") else ""
        rep.add("concentration", euro, tool,
                f"positions_above_threshold.key={h['key']}.total_value" if rep.named
                else "positions_above_threshold.total_value",
                f"total_value {h['total_value']} - limit {h['threshold']} x portfolio_value {res['portfolio_value']}",
                data_date(res),
                f"{who} is {pct(h['share_of_portfolio'])} of the portfolio "
                f"({money(h['total_value'], rep.ccy)}{how}), {money(q2(euro), rep.ccy)} above your limit of "
                f"{pct(limit)} (data as of {data_date(res)}).",
                subject=label(h),
                figures={"total_value": h["total_value"], "share_of_portfolio": h["share_of_portfolio"],
                         "limit": h["threshold"], "portfolio_value": res["portfolio_value"]})


def check_runway(rep: Report, res: dict) -> None:
    tool = "cashflow.py runway"
    target = res.get("target") or {}
    avg = res.get("average_monthly_spending")
    if not target:
        rep.skip("idle_cash", tool, "no cash target is set (goals_targets.py target set --dimension cash_months "
                                    "--bucket '*' --target 6)")
        return
    if avg is None or D(avg) <= 0:
        rep.skip("idle_cash", tool, "no complete month of spending to measure the cash target against")
        return
    dates = sorted(a["data_date"] for a in res.get("accounts_counted", []) if a.get("data_date"))
    cash_date = dates[0] if dates else res["as_of"]
    liquid, avg = D(res["liquid_cash"]), D(avg)
    upper_key = "max_months" if target.get("max_months") is not None else "target_months"
    upper = target.get(upper_key)
    figures = {"liquid_cash": res["liquid_cash"], "average_monthly_spending": res["average_monthly_spending"],
               "runway_months": res["runway_months"]}
    if upper is None:
        rep.skip("idle_cash", tool, "the cash_months target has no target and no max")
    else:
        euro = liquid - D(upper) * avg
        if euro > 0:
            word = "maximum" if upper_key == "max_months" else "target"
            rep.add("idle_cash", euro, tool, "liquid_cash",
                    f"liquid_cash {res['liquid_cash']} - {upper} months x average_monthly_spending "
                    f"{res['average_monthly_spending']}", cash_date,
                    f"Cash in checking and savings ({money(liquid, rep.ccy)}) covers {res['runway_months']} months "
                    f"of spending; {money(q2(euro), rep.ccy)} is more than your {word} of {upper} months "
                    f"(average spending {money(avg, rep.ccy)} a month, data as of {cash_date}).",
                    figures={**figures, upper_key: upper})
    low = target.get("min_months")
    if low is not None:
        short = D(low) * avg - liquid
        if short > 0:
            rep.add("cash_below_minimum", short, tool, "liquid_cash",
                    f"{low} months x average_monthly_spending {res['average_monthly_spending']} - liquid_cash "
                    f"{res['liquid_cash']}", cash_date,
                    f"Cash in checking and savings ({money(liquid, rep.ccy)}) covers {res['runway_months']} months "
                    f"of spending, {money(q2(short), rep.ccy)} short of your minimum of {low} months "
                    f"(data as of {cash_date}).", figures={**figures, "min_months": low})


def check_overlap(rep: Report, res: dict) -> None:
    tool = "allocation.py overlap"
    funds = res.get("funds") or []
    blind = [f for f in funds if not f.get("looked_through")]
    if blind:
        what = ", ".join(sorted(f["fund"] for f in blind)) if rep.named else f"{len(blind)} fund(s)"
        rep.skip("fund_overlap", tool, f"no constituent data for {what}: what they hold cannot be compared "
                                       "(tools/import_fund_holdings.py)")
    value = D(res.get("value_held_by_more_than_one_route") or 0)
    if value > 0:
        rows = res.get("held_by_more_than_one_route") or []
        names = ", ".join(label(r) for r in rows[:3])
        who = f" ({names}{', ...' if len(rows) > 3 else ''})" if rep.named and names else ""
        rep.add("fund_overlap", value, tool, "value_held_by_more_than_one_route", "as reported", data_date(res),
                f"{money(value, rep.ccy)} is held by more than one route, directly and inside funds or in "
                f"several funds: {res['held_by_more_than_one_route_count']} holding(s){who} "
                f"(data as of {data_date(res)}).",
                figures={"holdings": res["held_by_more_than_one_route_count"],
                         "fund_pairs_with_overlap": sum(1 for p in res.get("fund_pairs") or []
                                                        if D(p["overlap_by_weight"]) > 0)})


def check_drift(rep: Report, res: dict) -> None:
    tool = "drift.py"
    if not res.get("rows"):
        rep.skip("drift", tool, "no allocation targets are set (goals_targets.py target set --dimension "
                                "asset_class ...)")
        return
    for r in res.get("outside_band", []):
        band = r.get("amount_to_band") or {}
        if band.get("amount") is None:
            continue
        euro = abs(D(band["amount"]))
        lo = pct(r["min"]) if r.get("min") is not None else "none"
        hi = pct(r["max"]) if r.get("max") is not None else "none"
        rep.add("drift", euro, tool, f"outside_band.bucket={r['bucket']}.amount_to_band.amount", "as reported",
                data_date(res),
                f"{r['bucket']} ({r['dimension'].replace('_', ' ')}) is {pct(r['actual'])} of the {res['basis']}, "
                f"outside your band ({lo} to {hi}): {money(euro, rep.ccy)} {band.get('bucket_is', 'outside the band')} "
                f"(data as of {data_date(res)}).",
                subject=f"{r['dimension']} {r['bucket']}",
                figures={"actual": r["actual"], "min": r.get("min"), "max": r.get("max"),
                         "actual_value": r["actual_value"], "basis_total": res["basis_total"]})


def check_fees(rep: Report, res: dict) -> None:
    year = int(rep.as_of[:4])
    row = next((y for y in res.get("by_year", []) if int(y["year"]) == year), None)
    if row and D(row["fees"]) > 0:
        rep.add("fees", D(row["fees"]), "fees.py", f"by_year.year={year}.fees", "as reported", res["as_of"],
                f"{money(row['fees'], rep.ccy)} in fees booked on investment accounts in {year} up to "
                f"{res['as_of']} (not annualised; fund ongoing charges are not included).",
                figures={"year": year, "fees": row["fees"], "taxes": row["taxes"],
                         "total_share_of_average_value": row.get("total_share_of_average_value")})


def check_fund_costs(rep: Report, res: dict) -> None:
    missing = res.get("funds_without_ter_count") or 0
    if missing:
        rep.skip("fund_costs", "fund_costs.py report", f"{missing} fund(s) have no running cost stored "
                                                       "(tools/fund_costs.py set, from the factsheet)")
    cost = D(res["total_yearly_cost"])
    if cost > 0:
        rep.add("fund_costs", cost, "fund_costs.py report", "total_yearly_cost", "value on the date x the rate, per fund",
                res["as_of"], f"{money(cost, rep.ccy)} a year is taken out inside your funds at today's value (a "
                              f"weighted rate of {D(res['weighted_ter']) * 100:.2f}%); the prices are already net of it.",
                figures={"total_yearly_cost": res["total_yearly_cost"], "weighted_ter": res["weighted_ter"]})


def check_recurring(rep: Report, res: dict) -> None:
    tool = "cashflow.py recurring"
    active = [c for c in res.get("recurring", []) if c.get("status") == "active"]
    if res.get("active_count") and D(res.get("active_annual_cost") or 0) > 0:
        top = max(active, key=lambda c: D(c.get("monthly_cost_base") or 0), default=None)
        largest = f", the largest {top['name']} ({money(top['monthly_cost_base'], rep.ccy)} a month)" \
            if rep.named and top and top.get("monthly_cost_base") is not None else ""
        latest = max((c["last_date"] for c in active), default=res["as_of"])
        rep.add("recurring", D(res["active_annual_cost"]), tool, "active_annual_cost", "as reported", latest,
                f"{res['active_count']} recurring charge(s) cost {money(res['active_annual_cost'], rep.ccy)} a year "
                f"({money(res['active_monthly_cost'], rep.ccy)} a month){largest} (latest charge {latest}).",
                figures={"active_count": res["active_count"], "active_monthly_cost": res["active_monthly_cost"],
                         **({"charges": [{"name": c["name"], "cadence": c["cadence"],
                                          "monthly_cost_base": c.get("monthly_cost_base"),
                                          "last_date": c["last_date"]} for c in active]} if rep.named else {})})
    since = (date.fromisoformat(rep.as_of) - timedelta(days=365)).isoformat()
    for c in active:
        changes = [p for p in c.get("price_changes") or [] if p["date"] >= since]
        if not changes or c.get("monthly_cost_base") is None or D(c["last_amount"]) == 0:
            continue
        last = changes[-1]
        # charges per month = monthly_cost_base / last_amount (in base currency per unit of the charge)
        euro = D(last["change"]) * 12 * D(c["monthly_cost_base"]) / D(c["last_amount"])
        who = c["name"] if rep.named else "A recurring charge"
        rep.add("recurring_price_change", abs(euro), tool,
                f"recurring.key={c['key']}.price_changes" if rep.named else "recurring.price_changes",
                f"change {last['change']} x 12 x monthly_cost_base {c['monthly_cost_base']} / last_amount "
                f"{c['last_amount']}", last["date"],
                f"{who} went from {last['from']} to {last['to']} {c['currency']} on {last['date']} "
                f"({pct(last['change_pct'])}): {money(q2(euro), rep.ccy, signed=True)} a year.",
                subject=c["name"], figures={"from": last["from"], "to": last["to"], "date": last["date"],
                                            "annual_effect": q2(euro)})


def check_uncategorised(rep: Report, res: dict) -> None:
    tool = "cashflow.py summary --months 12"
    total = (res.get("total") or {}).get("uncategorised") or {}
    spending = D(total.get("spending") or 0)
    if spending <= 0:
        return
    months = [m["month"] for m in res.get("months", []) if (m.get("uncategorised") or {}).get("count")]
    span = f"{months[0]} to {months[-1]}" if len(months) > 1 else (months[0] if months else "")
    rep.add("uncategorised", spending, tool, "total.uncategorised.spending", "as reported",
            res.get("data_through") or res["as_of"],
            f"{money(spending, rep.ccy)} of spending in {len(months)} of the last 12 months ({span}) has no "
            f"category ({total.get('count')} transactions, also {money(total.get('income') or 0, rep.ccy)} of "
            f"income), so budgets and the spending split do not see it (data to {res.get('data_through')}).",
            figures={"months": months, "income": total.get("income"), "count": total.get("count")})


def check_manual(rep: Report, res: dict) -> None:
    for it in res.get("items", []):
        if not it.get("stale") or it.get("value_base") is None:
            continue
        euro = abs(D(it["value_base"]))
        rep.stale_assets.add(it["name"])
        kind = "debt" if it.get("is_liability") else "asset"
        who = it["name"] if rep.named else f"A manual {kind} ({it['kind']})"
        real = it.get("real_valuation_date")
        estimate = it.get("method") == INDEX_ESTIMATE
        if estimate and real:          # staleness counts from the real valuation, not from the index estimate
            when = (f"{who} had its last real valuation on {real}, {it['age_days']} days ago; the current value "
                    f"is an index estimate from {it['valued_on']}")
        elif estimate:
            when = (f"{who} has never had a real valuation; the current value is an index estimate from "
                    f"{it['valued_on']}")
        else:
            when = (f"{who} was last valued on {real or it['valued_on']} ({it.get('method')}), "
                    f"{it['age_days']} days ago")
        rep.add("stale_valuation", euro, "manual_asset.py list",
                f"items.id={it['id']}.value_base", "as reported (absolute value)", real or it["valued_on"],
                f"{when}; {money(euro, rep.ccy)} of net worth rests on that value.",
                subject=it["name"], figures={"value_base": it["value_base"], "age_days": it["age_days"],
                                             "valued_on": it["valued_on"], "real_valuation_date": real,
                                             "method": it.get("method")})


def check_budget(rep: Report, res: dict) -> None:
    tool = "budget.py status"
    if not res.get("budgets"):
        rep.skip("over_budget", tool, "no budgets are set (budget.py set --category NAME --monthly AMOUNT)")
        return
    for b in res.get("over_budget", []):
        if b.get("inside_another_budget"):
            continue
        rep.add("over_budget", D(b["over_by"]), tool, f"budgets.category={b['category']}.over_by", "as reported",
                res.get("data_through") or res["as_of"],
                f"{b['category']}: {money(b['spent'], rep.ccy)} spent in {res['month']} against a budget of "
                f"{money(b['monthly_limit'], rep.ccy)}, over by {money(b['over_by'], rep.ccy)} "
                f"(data to {res.get('data_through')}).",
                subject=b["category"], figures={"spent": b["spent"], "monthly_limit": b["monthly_limit"]})


CHECKS = [  # (result key, function, tool label shown when the tool failed, finding kinds it covers)
    ("concentration", check_concentration, "allocation.py concentration", ["concentration"]),
    ("runway", check_runway, "cashflow.py runway", ["idle_cash", "cash_below_minimum"]),
    ("overlap", check_overlap, "allocation.py overlap", ["fund_overlap"]),
    ("drift", check_drift, "drift.py", ["drift"]),
    ("fees", check_fees, "fees.py", ["fees"]),
    ("fund_costs", check_fund_costs, "fund_costs.py report", ["fund_costs"]),
    ("recurring", check_recurring, "cashflow.py recurring", ["recurring", "recurring_price_change"]),
    ("summary", check_uncategorised, "cashflow.py summary", ["uncategorised"]),
    ("manual", check_manual, "manual_asset.py list", ["stale_valuation"]),
    ("budget", check_budget, "budget.py status", ["over_budget"]),
]


def build(db_file: str, as_of: str, level: str = "full", runner=radar_run.run_tool) -> dict:
    results = run_all(db_file, as_of, runner)
    rep = Report(as_of, named=(level == "full"))
    failed = []
    targets, t_err = results["targets"]
    if t_err:
        failed.append({"tool": "goals_targets.py target list", "error": t_err})
    for key, fn, tool, kinds in CHECKS:
        res, err = results[key]
        if err:
            failed.append({"tool": tool, "error": err})
            for k in kinds:
                rep.skip(k, tool, f"the tool failed: {err}")
            continue
        rep.ccy = res.get("base_currency") or rep.ccy
        if key == "concentration":
            if t_err:
                rep.skip("concentration", tool, f"the owner's limits could not be read: {t_err}")
            else:
                fn(rep, res, targets)
        else:
            fn(rep, res)
        # no budgets, or a fund without a rate (already under not_checked): its completeness is beside the point
        if not ((key == "budget" and not res.get("budgets")) or key == "fund_costs"):
            rep.incomplete(tool, res)
    incomplete, rep.gaps = rep.gaps, []           # data_quality's gaps (worst first) go before these
    dq, dq_err = results["data_quality"]
    if dq_err:
        failed.append({"tool": "data_quality.py", "error": dq_err})
        rep.gaps.append({"code": "data_quality_failed", "severity": "high", "tool": "data_quality.py",
                         "data_date": None, "detail": f"the data quality check could not run: {dq_err}",
                         "how_to_fix": "run tools/data_quality.py and read its error"})
    else:
        for i in dq.get("issues", []):
            if i["code"] == "uncategorised" or (i["code"] == "valuation_stale"
                                                 and i.get("subject") in rep.stale_assets):
                continue                          # already a finding with its euro size
            gap = {"code": i["code"], "severity": i["severity"], "tool": "data_quality.py",
                   "data_date": i.get("data_date"), "how_to_fix": i.get("how_to_fix")}
            if rep.named:
                gap.update(subject=i.get("subject"), detail=i.get("detail"))
            if i.get("days_old") is not None:
                gap["days_old"] = i["days_old"]
            rep.gaps.append(gap)
        manual_res = results["manual"][0] or {}
        if not dq.get("accounts") and not (manual_res.get("items") or results["manual"][1]):
            rep.gaps.insert(0, {"code": "no_data", "severity": "high", "tool": "data_quality.py",
                                "data_date": None,
                                "detail": "the ledger has no accounts and no manual assets or debts yet, so there "
                                          "is nothing to check: every finding is missing, not zero",
                                "how_to_fix": "add an account (workflows/onboard_account.md) and import a statement"})
        if dq.get("net_worth_complete") is False:
            rep.gaps.insert(0, {"code": "net_worth_incomplete", "severity": "high", "tool": "data_quality.py",
                                "data_date": dq.get("as_of"),
                                "detail": f"{dq.get('unvalued_items')} holding(s) cannot be valued and are "
                                          "missing from net worth and from every finding below",
                                "how_to_fix": "see the price_missing / fx_missing / valuation_missing gaps"})
    rep.gaps += incomplete
    rep.findings.sort(key=lambda f: (-f["euro"], f["what"], f.get("subject") or "", f["field"]))
    for n, f in enumerate(rep.findings, start=1):
        f["rank"] = n
    return {
        "as_of": as_of, "base_currency": rep.ccy, "level": level,
        "data_gaps": rep.gaps,
        "findings": rep.findings,
        "finding_count": len(rep.findings),
        "largest": ({k: rep.findings[0][k] for k in ("euro", "what", "description")} if rep.findings else None),
        "not_checked": rep.not_checked,
        "withheld_at_this_level": [{"what": w, "count": n, "description": WITHHELD_AT_TOTALS[w].format(n=n),
                                    "reason": "about single holdings or charges: amounts, shares, prices and "
                                              "dates are left out at level totals (ask at full detail)"}
                                   for w, n in sorted(rep.withheld.items())],
        "tools_failed": failed,
        "complete": not failed and not any(g["code"] in ("incomplete", "net_worth_incomplete", "no_data")
                                           for g in rep.gaps),
        "notes": ["Euro sizes are how much money each finding touches, not a cost or a gain. They describe "
                  "the gap against your own limits and targets; none of them says what to buy or sell.",
                  "Findings come from separate tools and can overlap (the same holding can be both above a "
                  "limit and held by more than one route); do not add them up."],
    }


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--as-of", default=db.today(), help="date to check (default: today)")
    p.add_argument("--level", choices=["full", "totals"], default="full",
                   help="totals = no names of accounts, institutions, instruments or counterparties")
    args = p.parse_args(argv)
    as_of = cfc.parse_date(args.as_of, "--as-of")
    db.connect(args.db).close()                                   # fail early, and clearly, without a ledger
    db.emit(build(str(db.db_path(args.db)), as_of, args.level))


if __name__ == "__main__":
    main()
