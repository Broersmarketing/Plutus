#!/usr/bin/env python3
"""Learn from one stretch of market history, then check what was learned against the years that followed.

Usage:
  python tools/history_check.py fetch --symbol ^SP500TR --from 1999-12-01 [--out .tmp/history/sp500tr.csv]
  python tools/history_check.py split --csv FILE --train-from 2006-01-01 --split 2016-01-01 --to 2026-01-01
  python tools/history_check.py walk  --csv FILE [--train-years 10] [--horizon-years 5] [--step-months 12]

The question it answers: "if I had set my return and risk assumptions from the past N years, would the
range they imply have contained what actually happened next?" That is the honest version of training on
one decade and validating on the next, and it is the test that matters here, because the scenario tools
(monte_carlo.py, plan.py, fi_date.py) are only as good as the assumptions you give them.
fetch  downloads public daily closes for one symbol from Yahoo Finance into a CSV (date,close). Only the
       symbol is sent. Use a total-return or accumulating series if you can (^SP500TR, an accumulating ETF):
       a price index leaves dividends out. Nothing is written to the ledger.
split  estimates, from the month-end closes between --train-from and --split, the two numbers monte_carlo.py
       asks for (expected annual return and volatility), builds the range that model gives for the period
       --split to --to, and shows where the real outcome fell in it.
walk   does the same from many starting points (every --step-months), each time learning from the
       --train-years before it and looking --horizon-years ahead, and reports how often the outcome landed
       inside the 5-95% and the 25-75% range. A well-calibrated range holds about 90% and 50% of them.
What it is not: a forecast, and not evidence that the next ten years will resemble any past ten. Returns
are nominal and in the currency of the series (no inflation, no exchange rate, no costs, no tax). The
starting points of walk overlap, so they are not independent tests: read the counts as a description.
Output: JSON, labelled "history check, not a forecast".
"""
from __future__ import annotations

import argparse
import csv
import math
import statistics
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import fetch_prices  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db  # noqa: E402

LABEL = "history check, not a forecast"
PCTS = {"p5": -1.6448536, "p25": -0.6744898, "p50": 0.0, "p75": 0.6744898, "p95": 1.6448536}
MIN_TRAIN_MONTHS = 24


def rnd(x: float | None, n: int = 6) -> float | None:
    return None if x is None or not math.isfinite(x) else round(x, n)


def read_month_ends(path: str) -> list[tuple[str, float]]:
    """(YYYY-MM, last close of that month), oldest first. A month without a close is simply absent."""
    last: dict[str, tuple[str, float]] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                d, c = (row.get("date") or "").strip(), (row.get("close") or "").strip()
                try:
                    date.fromisoformat(d)
                    value = float(c)
                except ValueError:
                    continue
                if value > 0 and (d[:7] not in last or d > last[d[:7]][0]):
                    last[d[:7]] = (d, value)
    except OSError as e:
        db.fail(f"cannot read {path}: {e}")
    if len(last) < MIN_TRAIN_MONTHS:
        db.fail(f"{path} holds {len(last)} usable months; a column 'date' and a column 'close' are needed")
    return [(m, last[m][1]) for m in sorted(last)]


def learn(closes: list[float]) -> dict | None:
    """The two assumptions of monte_carlo.py from month-end closes: expected annual return (arithmetic) and
    volatility (standard deviation of the annual log return), plus the monthly numbers behind them."""
    if len(closes) < MIN_TRAIN_MONTHS + 1:
        return None
    r = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    m, s = statistics.fmean(r), statistics.stdev(r)
    sigma = s * math.sqrt(12)
    return {"months": len(r), "mean_monthly_log_return": m, "volatility": sigma,
            "expected_annual_return": math.exp(12 * m + sigma * sigma / 2) - 1,
            "median_annual_return": math.exp(12 * m) - 1}


def band(fit: dict, months: int) -> dict:
    """Growth multiples the lognormal model gives over `months`, at the usual percentiles."""
    mean = fit["mean_monthly_log_return"] * months
    sd = fit["volatility"] * math.sqrt(months / 12)
    return {k: math.exp(mean + z * sd) for k, z in PCTS.items()}


