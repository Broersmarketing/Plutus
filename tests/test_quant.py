"""Tests for the scenario tools: stress_test.py, monte_carlo.py, fi_date.py.

Every expected value is worked out by hand in a comment. Demo ledger (tests/fixtures/seed_demo.py) on
2026-09-30, base EUR:
  cash      Checking 14106.64 + Savings 22700.00 + Brokerage 930.64 + Spot 0.00 = 37737.28
  WLD  etf     136 x 112.00            = 15232.00
  ACME equity   10 x 280.00 USD / 1.12 =  2500.00
  NLCO equity   60 x  55.00            =  3300.00
  BTC  crypto  0.1 x 74000.00          =  7400.00
  Home 420000.00, mortgage -257500.00, credit card -61.30
  net worth = 486169.28 - 257561.30 = 228607.98
  invested assets = 15232 + 2500 + 3300 + 7400 = 28432.00
  WLD look-through: ACME 10% (US, Technology), NLCO 2% (NL, Financials), Rest of US 58%,
                    Rest of Europe 20%, Rest of Asia 10% -- all equity, weights add up to 1.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools.lib import db  # noqa: E402

AS_OF = "2026-09-30"
NOW = "2026-10-01T00:00:00Z"


@pytest.fixture(autouse=True)
def _private_run_log(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.delenv("PLUTUS_DB", raising=False)


@pytest.fixture
def demo(tmp_path) -> str:
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    return str(path)


def raw(tool: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "tools" / tool), *args],
                          capture_output=True, text=True, env=os.environ.copy())


def run(tool: str, *args: str) -> dict:
    proc = raw(tool, *args)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def run_fail(tool: str, *args: str) -> dict:
    proc = raw(tool, *args)
    assert proc.returncode != 0
    out = json.loads(proc.stdout)
    assert out["ok"] is False
    return out


def mini_ledger(path) -> "db.sqlite3.Connection":
    """Empty ledger with one bank, one broker and a source row (id 1)."""
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    db.start_source(conn, "seed", "test_quant.py", "synthetic")
    conn.execute("INSERT INTO institutions(id, name, kind, country, created_at) VALUES (1, 'TestBank', 'bank', 'NL', ?)", (NOW,))
    conn.execute("INSERT INTO institutions(id, name, kind, country, created_at) VALUES (2, 'TestBroker', 'broker', 'NL', ?)", (NOW,))
    return conn


def add_account(conn, acc_id, inst, name, kind, currency="EUR"):
    conn.execute("INSERT INTO accounts(id, institution_id, name, kind, currency, created_at) VALUES (?,?,?,?,?,?)",
                 (acc_id, inst, name, kind, currency, NOW))


def positions_by_label(out: dict) -> dict:
    return {p["label"]: p for p in out["positions"]}


# ---------------------------------------------------------------- stress test

def test_stress_list_needs_no_ledger(tmp_path):
    out = run("stress_test.py", "--list", "--db", str(tmp_path / "missing.db"))
    keys = {s["key"] for s in out["scenarios"]}
    assert {"equities_down_30", "equities_down_50_property_down_15", "usd_down_15_vs_eur", "crypto_down_70",
            "rates_shock_bonds_down_10"} <= keys
    for s in out["scenarios"]:
        assert s["hypothetical"] is True and s["description"]
        assert "hypothetical" in s["description"].lower()


def test_stress_equities_down_30_on_demo(demo):
    # WLD 15232.00 x 0.30 = 4569.60 ; ACME 2500.00 x 0.30 = 750.00 ; NLCO 3300.00 x 0.30 = 990.00
    # loss = 6309.60 ; net worth after = 228607.98 - 6309.60 = 222298.38
    # loss % of net worth = 6309.60 / 228607.98 = 2.76%
    # liquid cash = checking 14106.64 + savings 22700.00 = 36806.64 (broker and exchange cash are not counted,
    # the same rule as the runway); 36806.64 / 2000 = 18.40 months (cash is not shocked, so before == after)
    out = run("stress_test.py", "--scenario", "equities_down_30", "--as-of", AS_OF, "--db", demo,
              "--monthly-spending", "2000")
    assert out["kind"] == "model_result" and out["scenario"]["hypothetical"] is True
    assert out["net_worth_before"] == "228607.98"
    assert out["loss"] == "6309.60"
    assert out["net_worth_after"] == "222298.38"
    assert out["loss_pct_of_net_worth"] == 2.76
    pos = positions_by_label(out)
    assert set(pos) == {"WLD", "ACME", "NLCO"}
    assert (pos["WLD"]["loss"], pos["WLD"]["after"]) == ("4569.60", "10662.40")
    assert pos["ACME"]["loss"] == "750.00" and pos["NLCO"]["loss"] == "990.00"
    assert [p["label"] for p in out["positions"]] == ["WLD", "NLCO", "ACME"]  # largest loss first
    assert pos["WLD"]["change_pct"] == -30.0
    assert out["loss_by_asset_class"]["etf"] == {"before": "15232.00", "after": "10662.40", "loss": "4569.60"}
    assert out["loss_by_asset_class"]["equity"]["loss"] == "1740.00"
    assert out["loss_by_asset_class"]["cash"]["loss"] == "0.00"
    # not covered: 4 cash lines, BTC, credit card, Home, mortgage
    assert {r["label"] for r in out["not_covered"]} == {
        "Checking cash", "Savings cash", "Brokerage cash", "Spot cash", "BTC", "Credit Card cash", "Home", "Home mortgage"}
    # positive values not covered: 37737.28 + 7400.00 + 420000.00 = 465137.28
    assert out["not_covered_value"] == "465137.28"
    assert out["shocks_without_match"] == ["asset_class:fund"]  # no instrument of class 'fund' is held
    assert out["liquid_cash"]["before"] == "36806.64" and out["liquid_cash"]["after"] == "36806.64"
    assert out["liquid_cash"]["months_before"] == 18.4 and out["liquid_cash"]["months_after"] == 18.4
    assert out["complete"] is True and out["unvalued"] == []


def test_stress_named_scenarios_on_demo(demo):
    # equities -50% and property -15%: 7616.00 + 1250.00 + 1650.00 + 420000 x 0.15 (63000.00) = 73516.00
    out = run("stress_test.py", "--scenario", "equities_down_50_property_down_15", "--as-of", AS_OF, "--db", demo)
    assert out["loss"] == "73516.00" and out["net_worth_after"] == "155091.98"
    assert out["loss_by_asset_class"]["real_estate"]["loss"] == "63000.00"
    # USD -15%: only ACME is quoted in USD: 2500.00 x 0.15 = 375.00
    out = run("stress_test.py", "--scenario", "usd_down_15_vs_eur", "--as-of", AS_OF, "--db", demo)
    assert out["loss"] == "375.00" and list(positions_by_label(out)) == ["ACME"]
    # crypto -70%: 7400.00 x 0.70 = 5180.00
    out = run("stress_test.py", "--scenario", "crypto_down_70", "--as-of", AS_OF, "--db", demo)
    assert out["loss"] == "5180.00" and out["net_worth_after"] == "223427.98"
    # bonds -10%: no bonds held -> nothing moves, and the tool says the shock matched nothing
    out = run("stress_test.py", "--scenario", "rates_shock_bonds_down_10", "--as-of", AS_OF, "--db", demo)
    assert out["loss"] == "0.00" and out["positions"] == []
    assert out["shocks_without_match"] == ["asset_class:bond"]
    assert len(out["not_covered"]) == 11


def test_stress_custom_shocks_combine(demo):
    # equity -30% and USD -15% multiply on ACME: 2500 x 0.70 x 0.85 = 1487.50 -> loss 1012.50
    # NLCO (EUR): 3300 x 0.30 = 990.00 ; total 2002.50
    out = run("stress_test.py", "--shock", "asset_class:equity=-0.3", "--shock", "currency:USD=-15%",
              "--as-of", AS_OF, "--db", demo)
    pos = positions_by_label(out)
    assert pos["ACME"]["after"] == "1487.50" and pos["ACME"]["loss"] == "1012.50"
    assert pos["ACME"]["change_pct"] == -40.5
    assert out["loss"] == "2002.50"
    assert out["scenario"]["key"] is None and out["scenario"]["name"] == "custom shocks"


def test_stress_instrument_shock_replaces_class_shock(demo):
    # NLCO gets its own -10% (330.00) instead of the equity -30%; ACME keeps -30% (750.00)
    out = run("stress_test.py", "--shock", "asset_class:equity=-0.3", "--shock", "instrument:nlco=-0.1",
              "--as-of", AS_OF, "--db", demo)
    pos = positions_by_label(out)
    assert pos["NLCO"]["loss"] == "330.00" and pos["ACME"]["loss"] == "750.00"
    assert out["loss"] == "1080.00"


def test_stress_custom_shock_overrides_scenario_bucket(demo):
    # scenario says etf -30%; the custom shock sets etf to -10%: WLD 1523.20 ; equities still -30%: 1740.00
    out = run("stress_test.py", "--scenario", "equities_down_30", "--shock", "asset_class:etf=-0.1",
              "--as-of", AS_OF, "--db", demo)
    assert positions_by_label(out)["WLD"]["loss"] == "1523.20"
    assert out["loss"] == "3263.20"


def test_stress_country_shock_with_and_without_look_through(demo):
    args = ("--shock", "country:US=-0.2", "--as-of", AS_OF, "--db", demo)
    # without look-through only the directly held US share moves: ACME 2500 x 0.20 = 500.00
    out = run("stress_test.py", *args)
    assert out["loss"] == "500.00"
    assert any("--look-through" in w for w in out["warnings"])
    assert "WLD" in {r["label"] for r in out["not_covered"]}
    # with look-through 68% of WLD is US (10% + 58%): 15232 x 0.68 x 0.20 = 2071.552
    #   WLD after = 15232 x 0.864 = 13160.448 -> 13160.45, loss 2071.55 ; total 2571.55
    out = run("stress_test.py", *args, "--look-through")
    pos = positions_by_label(out)
    assert pos["WLD"]["after"] == "13160.45" and pos["WLD"]["loss"] == "2071.55"
    assert pos["WLD"]["looked_through"] is True
    assert pos["WLD"]["shocks_applied"][0]["share_of_holding"] == "0.6800"
    assert out["loss"] == "2571.55" and out["net_worth_after"] == "226036.43"
    assert out["look_through"]["funds"][0]["data_date"] == AS_OF


def test_stress_instrument_and_sector_reach_fund_constituents(demo):
    # ACME -50%: direct 1250.00 ; inside WLD 15232 x 0.10 x 0.50 = 761.60 ; total 2011.60
    out = run("stress_test.py", "--shock", "instrument:ACME=-0.5", "--look-through", "--as-of", AS_OF, "--db", demo)
    assert positions_by_label(out)["WLD"]["loss"] == "761.60" and out["loss"] == "2011.60"
    # Technology -40%: ACME 1000.00 ; WLD 15232 x 0.10 x 0.40 = 609.28 ; total 1609.28
    out = run("stress_test.py", "--shock", "sector:technology=-0.4", "--look-through", "--as-of", AS_OF, "--db", demo)
    assert out["loss"] == "1609.28"
    # equities -30% with look-through: every WLD constituent is equity, so the result equals the plain run
    out = run("stress_test.py", "--scenario", "equities_down_30", "--look-through", "--as-of", AS_OF, "--db", demo)
    assert out["loss"] == "6309.60"


def test_stress_is_repeatable_and_does_not_write(demo):
    args = ("--scenario", "equities_down_30", "--look-through", "--as-of", AS_OF, "--db", demo)
    before = Path(demo).read_bytes()
    first = raw("stress_test.py", *args).stdout
    second = raw("stress_test.py", *args).stdout
    assert first == second
    assert Path(demo).read_bytes() == before


def test_stress_empty_ledger(tmp_path):
    path = tmp_path / "empty.db"
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    conn.close()
    out = run("stress_test.py", "--scenario", "equities_down_30", "--as-of", AS_OF, "--db", str(path),
              "--monthly-spending", "1000")
    assert out["net_worth_before"] == "0.00" and out["net_worth_after"] == "0.00" and out["loss"] == "0.00"
    assert out["loss_pct_of_net_worth"] is None
    assert out["positions"] == [] and out["not_covered"] == []
    assert out["liquid_cash"]["months_after"] == 0.0
    assert any("no holdings" in w for w in out["warnings"])


def test_stress_missing_price_fx_partial_look_through_and_cash_currency(tmp_path):
    path = tmp_path / "mini.db"
    conn = mini_ledger(path)
    add_account(conn, 1, 1, "Euro", "checking")
    add_account(conn, 2, 1, "Dollar", "savings", "USD")
    add_account(conn, 3, 1, "Franc", "savings", "CHF")       # no CHF rate -> cannot be valued
    add_account(conn, 4, 2, "Broker", "brokerage")
    for acc, amount in [(1, "3000.00"), (2, "1100.00"), (3, "500.00")]:
        conn.execute("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?, ?, ?, 1)", (acc, AS_OF, amount))
    conn.execute("INSERT INTO fx_rates(date, quote, rate, source_id) VALUES (?, 'USD', '1.1000', 1)", (AS_OF,))
    conn.execute("INSERT INTO instruments(id, symbol, name, asset_class, currency) VALUES (1, 'FND', 'Half-known fund', 'etf', 'EUR')")
    conn.execute("INSERT INTO instruments(id, symbol, name, asset_class, currency) VALUES (2, 'NOPX', 'No price plc', 'equity', 'EUR')")
    conn.execute("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (1, ?, '10.00', 'EUR', 1)", (AS_OF,))
    for inst, qty in [(1, "100"), (2, "5")]:
        conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                     "VALUES (4, ?, ?, ?, '1.00', 1)", (inst, AS_OF, qty))
    conn.execute("INSERT INTO fund_holdings(fund_instrument_id, as_of, constituent_key, constituent_name, weight, "
                 "country, sector, asset_class, source_id) VALUES (1, ?, 'US BLOCK', 'US block', '0.60', 'US', NULL, 'equity', 1)", (AS_OF,))
    conn.commit()
    conn.close()
    # valued: Euro 3000.00 ; Dollar 1100 USD / 1.10 = 1000.00 ; FND 100 x 10 = 1000.00 -> net worth 5000.00
    # equity -50% with look-through: only the known 60% of FND is equity: 1000 x 0.60 x 0.50 = 300.00
    # USD -15%: Dollar cash 1000.00 -> 850.00, loss 150.00 ; total loss 450.00
    # liquid cash before 4000.00 / 500 = 8.0 months ; after 3850.00 / 500 = 7.7 months
    out = run("stress_test.py", "--shock", "asset_class:equity=-0.5", "--shock", "currency:USD=-0.15",
              "--look-through", "--monthly-spending", "500", "--as-of", AS_OF, "--db", str(path))
    assert out["net_worth_before"] == "5000.00" and out["loss"] == "450.00" and out["net_worth_after"] == "4550.00"
    pos = positions_by_label(out)
    assert pos["FND"]["loss"] == "300.00" and pos["FND"]["change_pct"] == -30.0
    assert pos["Dollar cash"]["loss"] == "150.00"
    assert out["liquid_cash"] == {**out["liquid_cash"], "before": "4000.00", "after": "3850.00",
                                  "months_before": 8.0, "months_after": 7.7}
    assert out["complete"] is False
    missing = {u["label"]: u["missing"] for u in out["unvalued"]}
    assert missing["NOPX"] == ["price"] and missing["Franc cash"] == ["fx rate CHF"]
    assert any("60.0%" in w for w in out["warnings"])
    assert any("left out" in w for w in out["warnings"])
    # without look-through the fund is class 'etf', so an equity shock does not touch it at all
    out = run("stress_test.py", "--shock", "asset_class:equity=-0.5", "--as-of", AS_OF, "--db", str(path))
    assert out["loss"] == "0.00" and out["shocks_without_match"] == ["asset_class:equity"]


def test_stress_rejects_bad_input(demo):
    base = ("--as-of", AS_OF, "--db", demo)
    assert "unknown scenario" in run_fail("stress_test.py", "--scenario", "nope", *base)["error"]
    assert "unknown dimension" in run_fail("stress_test.py", "--shock", "planet:mars=-0.1", *base)["error"]
    assert "100%" in run_fail("stress_test.py", "--shock", "asset_class:equity=-1.5", *base)["error"]
    assert "expected dimension:bucket=value" in run_fail("stress_test.py", "--shock", "equity-0.3", *base)["error"]
    assert "base currency" in run_fail("stress_test.py", "--shock", "currency:EUR=-0.1", *base)["error"]
    assert "--scenario" in run_fail("stress_test.py", *base)["error"]
    assert "greater than zero" in run_fail("stress_test.py", "--scenario", "crypto_down_70",
                                           "--monthly-spending", "0", *base)["error"]


# ---------------------------------------------------------------- Monte Carlo

MC = ("--years", "10", "--trials", "500")


def test_mc_zero_volatility_equals_closed_form():
    # No randomness left: V_n = V0 * g^n + c * (g^n - 1) / (g - 1), g = 1.05^(1/12), n = 120.
    # g^120 = 1.05^10 = 1.628894627 ; g - 1 = 0.004074124
    # 10000 x 1.628894627 = 16288.95 ; 500 x 0.628894627 / 0.004074124 = 77181.57 ; total ~ 93470.5
    g = 1.05 ** (1 / 12)
    expected = 10000 * 1.05 ** 10 + 500 * (1.05 ** 10 - 1) / (g - 1)
    assert abs(expected - 93470.5) < 1.0  # the hand calculation above
    out = run("monte_carlo.py", "run", "--start-value", "10000", "--monthly-contribution", "500",
              "--real-return", "0.05", "--volatility", "0", "--target", "90000", *MC)
    for key in ("p5", "p25", "p50", "p75", "p95", "mean"):
        assert float(out["end_value"][key]) == pytest.approx(expected, abs=0.006)
    assert out["target"]["probability_reached"] == 1.0
    assert out["total_net_flow"] == "60000.00"  # 120 x 500
    assert out["assumptions"]["implied_median_annual_return"] == 0.05
    # year 1 of the path: 10000 x 1.05 + 500 x 0.05 / (g - 1) = 10500 + 6136.29 = 16636.29
    year1 = 10000 * 1.05 + 500 * 0.05 / (g - 1)
    assert float(out["path_by_year"][1]["p50"]) == pytest.approx(year1, abs=0.006)
    assert out["path_by_year"][0]["p5"] == "10000.00" and len(out["path_by_year"]) == 11


def test_mc_zero_return_zero_volatility_is_plain_addition():
    # 10000 + 120 x 500 = 70000.00 exactly; a target of 70000.01 is missed in every trial
    out = run("monte_carlo.py", "run", "--start-value", "10000", "--monthly-contribution", "500",
              "--real-return", "0", "--volatility", "0", "--target", "70000.01", *MC)
    assert out["end_value"]["p5"] == "70000.00" and out["end_value"]["p95"] == "70000.00"
    assert out["target"]["probability_reached"] == 0.0
    assert "withdrawal" not in out


def test_mc_contribution_growth_steps_up_yearly():
    # year 1: 12 x 100 = 1200 ; year 2: 12 x 110 = 1320 ; end = 1000 + 2520 = 3520.00
    out = run("monte_carlo.py", "run", "--start-value", "1000", "--monthly-contribution", "100",
              "--contribution-growth", "0.10", "--years", "2", "--real-return", "0", "--volatility", "0",
              "--trials", "10")
    assert out["end_value"]["p50"] == "3520.00" and out["total_net_flow"] == "2520.00"
    assert out["path_by_year"][1]["p50"] == "2200.00"


def test_mc_withdrawals_and_depletion():
    common = ("--start-value", "12000", "--monthly-withdrawal", "1000", "--real-return", "0",
              "--volatility", "0", "--trials", "50")
    # 12 withdrawals of 1000 are all paid; the pot ends at exactly 0 and is NOT counted as depleted
    out = run("monte_carlo.py", "run", *common, "--years", "1")
    assert out["withdrawal"]["probability_not_depleted"] == 1.0
    assert out["end_value"]["p50"] == "0.00"
    # over 2 years the 13th withdrawal cannot be paid: depleted in every trial, value stays 0
    out = run("monte_carlo.py", "run", *common, "--years", "2")
    assert out["withdrawal"]["probability_not_depleted"] == 0.0
    assert out["end_value"]["p95"] == "0.00"
    assert [r["share_depleted"] for r in out["path_by_year"]] == [0.0, 0.0, 1.0]
    assert out["assumptions"]["monthly_flow"] == "-1000.00"
    # --monthly-contribution with a negative number is the same thing
    same = run("monte_carlo.py", "run", "--start-value", "12000", "--monthly-contribution", "-1000",
               "--real-return", "0", "--volatility", "0", "--trials", "50", "--years", "2")
    assert same["withdrawal"] == out["withdrawal"]


def test_mc_same_seed_same_output_and_seed_is_printed():
    args = ("run", "--start-value", "50000", "--monthly-contribution", "800", "--years", "20",
            "--real-return", "0.04", "--volatility", "0.15", "--target", "600000", "--trials", "2000")
    a = raw("monte_carlo.py", *args).stdout
    b = raw("monte_carlo.py", *args).stdout
    assert a == b  # byte-for-byte identical
    out = json.loads(a)
    assert out["assumptions"]["seed"] == 42 and out["assumptions"]["trials"] == 2000
    assert out["kind"] == "model_result" and "assumptions" in out["statement"]
    explicit = raw("monte_carlo.py", *args, "--seed", "42").stdout
    assert json.loads(explicit)["end_value"] == out["end_value"]
    other = json.loads(raw("monte_carlo.py", *args, "--seed", "7").stdout)
    assert other["end_value"] != out["end_value"] and other["assumptions"]["seed"] == 7
    e = out["end_value"]
    assert float(e["p5"]) < float(e["p25"]) < float(e["p50"]) < float(e["p75"]) < float(e["p95"])
    assert 0.0 < out["target"]["probability_reached"] < 1.0


def test_mc_distribution_matches_the_stated_model():
    # 1 year, no flows, start 100, mu 0.05, sigma 0.15:
    #   mean   = 100 x 1.05 = 105.00 (the expected return is the arithmetic mean)
    #   median = 100 x exp(ln 1.05 - 0.15^2 / 2) = 100 x exp(0.048790 - 0.011250) = 103.83
    # with 200000 trials the standard error of the mean is about 105 x 0.15 / sqrt(200000) = 0.035
    out = run("monte_carlo.py", "run", "--start-value", "100", "--years", "1", "--real-return", "0.05",
              "--volatility", "0.15", "--trials", "200000")
    assert float(out["end_value"]["mean"]) == pytest.approx(105.0, abs=0.2)
    assert float(out["end_value"]["p50"]) == pytest.approx(103.83, abs=0.2)
    assert out["assumptions"]["implied_median_annual_return"] == pytest.approx(0.038254, abs=1e-5)
    assert out["assumptions"]["monthly_flow"] == "0.00"


def test_mc_from_ledger_and_goal(demo):
    # invested assets 28432.00 ; zero return and volatility: 28432 + 12 x 100 = 29632.00
    out = run("monte_carlo.py", "run", "--from-ledger", "invested", "--as-of", AS_OF, "--db", demo,
              "--goal", "Financial independence", "--monthly-contribution", "100", "--years", "1",
              "--real-return", "0", "--volatility", "0", "--trials", "20")
    assert out["from_ledger"]["value"] == "28432.00" and out["from_ledger"]["complete"] is True
    assert out["from_ledger"]["components"] == {"etf": "15232.00", "crypto": "7400.00", "equity": "5800.00"}
    assert out["assumptions"]["start_value"] == "28432.00"
    assert out["end_value"]["p50"] == "29632.00"
    assert out["target"]["amount"] == "1000000.00" and out["target"]["probability_reached"] == 0.0
    assert out["goal"]["target_date"] == "2045-01-01"
    # net worth basis: 228607.98 ; --db may also be given before the subcommand
    out = run("monte_carlo.py", "--db", demo, "run", "--from-ledger", "net_worth", "--as-of", AS_OF,
              "--years", "1", "--real-return", "0", "--volatility", "0", "--trials", "20")
    assert out["end_value"]["p50"] == "228607.98"
    assert "net_worth" in out["assumptions"]["start_value_source"]


def test_mc_from_ledger_flags_unpriced_holdings(tmp_path):
    path = tmp_path / "mini.db"
    conn = mini_ledger(path)
    add_account(conn, 1, 2, "Broker", "brokerage")
    conn.execute("INSERT INTO instruments(id, symbol, name, asset_class, currency) VALUES (1, 'AAA', 'Priced', 'equity', 'EUR')")
    conn.execute("INSERT INTO instruments(id, symbol, name, asset_class, currency) VALUES (2, 'BBB', 'Unpriced', 'equity', 'EUR')")
    conn.execute("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (1, ?, '20.00', 'EUR', 1)", (AS_OF,))
    for inst in (1, 2):
        conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                     "VALUES (1, ?, ?, '10', '1.00', 1)", (inst, AS_OF))
    conn.commit()
    conn.close()
    # only AAA can be valued: 10 x 20.00 = 200.00 ; BBB is reported, not silently dropped
    out = run("monte_carlo.py", "run", "--from-ledger", "invested", "--as-of", AS_OF, "--db", str(path),
              "--years", "1", "--real-return", "0", "--volatility", "0", "--trials", "5")
    assert out["assumptions"]["start_value"] == "200.00"
    assert out["from_ledger"]["complete"] is False
    assert [u["label"] for u in out["from_ledger"]["unvalued"]] == ["BBB"]
    assert any("leaves out" in w for w in out["warnings"])


def test_mc_sensitivity_grid():
    # zero volatility, so each cell is the closed form: 1000 x (1 + r)^5 for r = 0, 0.05, 0.10
    #   1000.00 ; 1000 x 1.2762815625 = 1276.28 ; 1000 x 1.61051 = 1610.51
    args = ("sensitivity", "--start-value", "1000", "--years", "5", "--real-return", "0.05", "--volatility", "0",
            "--returns", "0,0.05,0.10", "--vols", "0", "--target", "1500", "--trials", "20")
    out = run("monte_carlo.py", *args)
    assert [c["end_value"]["p50"] for c in out["grid"]] == ["1000.00", "1276.28", "1610.51"]
    assert [c["probability_target_reached"] for c in out["grid"]] == [0.0, 0.0, 1.0]
    assert [c["is_base_case"] for c in out["grid"]] == [False, True, False]
    assert raw("monte_carlo.py", *args).stdout == raw("monte_carlo.py", *args).stdout
    # default grid: return 0.04 +/- 0.01 and volatility 0.15 +/- 0.05 -> 3 x 3 cells
    out = run("monte_carlo.py", "sensitivity", "--start-value", "100000", "--monthly-withdrawal", "400",
              "--years", "30", "--real-return", "0.04", "--volatility", "0.15", "--trials", "400")
    assert out["returns"] == [0.03, 0.04, 0.05] and out["volatilities"] == [0.1, 0.15, 0.2]
    assert len(out["grid"]) == 9 and sum(c["is_base_case"] for c in out["grid"]) == 1
    cell = {(c["expected_real_return"], c["volatility"]): c["probability_not_depleted"] for c in out["grid"]}
    # same random draws in every cell: a higher return can only help
    assert cell[(0.03, 0.15)] <= cell[(0.04, 0.15)] <= cell[(0.05, 0.15)]
    # volatility cannot go below zero: 0.03 +/- 0.05 gives 0, 0.03, 0.08
    out = run("monte_carlo.py", "sensitivity", "--start-value", "1000", "--years", "1", "--real-return", "0.04",
              "--volatility", "0.03", "--trials", "50")
    assert out["volatilities"] == [0.0, 0.03, 0.08]


def test_mc_rejects_bad_input(tmp_path):
    ok = ("--years", "5", "--real-return", "0.04", "--volatility", "0.1")
    assert "exactly one" in run_fail("monte_carlo.py", "run", *ok)["error"]
    assert "exactly one" in run_fail("monte_carlo.py", "run", "--start-value", "1", "--from-ledger", "invested", *ok)["error"]
    assert "not both" in run_fail("monte_carlo.py", "run", "--start-value", "1", "--monthly-contribution", "1",
                                  "--monthly-withdrawal", "1", *ok)["error"]
    assert "--trials" in run_fail("monte_carlo.py", "run", "--start-value", "1", "--trials", "0", *ok)["error"]
    assert "volatility" in run_fail("monte_carlo.py", "run", "--start-value", "1", "--years", "5",
                                    "--real-return", "0.04", "--volatility", "-0.1")["error"]
    assert "negative" in run_fail("monte_carlo.py", "run", "--start-value", "-5", *ok)["error"]
    missing = run_fail("monte_carlo.py", "run", "--from-ledger", "invested", "--db", str(tmp_path / "none.db"), *ok)
    assert "ledger not found" in missing["error"]


# ---------------------------------------------------------------- FI date

def test_fi_zero_return_is_simple_division():
    # target = 40000 / 0.04 = 1,000,000 ; gap 900,000 / 2000 per month = 450 months = 37.5 years
    # 2026-09 + 450 months (37 years 6 months) = 2064-03
    out = run("fi_date.py", "--assets", "100000", "--monthly-saving", "2000", "--annual-spending", "40000",
              "--real-return", "0", "--withdrawal-rate", "0.04", "--as-of", AS_OF)
    assert out["kind"] == "model_result"
    assert out["target_amount"] == "1000000.00" and out["gap_today"] == "900000.00"
    assert out["progress_pct_today"] == 10.0
    assert out["fi"] == {"reached": True, "months": 450, "years": 37.5, "date": "2064-03", "year": 2064}
    # table: year 0 .. 38 ; after year 1 assets are 100000 + 24000 = 124000.00, which pays 4960.00 a year at 4%
    assert len(out["table"]) == 39
    assert out["table"][1] == {"year": 1, "date": "2027-09", "assets": "124000.00", "progress_pct": 12.4,
                               "income_at_withdrawal_rate": "4960.00", "reached": False}
    assert out["table"][37]["reached"] is False and out["table"][38]["reached"] is True
    # sensitivity: closed form n = ln((T + c/i) / (V0 + c/i)) / ln(g), i = g - 1, rounded up
    sens = {s["real_return"]: s for s in out["sensitivity_return"]}
    assert sens[0.0]["months"] == 450
    for r in (-0.01, 0.01):
        g = (1 + r) ** (1 / 12)
        k = 2000 / (g - 1)
        assert sens[r]["months"] == math.ceil(math.log((1_000_000 + k) / (100_000 + k)) / math.log(g))
    assert sens[0.01]["months"] < 450 < sens[-0.01]["months"]


def test_fi_closed_form_with_growth():
    # target 24000 / 0.04 = 600000 ; g - 1 = 0.00407412 ; c/i = 1000 / 0.00407412 = 245451.7
    # (600000 + 245451.7) / (50000 + 245451.7) = 2.861556 ; ln = 1.051365 ; / ln(g) 0.00406585 = 258.6 -> 259 months
    # 259 months = 21 years 7 months -> 2026-09 + 259 = 2048-04
    out = run("fi_date.py", "--assets", "50000", "--monthly-saving", "1000", "--annual-spending", "24000",
              "--real-return", "0.05", "--withdrawal-rate", "0.04", "--as-of", AS_OF)
    assert out["fi"]["months"] == 259 and out["fi"]["date"] == "2048-04" and out["fi"]["years"] == 21.6
    # year 1 by hand: 50000 x 1.05 + 1000 x 0.05 / 0.00407412 = 52500 + 12272.58 = 64772.58
    assert float(out["table"][1]["assets"]) == pytest.approx(64772.58, abs=0.02)
    assert len(out["table"]) == 23  # years 0..22


def test_fi_already_there_and_never_there():
    # target 30000 / 0.04 = 750000 <= 1,000,000 held today
    out = run("fi_date.py", "--assets", "1000000", "--monthly-saving", "0", "--annual-spending", "30000",
              "--real-return", "0.03", "--withdrawal-rate", "0.04", "--as-of", AS_OF)
    assert out["fi"] == {"reached": True, "months": 0, "years": 0.0, "date": "2026-09", "year": 2026}
    assert out["gap_today"] == "0.00"
    # nothing saved and no growth: 1000 never becomes 750000
    out = run("fi_date.py", "--assets", "1000", "--monthly-saving", "0", "--annual-spending", "30000",
              "--real-return", "0", "--withdrawal-rate", "0.04", "--as-of", AS_OF, "--max-years", "40")
    assert out["fi"]["reached"] is False and out["fi"]["date"] is None
    assert all(s["reached"] is False for s in out["sensitivity_return"])
    assert len(out["table"]) == 41
    assert any("not reached within 40 years" in w for w in out["warnings"])


def test_fi_from_ledger_on_demo(demo):
    # spending Jan-Sep 2026 (kind 'cash', negative, all uncategorised in the demo):
    #   rent 1100.00 + StreamCo 13.99 + GymFit 29.00 = 1142.99 a month x 9 = 10286.91
    #   groceries 182.40+175.10+190.25+168.90+201.35+177.80+185.60+193.15+171.45 = 1646.00
    #   dining (credit card) 64.00+88.50+42.00+120.75+95.20+150.00+61.30 = 621.75
    #   total 12554.66 over 9 months -> 1394.96 a month -> x 12 = 16739.55 a year
    # (transfers, broker deposits, buys and the card payments have another kind and are left out;
    #  December 2025 only has opening balances on the 31st, so the window starts 2026-01-01)
    # target = 16739.55 / 0.04 = 418488.75 ; assets 28432.00 ; gap 390056.75 / 1000 = 390.06 -> 391 months
    args = ("--from-ledger", "--monthly-saving", "1000", "--real-return", "0", "--withdrawal-rate", "0.04",
            "--as-of", AS_OF, "--db", demo)
    out = run("fi_date.py", *args)
    sp = out["from_ledger"]["spending"]
    assert (sp["window_start"], sp["window_end"], sp["months_used"]) == ("2026-01-01", "2026-09-30", 9)
    assert sp["total"] == "12554.66" and sp["monthly"] == "1394.96" and sp["annual"] == "16739.55"
    assert out["from_ledger"]["assets"]["value"] == "28432.00"
    assert out["assumptions"]["assets"] == "28432.00" and out["assumptions"]["annual_spending"] == "16739.55"
    assert out["target_amount"] == "418488.75"
    assert out["fi"]["months"] == 391
    assert any("only 9 complete month" in w.lower() for w in out["warnings"])
    assert raw("fi_date.py", *args).stdout == raw("fi_date.py", *args).stdout
    # last 3 complete months (Jul-Sep): 3 x 1142.99 = 3428.97 ; groceries 550.20 ; dining 306.50 -> 4285.67
    #   1428.5567 a month -> 1428.56 ; x 12 = 17142.68
    out = run("fi_date.py", *args, "--spending-months", "3")
    sp = out["from_ledger"]["spending"]
    assert (sp["window_start"], sp["total"], sp["monthly"], sp["annual"]) == ("2026-07-01", "4285.67", "1428.56", "17142.68")
    # mid-month as-of: September is not complete, so 2 months means Jul-Aug:
    #   2 x 1142.99 = 2285.98 ; groceries 378.75 ; dining 245.20 -> 2909.93 ; x 6 = 17459.58 a year
    out = run("fi_date.py", "--from-ledger", "--monthly-saving", "1000", "--real-return", "0", "--withdrawal-rate",
              "0.04", "--as-of", "2026-09-15", "--db", demo, "--spending-months", "2")
    sp = out["from_ledger"]["spending"]
    assert (sp["window_start"], sp["window_end"], sp["total"], sp["annual"]) == ("2026-07-01", "2026-08-31", "2909.93", "17459.58")
    # an explicit --annual-spending wins over the ledger; assets still come from the ledger
    out = run("fi_date.py", *args, "--annual-spending", "20000")
    assert out["target_amount"] == "500000.00" and "spending" not in out["from_ledger"]


def test_fi_spending_respects_categories_and_transfers(tmp_path):
    path = tmp_path / "mini.db"
    conn = mini_ledger(path)
    add_account(conn, 1, 1, "Main", "checking")
    for cid, name, kind in [(1, "Food", "expense"), (2, "Pay", "income"), (3, "Moves", "transfer")]:
        conn.execute("INSERT INTO categories(id, name, kind) VALUES (?,?,?)", (cid, name, kind))
    rows = [  # date, amount, kind, category, transfer group
        ("2026-08-01", "-100.00", "cash", 1, None),     # expense                       -> +100
        ("2026-08-05", "20.00", "cash", 1, None),       # refund in an expense category ->  -20
        ("2026-08-10", "3000.00", "cash", 2, None),     # income                        ->    0
        ("2026-08-11", "-500.00", "cash", 3, None),     # categorised as transfer       ->    0
        ("2026-08-12", "-50.00", "cash", None, None),   # uncategorised outflow         ->  +50
        ("2026-08-13", "70.00", "cash", None, None),    # uncategorised inflow          ->    0
        ("2026-08-14", "-200.00", "cash", None, "T1"),  # matched internal transfer     ->    0
        ("2026-08-15", "-300.00", "transfer", None, None),  # kind transfer             ->    0
        ("2026-09-02", "-999.00", "cash", 1, None),     # after the window (as-of 2026-09-15 -> ends 08-31)
    ]
    for i, (d, amount, kind, cat, grp) in enumerate(rows):
        conn.execute("INSERT INTO transactions(account_id, booked_date, amount, currency, kind, category_id, "
                     "transfer_group_id, source_id, dedupe_key) VALUES (1, ?, ?, 'EUR', ?, ?, ?, 1, ?)",
                     (d, amount, kind, cat, grp, f"k{i}"))
    conn.commit()
    conn.close()
    # August spending = 100 - 20 + 50 = 130.00 ; one month -> 1560.00 a year ; target 1560 / 0.04 = 39000.00
    out = run("fi_date.py", "--from-ledger", "--assets", "0", "--monthly-saving", "100", "--real-return", "0",
              "--withdrawal-rate", "0.04", "--as-of", "2026-09-15", "--db", str(path))
    sp = out["from_ledger"]["spending"]
    assert sp["total"] == "130.00" and sp["months_used"] == 1 and sp["annual"] == "1560.00"
    assert out["target_amount"] == "39000.00" and out["fi"]["months"] == 390


def test_fi_rejects_bad_input(tmp_path):
    ok = ("--monthly-saving", "100", "--real-return", "0.04", "--withdrawal-rate", "0.04")
    assert "--from-ledger" in run_fail("fi_date.py", "--assets", "1000", *ok)["error"]
    assert "withdrawal-rate" in run_fail("fi_date.py", "--assets", "1", "--annual-spending", "1", "--monthly-saving",
                                         "1", "--real-return", "0.04", "--withdrawal-rate", "0")["error"]
    assert "greater than zero" in run_fail("fi_date.py", "--assets", "1", "--annual-spending", "0", *ok)["error"]
    # empty ledger: no transactions to average, the tool says so instead of guessing
    path = tmp_path / "empty.db"
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    conn.close()
    err = run_fail("fi_date.py", "--from-ledger", "--db", str(path), "--as-of", AS_OF, *ok)["error"]
    assert "no bank transactions" in err.lower() and "--annual-spending" in err
    # with spending given, an empty ledger simply means zero invested assets
    out = run("fi_date.py", "--from-ledger", "--annual-spending", "12000", "--db", str(path), "--as-of", AS_OF,
              "--monthly-saving", "1000", "--real-return", "0", "--withdrawal-rate", "0.04")
    assert out["assumptions"]["assets"] == "0.00" and out["fi"]["months"] == 300  # 300000 / 1000
