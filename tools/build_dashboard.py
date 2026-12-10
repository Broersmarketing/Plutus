#!/usr/bin/env python3
"""Build the local dashboard page: one self-contained HTML file that loads nothing from the internet.

Usage: python tools/build_dashboard.py [--as-of YYYY-MM-DD] [--out PATH] [--db PATH]
       python tools/build_dashboard.py --year-review YYYY [--as-of YYYY-MM-DD] [--out PATH] [--db PATH]
Output: JSON with the path written, the totals shown and which sibling tools were available.

--year-review YYYY writes the year-in-review page instead (default outputs/year_review_YYYY.html): the
result of tools/year_review.py drawn in the same visual system, with its gaps at the top. The year of
--as-of itself gives the year to date. The normal dashboard links to the latest year-review file that
sits next to it, when there is one.

The page derives no financial figure itself. Everything it shows is collected here from the valuation
library, the snapshots table and the JSON of the sibling tools (cashflow, allocation, drift, performance,
data_quality), then embedded in the file. A tool that is missing or fails gives a visible "not available"
note in its section, never a made-up number. Default output: outputs/dashboard.html.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import year_review  # noqa: E402
from tools.lib import cashflow_core as cf  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib.valuation import D, ZERO, q2  # noqa: E402

TOOLS = Path(__file__).resolve().parent
TEMPLATE = TOOLS / "lib" / "dashboard_template.html"
YEAR_TEMPLATE = TOOLS / "lib" / "year_review_template.html"
MARK = "/*__DASHBOARD_DATA__*/null"
YEAR_MARK = "/*__YEAR_REVIEW_DATA__*/null"
STYLE_MARK = "/*__SHARED_STYLE__*/"
SCRIPT_MARK = "/*__SHARED_SCRIPT__*/"
SHARED_RE = re.compile(r"/\*@shared\*/\n(.*?)/\*@end\*/", re.S)
STYLE_RE = re.compile(r"<style>\n(.*?)</style>", re.S)
YEAR_FILE_RE = re.compile(r"^year_review_(\d{4})\.html$")


def run_tool(script: str, args: list[str], db_file: str) -> dict:
    """Run a sibling tool and return its JSON, or {'ok': False, 'error': ...} when it is missing or fails."""
    path = TOOLS / script
    if not path.exists():
        return {"ok": False, "error": f"{script} is not installed"}
    try:
        res = subprocess.run([sys.executable, str(path), "--db", db_file, *args],
                             capture_output=True, text=True, timeout=120)
        out = json.loads(res.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        return {"ok": False, "error": f"{script} failed: {type(exc).__name__}"}
    if not out.get("ok", False):
        return {"ok": False, "error": out.get("error", f"{script} reported an error")}
    return out


def month_ends_between(first: str, last: str) -> list[str]:
    return [cf.month_end(m) for m in cf.month_range(cf.month_of(first), cf.month_of(last))
            if cf.month_end(m) <= last]


def history(conn, as_of: str, summary: dict) -> dict:
    """Net worth over time: stored snapshots when there are any, else month ends valued on the fly."""
    rows = conn.execute(
        "SELECT as_of, assets, liabilities, net_worth, breakdown_json FROM snapshots "
        "WHERE as_of <= ? ORDER BY as_of", (as_of,)).fetchall()
    points, stored = [], True
    if len(rows) >= 2:
        for r in rows:
            try:
                by_class = json.loads(r["breakdown_json"]).get("by_asset_class", {})
            except (ValueError, AttributeError):
                by_class = {}
            points.append({"as_of": r["as_of"], "assets": r["assets"], "liabilities": r["liabilities"],
                           "net_worth": r["net_worth"], "by_asset_class": by_class, "complete": True})
    else:
        stored = False
        first = conn.execute(
            "SELECT MIN(d) AS d FROM (SELECT MIN(as_of) AS d FROM balances UNION ALL "
            "SELECT MIN(as_of) FROM positions UNION ALL SELECT MIN(as_of) FROM valuations)").fetchone()["d"]
        if first:
            base = db.base_currency(conn)
            for d in month_ends_between(first, as_of):
                s = valuation.summarize(valuation.holdings(conn, d), base, d)
                points.append({"as_of": d, "assets": s["assets"], "liabilities": s["liabilities"],
                               "net_worth": s["net_worth"], "by_asset_class": s["by_asset_class"],
                               "complete": s["complete"]})
    if not points or points[-1]["as_of"] != as_of:
        points.append({"as_of": as_of, "assets": summary["assets"], "liabilities": summary["liabilities"],
                       "net_worth": summary["net_worth"], "by_asset_class": summary["by_asset_class"],
                       "complete": summary["complete"]})
    return {"points": points, "stored": stored}


def change(points: list[dict]) -> dict | None:
    """Difference between the latest point and the one before it, in total and per asset class."""
    if len(points) < 2:
        return None
    prev, cur = points[-2], points[-1]
    diff = D(cur["net_worth"]) - D(prev["net_worth"])
    classes = sorted(set(prev["by_asset_class"]) | set(cur["by_asset_class"]))
    by_class = [{"asset_class": c,
                 "change": q2(D(cur["by_asset_class"].get(c, 0)) - D(prev["by_asset_class"].get(c, 0)))}
                for c in classes]
    by_class = [r for r in by_class if r["change"] != ZERO]
    by_class.sort(key=lambda r: -abs(r["change"]))
    pct = None
    if D(prev["net_worth"]) != ZERO:
        pct = (diff / abs(D(prev["net_worth"]))).quantize(Decimal("0.0001"))
    return {"since": prev["as_of"], "previous": prev["net_worth"], "change": q2(diff),
            "change_fraction": pct, "by_asset_class": by_class,
            "both_complete": bool(prev.get("complete", True) and cur.get("complete", True))}


def spending_strip(conn, as_of: str) -> list[list]:
    """Every outgoing payment that counts as spending: [date, amount]. No names leave the ledger here."""
    groups = cf.transfer_groups(conn)
    out = []
    for tx in cf.load_transactions(conn, as_of):
        bucket = cf.classify(tx, groups)
        amount = D(tx["amount"])
        if bucket in ("spending", "uncategorised") and amount < ZERO:
            out.append([tx["booked_date"], str(-amount)])
    return out


def radar_alerts(conn, as_of: str) -> list[dict]:
    """The latest run of each Radar, when it triggered."""
    rows = conn.execute(
        "SELECT r.slug, r.run_at, r.as_of, r.message FROM radar_runs r JOIN "
        "(SELECT slug, MAX(id) AS id FROM radar_runs WHERE as_of <= ? GROUP BY slug) m ON m.id = r.id "
        "WHERE r.triggered = 1", (as_of,)).fetchall()
    return [{"slug": r["slug"], "as_of": r["as_of"], "message": r["message"]} for r in rows]


def insight(conn, db_file: str, as_of: str) -> dict:
    """The 'what changed and what is coming' section: every block is another tool's result, unchanged."""
    from datetime import date, timedelta
    day = date.fromisoformat(as_of)
    spans = [("Last 30 days", (day - timedelta(days=30)).isoformat()),
             ("This year", f"{day.year - 1}-12-31")]
    changes = []
    for label, start in spans:
        r = run_tool("net_worth_change.py", ["--from", start, "--to", as_of], db_file)
        keep = ("ok", "error", "from", "to", "net_worth_from", "net_worth_to", "change", "parts", "complete",
                "income_minus_spending_detail", "investment_result_detail")
        r = {k: r.get(k) for k in keep if k in r}
        if isinstance(r.get("investment_result_detail"), dict):
            r["investment_result_detail"].pop("accounts", None)
        changes.append({"label": label, **r})
    a = ["--as-of", as_of]
    history = [{"slug": r["slug"], "as_of": r["as_of"], "alerted": bool(r["alerted"])} for r in conn.execute(
        "SELECT slug, as_of, alerted FROM radar_runs WHERE triggered = 1 AND as_of <= ? ORDER BY as_of DESC, id DESC "
        "LIMIT 12", (as_of,))]
    return {"changes": changes,
            "budget": run_tool("budget.py", ["status", *a], db_file),
            "goals": run_tool("goals_targets.py", ["goal", "progress", *a], db_file),
            "income": run_tool("income.py", a, db_file),
            "dates": run_tool("dates.py", ["list", "--within", "60", *a], db_file),
            "radar_history": history}


