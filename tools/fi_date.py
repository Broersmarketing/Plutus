#!/usr/bin/env python3
"""Financial-independence date: when invested assets reach annual spending / withdrawal rate.

Usage: python tools/fi_date.py --assets 120000 --monthly-saving 1500 --annual-spending 30000
           --real-return 0.04 --withdrawal-rate 0.035 [--as-of YYYY-MM-DD] [--max-years 60]
       python tools/fi_date.py --from-ledger [--spending-months 12] --monthly-saving 1500
           --real-return 0.04 --withdrawal-rate 0.035 [--as-of YYYY-MM-DD] [--db PATH]
--from-ledger fills the assets (invested assets from the valuation) and the annual spending (average
of the last complete months of transactions); an explicit --assets or --annual-spending still wins.
The return, the withdrawal rate and the monthly saving are always given by the caller.
Model: no randomness. Assets grow by (1 + return)^(1/12) each month and the saving is added at the
end of the month; everything is in today's money (real terms), so spending stays constant.
Output: JSON model result. The target amount, the month it is reached, a table per year, and the same
date with the return one percentage point lower and higher. A projection, not a forecast.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, quant_ledger  # noqa: E402

STATEMENT = ("Model result, not a forecast. The date follows mechanically from the assumed return, withdrawal "
             "rate, saving and spending; a constant return every year is a simplification and real returns vary.")


def money(x: float) -> str:
    return f"{float(x):.2f}"


def project(assets: float, monthly_saving: float, target: float, real_return: float, max_years: int) -> dict:
    """Month-by-month projection. Returns months until assets >= target (None if not within max_years)
    and the value at the end of each year."""
    g = (1.0 + real_return) ** (1.0 / 12.0)
    tol = target * 1e-12
    v = float(assets)
    months = 0 if v >= target - tol else None
    year_end = [v]
    for m in range(1, max_years * 12 + 1):
        v = v * g + monthly_saving
        if months is None and v >= target - tol:
            months = m
        if m % 12 == 0:
            year_end.append(v)
    return {"months": months, "year_end": year_end}


def describe(months: int | None, as_of: str) -> dict:
    if months is None:
        return {"reached": False, "months": None, "years": None, "date": None, "year": None}
    label = quant_ledger.add_months_label(as_of, months)
    return {"reached": True, "months": months, "years": round(months / 12.0, 1), "date": label,
            "year": int(label[:4])}


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--assets", type=float, help="current invested assets, today's money")
    p.add_argument("--annual-spending", type=float, help="yearly spending to be covered, today's money")
    p.add_argument("--monthly-saving", type=float, required=True, help="amount invested each month")
    p.add_argument("--real-return", type=float, required=True, help="assumed annual real return, e.g. 0.04")
    p.add_argument("--withdrawal-rate", type=float, required=True, help="assumed withdrawal rate, e.g. 0.035")
    p.add_argument("--from-ledger", action="store_true", help="fill assets and spending from the ledger")
    p.add_argument("--spending-months", type=int, default=12,
                   help="months of transactions to average for --from-ledger (default 12)")
    p.add_argument("--as-of", default=db.today(), help="start date of the projection (default: today)")
    p.add_argument("--max-years", type=int, default=60, help="stop the projection after this many years (default 60)")
    args = p.parse_args()

    for name in ("assets", "annual_spending", "monthly_saving", "real_return", "withdrawal_rate"):
        value = getattr(args, name)
        if value is not None and not math.isfinite(value):
            db.fail(f"--{name.replace('_', '-')} must be a finite number")
    if not 0 < args.withdrawal_rate <= 1:
        db.fail("--withdrawal-rate must be a fraction between 0 and 1, e.g. 0.035")
    if args.real_return - 0.01 <= -1:
        db.fail("--real-return must be greater than -0.99 so that the one-point-lower case is still valid")
    if args.monthly_saving < 0:
        db.fail("--monthly-saving must be zero or more")
    if not 1 <= args.max_years <= 100:
        db.fail("--max-years must be between 1 and 100")
    if args.spending_months < 1:
        db.fail("--spending-months must be 1 or more")

    assets, spending = args.assets, args.annual_spending
    sources = {"assets": "given as argument", "annual_spending": "given as argument"}
    ledger: dict = {}
    warnings: list[str] = []
    if args.from_ledger:
        conn = db.connect(args.db)
        if assets is None:
            sv = quant_ledger.start_value(conn, args.as_of, "invested")
            assets = float(sv["value"])
            ledger["assets"] = sv
            sources["assets"] = f"ledger: invested assets on {args.as_of}"
            if not sv["complete"]:
                warnings.append("invested assets leave out holdings without a price or FX rate; see from_ledger.assets.unvalued")
            if sv["stale"]:
                warnings.append("invested assets use stale data for some holdings; see from_ledger.assets.stale")
        if spending is None:
            sp = quant_ledger.average_spending(conn, args.as_of, args.spending_months)
            if not sp["ok"]:
                db.fail(f"cannot derive spending from the ledger: {sp['reason']}; give --annual-spending")
            del sp["ok"]
            spending = float(sp["annual"])
            ledger["spending"] = sp
            sources["annual_spending"] = (f"ledger: average of {sp['months_used']} month(s), "
                                          f"{sp['window_start']} to {sp['window_end']}, times 12")
            warnings.extend(sp["warnings"])
    if assets is None or spending is None:
        db.fail("give --assets and --annual-spending, or --from-ledger to read them from the ledger")
    if assets < 0:
        db.fail("assets must be zero or more")
    if spending <= 0:
        db.fail("annual spending must be greater than zero")

    target = spending / args.withdrawal_rate
    base = project(assets, args.monthly_saving, target, args.real_return, args.max_years)
    result = describe(base["months"], args.as_of)

    last_year = args.max_years if base["months"] is None else max(1, math.ceil(base["months"] / 12))
    table = []
    for y in range(last_year + 1):
        value = base["year_end"][y]
        table.append({
            "year": y,
            "date": quant_ledger.add_months_label(args.as_of, 12 * y),
            "assets": money(value),
            "progress_pct": round(value / target * 100, 1),
            "income_at_withdrawal_rate": money(value * args.withdrawal_rate),
            "reached": value >= target * (1 - 1e-12),
        })

    sensitivity = []
    for delta in (-0.01, 0.0, 0.01):
        r = round(args.real_return + delta, 10)
        months = project(assets, args.monthly_saving, target, r, args.max_years)["months"]
        sensitivity.append({"real_return": r, **describe(months, args.as_of)})

    if not result["reached"]:
        warnings.append(f"the target is not reached within {args.max_years} years on these assumptions")
    out = {
        "kind": "model_result",
        "model": "deterministic compound growth",
        "statement": STATEMENT,
        "as_of": args.as_of,
        "target_amount": money(target),
        "fi": result,
        "gap_today": money(max(target - assets, 0.0)),
        "progress_pct_today": round(assets / target * 100, 1),
        "sensitivity_return": sensitivity,
        "table": table,
        "assumptions": {
            "assets": money(assets),
            "annual_spending": money(spending),
            "monthly_saving": money(args.monthly_saving),
            "real_return": args.real_return,
            "withdrawal_rate": args.withdrawal_rate,
            "sources": sources,
            "target_formula": "annual spending / withdrawal rate",
            "growth": "(1 + real return)^(1/12) per month, saving added at the end of each month",
            "terms": "real (today's money): spending and saving keep today's buying power",
            "not_modelled": "taxes on withdrawals, state pension or other income, changing spending or saving, market swings",
            "max_years": args.max_years,
        },
        "warnings": warnings,
    }
    if ledger:
        out["from_ledger"] = ledger
    db.emit(out)


if __name__ == "__main__":
    main()