def position(fit: dict, months: int, multiple: float) -> float | None:
    """Where the real outcome sits in the model's range, as a share (0.5 = exactly the median)."""
    sd = fit["volatility"] * math.sqrt(months / 12)
    if sd == 0:
        return None
    z = (math.log(multiple) - fit["mean_monthly_log_return"] * months) / sd
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def window(series: list[tuple[str, float]], first: str, last: str) -> list[tuple[str, float]]:
    return [(m, c) for m, c in series if first <= m <= last]


def one_test(series, train_first: str, split: str, end: str) -> dict | None:
    train = window(series, train_first, split)
    after = window(series, split, end)
    fit = learn([c for _, c in train])
    if fit is None or len(after) < 2 or train[-1][0] != split or after[-1][0] != end:
        return None
    months = len(after) - 1
    multiple = after[-1][1] / after[0][1]
    b = band(fit, months)
    seen = learn([c for _, c in after]) if months >= MIN_TRAIN_MONTHS else None
    return {
        "learned_from": {"from": train[0][0], "to": split, "months": fit["months"],
                         "expected_annual_return": rnd(fit["expected_annual_return"]), "volatility": rnd(fit["volatility"])},
        "checked_on": {"from": split, "to": end, "months": months},
        "range_the_model_gave": {k: rnd(v, 4) for k, v in b.items()},
        "what_happened": {"growth_multiple": rnd(multiple, 4), "annualised_return": rnd(multiple ** (12 / months) - 1),
                          "volatility": rnd(seen["volatility"]) if seen else None,
                          "position_in_range": rnd(position(fit, months, multiple), 4)},
        "inside_5_to_95": b["p5"] <= multiple <= b["p95"], "inside_25_to_75": b["p25"] <= multiple <= b["p75"],
    }


def cmd_fetch(args) -> dict:
    start = core.parse_date(args.start, "--from")
    end = core.parse_date(args.to, "--to") if args.to else db.today()
    epoch = lambda d: int(time.mktime(date.fromisoformat(d).timetuple()))  # noqa: E731
    status, body = fetch_prices.http_get_yahoo(args.symbol, {"period1": epoch(start), "period2": epoch(end) + 86400,
                                                             "interval": "1d", "events": "div,split"})
    if status != 200:
        db.fail(f"Yahoo answered HTTP {status} for {args.symbol}")
    try:
        meta, rows, _ = fetch_prices.parse_yahoo(body, int(time.time()))
    except Exception as e:  # noqa: BLE001
        db.fail(f"the answer for {args.symbol} could not be read: {type(e).__name__}")
    if not rows:
        db.fail(f"no prices came back for {args.symbol}")
    safe = "".join(ch if ch.isalnum() else "_" for ch in args.symbol).strip("_").lower()
    out = Path(args.out) if args.out else db.ROOT / ".tmp" / "history" / f"{safe}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "close"])
        w.writerows((d, str(c)) for d, c in rows)
    return {"label": LABEL, "symbol": args.symbol, "name": meta.get("name"), "currency": meta.get("currency"),
            "rows": len(rows), "first_date": rows[0][0], "last_date": rows[-1][0], "csv": str(out),
            "source": "Yahoo Finance public chart data: not an official feed; closes as traded, unadjusted for dividends",
            "note": "A price index leaves dividends out. Prefer a total-return index or an accumulating fund."}


def cmd_split(args) -> dict:
    series = read_month_ends(args.csv)
    first, split, end = (core.parse_date(x, n)[:7] for x, n in ((args.train_from, "--train-from"), (args.split, "--split"),
                                                                 (args.to, "--to")))
    # "2016-01-01" means the close of December 2015: step back to the last finished month
    first, split, end = (core.add_months(m, -1) for m in (first, split, end))
    if not first < split < end:
        db.fail("the dates must be in order: --train-from before --split before --to")
    res = one_test(series, first, split, end)
    if res is None:
        db.fail(f"the series has no month-end close for {split} or {end}, or fewer than {MIN_TRAIN_MONTHS} months to "
                f"learn from (it runs from {series[0][0]} to {series[-1][0]})")
    pos = res["what_happened"]["position_in_range"]
    return {"label": LABEL, "csv": args.csv, **res,
            "reading": ("The outcome was inside the middle half of the range." if res["inside_25_to_75"] else
                        "The outcome was inside the 5-95% range but outside its middle half." if res["inside_5_to_95"] else
                        "The outcome was OUTSIDE the 5-95% range the earlier years implied.")
            + (f" It sat at the {pos * 100:.0f}th percentile." if pos is not None else ""),
            "notes": notes()}