def attention(summary, dq, conc, drift, recurring, radars) -> list[dict]:
    """Everything that deserves a look, most serious first. Each item names where it came from."""
    items: list[dict] = []
    for u in summary["unvalued"]:
        items.append({"level": "high", "title": f"{u['label']} could not be valued",
                      "detail": "Missing: " + ", ".join(u["missing"]) + ". It is left out of every total.",
                      "date": summary["as_of"], "source": "valuation", "ref": u["label"]})
    for r in radars:
        if r["message"]:
            items.append({"level": "medium", "title": r["slug"].replace("-", " ").capitalize(),
                          "detail": r["message"], "date": r["as_of"], "source": "Radar", "ref": None})
    if dq.get("ok"):
        for i in dq.get("issues", []):
            items.append({"level": i["severity"], "title": i["subject"][:1].upper() + i["subject"][1:] + ": " + i["code"].replace("_", " "),
                          "detail": i["detail"], "fix": i.get("how_to_fix"), "date": i.get("data_date"),
                          "source": "data quality", "ref": i.get("subject")})
    if conc.get("ok"):
        for p in conc.get("positions_above_threshold", []):
            if p.get("fund_remainder"):
                continue
            items.append({"level": "medium", "title": f"{p['name']} is a large position",
                          "share": p["share_of_portfolio"], "limit": conc.get("threshold"),
                          "amount": p["total_value"], "indirect": p["indirect_value"],
                          "date": conc["as_of"], "source": "concentration", "ref": p.get("symbol") or p["name"],
                          "kind": "concentration"})
    if drift.get("ok"):
        for r in drift.get("outside_band", []):
            items.append({"level": "medium", "title": f"{r['bucket'].replace('_', ' ').capitalize()} is outside its target band",
                          "share": r["actual"], "target": r["target"], "date": drift["as_of"],
                          "source": "targets", "ref": None, "kind": "drift"})
    if recurring.get("ok"):
        for r in recurring.get("with_price_changes", []):
            items.append({"level": "low", "title": f"{r['name']} changed its price",
                          "amount": r.get("last_amount"), "date": r.get("last_date"),
                          "source": "recurring charges", "ref": None, "kind": "price"})
        for r in recurring.get("stopped", []):
            items.append({"level": "low", "title": f"{r['name']} seems to have stopped",
                          "amount": r.get("last_amount"), "date": r.get("last_date"),
                          "source": "recurring charges", "ref": None, "kind": "stopped"})
    order = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda i: order.get(i["level"], 3))
    return items


