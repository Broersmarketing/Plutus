#!/usr/bin/env python3
"""Monte Carlo projection of a goal or a retirement pot, in today's money (real terms).

Usage: python tools/monte_carlo.py run --start-value 50000 --monthly-contribution 800 --years 20
           --real-return 0.04 --volatility 0.15 [--contribution-growth 0.01] [--target 600000]
           [--trials 10000] [--seed 42]
       python tools/monte_carlo.py run --from-ledger invested|net_worth [--as-of YYYY-MM-DD] [--goal NAME]
           --monthly-withdrawal 2500 --years 30 --real-return 0.035 --volatility 0.12 [--db PATH]
       python tools/monte_carlo.py sensitivity <same arguments> [--return-step 0.01] [--vol-step 0.05]
           [--returns 0.02,0.04,0.06] [--vols 0.10,0.15,0.20]
The expected return and the volatility are always given by the caller; the tool never picks them.
Model: monthly steps, lognormal returns, the contribution or withdrawal happens at the end of each
month and steps up once a year by --contribution-growth. A pot that cannot pay a withdrawal is
depleted and stays at zero. Same arguments and same --seed give exactly the same output.
Output: JSON model result. Percentiles of the end value (5/25/50/75/95), probability of reaching the
target, for withdrawals the probability of not running out, the percentile path by year, and the
assumptions block. Results depend entirely on the return and volatility assumptions.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, quant_ledger  # noqa: E402

DEFAULT_SEED = 42
DEFAULT_TRIALS = 10000
MAX_TRIALS = 200000
MAX_YEARS = 100
PCTS = (5, 25, 50, 75, 95)
STATEMENT = ("Model result, not a forecast. Every number here follows from the expected return and the "
             "volatility that were assumed; change those assumptions and the result changes. Real markets "
             "do not follow this model exactly (returns are not lognormal, bad years cluster).")


def money(x: float) -> str:
    """Model money as a 2-decimal string, the same shape other tools use for money."""
    return f"{float(x):.2f}"


def simulate(start: float, monthly: float, years: int, mu: float, sigma: float, growth: float,
             trials: int, seed: int) -> dict:
    """Run the simulation. monthly > 0 is a contribution, < 0 a withdrawal. Returns raw numpy results.

    Monthly log return ~ Normal(m, s^2) with s = sigma / sqrt(12) and m = ln(1 + mu) / 12 - s^2 / 2,
    so the EXPECTED growth over a year is exactly 1 + mu and sigma is the standard deviation of the
    annual log return. With sigma = 0 every month grows by (1 + mu)^(1/12).
    """
    rng = np.random.Generator(np.random.PCG64(seed))
    s = sigma / math.sqrt(12.0)
    m = math.log1p(mu) / 12.0 - s * s / 2.0
    v = np.full(trials, float(start), dtype=np.float64)
    alive = np.ones(trials, dtype=bool)
    yearly = np.empty((years + 1, trials), dtype=np.float64)
    yearly[0] = v
    depleted_share = [0.0]
    contributed = 0.0
    for month in range(years * 12):
        flow = monthly * (1.0 + growth) ** (month // 12)
        z = rng.standard_normal(trials)
        v = v * np.exp(m + s * z) + flow
        if flow < 0:
            alive &= v > -1e-9  # the withdrawal could not be paid in full: depleted for good
            v = np.where(alive, np.maximum(v, 0.0), 0.0)
        contributed += flow
        if (month + 1) % 12 == 0:
            yearly[(month + 1) // 12] = v
            depleted_share.append(float(1.0 - alive.mean()))
    return {"yearly": yearly, "end": yearly[years], "alive": alive, "depleted_share": depleted_share,
            "net_flow": contributed}


def summarise(sim: dict, target: float | None, withdrawing: bool, with_path: bool = True) -> dict:
    end = sim["end"]
    trials = end.size
    p = np.percentile(end, PCTS)
    out = {"end_value": {**{f"p{q}": money(x) for q, x in zip(PCTS, p)}, "mean": money(end.mean())}}
    if target is not None:
        prob = float((end >= target * (1 - 1e-12)).mean())
        out["target"] = {"amount": money(target), "probability_reached": round(prob, 4),
                         "std_error": round(math.sqrt(prob * (1 - prob) / trials), 4)}
    if withdrawing:
        prob = float(sim["alive"].mean())
        out["withdrawal"] = {"probability_not_depleted": round(prob, 4),
                             "std_error": round(math.sqrt(prob * (1 - prob) / trials), 4),
                             "meaning": "share of trials in which every withdrawal over the whole period was paid in full"}
    if with_path:
        table = np.percentile(sim["yearly"], PCTS, axis=1)
        path = []
        for y in range(sim["yearly"].shape[0]):
            row = {"year": y, **{f"p{q}": money(table[i][y]) for i, q in enumerate(PCTS)}}
            if withdrawing:
                row["share_depleted"] = round(sim["depleted_share"][y], 4)
            path.append(row)
        out["path_by_year"] = path
    return out


def _float_list(text: str, name: str) -> list[float]:
    try:
        values = [float(x) for x in text.split(",") if x.strip()]
    except ValueError:
        db.fail(f"{name} must be a comma-separated list of numbers, e.g. 0.02,0.04,0.06")
    if not values:
        db.fail(f"{name} is empty")
    return values


def resolve_inputs(args) -> dict:
    """Validate arguments and read the ledger when asked. Returns the plain numbers the model needs."""
    if (args.start_value is None) == (args.from_ledger is None):
        db.fail("give exactly one of --start-value or --from-ledger invested|net_worth")
    if args.monthly_contribution is not None and args.monthly_withdrawal is not None:
        db.fail("give --monthly-contribution or --monthly-withdrawal, not both")
    if args.monthly_withdrawal is not None and args.monthly_withdrawal < 0:
        db.fail("--monthly-withdrawal is a positive amount")
    monthly = -args.monthly_withdrawal if args.monthly_withdrawal is not None else (args.monthly_contribution or 0.0)
    if not 1 <= args.years <= MAX_YEARS:
        db.fail(f"--years must be between 1 and {MAX_YEARS}")
    if not 1 <= args.trials <= MAX_TRIALS:
        db.fail(f"--trials must be between 1 and {MAX_TRIALS}")
    if args.seed < 0:
        db.fail("--seed must be zero or a positive whole number")
    if args.contribution_growth <= -1:
        db.fail("--contribution-growth must be greater than -1")
    if args.goal and args.target is not None:
        db.fail("give --target or --goal, not both")
    for name in ("start_value", "monthly_contribution", "monthly_withdrawal", "real_return", "volatility",
                 "contribution_growth", "target"):
        value = getattr(args, name)
        if value is not None and not math.isfinite(value):
            db.fail(f"--{name.replace('_', '-')} must be a finite number")

    ledger = None
    target = args.target
    goal = None
    if args.from_ledger or args.goal:
        conn = db.connect(args.db)
        if args.from_ledger:
            ledger = quant_ledger.start_value(conn, args.as_of, args.from_ledger)
            start = float(ledger["value"])
        if args.goal:
            row = conn.execute("SELECT * FROM goals WHERE name = ?", (args.goal,)).fetchone()
            if row is None:
                db.fail(f"no goal named '{args.goal}'",
                        available=[r["name"] for r in conn.execute("SELECT name FROM goals ORDER BY name")])
            base = db.base_currency(conn)
            if row["currency"] != base:
                db.fail(f"goal '{args.goal}' is in {row['currency']}, the ledger base currency is {base}; give --target")
            target = float(row["target_amount"])
            goal = {"name": row["name"], "target_amount": row["target_amount"], "currency": row["currency"],
                    "target_date": row["target_date"]}
    if not args.from_ledger:
        start = args.start_value
    if start < 0:
        db.fail(f"the start value is negative ({money(start)}); the model needs a start value of zero or more")
    if target is not None and target <= 0:
        db.fail("the target must be greater than zero")
    return {"start": float(start), "monthly": float(monthly), "target": target, "ledger": ledger, "goal": goal}


def check_market(mu: float, sigma: float) -> None:
    if mu <= -1:
        db.fail(f"expected return {mu} must be greater than -1")
    if sigma < 0:
        db.fail(f"volatility {sigma} must be zero or more")


def assumptions(args, inp: dict, mu: float | None, sigma: float | None) -> dict:
    out = {
        "start_value": money(inp["start"]),
        "start_value_source": (f"ledger: {inp['ledger']['basis']} on {inp['ledger']['as_of']}"
                               if inp["ledger"] else "given as argument"),
        "monthly_flow": money(inp["monthly"]),
        "monthly_flow_meaning": "positive = contribution, negative = withdrawal; paid at the end of each month",
        "annual_step_up_of_flow": args.contribution_growth,
        "years": args.years,
        "trials": args.trials,
        "seed": args.seed,
        "terms": "real (today's money): the return is after inflation, so amounts keep today's buying power",
        "return_model": "lognormal monthly steps, independent from month to month, constant over time",
        "volatility_meaning": "standard deviation of the annual log return",
        "expected_return_meaning": "arithmetic mean of the annual real return",
        "not_modelled": "taxes, fees, changing allocation, fat tails, runs of bad years, changes in spending",
        "numpy_version": np.__version__,
    }
    if mu is not None:
        out["expected_real_return"] = mu
        out["volatility"] = sigma
        out["implied_median_annual_return"] = round(math.exp(math.log1p(mu) - sigma * sigma / 2.0) - 1.0, 6)
    return out


def ledger_block(inp: dict) -> dict:
    out = {}
    if inp["ledger"]:
        out["from_ledger"] = inp["ledger"]
    if inp["goal"]:
        out["goal"] = inp["goal"]
    return out


def warnings_for(inp: dict) -> list[str]:
    w = []
    if inp["ledger"] and not inp["ledger"]["complete"]:
        w.append("the start value leaves out holdings without a price or FX rate; see from_ledger.unvalued")
    if inp["ledger"] and inp["ledger"]["stale"]:
        w.append("the start value uses stale data for some holdings; see from_ledger.stale")
    return w


def cmd_run(args) -> None:
    inp = resolve_inputs(args)
    check_market(args.real_return, args.volatility)
    sim = simulate(inp["start"], inp["monthly"], args.years, args.real_return, args.volatility,
                   args.contribution_growth, args.trials, args.seed)
    out = {
        "kind": "model_result",
        "model": "monte_carlo_lognormal",
        "statement": STATEMENT,
        "assumptions": assumptions(args, inp, args.real_return, args.volatility),
        "total_net_flow": money(sim["net_flow"]),
        **summarise(sim, inp["target"], inp["monthly"] < 0),
        **ledger_block(inp),
        "warnings": warnings_for(inp),
    }
    db.emit(out)


def cmd_sensitivity(args) -> None:
    inp = resolve_inputs(args)
    if args.return_step <= 0 or args.vol_step <= 0:
        db.fail("--return-step and --vol-step must be greater than zero")
    returns = (_float_list(args.returns, "--returns") if args.returns else
               [round(args.real_return + k * args.return_step, 10) for k in (-1, 0, 1)])
    vols = (_float_list(args.vols, "--vols") if args.vols else
            sorted({round(max(args.volatility + k * args.vol_step, 0.0), 10) for k in (-1, 0, 1)}))
    if len(returns) * len(vols) > 49:
        db.fail("the grid is limited to 49 cells")
    grid = []
    for mu in returns:
        for sigma in vols:
            check_market(mu, sigma)
            sim = simulate(inp["start"], inp["monthly"], args.years, mu, sigma, args.contribution_growth,
                           args.trials, args.seed)
            res = summarise(sim, inp["target"], inp["monthly"] < 0, with_path=False)
            cell = {"expected_real_return": mu, "volatility": sigma,
                    "is_base_case": mu == args.real_return and sigma == args.volatility,
                    "end_value": res["end_value"]}
            if "target" in res:
                cell["probability_target_reached"] = res["target"]["probability_reached"]
            if "withdrawal" in res:
                cell["probability_not_depleted"] = res["withdrawal"]["probability_not_depleted"]
            grid.append(cell)
    out = {
        "kind": "model_result",
        "model": "monte_carlo_lognormal_sensitivity",
        "statement": STATEMENT,
        "assumptions": {**assumptions(args, inp, None, None),
                        "base_case": {"expected_real_return": args.real_return, "volatility": args.volatility},
                        "grid_note": "every cell reuses the same seed, so cells differ only through the assumptions"},
        "returns": returns,
        "volatilities": vols,
        "grid": grid,
        **ledger_block(inp),
        "warnings": warnings_for(inp),
    }
    if inp["target"] is not None:
        out["target"] = money(inp["target"])
    db.emit(out)


def add_model_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--db", default=argparse.SUPPRESS, help="path to the ledger (only read with --from-ledger/--goal)")
    p.add_argument("--start-value", type=float, help="start value in today's money")
    p.add_argument("--from-ledger", choices=["invested", "net_worth"],
                   help="take the start value from the ledger: invested assets or net worth")
    p.add_argument("--as-of", default=db.today(), help="valuation date for --from-ledger (default: today)")
    p.add_argument("--monthly-contribution", type=float, help="amount added each month (negative = withdrawal)")
    p.add_argument("--monthly-withdrawal", type=float, help="amount taken out each month (positive number)")
    p.add_argument("--years", type=int, required=True, help="length of the projection in whole years")
    p.add_argument("--real-return", type=float, required=True, help="expected annual real return, e.g. 0.04")
    p.add_argument("--volatility", type=float, required=True, help="annual volatility, e.g. 0.15")
    p.add_argument("--contribution-growth", type=float, default=0.0,
                   help="yearly real step-up of the contribution or withdrawal (default 0)")
    p.add_argument("--target", type=float, help="target amount in today's money")
    p.add_argument("--goal", help="read the target amount from the goals table by name")
    p.add_argument("--trials", type=int, default=DEFAULT_TRIALS, help=f"number of trials (default {DEFAULT_TRIALS})")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"random seed (default {DEFAULT_SEED})")


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="one projection")
    add_model_args(run)
    run.set_defaults(func=cmd_run)
    sens = sub.add_parser("sensitivity", help="rerun across a grid of return and volatility assumptions")
    add_model_args(sens)
    sens.add_argument("--return-step", type=float, default=0.01, help="grid step for the return (default 0.01)")
    sens.add_argument("--vol-step", type=float, default=0.05, help="grid step for the volatility (default 0.05)")
    sens.add_argument("--returns", help="explicit comma-separated returns, replaces the +/- step grid")
    sens.add_argument("--vols", help="explicit comma-separated volatilities, replaces the +/- step grid")
    sens.set_defaults(func=cmd_sensitivity)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