def cmd_walk(args) -> dict:
    series = read_month_ends(args.csv)
    if args.train_years < 2 or args.horizon_years < 1 or args.step_months < 1:
        db.fail("--train-years must be at least 2, --horizon-years and --step-months at least 1")
    months = [m for m, _ in series]
    tests = []
    split = core.add_months(months[0], args.train_years * 12)
    while core.add_months(split, args.horizon_years * 12) <= months[-1]:
        res = one_test(series, core.add_months(split, -args.train_years * 12), split,
                       core.add_months(split, args.horizon_years * 12))
        if res:
            tests.append(res)
        split = core.add_months(split, args.step_months)
    if not tests:
        db.fail(f"the series ({months[0]} to {months[-1]}) is too short for {args.train_years} years of learning "
                f"plus {args.horizon_years} years of checking")
    n = len(tests)
    in90, in50 = sum(t["inside_5_to_95"] for t in tests), sum(t["inside_25_to_75"] for t in tests)
    below = sum(1 for t in tests if t["what_happened"]["growth_multiple"] < t["range_the_model_gave"]["p5"])
    return {"label": LABEL, "csv": args.csv, "series": {"from": months[0], "to": months[-1]},
            "setup": {"train_years": args.train_years, "horizon_years": args.horizon_years, "step_months": args.step_months},
            "tests": n,
            "inside_5_to_95": {"count": in90, "share": rnd(in90 / n, 4), "a_calibrated_range_holds": 0.9},
            "inside_25_to_75": {"count": in50, "share": rnd(in50 / n, 4), "a_calibrated_range_holds": 0.5},
            "outside": {"below_p5": below, "above_p95": n - in90 - below},
            "by_start": [{"split": t["checked_on"]["from"], "to": t["checked_on"]["to"],
                          "assumed_return": t["learned_from"]["expected_annual_return"],
                          "assumed_volatility": t["learned_from"]["volatility"],
                          "realised_annualised_return": t["what_happened"]["annualised_return"],
                          "position_in_range": t["what_happened"]["position_in_range"],
                          "inside_5_to_95": t["inside_5_to_95"]} for t in tests],
            "notes": notes() + ["The starting points overlap, so these are not independent tests. With few of them, "
                                "a share can sit far from 0.9 by chance alone."]}


def notes() -> list[str]:
    return ["History check, not a forecast: it shows how a range built from past years would have fared. It does "
            "not say the coming years will look like any of them.",
            "Nominal returns in the currency of the series: no inflation, exchange rate, costs or tax.",
            "The assumptions are estimated the way monte_carlo.py reads them: expected annual return (arithmetic) "
            "and the standard deviation of the annual log return, from month-end closes."]


def main() -> None:
    p = db.ToolParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("fetch", help="download a public price series to a CSV")
    s.add_argument("--symbol", required=True)
    s.add_argument("--from", dest="start", required=True)
    s.add_argument("--to")
    s.add_argument("--out")
    s = sub.add_parser("split", help="learn from one period, check on the next")
    s.add_argument("--csv", required=True)
    s.add_argument("--train-from", required=True)
    s.add_argument("--split", required=True)
    s.add_argument("--to", required=True)
    s = sub.add_parser("walk", help="the same from many starting points")
    s.add_argument("--csv", required=True)
    s.add_argument("--train-years", type=int, default=10)
    s.add_argument("--horizon-years", type=int, default=5)
    s.add_argument("--step-months", type=int, default=12)
    args = p.parse_args()
    db.emit({"fetch": cmd_fetch, "split": cmd_split, "walk": cmd_walk}[args.cmd](args))


if __name__ == "__main__":
    main()