LINE_KEYS = ("type", "label", "instrument", "symbol", "account", "institution", "account_kind", "asset_class",
             "currency", "quantity", "price", "price_date", "value_base", "cost_basis_base", "data_date",
             "stale", "missing", "is_liability", "sync_method", "valuation_method")


def collect(conn, db_file: str, as_of: str) -> dict:
    base = db.base_currency(conn)
    lines = valuation.holdings(conn, as_of)
    summary = valuation.summarize(lines, base, as_of)
    hist = history(conn, as_of, summary)

    a = ["--as-of", as_of]
    cash = run_tool("cashflow.py", ["summary", *a], db_file)
    recurring = run_tool("cashflow.py", ["recurring", *a], db_file)
    runway = run_tool("cashflow.py", ["runway", *a], db_file)
    alloc = run_tool("allocation.py", ["weights", *a, "--look-through"], db_file)
    conc = run_tool("allocation.py", ["concentration", *a, "--look-through"], db_file)
    drift = run_tool("drift.py", a, db_file)
    perf = run_tool("performance.py", ["--to", as_of], db_file)
    dq = run_tool("data_quality.py", a, db_file)

    returns = {}
    inv_cash = inv_positions = None
    if perf.get("ok"):
        scope = {a["account"] for a in (perf.get("scope") or {}).get("accounts", [])}
        in_scope = [ln for ln in lines if f"{ln['institution']} / {ln['account']}" in scope
                    and ln["value_base"] is not None]
        inv_cash = q2(sum((ln["value_base"] for ln in in_scope if ln["type"] == "cash"), ZERO))
        inv_positions = q2(sum((ln["value_base"] for ln in in_scope if ln["type"] == "position"), ZERO))
        for p in perf.get("positions", []):
            returns[f"{p['account']}|{p['label']}"] = {"gain": p.get("unrealised_gain"),
                                                       "return": p.get("unrealised_return")}
        perf = {k: perf.get(k) for k in ("ok", "from", "to", "days", "start_value", "end_value",
                                         "net_external_flows", "gain", "money_weighted_return",
                                         "time_weighted_return", "risk", "income", "costs", "warnings")}
        for key in ("money_weighted_return", "time_weighted_return"):
            if isinstance(perf.get(key), dict):
                perf[key] = {k: v for k, v in perf[key].items() if k in ("xirr_annualised", "return_over_period",
                                                                         "annualised", "reason", "observations")}
    if alloc.get("ok"):
        alloc = {"ok": True, "portfolio_value": alloc.get("portfolio_value"), "by": {
            k: alloc["by"].get(k, []) for k in ("asset_class", "currency", "country")},
            "top_holdings": alloc.get("top_holdings", []), "funds": alloc.get("funds", [])}
    if dq.get("ok"):
        dq_out = {"ok": True, "status": dq.get("status"), "issue_counts": dq.get("issue_counts"),
                  "accounts": dq.get("accounts", []), "issues": dq.get("issues", [])}
    else:
        dq_out = dq

    kinds = {r["kind"] for r in conn.execute("SELECT DISTINCT kind FROM import_log")}
    synthetic = kinds == {"seed"}  # a ledger that only ever saw the demo seed

    holdings = []
    for ln in lines:
        row = {k: ln.get(k) for k in LINE_KEYS}
        row["account"] = f"{ln['institution']} / {ln['account']}" if ln["type"] != "manual" else ln["account"]
        r = returns.get(f"{ln['institution']} / {ln['account']}|{ln['label']}")
        row["gain"] = r["gain"] if r else None
        row["return"] = r["return"] if r else None
        holdings.append(row)

    return {
        "meta": {"as_of": as_of, "base_currency": base, "generated_at": db.now_utc(),
                 "synthetic": synthetic},
        "invested": None if inv_cash is None else {"positions": inv_positions, "cash": inv_cash,
                                                    "total": q2(inv_positions + inv_cash)},
        "summary": summary,
        "holdings": holdings,
        "history": hist,
        "change": change(hist["points"]),
        "cash": cash, "recurring": recurring, "runway": runway,
        "strip": spending_strip(conn, as_of),
        "alloc": alloc, "drift": drift, "perf": perf, "dq": dq_out,
        "insight": insight(conn, db_file, as_of),
        "attention": attention(summary, dq, conc, drift, recurring, radar_alerts(conn, as_of)),
    }


