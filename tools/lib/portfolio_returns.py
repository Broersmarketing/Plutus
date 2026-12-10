"""Return statistics for tools/performance.py: XIRR, chained time-weighted return, drawdown, volatility.

These are statistics, so they work in floats (see tools/README.md); money stays in Decimal in the tool.
"""
from __future__ import annotations

import math
from datetime import date


def days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _npv(rate: float, flows: list[tuple[float, float]]) -> float:
    return sum(cf * (1.0 + rate) ** (-t) for t, cf in flows)


def xirr(cash_flows: list[tuple[str, float]]) -> tuple[float | None, str | None]:
    """Annual rate r with sum(cf_i / (1+r)^(days_i/365)) = 0. Returns (rate, None) or (None, reason).

    Sign convention: money put in is negative, money taken out and the end value are positive.
    Solved by bracketing on a fixed grid and bisection, so the result is deterministic. When several
    rates solve the equation, the one closest to zero is returned.
    """
    flows = [(d, cf) for d, cf in cash_flows if cf != 0]
    if len(flows) < 2:
        return None, "needs at least two non-zero cash flows"
    if not (any(cf < 0 for _, cf in flows) and any(cf > 0 for _, cf in flows)):
        return None, "cash flows must contain both money in and money out"
    t0 = min(d for d, _ in flows)
    timed = [(days(t0, d) / 365.0, cf) for d, cf in flows]
    if max(t for t, _ in timed) == 0:
        return None, "all cash flows are on the same day"
    grid = [-0.999999, -0.9999, -0.999, -0.99, -0.95, -0.9, -0.8, -0.7, -0.6, -0.5, -0.4, -0.3, -0.2, -0.1,
            -0.05, 0.0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0, 100.0, 1e3, 1e4,
            1e6, 1e9]
    vals = []
    for r in grid:
        try:
            vals.append(_npv(r, timed))
        except OverflowError:
            vals.append(math.nan)
    brackets = []
    for i in range(len(grid) - 1):
        a, b = vals[i], vals[i + 1]
        if math.isnan(a) or math.isnan(b):
            continue
        if a == 0:
            return grid[i], None
        if a * b < 0:
            brackets.append((grid[i], grid[i + 1]))
    if not brackets:
        return None, "no rate between -99.9999% and +1e9 solves the cash flows"
    lo, hi = min(brackets, key=lambda br: min(abs(br[0]), abs(br[1])))
    flo = _npv(lo, timed)
    for _ in range(200):
        mid = (lo + hi) / 2.0
        fmid = _npv(mid, timed)
        if fmid == 0:
            return mid, None
        if flo * fmid < 0:
            hi = mid
        else:
            lo, flo = mid, fmid
    return (lo + hi) / 2.0, None


def chain(points: list[dict]) -> dict:
    """Time-weighted return over valuation points [{date, value, flows}], flows = net external flows
    booked after the previous point up to and including this one (0 for the first point).

    Each sub-period uses the Modified Dietz return (V_end - V_start - flows) / (V_start + weighted flows),
    where a point's "weighted" is the sum of each flow times the share of the sub-period it was invested
    (a deposit on the first day counts almost fully, one on the last day hardly at all). Without
    "weighted", flows are taken at the end of the sub-period. A sub-period whose average capital is not
    positive, or that lost more than everything, makes the whole chain undefined.
    """
    periods, index, series = [], 1.0, []
    reason = None
    if points:
        series.append((points[0]["date"], 1.0))
    for prev, cur in zip(points, points[1:]):
        v0, v1, f = prev["value"], cur["value"], cur["flows"]
        basis, r = "flows at end", None
        wf = cur.get("weighted")
        capital = v0 + (wf if wf is not None else 0.0)
        if wf is not None and capital > 0:
            basis, r = "Modified Dietz (flows weighted by days invested)", (v1 - v0 - f) / capital
        elif v0 > 0:
            r = (v1 - f) / v0 - 1.0
        elif v0 == 0 and f > 0:
            basis, r = "flows at start (nothing was invested before)", v1 / f - 1.0
        elif v0 == 0 and f == 0 and v1 == 0:
            basis, r = "nothing invested", 0.0
        else:
            reason = reason or (f"sub-period {prev['date']} to {cur['date']} cannot be measured "
                                f"(start value {v0}, flows {f})")
        if r is not None and r < -1.0:
            reason = reason or f"sub-period {prev['date']} to {cur['date']} lost more than everything invested"
        periods.append({"from": prev["date"], "to": cur["date"], "start_value": v0, "flows": f,
                        "end_value": v1, "return": None if r is None else round(r, 6), "assumption": basis,
                        "_r": r, "_invested": basis != "nothing invested"})
        if r is not None and reason is None:
            index *= 1.0 + r
            series.append((cur["date"], index))
    return {"periods": periods, "twr": None if reason or len(points) < 2 else index - 1.0,
            "reason": reason if reason else ("needs at least two valuation dates" if len(points) < 2 else None),
            "index": series}


def max_drawdown(index: list[tuple[str, float]]) -> dict | None:
    """Largest fall from a peak of the return index, as a negative fraction (0.0 = never below a peak)."""
    if len(index) < 2:
        return None
    peak_date, peak = index[0]
    worst = {"drawdown": 0.0, "peak_date": None, "trough_date": None}
    for d, v in index:
        if v > peak:
            peak_date, peak = d, v
        dd = v / peak - 1.0 if peak > 0 else 0.0
        if dd < worst["drawdown"]:
            worst = {"drawdown": dd, "peak_date": peak_date, "trough_date": d}
    return worst


def volatility(periods: list[dict]) -> dict | None:
    """Sample standard deviation of the sub-period returns, annualised with the average sub-period length."""
    used = [p for p in periods if p["_r"] is not None and p["_invested"]]
    if len(used) < 2:
        return None
    rs = [p["_r"] for p in used]
    mean = sum(rs) / len(rs)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / (len(rs) - 1))
    avg_days = sum(days(p["from"], p["to"]) for p in used) / len(used)
    return {"per_period": sd, "annualised": sd * math.sqrt(365.0 / avg_days) if avg_days > 0 else None,
            "returns_used": len(rs), "average_period_days": round(avg_days, 1)}
