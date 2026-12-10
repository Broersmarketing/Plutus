"""tools/history_check.py on series whose answer can be worked out by hand. No network."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def series(path: Path, monthly_log_returns: list[float], start=(2000, 1)) -> Path:
    y, m, price, rows = start[0], start[1], 100.0, ["date,close"]
    rows.append(f"{y}-{m:02d}-28,{price!r}")
    for r in monthly_log_returns:
        m += 1
        if m > 12:
            y, m = y + 1, 1
        price *= math.exp(r)
        rows.append(f"{y}-{m:02d}-15,{price * 0.5!r}")            # an earlier day in the month must be ignored
        rows.append(f"{y}-{m:02d}-28,{price!r}")
    path.write_text("\n".join(rows) + "\n")
    return path


def run(tmp_path, *args, ok=True):
    env = {**os.environ, "PLUTUS_RUN_LOG": str(tmp_path / "log.jsonl")}
    proc = subprocess.run([sys.executable, str(ROOT / "tools" / "history_check.py"), *args], capture_output=True,
                          text=True, env=env)
    out = json.loads(proc.stdout)
    assert out["ok"] is ok, out
    return out


def test_a_steady_series_is_learned_exactly_and_the_outcome_sits_on_the_median(tmp_path):
    r = math.log(2) / 12                                       # doubles every year, no noise
    csv = series(tmp_path / "s.csv", [r] * 60)                 # January 2000 .. January 2005
    out = run(tmp_path, "split", "--csv", str(csv), "--train-from", "2000-02-01", "--split", "2003-02-01",
              "--to", "2005-02-01")
    # learned from the closes of January 2000 to January 2003: 36 months, 100% a year, no volatility
    assert out["learned_from"] == {"from": "2000-01", "to": "2003-01", "months": 36,
                                   "expected_annual_return": pytest.approx(1.0), "volatility": 0.0}
    # two more years of doubling: 4 times the starting value, and the model's whole range is that one number
    assert out["what_happened"]["growth_multiple"] == pytest.approx(4.0)
    assert out["range_the_model_gave"]["p5"] == out["range_the_model_gave"]["p95"] == pytest.approx(4.0)
    assert out["what_happened"]["annualised_return"] == pytest.approx(1.0) and out["label"] == "history check, not a forecast"


def test_volatility_and_the_range_follow_the_formulas(tmp_path):
    a = 0.05
    train = [a, -a] * 12                                       # 24 months: mean 0
    after = [0.02] * 12                                        # then a calm year: +24% in logs
    csv = series(tmp_path / "s.csv", train + after)
    out = run(tmp_path, "split", "--csv", str(csv), "--train-from", "2000-02-01", "--split", "2002-02-01",
              "--to", "2003-02-01")
    # sample standard deviation of 24 values of +-0.05 around 0: 0.05 x sqrt(24/23); annual: x sqrt(12)
    sigma = a * math.sqrt(24 / 23) * math.sqrt(12)
    assert out["learned_from"]["volatility"] == pytest.approx(sigma, abs=1e-6)
    assert out["learned_from"]["expected_annual_return"] == pytest.approx(math.exp(sigma ** 2 / 2) - 1, abs=1e-6)
    # one year ahead, median 1.0, 95th percentile exp(1.6448536 x sigma)
    assert out["range_the_model_gave"]["p50"] == pytest.approx(1.0, abs=1e-4)
    assert out["range_the_model_gave"]["p95"] == pytest.approx(math.exp(1.6448536 * sigma), abs=1e-4)
    # what happened: exp(0.24) = 1.2712; z = 0.24 / sigma -> its place in the range
    z = 0.24 / sigma
    assert out["what_happened"]["growth_multiple"] == pytest.approx(math.exp(0.24), abs=1e-4)
    assert out["what_happened"]["position_in_range"] == pytest.approx(0.5 * (1 + math.erf(z / math.sqrt(2))), abs=1e-4)
    assert out["inside_5_to_95"] is (math.exp(0.24) <= math.exp(1.6448536 * sigma))


def test_walk_counts_how_often_the_range_held_and_a_regime_change_breaks_it(tmp_path):
    calm = [0.01, -0.005] * 36                                 # six quiet years
    crash = [-0.15] * 12                                       # then a year the quiet years never showed
    csv = series(tmp_path / "s.csv", calm + crash)
    out = run(tmp_path, "walk", "--csv", str(csv), "--train-years", "2", "--horizon-years", "1")
    # splits at January 2002, 2003, 2004, 2005 (calm year follows: inside) and January 2006 (the crash: outside)
    assert out["tests"] == 5 and out["inside_5_to_95"]["count"] == 4 and out["outside"] == {"below_p5": 1, "above_p95": 0}
    assert [t["inside_5_to_95"] for t in out["by_start"]] == [True, True, True, True, False]
    assert out["by_start"][-1]["position_in_range"] < 0.001
    assert any("not independent" in n for n in out["notes"])
    run(tmp_path, "walk", "--csv", str(csv), "--train-years", "10", "--horizon-years", "5", ok=False)
    run(tmp_path, "split", "--csv", str(csv), "--train-from", "2003-01-01", "--split", "2002-01-01",
        "--to", "2004-01-01", ok=False)