def embed(data: dict) -> str:
    """The data as script text. No "<" survives, so no bank description can open a comment or close the
    script."""
    return (json.dumps(data, cls=db._Encoder, ensure_ascii=False).replace("<", "\\u003c")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def write_page(out: Path, html: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    try:
        out.chmod(0o600)
    except OSError:
        pass


def latest_year_review(folder: Path) -> dict | None:
    """The newest year_review_YYYY.html next to the dashboard, for a link in its footer."""
    years = sorted(int(m.group(1)) for f in folder.glob("year_review_*.html") if (m := YEAR_FILE_RE.match(f.name)))
    if not years:
        return None
    return {"file": f"year_review_{years[-1]}.html", "label": str(years[-1])}


def year_review_page(conn, db_file: str, year: int, as_of: str, dashboard: str | None) -> tuple[str, dict]:
    """The year-review page: its own template, with the dashboard's styles and shared script regions copied
    in, so both pages are one visual system (themes, the hide-amounts switch, tables, charts, tooltip)."""
    for t in (TEMPLATE, YEAR_TEMPLATE):
        if not t.exists():
            db.fail(f"template missing: {t}")
    dash = TEMPLATE.read_text(encoding="utf-8")
    page = YEAR_TEMPLATE.read_text(encoding="utf-8")
    style, shared = STYLE_RE.search(dash), SHARED_RE.findall(dash)
    if not style or not shared or any(m not in page for m in (YEAR_MARK, STYLE_MARK, SCRIPT_MARK)):
        db.fail("a template has lost its markers (style, shared script regions or data marker)")
    review = year_review.review(conn, db_file, year, as_of)
    kinds = {r["kind"] for r in conn.execute("SELECT DISTINCT kind FROM import_log")}
    data = {"meta": {"as_of": review["as_of"], "base_currency": review["base_currency"],
                     "generated_at": db.now_utc(), "synthetic": kinds == {"seed"}, "dashboard": dashboard},
            "review": review}
    html = (page.replace(STYLE_MARK, style.group(1)).replace(SCRIPT_MARK, "".join(shared))
            .replace(YEAR_MARK, embed(data)))
    return html, review


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today(), help="date of the figures (default: today)")
    p.add_argument("--out", help="output file (default: outputs/dashboard.html, or outputs/year_review_YYYY.html)")
    p.add_argument("--year-review", type=int, metavar="YYYY",
                   help="write the year-in-review page for this calendar year instead of the dashboard")
    args = p.parse_args()
    out_dir = Path(os.environ.get("PLUTUS_OUTPUT_DIR") or db.ROOT / "outputs")
    conn = db.connect(args.db)
    if args.year_review is not None:
        as_of = cf.parse_date(args.as_of, "--as-of")
        out = Path(args.out) if args.out else out_dir / f"year_review_{args.year_review}.html"
        link = "dashboard.html" if (out.parent / "dashboard.html").exists() else None
        html, r = year_review_page(conn, str(db.db_path(args.db)), args.year_review, as_of, link)
        write_page(out, html)
        db.emit({"path": str(out), "year": r["year"], "label": r["label"], "as_of": r["as_of"],
                 "base_currency": r["base_currency"], "complete": r["complete"],
                 "incomplete_blocks": r["incomplete_blocks"],
                 "gaps": [g["code"] for g in r["gaps"]],
                 "net_worth_change": (r["net_worth"] or {}).get("change"),
                 "income": r["cash_flow"]["income"], "spending": r["cash_flow"]["spending"],
                 "kept": r["cash_flow"]["kept"]})
        return
    if not TEMPLATE.exists():
        db.fail(f"template missing: {TEMPLATE}")
    data = collect(conn, str(db.db_path(args.db)), args.as_of)
    template = TEMPLATE.read_text(encoding="utf-8")
    if MARK not in template:
        db.fail("template has no data marker")
    out = Path(args.out) if args.out else out_dir / "dashboard.html"
    data["meta"]["year_review"] = latest_year_review(out.parent)
    write_page(out, template.replace(MARK, embed(data)))
    db.emit({"path": str(out), "as_of": args.as_of, "base_currency": data["meta"]["base_currency"],
             "net_worth": data["summary"]["net_worth"], "complete": data["summary"]["complete"],
             "attention_items": len(data["attention"]), "holdings": len(data["holdings"]),
             "history_points": len(data["history"]["points"]), "history_stored": data["history"]["stored"],
             "tools": {k: bool(isinstance(data[k], dict) and data[k].get("ok")) for k in
                       ("cash", "recurring", "runway", "alloc", "drift", "perf", "dq")}})


if __name__ == "__main__":
    main()
