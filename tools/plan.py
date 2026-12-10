#!/usr/bin/env python3
"""Plans with life events: what a pot does under a monthly saving, dated events and assumptions you give.

Usage:
  python tools/plan.py set --name "Stay" --monthly-saving 1200 [--notes "..."]
  python tools/plan.py event add --plan "Buy 2029" --name "Down payment" --month 2029-06 --kind one_off --amount -60000
  python tools/plan.py event add --plan "Buy 2029" --name "Child" --month 2028-01 --kind monthly_change --amount -400
  python tools/plan.py event delete --plan "Buy 2029" --name "Child"
  python tools/plan.py list | delete --name "Stay"
  python tools/plan.py run --plan "Stay" --years 20 --real-return 0.04 --volatility 0.15
         (--from-ledger invested|net_worth | --start-value 50000) [--target 600000] [--trials 10000] [--seed 42]
         [--as-of YYYY-MM-DD]
  python tools/plan.py compare --plan "Stay" --plan "Buy 2029" <the same assumptions as run>
  (every subcommand also takes --db PATH)

A plan stores what YOU intend: a monthly saving (negative = a withdrawal) and events.
  one_off         the amount is added to the pot (+) or taken from it (-) at the end of that month
  monthly_change  from that month on the monthly saving changes by the amount (+ more, - less)
What the pot earns is never stored: --real-return and --volatility are given on every run, in today's
money, and repeated in the output. The engine is the one of tools/monte_carlo.py: monthly steps, lognormal
returns, flows at the end of each month, a fixed seed. Month 1 is the month after --as-of. An event before
that is in the past and ignored; one after the horizon is listed and ignored. A pot that cannot pay an
outflow is empty from then on, and the output gives the share of trials in which every outflow was paid.
compare runs the plans on the SAME random paths, so the difference between them comes only from the plans.
Output: JSON model result, labelled "model result, not a forecast". It never says which plan to choose.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import monte_carlo as mc  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, quant_ledger  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

KINDS = ("one_off", "monthly_change")
money = mc.money


def plan_row(conn, name: str):
    row = conn.execute("SELECT * FROM plans WHERE name = ? COLLATE NOCASE", (name.strip(),)).fetchone()
    if row is None:
        db.fail(f"no plan called {name!r}", plans=[r["name"] for r in conn.execute("SELECT name FROM plans ORDER BY name")])
    return row


def events_of(conn, plan_id: int) -> list:
    return conn.execute("SELECT * FROM plan_events WHERE plan_id = ? ORDER BY month, name", (plan_id,)).fetchall()


def view(conn, row) -> dict:
    return {"name": row["name"], "monthly_saving": money(float(row["monthly_saving"])), "notes": row["notes"],
            "events": [{"name": e["name"], "month": e["month"], "kind": e["kind"], "amount": money(float(e["amount"]))}
                       for e in events_of(conn, row["id"])]}


def cmd_set(conn, args) -> dict:
    name = args.name.strip()
    if not name:
        db.fail("--name cannot be empty")
    saving = ru.cli_decimal(args.monthly_saving, "--monthly-saving")
    old = conn.execute("SELECT * FROM plans WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    if old:
        conn.execute("UPDATE plans SET monthly_saving = ?, notes = COALESCE(?, notes) WHERE id = ?",
                     (str(saving), args.notes, old["id"]))
    else:
        conn.execute("INSERT INTO plans(name, monthly_saving, notes, created_at) VALUES (?,?,?,?)",
                     (name, str(saving), args.notes, db.now_utc()))
    conn.commit()
    return {"action": "updated" if old else "created", "plan": view(conn, plan_row(conn, name))}


def cmd_event(conn, args) -> dict:
    plan = plan_row(conn, args.plan)
    name = args.name.strip()
    if not name:
        db.fail("--name cannot be empty")
    if args.action == "delete":
        n = conn.execute("DELETE FROM plan_events WHERE plan_id = ? AND name = ? COLLATE NOCASE",
                         (plan["id"], name)).rowcount
        conn.commit()
        if not n:
            db.fail(f"plan {plan['name']!r} has no event called {name!r}")
        return {"action": "event deleted", "plan": view(conn, plan)}
    if not args.month or not args.kind or args.amount is None:
        db.fail("event add needs --month, --kind and --amount")
    month = core.parse_month(args.month, "--month")
    amount = ru.cli_decimal(args.amount, "--amount")
    if amount == 0:
        db.fail("--amount must not be zero")
    old = conn.execute("SELECT id FROM plan_events WHERE plan_id = ? AND name = ? COLLATE NOCASE",
                       (plan["id"], name)).fetchone()
    if old:                                   # "Child" and "child" are one event, as with plan names
        conn.execute("UPDATE plan_events SET name = ?, month = ?, kind = ?, amount = ? WHERE id = ?",
                     (name, month, args.kind, str(amount), old["id"]))
    else:
        conn.execute("INSERT INTO plan_events(plan_id, name, month, kind, amount) VALUES (?,?,?,?,?)",
                     (plan["id"], name, month, args.kind, str(amount)))
    conn.commit()
    return {"action": "event saved", "plan": view(conn, plan)}


def cmd_delete(conn, args) -> dict:
    plan = plan_row(conn, args.name)
    conn.execute("DELETE FROM plan_events WHERE plan_id = ?", (plan["id"],))
    conn.execute("DELETE FROM plans WHERE id = ?", (plan["id"],))
    conn.commit()
    return {"action": "deleted", "name": plan["name"]}


def flows_for(conn, plan, as_of: str, years: int) -> tuple[np.ndarray, list[dict]]:
    """Net flow at the end of each of years*12 months, and what happened to every event."""
    months = years * 12
    flows = np.full(months, float(plan["monthly_saving"]), dtype=np.float64)
    first = core.add_months(core.month_of(as_of), 1)
    used = []
    for e in events_of(conn, plan["id"]):
        idx = (int(e["month"][:4]) - int(first[:4])) * 12 + int(e["month"][5:7]) - int(first[5:7])
        row = {"name": e["name"], "month": e["month"], "kind": e["kind"], "amount": money(float(e["amount"]))}
        if idx < 0:
            row["applied"] = f"no: it lies before the first month of the projection ({first})"
        elif idx >= months:
            row["applied"] = "no: it lies after the horizon"
        else:
            row["applied"] = "yes"
            if e["kind"] == "one_off":
                flows[idx] += float(e["amount"])
            else:
                flows[idx:] += float(e["amount"])
        used.append(row)
    return flows, used


def simulate(start: float, flows: np.ndarray, mu: float, sigma: float, trials: int, seed: int) -> dict:
    """The model of tools/monte_carlo.py with a different flow every month."""
    rng = np.random.Generator(np.random.PCG64(seed))
    s = sigma / math.sqrt(12.0)
    m = math.log1p(mu) / 12.0 - s * s / 2.0
    v = np.full(trials, float(start), dtype=np.float64)
    alive = np.ones(trials, dtype=bool)
    years = flows.size // 12
    yearly = np.empty((years + 1, trials), dtype=np.float64)
    yearly[0] = v
    depleted = [0.0]
    for month, flow in enumerate(flows):
        z = rng.standard_normal(trials)
        v = v * np.exp(m + s * z) + flow
        if flow < 0:
            alive &= v > -1e-9
        v = np.where(alive, np.maximum(v, 0.0), 0.0)
        if (month + 1) % 12 == 0:
            yearly[(month + 1) // 12] = v
            depleted.append(float(1.0 - alive.mean()))
    return {"yearly": yearly, "end": yearly[years], "alive": alive, "depleted_share": depleted,
            "net_flow": float(flows.sum())}


def inputs(conn, args) -> dict:
    as_of = core.parse_date(args.as_of, "--as-of")
    if (args.start_value is None) == (args.from_ledger is None):
        db.fail("give exactly one of --start-value or --from-ledger invested|net_worth")
    if not 1 <= args.years <= mc.MAX_YEARS:
        db.fail(f"--years must be between 1 and {mc.MAX_YEARS}")
    if not 1 <= args.trials <= mc.MAX_TRIALS:
        db.fail(f"--trials must be between 1 and {mc.MAX_TRIALS}")
    if args.seed < 0:
        db.fail("--seed must be zero or a positive whole number")
    for label, value in (("--real-return", args.real_return), ("--volatility", args.volatility),
                         ("--start-value", args.start_value), ("--target", args.target)):
        if value is not None and not math.isfinite(value):
            db.fail(f"{label} must be a finite number")
    if args.target is not None and args.target <= 0:
        db.fail("--target must be greater than zero")
    mc.check_market(args.real_return, args.volatility)
    ledger = None
    if args.from_ledger:
        ledger = quant_ledger.start_value(conn, as_of, args.from_ledger)
        start = float(ledger["value"])
    else:
        start = args.start_value
    if start < 0:
        db.fail(f"the start value is negative ({mc.money(start)}): a pot cannot start below zero in this model")
    return {"as_of": as_of, "start": start, "ledger": ledger, "goal": None}


def run_plan(conn, args, inp: dict, name: str) -> tuple[dict, dict]:
    plan = plan_row(conn, name)
    flows, events = flows_for(conn, plan, inp["as_of"], args.years)
    sim = simulate(inp["start"], flows, args.real_return, args.volatility, args.trials, args.seed)
    res = mc.summarise(sim, args.target, bool((flows < 0).any()))
    if "withdrawal" in res:
        res["outflows"] = res.pop("withdrawal")
        res["outflows"]["meaning"] = "share of trials in which every outflow of the plan was paid in full"
        res["outflows"]["rule"] = ("a trial in which an outflow could not be paid ends there: the pot stays at "
                                   "zero and later savings are not counted, so its end value is 0.00 even "
                                   "when total_net_flow is positive")
    return {"plan": plan["name"], "monthly_saving": money(float(plan["monthly_saving"])), "events": events,
            "total_net_flow": money(sim["net_flow"]), **res}, sim


def assumptions(args, inp: dict) -> dict:
    return {
        "start_value": money(inp["start"]),
        "start_value_source": (f"ledger: {inp['ledger']['basis']} on {inp['ledger']['as_of']}" if inp["ledger"]
                               else "given as argument"),
        "first_month": core.add_months(core.month_of(inp["as_of"]), 1), "years": args.years,
        "expected_real_return": args.real_return, "volatility": args.volatility,
        "trials": args.trials, "seed": args.seed,
        "terms": "real (today's money): the return is after inflation; savings and events are in today's money",
        "return_model": "lognormal monthly steps, independent from month to month, constant over time",
        "flows": "the monthly saving and every event happen at the end of their month",
        "not_modelled": "taxes, fees, fat tails, runs of bad years, a saving that changes with your income",
        "source_of_assumptions": "--real-return and --volatility: given by you on this run, not stored",
    }


def cmd_run(conn, args) -> dict:
    if len(args.plan) != 1:
        db.fail("run takes one --plan; use compare for several")
    inp = inputs(conn, args)
    result, _ = run_plan(conn, args, inp, args.plan[0])
    out = {"kind": "model_result", "model": "plan_monte_carlo_lognormal", "statement": mc.STATEMENT,
           "assumptions": assumptions(args, inp), **result, "warnings": mc.warnings_for(inp)}
    if inp["ledger"]:
        out["from_ledger"] = inp["ledger"]
    return out


def cmd_compare(conn, args) -> dict:
    if len(args.plan) < 2:
        db.fail("compare needs at least two --plan names")
    if len({p.strip().lower() for p in args.plan}) != len(args.plan):
        db.fail("each --plan may be given once")
    inp = inputs(conn, args)
    results, sims = [], []
    for name in args.plan:
        r, sim = run_plan(conn, args, inp, name)
        r.pop("path_by_year", None)
        results.append(r)
        sims.append(sim)
    base = sims[0]["end"]
    pairs = []
    for r, sim in zip(results[1:], sims[1:]):
        diff = sim["end"] - base
        p = np.percentile(diff, mc.PCTS)
        pairs.append({"plan": r["plan"], "minus": results[0]["plan"],
                      "end_value_difference": {f"p{q}": money(x) for q, x in zip(mc.PCTS, p)},
                      "share_of_trials_ending_higher": round(float((diff > 0).mean()), 4)})
    out = {"kind": "model_result", "model": "plan_monte_carlo_lognormal_compare", "statement": mc.STATEMENT,
           "assumptions": {**assumptions(args, inp),
                           "same_paths": "every plan is run on the same random paths (same seed), so differences "
                                         "come from the plans alone"},
           "plans": results, "differences": pairs, "warnings": mc.warnings_for(inp),
           "note": "No recommendation. A plan that ends with less money may still be the one you want: the "
                   "events are things you get for that money. The differences hold only under these assumptions."}
    if inp["ledger"]:
        out["from_ledger"] = inp["ledger"]
    return out


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set", help="create or change a plan")
    core.add_common(s, as_of=False)
    s.add_argument("--name", required=True)
    s.add_argument("--monthly-saving", required=True, help="today's money; negative = a withdrawal")
    s.add_argument("--notes")
    s = sub.add_parser("event", help="add or delete an event of a plan")
    s.add_argument("action", choices=("add", "delete"))
    core.add_common(s, as_of=False)
    s.add_argument("--plan", required=True)
    s.add_argument("--name", required=True)
    s.add_argument("--month", help="YYYY-MM")
    s.add_argument("--kind", choices=KINDS)
    s.add_argument("--amount", help="signed amount in today's money")
    s = sub.add_parser("list", help="show the stored plans")
    core.add_common(s, as_of=False)
    s = sub.add_parser("delete", help="remove a plan and its events")
    core.add_common(s, as_of=False)
    s.add_argument("--name", required=True)
    for name in ("run", "compare"):
        s = sub.add_parser(name, help="project one plan" if name == "run" else "project several plans on the same paths")
        core.add_common(s)
        s.add_argument("--plan", action="append", required=True)
        s.add_argument("--years", type=int, required=True)
        s.add_argument("--real-return", type=float, required=True, help="expected annual real return (0.04)")
        s.add_argument("--volatility", type=float, required=True, help="annual volatility (0.15)")
        s.add_argument("--start-value", type=float)
        s.add_argument("--from-ledger", choices=("invested", "net_worth"))
        s.add_argument("--target", type=float)
        s.add_argument("--trials", type=int, default=mc.DEFAULT_TRIALS)
        s.add_argument("--seed", type=int, default=mc.DEFAULT_SEED)
    args = p.parse_args()
    conn = db.connect(args.db)
    db.init_schema(conn)          # creates the plan tables in a ledger made before this tool existed
    if args.cmd == "list":
        db.emit({"plans": [view(conn, r) for r in conn.execute("SELECT * FROM plans ORDER BY name")]})
    else:
        db.emit({"set": cmd_set, "event": cmd_event, "delete": cmd_delete, "run": cmd_run,
                 "compare": cmd_compare}[args.cmd](conn, args))


if __name__ == "__main__":
    main()
