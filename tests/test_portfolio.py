"""Tests for the portfolio analytics tools: allocation, drift, performance, fees.

Every expected number is worked out by hand in a comment next to the assertion. The tools are run the way
the agent runs them (as scripts, reading their JSON), on small hand-built ledgers in a temp directory and
on the synthetic demo ledger (tests/fixtures/seed_demo.py, as-of 2026-09-30).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import portfolio_returns as pr  # noqa: E402

NOW = "2026-01-01T00:00:00Z"


def run(tool: str, path: Path, *args: str, expect_ok: bool = True) -> dict:
    env = {**os.environ, "PLUTUS_RUN_LOG": str(path.parent / "run_log.jsonl")}
    env.pop("PLUTUS_DB", None)
    res = subprocess.run([sys.executable, str(ROOT / "tools" / tool), *args, "--db", str(path)],
                         capture_output=True, text=True, env=env, cwd=path.parent)
    out = json.loads(res.stdout)          # exactly one JSON object on stdout, also on failure
    assert out["ok"] is expect_ok, out
    assert (res.returncode == 0) is expect_ok
    return out


class Ledger:
    """A tiny ledger builder so each test can state its data in a few lines."""

    def __init__(self, tmp_path: Path, name: str = "ledger.db"):
        self.path = tmp_path / name
        self.conn = db.connect(str(self.path), must_exist=False)
        db.init_schema(self.conn)
        self.src = db.start_source(self.conn, "seed", "test_portfolio.py", "synthetic test data")
        self.conn.execute("INSERT INTO institutions(id, name, kind, created_at) VALUES (1, 'TestBroker', 'broker', ?)",
                          (NOW,))
        self.n = 0

    def account(self, id_, name, kind="brokerage", currency="EUR", liability=0, wrapper=None):
        self.conn.execute("INSERT INTO accounts(id, institution_id, name, kind, currency, is_liability, "
                          "tax_wrapper, created_at) VALUES (?,1,?,?,?,?,?,?)",
                          (id_, name, kind, currency, liability, wrapper, NOW))

    def instrument(self, id_, symbol, asset_class="equity", currency="EUR", isin=None, country=None, sector=None):
        self.conn.execute("INSERT INTO instruments(id, symbol, isin, name, asset_class, currency, country, sector) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (id_, symbol, isin, f"{symbol} Corp", asset_class, currency, country, sector))

    def price(self, instrument_id, d, close, currency="EUR"):
        self.conn.execute("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (?,?,?,?,?)",
                          (instrument_id, d, close, currency, self.src))

    def fx(self, d, quote, rate):
        self.conn.execute("INSERT INTO fx_rates(date, quote, rate, source_id) VALUES (?,?,?,?)",
                          (d, quote, rate, self.src))

    def tx(self, account_id, d, amount, kind, instrument_id=None, qty=None, fee=None, group=None, currency="EUR"):
        self.n += 1
        self.conn.execute(
            "INSERT INTO transactions(account_id, booked_date, amount, currency, kind, instrument_id, quantity, "
            "fee, transfer_group_id, source_id, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (account_id, d, amount, currency, kind, instrument_id, qty, fee, group, self.src,
             db.dedupe_key("test", self.n)))

    def balance(self, account_id, d, amount):
        self.conn.execute("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?,?,?,?)",
                          (account_id, d, amount, self.src))

    def position(self, account_id, instrument_id, d, qty, cost=None):
        self.conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                          "VALUES (?,?,?,?,?,?)", (account_id, instrument_id, d, qty, cost, self.src))

    def fund_holding(self, fund_id, d, key, weight, isin=None, country=None, sector=None, asset_class="equity"):
        self.conn.execute("INSERT INTO fund_holdings(fund_instrument_id, as_of, constituent_key, constituent_name, "
                          "constituent_isin, weight, country, sector, asset_class, source_id) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (fund_id, d, key, key.title(), isin, weight, country, sector, asset_class, self.src))

    def target(self, dimension, bucket, target=None, lo=None, hi=None):
        self.conn.execute("INSERT INTO targets(dimension, bucket, target, min_value, max_value) VALUES (?,?,?,?,?)",
                          (dimension, bucket, target, lo, hi))

    def done(self) -> Path:
        db.finish_source(self.conn, self.src, self.n)
        self.conn.commit()
        self.conn.close()
        return self.path


@pytest.fixture(scope="module")
def demo(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("demo") / "demo.db"
    seed_demo.build(str(path))
    return path


def npv(rate: float, flows: list[tuple[float, float]]) -> float:
    """Independent check of an XIRR: flows are (years from the first flow, amount)."""
    return sum(cf / (1 + rate) ** t for t, cf in flows)


# ---------------------------------------------------------------- return maths (pure functions)

def test_xirr_closed_forms():
    # 100 in, 200 back exactly 365 days later: 100 * (1 + r) = 200 -> r = 1.0
    r, why = pr.xirr([("2025-01-01", -100.0), ("2026-01-01", 200.0)])
    assert why is None and r == pytest.approx(1.0, abs=1e-9)
    # 100 in, 121 back after 730 days (two 365-day years): (1 + r)^2 = 1.21 -> r = 0.10
    r, _ = pr.xirr([("2025-01-01", -100.0), ("2027-01-01", 121.0)])
    assert r == pytest.approx(0.10, abs=1e-9)
    # 100 in, 50 back after a year: r = -0.5
    r, _ = pr.xirr([("2025-01-01", -100.0), ("2026-01-01", 50.0)])
    assert r == pytest.approx(-0.5, abs=1e-9)


def test_xirr_refuses_when_there_is_no_answer():
    assert pr.xirr([("2025-01-01", -100.0), ("2026-01-01", -5.0)])[0] is None      # only money in
    assert pr.xirr([("2025-01-01", -100.0)])[0] is None                             # one flow
    assert pr.xirr([("2025-01-01", -100.0), ("2025-01-01", 120.0)])[0] is None      # same day: no time passes
    assert pr.xirr([])[0] is None


def test_chain_drawdown_and_volatility_by_hand():
    # values 100 -> 120 -> 90 -> 99 without flows: returns +20%, -25%, +10%
    pts = [{"date": d, "value": v, "flows": 0.0} for d, v in
           [("2025-01-01", 100.0), ("2025-04-01", 120.0), ("2025-07-01", 90.0), ("2025-10-01", 99.0)]]
    ch = pr.chain(pts)
    assert ch["twr"] == pytest.approx(-0.01)                      # 1.2 * 0.75 * 1.1 = 0.99
    dd = pr.max_drawdown(ch["index"])
    assert dd["drawdown"] == pytest.approx(-0.25)                 # peak 1.20 on 04-01, trough 0.90 on 07-01
    assert (dd["peak_date"], dd["trough_date"]) == ("2025-04-01", "2025-07-01")
    vol = pr.volatility(ch["periods"])
    # mean = (0.20 - 0.25 + 0.10) / 3 = 0.016667; squared deviations: 0.033611 + 0.071111 + 0.006944 = 0.111667
    # sample sd = sqrt(0.111667 / 2) = 0.236291
    assert vol["per_period"] == pytest.approx(0.236291, abs=1e-6)
    # sub-periods are 90, 91 and 92 days: average 91 -> annualised = 0.236291 * sqrt(365 / 91) = 0.473230
    assert vol["annualised"] == pytest.approx(0.473230, abs=1e-5)
    assert pr.volatility(ch["periods"][:1]) is None               # one return: no standard deviation


def test_chain_is_undefined_when_start_value_is_negative():
    ch = pr.chain([{"date": "2025-01-01", "value": -5.0, "flows": 0.0},
                   {"date": "2025-02-01", "value": 10.0, "flows": 0.0}])
    assert ch["twr"] is None and "cannot be measured" in ch["reason"]


# ---------------------------------------------------------------- performance on hand-built ledgers

def doubling_ledger(tmp_path: Path) -> Path:
    """100 deposited and invested on 2025-01-01; the price doubles in exactly one year."""
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.instrument(1, "X")
    lg.tx(1, "2025-01-01", "100.00", "opening_balance")
    lg.tx(1, "2025-01-01", "-100.00", "buy", 1, "1")
    lg.balance(1, "2025-01-01", "0.00")
    lg.position(1, 1, "2025-01-01", "1", "100.00")
    lg.price(1, "2025-01-01", "100.00")
    lg.price(1, "2026-01-01", "200.00")
    return lg.done()


def test_value_doubles_in_a_year_is_100_percent(tmp_path):
    out = run("performance.py", doubling_ledger(tmp_path), "--from", "2025-01-01", "--to", "2026-01-01")
    # the opening balance is booked on the start date, so it is part of the start value and not a flow
    assert (out["start_value"], out["end_value"], out["net_external_flows"], out["gain"]) == \
        ("100.00", "200.00", "0.00", "100.00")
    assert out["days"] == 365
    assert out["money_weighted_return"]["xirr_annualised"] == pytest.approx(1.0, abs=1e-6)   # -100 -> +200 in 1y
    assert out["money_weighted_return"]["cash_flows"] == [
        {"date": "2025-01-01", "amount": "-100.00", "what": "start value"},
        {"date": "2026-01-01", "amount": "200.00", "what": "end value"}]
    twr = out["time_weighted_return"]
    assert twr["return_over_period"] == pytest.approx(1.0)        # 200 / 100 - 1
    assert twr["annualised"] == pytest.approx(1.0)                # exactly 365 days
    assert twr["valuation_dates"] == ["2025-01-01", "2026-01-01"]
    assert out["risk"]["volatility"] is None                      # a single return
    assert out["risk"]["max_drawdown"]["drawdown"] == 0.0
    assert "estimate from 2 observations" in out["risk"]["max_drawdown"]["label"]
    assert out["positions"][0]["unrealised_gain"] == "100.00"     # 200 - cost 100
    assert out["complete"] is True and out["warnings"] == []


def test_start_before_the_first_deposit_counts_it_as_a_flow(tmp_path):
    out = run("performance.py", doubling_ledger(tmp_path), "--from", "2024-12-31", "--to", "2026-01-01")
    # nothing on 2024-12-31; 100 arrives on 2025-01-01; gain = 200 - 0 - 100 = 100
    assert (out["start_value"], out["net_external_flows"], out["gain"]) == ("0.00", "100.00", "100.00")
    assert out["flows_by_kind"] == {"opening_balance": "100.00"}
    # XIRR: -100 on 2025-01-01, +200 on 2026-01-01 -> 100%
    assert out["money_weighted_return"]["xirr_annualised"] == pytest.approx(1.0, abs=1e-6)
    twr = out["time_weighted_return"]
    assert twr["valuation_dates"] == ["2024-12-31", "2025-01-01", "2026-01-01"]
    # sub-period 1 starts at 0: 100 / 100 - 1 = 0 (flow at start); sub-period 2: 200 / 100 - 1 = 1
    assert [p["return"] for p in twr["periods"]] == [0.0, 1.0]
    assert twr["return_over_period"] == pytest.approx(1.0)


def mid_period_ledger(tmp_path: Path, deposit_date: str = "2025-07-01", extra_prices=()) -> Path:
    """1000 invested at 100; half a year later the price is 110 and another 1100 goes in; end price 132."""
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.instrument(1, "X")
    lg.tx(1, "2025-01-01", "1000.00", "opening_balance")
    lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "10")
    lg.balance(1, "2025-01-01", "0.00")
    lg.position(1, 1, "2025-01-01", "10", "1000.00")
    lg.tx(1, deposit_date, "1100.00", "deposit")
    lg.tx(1, "2025-07-01", "-1100.00", "buy", 1, "10")
    lg.balance(1, "2025-07-01", "0.00")
    lg.position(1, 1, "2025-07-01", "20", "2100.00")
    for d, c in [("2025-01-01", "100.00"), ("2025-07-01", "110.00"), ("2026-01-01", "132.00"), *extra_prices]:
        lg.price(1, d, c)
    return lg.done()


def test_deposit_mid_period(tmp_path):
    out = run("performance.py", mid_period_ledger(tmp_path), "--from", "2025-01-01", "--to", "2026-01-01")
    # start 10 * 100 = 1000; end 20 * 132 = 2640; flows 1100; gain = 2640 - 1000 - 1100 = 540
    assert (out["start_value"], out["end_value"], out["net_external_flows"], out["gain"]) == \
        ("1000.00", "2640.00", "1100.00", "540.00")
    twr = out["time_weighted_return"]
    assert twr["valuation_dates"] == ["2025-01-01", "2025-07-01", "2026-01-01"]
    # (2200 - 1100) / 1000 - 1 = 0.10, then 2640 / 2200 - 1 = 0.20 -> 1.1 * 1.2 - 1 = 0.32
    assert [p["return"] for p in twr["periods"]] == [0.1, 0.2]
    assert twr["return_over_period"] == pytest.approx(0.32)
    assert twr["annualised"] == pytest.approx(0.32)
    # XIRR: -1000 at t=0, -1100 after 181 days (1 Jan -> 1 Jul 2025), +2640 after 365 days.
    # By hand it lies between 35% (npv +9.6) and 36% (npv -4.5); check it solves the equation.
    r = out["money_weighted_return"]["xirr_annualised"]
    assert 0.35 < r < 0.36
    assert npv(r, [(0, -1000), (181 / 365, -1100), (1, 2640)]) == pytest.approx(0, abs=0.01)
    assert [c["amount"] for c in out["money_weighted_return"]["cash_flows"]] == ["-1000.00", "-1100.00", "2640.00"]
    # the money-weighted return is higher than the time-weighted one: more money was in for the better half
    assert r > twr["return_over_period"]
    vol = out["risk"]["volatility"]
    # returns 0.10 and 0.20: sample sd = sqrt(2 * 0.05^2 / 1) = 0.070711; periods of 181 and 184 days,
    # average 182.5 -> annualised = 0.070711 * sqrt(365 / 182.5) = 0.070711 * 1.414214 = 0.100000
    assert vol["per_period"] == pytest.approx(0.070711, abs=1e-6)
    assert vol["annualised"] == pytest.approx(0.1, abs=1e-6)
    assert vol["returns_used"] == 2 and "estimate from 3 observations" in vol["label"]
    assert out["risk"]["max_drawdown"]["drawdown"] == 0.0


def test_extra_price_date_shows_a_drawdown_without_changing_the_return(tmp_path):
    path = mid_period_ledger(tmp_path, extra_prices=[("2025-08-01", "99.00")])
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2026-01-01")
    twr = out["time_weighted_return"]
    assert twr["valuation_dates"] == ["2025-01-01", "2025-07-01", "2025-08-01", "2026-01-01"]
    # 0.10, then 20 * 99 = 1980 -> 1980 / 2200 - 1 = -0.10, then 2640 / 1980 - 1 = 0.333333
    assert [p["return"] for p in twr["periods"]] == [0.1, -0.1, 0.333333]
    assert twr["return_over_period"] == pytest.approx(0.32)       # 1.1 * 0.9 * 1.333333 = 1.32
    dd = out["risk"]["max_drawdown"]
    assert dd["drawdown"] == pytest.approx(-0.1)
    assert (dd["peak_date"], dd["trough_date"]) == ("2025-07-01", "2025-08-01")
    assert "estimate from 4 observations" in dd["label"]


def test_date_is_skipped_when_snapshots_are_behind_the_transactions(tmp_path):
    # the deposit is booked on 06-20 but the next statement is from 07-01; a price exists on 06-25.
    # On 06-25 the ledger's cash balance (from 01-01) does not contain the deposit, so that date is unusable.
    path = mid_period_ledger(tmp_path, deposit_date="2025-06-20", extra_prices=[("2025-06-25", "105.00")])
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2026-01-01")
    twr = out["time_weighted_return"]
    assert twr["valuation_dates"] == ["2025-01-01", "2025-07-01", "2026-01-01"]
    assert twr["dates_skipped"]["snapshots_out_of_date"] == 1
    # Modified Dietz: the 1100 was invested for the last 11 of the 181 days of the first sub-period, so
    # r1 = (2200 - 1000 - 1100) / (1000 + 1100 * 11 / 181) = 100 / 1066.851 = 0.093734; r2 = 0.20
    assert twr["return_over_period"] == pytest.approx(1.2 * (1 + 100 / (1000 + 1100 * 11 / 181)) - 1, abs=1e-6)
    # asking for that date as an end date still answers, but says the value may be out of date
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2025-06-25")
    assert any("may be out of date" in w for w in out["warnings"])


def usd_ledger(tmp_path: Path, with_fx: bool = True) -> Path:
    """11 shares of a USD stock bought at 100 USD with EUR/USD 1.10 (= 1000 EUR); later 120 USD at parity."""
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.instrument(1, "U", currency="USD", country="US")
    lg.tx(1, "2025-01-01", "1000.00", "opening_balance")
    lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "11")
    lg.balance(1, "2025-01-01", "0.00")
    lg.position(1, 1, "2025-01-01", "11", "1000.00")
    lg.price(1, "2025-01-01", "100.00", "USD")
    lg.price(1, "2026-01-01", "120.00", "USD")
    if with_fx:
        lg.fx("2025-01-01", "USD", "1.1000")
        lg.fx("2026-01-01", "USD", "1.0000")
    return lg.done()


def test_usd_position_with_changing_fx(tmp_path):
    path = usd_ledger(tmp_path)
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2026-01-01", "--benchmark", "U")
    # start: 11 * 100 USD / 1.10 = 1000.00 EUR; end: 11 * 120 USD / 1.00 = 1320.00 EUR
    assert (out["start_value"], out["end_value"], out["gain"]) == ("1000.00", "1320.00", "320.00")
    # 20% from the share price and 10% from the dollar: 1.2 * 1.1 - 1 = 0.32
    assert out["time_weighted_return"]["return_over_period"] == pytest.approx(0.32)
    assert out["money_weighted_return"]["xirr_annualised"] == pytest.approx(0.32, abs=1e-6)
    b = out["benchmark"]
    assert b["price_return_local"] == pytest.approx(0.2)          # 120 / 100 - 1 in USD
    assert b["price_return_base"] == pytest.approx(0.32)          # (120 / 1.00) / (100 / 1.10) - 1 in EUR
    assert b["time_weighted_return_minus_benchmark"] == pytest.approx(0.0, abs=1e-6)
    assert out["positions"][0]["unrealised_gain"] == "320.00"
    alloc = run("allocation.py", path, "--as-of", "2026-01-01")
    assert alloc["by"]["currency"][0] == {"bucket": "USD", "value": "1320.00", "share_of_net_assets": "1.0000",
                                          "portfolio_value": "1320.00", "share_of_portfolio": "1.0000"}


def test_missing_fx_rate_gives_no_numbers_instead_of_wrong_ones(tmp_path):
    path = usd_ledger(tmp_path, with_fx=False)
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2026-01-01", "--benchmark", "U")
    assert out["complete"] is False and out["gain"] is None
    assert out["money_weighted_return"]["xirr_annualised"] is None
    assert out["time_weighted_return"]["return_over_period"] is None
    assert out["unvalued"]["end"][0]["missing"] == ["fx rate USD"]
    assert out["positions"][0]["value"] == "unknown" and out["positions"][0]["unrealised_gain"] == "unknown"
    assert out["benchmark"]["price_return_local"] == pytest.approx(0.2)   # still known in USD
    assert out["benchmark"]["price_return_base"] is None
    alloc = run("allocation.py", path, "--as-of", "2026-01-01")
    assert alloc["complete"] is False and alloc["portfolio_value"] == "0.00"
    assert alloc["unvalued"][0]["missing"] == ["fx rate USD"]
    drift = run("drift.py", path, "--as-of", "2026-01-01")
    assert drift["complete"] is False


def test_missing_price_and_unknown_cost_basis(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.instrument(1, "X")
    lg.instrument(2, "NOPRICE")
    lg.balance(1, "2025-01-01", "0.00")
    lg.position(1, 1, "2025-01-01", "10", None)          # cost basis not recorded
    lg.position(1, 2, "2025-01-01", "5", "50.00")        # never priced
    lg.price(1, "2025-01-01", "10.00")
    lg.price(1, "2025-06-01", "12.00")
    path = lg.done()
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2025-06-01")
    assert out["complete"] is False and out["gain"] is None
    by_label = {p["label"]: p for p in out["positions"]}
    # X is worth 10 * 12 = 120 but its cost is unknown: the gain is "unknown", never 0 or 120
    assert by_label["X"]["value"] == "120.00"
    assert by_label["X"]["cost_basis"] == "unknown" and by_label["X"]["unrealised_gain"] == "unknown"
    assert by_label["NOPRICE"]["value"] == "unknown" and by_label["NOPRICE"]["unrealised_gain"] == "unknown"
    alloc = run("allocation.py", path, "--as-of", "2025-06-01")
    assert alloc["complete"] is False
    assert alloc["portfolio_value"] == "120.00"          # only what could be valued
    assert [u["label"] for u in alloc["unvalued"]] == ["NOPRICE"]
    assert "price" in alloc["unvalued"][0]["missing"]


def test_account_without_cash_balance_treats_purchases_as_money_put_in(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "PositionsOnly")
    lg.instrument(1, "X")
    lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "10")   # paid from a bank account outside the scope
    lg.position(1, 1, "2025-01-01", "10", "1000.00")
    lg.tx(1, "2025-07-01", "50.00", "dividend", 1)        # paid out to that bank account
    lg.price(1, "2025-01-01", "100.00")
    lg.price(1, "2026-01-01", "200.00")
    path = lg.done()
    out = run("performance.py", path, "--from", "2024-12-31", "--to", "2026-01-01")
    assert out["scope"]["accounts"][0]["cash_tracked"] is False
    # flows: +1000 (purchase) - 50 (dividend leaves) = 950; gain = 2000 - 0 - 950 = 1050 (1000 price + 50 income)
    assert (out["start_value"], out["end_value"], out["net_external_flows"], out["gain"]) == \
        ("0.00", "2000.00", "950.00", "1050.00")
    assert out["flows_by_kind"] == {"buy": "1000.00", "dividend": "-50.00"}
    # sub-period 2 (2025-01-01 -> 2026-01-01), Modified Dietz: the 50 left on 07-01, 184 of 365 days before
    # the end, so average capital = 1000 - 50 * 184 / 365 = 974.795 and r = (2000 - 1000 + 50) / 974.795
    assert out["time_weighted_return"]["return_over_period"] == pytest.approx(1050 / (1000 - 50 * 184 / 365), abs=1e-6)
    # XIRR: -1000 at t=0, +50 after 181 days, +2000 after 365 days
    r = out["money_weighted_return"]["xirr_annualised"]
    assert npv(r, [(0, -1000), (181 / 365, 50), (1, 2000)]) == pytest.approx(0, abs=0.01)
    assert 1.0 < r < 1.1
    assert out["income"]["dividends"] == "50.00"
    assert any("no cash balance" in w for w in out["warnings"])


def test_holdings_that_appear_without_a_transaction_are_not_counted_as_gain(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Imported")
    lg.instrument(1, "X")
    lg.position(1, 1, "2025-03-01", "10", None)           # first statement, no transaction history at all
    lg.price(1, "2025-03-01", "100.00")
    lg.price(1, "2026-01-01", "150.00")
    path = lg.done()
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2026-01-01")
    # 1000 shows up on 03-01 out of nowhere: it is money put in; gain = 1500 - 0 - 1000 = 500
    assert (out["net_external_flows"], out["gain"]) == ("1000.00", "500.00")
    assert out["flows_by_kind"] == {"implied_opening": "1000.00"}
    assert out["time_weighted_return"]["return_over_period"] == pytest.approx(0.5)   # 1500 / 1000 - 1
    assert any("counted as money put in" in w for w in out["warnings"])
    # default --from is the first snapshot (2025-03-01): then the 1000 is simply the start value
    out = run("performance.py", path, "--to", "2026-01-01")
    assert (out["from"], out["start_value"], out["net_external_flows"], out["gain"]) == \
        ("2025-03-01", "1000.00", "0.00", "500.00")


def test_transfer_between_own_accounts_is_not_external_for_the_total(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "A")
    lg.account(2, "B")
    lg.tx(1, "2025-01-01", "1000.00", "opening_balance")
    lg.balance(1, "2025-01-01", "1000.00")
    lg.balance(2, "2025-01-01", "0.00")
    lg.tx(1, "2025-06-01", "-300.00", "transfer", group="T1")
    lg.tx(2, "2025-06-01", "300.00", "transfer", group="T1")
    lg.balance(1, "2025-06-01", "700.00")
    lg.balance(2, "2025-06-01", "300.00")
    path = lg.done()
    total = run("performance.py", path, "--from", "2025-01-01", "--to", "2025-12-31")
    # the 300 never left the scope: 1000 -> 1000, no flows, no gain
    assert (total["start_value"], total["end_value"], total["net_external_flows"], total["gain"]) == \
        ("1000.00", "1000.00", "0.00", "0.00")
    assert total["time_weighted_return"]["return_over_period"] == pytest.approx(0.0)
    assert total["money_weighted_return"]["xirr_annualised"] == pytest.approx(0.0, abs=1e-9)
    # for account B alone the same 300 is an external deposit: 0 -> 300 with 300 put in, gain 0
    b = run("performance.py", path, "--from", "2025-01-01", "--to", "2025-12-31", "--account", "B")
    assert (b["start_value"], b["end_value"], b["net_external_flows"], b["gain"]) == ("0.00", "300.00", "300.00", "0.00")
    a = run("performance.py", path, "--from", "2025-01-01", "--to", "2025-12-31", "--account", "1")
    assert (a["net_external_flows"], a["gain"]) == ("-300.00", "0.00")


def test_performance_refuses_bad_input(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.account(2, "Card", kind="credit_card", liability=1)
    path = lg.done()
    assert "not found" in run("performance.py", path, "--account", "Nope", expect_ok=False)["error"]
    assert "liability" in run("performance.py", path, "--account", "Card", expect_ok=False)["error"]
    assert "YYYY-MM-DD" in run("performance.py", path, "--from", "last year", expect_ok=False)["error"]
    (tmp_path / "other").mkdir()
    assert "must be before" in run("performance.py", doubling_ledger(tmp_path / "other"), "--from", "2026-01-01", "--to", "2025-01-01",
                                   expect_ok=False)["error"]


# ---------------------------------------------------------------- empty ledger, repeat runs

def test_empty_ledger_gives_empty_answers_not_errors(tmp_path):
    path = Ledger(tmp_path).done()
    alloc = run("allocation.py", path, "--as-of", "2026-01-01", "--look-through")
    assert alloc["net_assets"] == "0.00" and alloc["top_holdings"] == [] and alloc["complete"] is True
    assert all(rows == [] for rows in alloc["by"].values())
    conc = run("allocation.py", path, "concentration", "--as-of", "2026-01-01")
    assert conc["positions_above_threshold"] == [] and conc["threshold"] == "0.10"
    assert conc["threshold_source"] == "default 10%"
    drift = run("drift.py", path, "--as-of", "2026-01-01")
    assert drift["rows"] == [] and drift["all_within_bands"] is True
    perf = run("performance.py", path, "--to", "2026-01-01")
    assert perf["gain"] is None and perf["complete"] is False and "No investment accounts" in perf["notes"][0]
    fees = run("fees.py", path, "--as-of", "2026-01-01")
    assert fees["rows"] == [] and fees["by_year"] == []


def test_running_twice_gives_the_same_answer_and_leaves_the_ledger_untouched(demo):
    before = hashlib.sha256(demo.read_bytes()).hexdigest()
    calls = [("allocation.py", ["--as-of", "2026-09-30", "--look-through"]),
             ("allocation.py", ["concentration", "--as-of", "2026-09-30"]),
             ("drift.py", ["--as-of", "2026-09-30"]),
             ("performance.py", ["--to", "2026-09-30", "--benchmark", "WLD"]),
             ("fees.py", ["--as-of", "2026-09-30"])]
    for tool, args in calls:
        assert run(tool, demo, *args) == run(tool, demo, *args)
    assert hashlib.sha256(demo.read_bytes()).hexdigest() == before


# ---------------------------------------------------------------- allocation and look-through

# Demo ledger on 2026-09-30 (prices and quantities from seed_demo.py):
#   WLD  136 * 112.00            = 15232.00   (100 bought at the start + 9 monthly buys of 4)
#   ACME  10 * 280.00 USD / 1.12 =  2500.00
#   NLCO  60 * 55.00             =  3300.00   (100 bought, 40 sold in August)
#   BTC  0.1 * 74000.00          =  7400.00
#   invested portfolio                28432.00
# Net assets = 28432.00 + checking 14106.64 + savings 22700.00 + broker cash 930.64 + home 420000.00
#              - card 61.30 - mortgage 257500.00 = 228607.98

def bucket_map(rows: list[dict]) -> dict:
    return {r["bucket"]: r for r in rows}


def test_demo_allocation_without_look_through(demo):
    out = run("allocation.py", demo, "--as-of", "2026-09-30")
    assert (out["net_assets"], out["portfolio_value"], out["look_through"]) == ("228607.98", "28432.00", False)
    ac = bucket_map(out["by"]["asset_class"])
    # 15232 / 28432 = 0.5357; 15232 / 228607.98 = 0.0666
    assert (ac["etf"]["share_of_portfolio"], ac["etf"]["share_of_net_assets"]) == ("0.5357", "0.0666")
    assert ac["equity"]["portfolio_value"] == "5800.00" and ac["equity"]["share_of_portfolio"] == "0.2040"
    assert ac["crypto"]["share_of_portfolio"] == "0.2603"                    # 7400 / 28432
    # cash = 14106.64 + 22700.00 + 930.64 + 0.00 = 37737.28 -> 37737.28 / 228607.98 = 0.1651; no positions
    assert (ac["cash"]["value"], ac["cash"]["share_of_net_assets"], ac["cash"]["share_of_portfolio"]) == \
        ("37737.28", "0.1651", "0.0000")
    assert ac["mortgage"]["share_of_net_assets"] == "-1.1264"               # -257500 / 228607.98
    country = bucket_map(out["by"]["country"])
    assert country["IE"]["share_of_portfolio"] == "0.5357"                  # the fund's domicile, not its exposure
    assert country["not_applicable"]["portfolio_value"] == "0.00"           # cash, home and debts
    cur = bucket_map(out["by"]["currency"])
    assert cur["USD"]["share_of_portfolio"] == "0.0879"                     # 2500 / 28432
    acct = bucket_map(out["by"]["account"])
    # brokerage = 15232 + 2500 + 3300 + cash 930.64 = 21962.64, of which 21032.00 in positions (0.7397)
    assert (acct["DemoBroker / Brokerage"]["value"], acct["DemoBroker / Brokerage"]["share_of_portfolio"]) == \
        ("21962.64", "0.7397")
    wrap = bucket_map(out["by"]["tax_wrapper"])
    assert wrap["taxable"]["share_of_portfolio"] == "1.0000" and wrap["taxable"]["value"] == "29362.64"
    assert out["funds"][0]["looked_through"] is False
    wld = next(h for h in out["top_holdings"] if h["symbol"] == "WLD")
    assert wld["not_looked_through"] is True and wld["total_value"] == "15232.00"
    for dim, rows in out["by"].items():      # every dimension adds up to the same two totals
        assert sum(float(r["value"]) for r in rows) == pytest.approx(228607.98, abs=0.02), dim
        assert sum(float(r["portfolio_value"]) for r in rows) == pytest.approx(28432.00, abs=0.02), dim


def test_demo_look_through_adds_direct_and_indirect_exposure(demo):
    out = run("allocation.py", demo, "--as-of", "2026-09-30", "--look-through", "--top", "0")
    # WLD (15232.00) holds: ACME 10% = 1523.20, NLCO 2% = 304.64, rest of US 58% = 8834.56,
    # rest of Europe 20% = 3046.40, rest of Asia 10% = 1523.20 (sum 15232.00)
    h = {x["key"]: x for x in out["top_holdings"]}
    acme = h["US0000DEMO01"]
    # ACME: direct 2500.00 + inside WLD 1523.20 = 4023.20 -> 4023.20 / 28432 = 0.1415
    assert (acme["direct_value"], acme["indirect_value"], acme["total_value"], acme["share_of_portfolio"]) == \
        ("2500.00", "1523.20", "4023.20", "0.1415")
    assert acme["name"] == "Acme Corp" and acme["via_funds"] == ["WLD"]
    assert acme["accounts"] == ["DemoBroker / Brokerage"]
    nlco = h["NL0000DEMO01"]
    # NLCO: 3300.00 + 304.64 = 3604.64 -> 0.1268
    assert (nlco["direct_value"], nlco["indirect_value"], nlco["total_value"], nlco["share_of_portfolio"]) == \
        ("3300.00", "304.64", "3604.64", "0.1268")
    assert (h["REST OF US"]["direct_value"], h["REST OF US"]["total_value"]) == ("0.00", "8834.56")
    assert "IE00DEMO0001" not in h                       # the fund itself is replaced by what it holds
    assert out["holdings_count"] == 6                    # ACME, NLCO, BTC and three "rest of" baskets
    assert out["portfolio_value"] == "28432.00"          # look-through moves value around, it adds none
    country = bucket_map(out["by"]["country"])
    # US = 2500 + 1523.20 + 8834.56 = 12857.76 -> 0.4522; NL = 3604.64 -> 0.1268; EU 3046.40 -> 0.1071
    assert (country["US"]["portfolio_value"], country["US"]["share_of_portfolio"]) == ("12857.76", "0.4522")
    assert country["NL"]["share_of_portfolio"] == "0.1268"
    assert country["EU"]["share_of_portfolio"] == "0.1071" and country["ASIA"]["share_of_portfolio"] == "0.0536"
    assert country["unknown"]["portfolio_value"] == "7400.00"                # bitcoin has no country
    assert "IE" not in country
    sector = bucket_map(out["by"]["sector"])
    assert sector["Technology"]["portfolio_value"] == "4023.20"
    # diversified baskets: 8834.56 + 3046.40 + 1523.20 = 13404.16
    assert sector["Diversified"]["portfolio_value"] == "13404.16"
    ac = bucket_map(out["by"]["asset_class"])
    assert "etf" not in ac and ac["equity"]["portfolio_value"] == "21032.00"   # 28432 - 7400
    cur = bucket_map(out["by"]["currency"])
    # USD is known only for ACME (4023.20); the three baskets have no currency in fund_holdings
    assert cur["USD"]["portfolio_value"] == "4023.20" and cur["unknown"]["portfolio_value"] == "13404.16"
    f = out["funds"][0]
    assert (f["looked_through"], f["holdings_as_of"], f["weight_covered"]) == (True, "2026-09-30", "1.0000")


def test_fund_without_holdings_data_is_kept_and_flagged(demo):
    # the only fund_holdings are dated 2026-09-30, so on 2026-06-30 there is nothing to look through with
    out = run("allocation.py", demo, "--as-of", "2026-06-30", "--look-through")
    f = out["funds"][0]
    assert f["looked_through"] is False and "no fund_holdings" in f["reason"]
    wld = next(h for h in out["top_holdings"] if h["symbol"] == "WLD")
    # 124 units (100 + 6 * 4) * 108.00 = 13392.00, all direct
    assert (wld["direct_value"], wld["indirect_value"], wld["not_looked_through"]) == ("13392.00", "0.00", True)
    assert any("Not looked through" in n and "WLD" in n for n in out["notes"])
    conc = run("allocation.py", demo, "concentration", "--as-of", "2026-06-30")
    flagged = {p["symbol"]: p for p in conc["positions_above_threshold"]}
    assert flagged["WLD"]["not_looked_through"] is True


def multi_account_ledger(tmp_path: Path) -> Path:
    """Stock S in two accounts and inside fund F, whose holdings file covers only 90% of the fund."""
    lg = Ledger(tmp_path)
    lg.account(1, "One", wrapper="taxable")
    lg.account(2, "Two", kind="pension", wrapper="pension")
    lg.instrument(1, "S", isin="XX0000000001", country="US", sector="Tech", currency="EUR")
    lg.instrument(2, "F", asset_class="fund", isin="XX0000000002", country="LU")
    lg.position(1, 1, "2025-01-01", "10", "80.00")
    lg.position(2, 1, "2025-01-01", "5", "40.00")
    lg.position(2, 2, "2025-01-01", "100", "900.00")
    lg.price(1, "2025-01-01", "10.00")
    lg.price(2, "2025-01-01", "10.00")
    lg.fund_holding(2, "2024-12-31", "XX0000000001", "0.20", isin="XX0000000001", country="US", sector="Tech")
    lg.fund_holding(2, "2024-12-31", "OTHER CO", "0.70", country="DE", sector="Industrials")
    lg.fund_holding(2, "2024-06-30", "OLD CO", "1.00", country="FR")       # older file: must be ignored
    return lg.done()


def test_look_through_across_accounts_with_partial_holdings_file(tmp_path):
    path = multi_account_ledger(tmp_path)
    out = run("allocation.py", path, "--as-of", "2025-01-01", "--look-through", "--top", "0")
    # S direct: 10 * 10 + 5 * 10 = 150; fund F = 100 * 10 = 1000 -> S 20% = 200, OTHER CO 70% = 700,
    # not listed 10% = 100. Portfolio = 150 + 1000 = 1150.
    assert out["portfolio_value"] == "1150.00"
    h = {x["key"]: x for x in out["top_holdings"]}
    s = h["XX0000000001"]
    assert (s["direct_value"], s["indirect_value"], s["total_value"]) == ("150.00", "200.00", "350.00")
    assert s["share_of_portfolio"] == "0.3043"                               # 350 / 1150
    assert s["accounts"] == ["TestBroker / One", "TestBroker / Two"] and s["symbol"] == "S"
    assert h["OTHER CO"]["total_value"] == "700.00" and "OLD CO" not in h
    rest = h["REMAINDER:XX0000000002"]
    assert rest["total_value"] == "100.00" and rest["fund_remainder"] is True
    f = out["funds"][0]
    assert (f["holdings_as_of"], f["weight_covered"]) == ("2024-12-31", "0.9000")
    country = bucket_map(out["by"]["country"])
    assert country["US"]["portfolio_value"] == "350.00" and country["DE"]["portfolio_value"] == "700.00"
    assert country["unknown"]["portfolio_value"] == "100.00"                 # the unlisted 10%
    wrap = bucket_map(out["by"]["tax_wrapper"])
    # account One: 100 (taxable); account Two: 50 + 1000 = 1050 (pension) -> 1050 / 1150 = 0.9130
    assert wrap["taxable"]["portfolio_value"] == "100.00" and wrap["pension"]["share_of_portfolio"] == "0.9130"
    # concentration at 5%: OTHER CO (0.6087) and S (0.3043); the unlisted remainder (0.0870) is not a holding
    conc = run("allocation.py", path, "concentration", "--as-of", "2025-01-01", "--threshold", "0.05")
    assert [p["key"] for p in conc["positions_above_threshold"]] == ["OTHER CO", "XX0000000001"]
    assert conc["threshold_source"] == "argument"


def test_demo_concentration(demo):
    out = run("allocation.py", demo, "concentration", "--as-of", "2026-09-30")
    assert (out["threshold"], out["threshold_source"]) == ("0.10", "targets (position, *) max_value")
    # shares of 28432: rest of US 0.3107, BTC 0.2603, ACME 0.1415, NLCO 0.1268, rest of Europe 0.1071 are
    # above 10%; rest of Asia (0.0536) is not
    above = [(p["key"], p["share_of_portfolio"]) for p in out["positions_above_threshold"]]
    assert above == [("REST OF US", "0.3107"), ("BITCOIN", "0.2603"), ("US0000DEMO01", "0.1415"),
                     ("NL0000DEMO01", "0.1268"), ("REST OF EUROPE", "0.1071")]
    issuers = {i["name"]: i for i in out["issuers"]["above_threshold"]}
    assert issuers["Acme Corp"]["total_value"] == "4023.20"       # direct and in-fund ACME are one issuer
    assert (out["country"]["largest_in_portfolio"], out["country"]["largest_share_of_portfolio"]) == ("US", "0.4522")
    # by currency after look-through: unknown 13404.16 (0.4714) > EUR 3604.64 + 7400 = 11004.64 (0.3871)
    assert out["currency"]["largest_in_portfolio"] == "unknown"
    assert bucket_map(out["currency"]["buckets"])["EUR"]["share_of_portfolio"] == "0.3871"
    assert out["currency"]["largest_in_net_assets"] == "EUR"
    strict = run("allocation.py", demo, "concentration", "--as-of", "2026-09-30", "--threshold", "0.30")
    assert [p["key"] for p in strict["positions_above_threshold"]] == ["REST OF US"]
    assert "between 0 and 1" in run("allocation.py", demo, "concentration", "--threshold", "10",
                                    expect_ok=False)["error"]


# ---------------------------------------------------------------- drift

def test_demo_drift_inside_band(demo):
    out = run("drift.py", demo, "--as-of", "2026-09-30")
    assert out["basis"] == "portfolio" and out["basis_total"] == "28432.00"
    (row,) = out["rows"]
    # etf: target 0.60, band 0.50-0.70, actual 15232 / 28432 = 0.5357 -> 53.57 - 60 = -6.43 points;
    # 15232.00 - 0.60 * 28432.00 = 15232.00 - 17059.20 = -1827.20
    assert (row["bucket"], row["target"], row["min"], row["max"]) == ("etf", "0.60", "0.50", "0.70")
    assert (row["actual"], row["difference_points"], row["difference_amount"]) == ("0.5357", "-6.43", "-1827.20")
    assert row["status"] == "within_band" and row["amount_to_band"] is None
    assert row["amount_to_target"] == {"amount": "1827.20", "bucket_is": "below target"}
    assert out["outside_band"] == [] and out["all_within_bands"] is True
    assert {u["bucket"] for u in out["untargeted_buckets"]} == {"crypto", "equity"}


def test_drift_outside_band_on_three_bases(demo, tmp_path):
    path = tmp_path / "demo_targets.db"
    path.write_bytes(demo.read_bytes())
    conn = db.connect(str(path))
    for row in [("asset_class", "crypto", "0.10", None, "0.15"), ("asset_class", "cash", "0.10", None, "0.20"),
                ("country", "US", "0.50", "0.45", None), ("sector", "Technology", "0.25", "0.20", "0.30"),
                ("currency", "USD", "0.05", None, None)]:
        conn.execute("INSERT INTO targets(dimension, bucket, target, min_value, max_value) VALUES (?,?,?,?,?)", row)
    conn.commit()
    conn.close()

    out = run("drift.py", path, "--as-of", "2026-09-30")
    rows = {(r["dimension"], r["bucket"]): r for r in out["rows"]}
    crypto = rows[("asset_class", "crypto")]
    # 7400 / 28432 = 0.2603 -> 26.03 - 10 = +16.03 points; 7400 - 2843.20 = 4556.80 above target;
    # the band ends at 0.15 * 28432 = 4264.80 -> 7400 - 4264.80 = 3135.20 above the band
    assert (crypto["actual"], crypto["difference_points"], crypto["difference_amount"], crypto["status"]) == \
        ("0.2603", "16.03", "4556.80", "above_max")
    assert crypto["amount_to_band"] == {"amount": "3135.20", "bucket_is": "above band"}
    assert crypto["amount_to_target"] == {"amount": "4556.80", "bucket_is": "above target"}
    # without look-through only direct ACME is US: 2500 / 28432 = 0.0879, below the 0.45 minimum by
    # 0.45 * 28432 - 2500 = 12794.40 - 2500 = 10294.40
    us = rows[("country", "US")]
    assert (us["actual"], us["status"]) == ("0.0879", "below_min")
    assert us["amount_to_band"] == {"amount": "10294.40", "bucket_is": "below band"}
    # a target without a band: 2500 / 28432 = 0.0879 vs 0.05 -> +3.79 points, 2500 - 1421.60 = 1078.40
    usd = rows[("currency", "USD")]
    assert (usd["status"], usd["difference_points"], usd["difference_amount"]) == ("no_band", "3.79", "1078.40")
    # cash is not part of the 'portfolio' basis: actual 0, and the notes say why
    assert rows[("asset_class", "cash")]["actual"] == "0.0000"
    assert any("no holdings on this basis" in n for n in out["notes"])
    assert {(r["dimension"], r["bucket"]) for r in out["outside_band"]} == \
        {("asset_class", "crypto"), ("country", "US"), ("sector", "Technology")}

    looked = run("drift.py", path, "--as-of", "2026-09-30", "--look-through")
    lrows = {(r["dimension"], r["bucket"]): r for r in looked["rows"]}
    # with look-through the US share is 12857.76 / 28432 = 0.4522: inside the band, 4.78 points under target,
    # 12857.76 - 14216.00 = -1358.24
    us = lrows[("country", "US")]
    assert (us["actual"], us["status"], us["difference_points"], us["difference_amount"]) == \
        ("0.4522", "within_band", "-4.78", "-1358.24")
    # Technology = ACME direct + in fund = 4023.20 / 28432 = 0.1415: below the 0.20 minimum by
    # 5686.40 - 4023.20 = 1663.20
    tech = lrows[("sector", "Technology")]
    assert (tech["actual"], tech["status"]) == ("0.1415", "below_min")
    assert tech["amount_to_band"]["amount"] == "1663.20"
    assert lrows[("asset_class", "etf")]["actual"] == "0.0000"      # the fund was replaced by its holdings

    fin = run("drift.py", path, "--as-of", "2026-09-30", "--basis", "financial")
    # financial = positions 28432.00 + cash 37737.28 = 66169.28; cash share 0.5703;
    # band ends at 0.20 * 66169.28 = 13233.856 -> 37737.28 - 13233.856 = 24503.42 above
    cash = {(r["dimension"], r["bucket"]): r for r in fin["rows"]}[("asset_class", "cash")]
    assert fin["basis_total"] == "66169.28"
    assert (cash["actual"], cash["status"], cash["amount_to_band"]["amount"]) == ("0.5703", "above_max", "24503.42")

    net = run("drift.py", path, "--as-of", "2026-09-30", "--basis", "net_assets")
    assert net["basis_total"] == "228607.98"
    etf = {(r["dimension"], r["bucket"]): r for r in net["rows"]}[("asset_class", "etf")]
    assert (etf["actual"], etf["status"]) == ("0.0666", "below_min")          # 15232 / 228607.98

    # the tool reports distances only: no instrument, no trade, no buy/sell wording in any row
    for result in (out, looked, fin, net):
        text = json.dumps(result["rows"] + result["outside_band"]).lower()
        assert "buy" not in text and "sell" not in text and "acme" not in text and "wld" not in text


# ---------------------------------------------------------------- performance on the demo ledger

def test_demo_performance_totals(demo):
    out = run("performance.py", demo, "--to", "2026-09-30", "--benchmark", "WLD")
    assert [a["account"] for a in out["scope"]["accounts"]] == ["DemoBroker / Brokerage", "DemoExchange / Spot"]
    assert (out["from"], out["days"]) == ("2025-12-31", 273)      # first snapshot; 31+28+31+30+31+30+31+31+30
    # start: broker 100 WLD * 100 + 100 NLCO * 50 + cash 0 = 15000, exchange 0.1 BTC * 60000 = 6000 -> 21000
    # end: positions 28432.00 + broker cash 930.64 = 29362.64
    #   broker cash = 9 * 500 deposits - WLD buys (4 * 957 + 9 fees = 3837) - ACME 1928.61 + dividend 45
    #                 - tax 6.75 + sale 2158 = 930.64        (957 = sum of the nine WLD month-end prices)
    # flows: 9 deposits of 500 = 4500; gain = 29362.64 - 21000 - 4500 = 3862.64
    assert (out["start_value"], out["end_value"], out["net_external_flows"], out["gain"]) == \
        ("21000.00", "29362.64", "4500.00", "3862.64")
    assert out["flows_by_kind"] == {"deposit": "4500.00"}
    assert out["income"] == {"dividends": "45.00", "interest": "0.00", "total": "45.00"}
    # fees: 9 WLD buys * 1.00 + ACME 2.00 + NLCO sale 2.00 = 13.00; tax: 6.75 withheld on the dividend
    assert (out["costs"]["fees"], out["costs"]["taxes"], out["costs"]["total"]) == ("13.00", "6.75", "19.75")
    flows = out["money_weighted_return"]["cash_flows"]
    assert len(flows) == 11 and flows[0]["amount"] == "-21000.00" and flows[-1]["amount"] == "29362.64"
    assert [f["date"] for f in flows[1:-1]] == [f"2026-{m:02d}-27" for m in range(1, 10)]
    assert all(f["amount"] == "-500.00" for f in flows[1:-1])
    # the XIRR must solve: -21000 at day 0, -500 on the 27th of each month, +29362.64 on day 273
    r = out["money_weighted_return"]["xirr_annualised"]
    timed = [(0, -21000.0)] + [(pr.days("2025-12-31", f"2026-{m:02d}-27") / 365, -500.0) for m in range(1, 10)]
    timed.append((273 / 365, 29362.64))
    assert npv(r, timed) == pytest.approx(0, abs=0.05)
    assert 0.20 < r < 0.26                                        # roughly 3862.64 gain on ~23000 over 9 months
    assert out["money_weighted_return"]["return_over_period"] == pytest.approx((1 + r) ** (273 / 365) - 1, abs=1e-5)
    twr = out["time_weighted_return"]
    assert twr["valuation_dates"] == seed_demo.MONTH_ENDS and twr["observations"] == 10
    assert twr["annualised"] is None                              # shorter than a year
    # January: WLD 104 * 102 = 10608, NLCO 100 * 51 = 5100, ACME 2100 USD / 1.09 = 1926.61, BTC 6200,
    # cash 500 - 409 - 1928.61 = -1837.61 -> 21997.00. Modified Dietz: the 500 arrived on the 27th, 4 of the
    # 31 days before the month end: (21997 - 21000 - 500) / (21000 + 500 * 4 / 31) = 497 / 21064.516 = 0.023594
    first = twr["periods"][0]
    assert (first["end_value"], first["flows"], first["return"]) == (21997.0, 500.0, 0.023594)
    # February: 108 * 101 + 100 * 49 + 2200 / 1.08 + 5800 + (-1837.61 + 500 - 405) = 21902.43
    # (21902.43 - 21997 - 500) / (21997 + 500 * 1 / 28) = -594.57 / 22014.857 = -0.027008
    assert twr["periods"][1]["return"] == pytest.approx(-0.027008, abs=1e-6)
    assert 0.15 < twr["return_over_period"] < 0.18                # gain 3862.64 on roughly 21000-25500 invested
    gains = {p["label"]: (p["value"], p["cost_basis"], p["unrealised_gain"]) for p in out["positions"]}
    # WLD cost 10000 + 3837 = 13837; NLCO 60 left at average cost 50 = 3000; ACME cost 1928.61; BTC 6000
    assert gains == {"WLD": ("15232.00", "13837.00", "1395.00"), "NLCO": ("3300.00", "3000.00", "300.00"),
                     "ACME": ("2500.00", "1928.61", "571.39"), "BTC": ("7400.00", "6000.00", "1400.00")}
    b = out["benchmark"]
    assert (b["start_price"], b["end_price"], b["price_return_base"]) == ("100.00", "112.00", 0.12)
    assert b["time_weighted_return_minus_benchmark"] == pytest.approx(twr["return_over_period"] - 0.12, abs=1e-6)
    assert out["complete"] is True and out["warnings"] == []


def test_demo_performance_one_account(demo):
    out = run("performance.py", demo, "--to", "2026-09-30", "--account", "Spot")
    # the exchange account only holds 0.1 BTC: 6000 -> 7400 with no flows
    assert (out["start_value"], out["end_value"], out["net_external_flows"], out["gain"]) == \
        ("6000.00", "7400.00", "0.00", "1400.00")
    assert out["time_weighted_return"]["return_over_period"] == pytest.approx(0.233333, abs=1e-6)   # 74000/60000 - 1
    # annual rate for 23.33% in 273 days: 1.233333 ^ (365 / 273) - 1 = 0.3236
    assert out["money_weighted_return"]["xirr_annualised"] == pytest.approx(1.2333333 ** (365 / 273) - 1, abs=1e-5)
    assert out["money_weighted_return"]["return_over_period"] == pytest.approx(0.233333, abs=1e-5)
    dd = out["risk"]["max_drawdown"]
    # BTC month ends: 60, 62, 58, 65, 70, 68, 72, 75, 71, 74 (thousands). Falls: 58/62 - 1 = -0.064516,
    # 68/70 - 1 = -0.028571, 71/75 - 1 = -0.053333 -> worst is January to February
    assert dd["drawdown"] == pytest.approx(-0.064516, abs=1e-6)
    assert (dd["peak_date"], dd["trough_date"]) == ("2026-01-31", "2026-02-28")
    assert out["risk"]["volatility"]["returns_used"] == 9
    assert "estimate from 10 observations" in out["risk"]["volatility"]["label"]
    # between two chosen dates: 2026-03-31 (65000) to 2026-06-30 (72000): 72/65 - 1 = 0.107692
    q = run("performance.py", demo, "--from", "2026-03-31", "--to", "2026-06-30", "--account", "4")
    assert q["time_weighted_return"]["return_over_period"] == pytest.approx(0.107692, abs=1e-6)
    assert q["gain"] == "700.00"


def test_benchmark_that_cannot_be_used(demo):
    out = run("performance.py", demo, "--to", "2026-09-30", "--benchmark", "NOPE")
    assert out["benchmark"]["available"] is False and "not found" in out["benchmark"]["reason"]
    early = run("performance.py", demo, "--from", "2025-06-30", "--to", "2026-09-30", "--benchmark", "WLD")
    assert early["benchmark"]["available"] is False and "no price" in early["benchmark"]["reason"]


# ---------------------------------------------------------------- fees

def test_demo_fees(demo):
    out = run("fees.py", demo, "--as-of", "2026-09-30")
    (row,) = out["rows"]                                           # only the brokerage account paid anything
    assert (row["account"], row["year"]) == ("DemoBroker / Brokerage", 2026)
    assert (row["fees"], row["taxes"], row["total"]) == ("13.00", "6.75", "19.75")   # see test_demo_performance_totals
    # brokerage value at the nine month ends of 2026 (WLD + NLCO + ACME in EUR + cash):
    #   Jan 10608 + 5100 + 1926.61 - 1837.61 = 15797.00     Feb 10908 + 4900 + 2037.04 - 1742.61 = 16102.43
    #   Mar 11648 + 4800 + 1954.55 - 1659.61 = 16742.94     Apr 12296 + 5000 + 2053.57 - 1584.61 = 17764.96
    #   May 12600 + 5200 + 2252.25 - 1505.61 = 18546.64     Jun 13392 + 5100 + 2300.88 - 1400.36 = 19392.52
    #   Jul 14080 + 5300 + 2276.79 - 1341.36 = 20315.43     Aug 14388 + 3240 + 2368.42 +  879.64 = 20876.06
    #   Sep 15232 + 3300 + 2500.00 +  930.64 = 21962.64     sum 167500.62 / 9 = 18611.18
    assert row["average_value"] == "18611.18" and row["average_from"]["month_ends_used"] == 9
    assert row["fees_share_of_average_value"] == "0.000699"       # 13.00 / 18611.18
    assert row["taxes_share_of_average_value"] == "0.000363"      # 6.75 / 18611.18
    assert row["total_share_of_average_value"] == "0.001061"      # 19.75 / 18611.18
    assert out["by_year"] == [{"year": 2026, "fees": "13.00", "taxes": "6.75", "total": "19.75",
                               "average_value_of_listed_accounts": "18611.18",
                               "total_share_of_average_value": "0.001061"}]
    # up to the end of March: three WLD buys (3.00) and the ACME buy (2.00); the dividend tax came in June
    q1 = run("fees.py", demo, "--as-of", "2026-03-31")
    assert (q1["rows"][0]["fees"], q1["rows"][0]["taxes"]) == ("5.00", "0.00")
    # (15797.00 + 16102.43 + 16742.94) / 3 = 16214.12
    assert q1["rows"][0]["average_value"] == "16214.12"
    assert run("fees.py", demo, "--as-of", "2026-09-30", "--year", "2025")["rows"] == []
    assert run("fees.py", demo, "--as-of", "2026-09-30", "--account", "Spot")["rows"] == []


def test_fees_small_ledger(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.account(2, "UsdAcct", currency="USD")
    lg.balance(1, "2025-01-05", "500.00")
    lg.balance(1, "2025-01-31", "1000.00")
    lg.balance(1, "2025-02-28", "3000.00")
    lg.tx(1, "2025-01-10", "-1.00", "fee")                # custody fee
    lg.tx(1, "2025-02-10", "-12.00", "fee")
    lg.tx(1, "2025-02-11", "-5.00", "tax")
    lg.tx(1, "2025-02-12", "2.00", "tax")                 # refund
    lg.tx(1, "2024-12-15", "-7.00", "fee")                # previous year, no value known for that year
    lg.balance(2, "2025-01-31", "2200.00")                # USD
    lg.tx(2, "2025-01-20", "-110.00", "buy", fee="1.10", currency="USD")
    lg.fx("2025-01-01", "USD", "1.1000")
    path = lg.done()

    out = run("fees.py", path, "--as-of", "2025-02-28")
    rows = {(r["account"], r["year"]): r for r in out["rows"]}
    main = rows[("TestBroker / Main", 2025)]
    # fees 1 + 12 = 13; taxes 5 - 2 = 3; average of month ends (1000 + 3000) / 2 = 2000
    assert (main["fees"], main["taxes"], main["total"], main["average_value"]) == ("13.00", "3.00", "16.00", "2000.00")
    assert (main["fees_share_of_average_value"], main["taxes_share_of_average_value"],
            main["total_share_of_average_value"]) == ("0.006500", "0.001500", "0.008000")
    usd = rows[("TestBroker / UsdAcct", 2025)]
    # fee 1.10 USD / 1.10 = 1.00 EUR; account worth 2200 USD / 1.10 = 2000 EUR at both month ends
    assert (usd["fees"], usd["average_value"], usd["fees_share_of_average_value"]) == ("1.00", "2000.00", "0.000500")
    old = rows[("TestBroker / Main", 2024)]
    # 2024: the fee is counted, but there is no balance in 2024 -> no average and no share (not zero)
    assert (old["fees"], old["average_value"], old["fees_share_of_average_value"]) == ("7.00", None, None)
    assert old["average_from"]["month_ends_used"] == 0
    years = {y["year"]: y for y in out["by_year"]}
    # 2025: fees 13 + 1 = 14, taxes 3, over 2000 + 2000 = 4000 -> 17 / 4000 = 0.00425
    assert (years[2025]["fees"], years[2025]["total"], years[2025]["total_share_of_average_value"]) == \
        ("14.00", "17.00", "0.004250")
    assert years[2024]["total_share_of_average_value"] is None

    # mid-January there is no month end yet: the as-of date itself is the only observation (balance 500)
    jan = run("fees.py", path, "--as-of", "2025-01-15", "--account", "Main", "--year", "2025")
    (row,) = jan["rows"]
    assert (row["fees"], row["average_value"], row["fees_share_of_average_value"]) == ("1.00", "500.00", "0.002000")
    assert row["average_from"]["month_ends_used"] == 1 and row["average_from"]["first"] == "2025-01-15"


def test_fees_missing_fx_rate_is_reported(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "UsdAcct", currency="USD")
    lg.tx(1, "2025-01-20", "-3.00", "fee", currency="USD")
    path = lg.done()
    out = run("fees.py", path, "--as-of", "2025-02-28")
    # the 3 USD cannot be converted: the row says so instead of presenting 0.00 as the full answer
    row = out["rows"][0]
    assert out["complete"] is False and row["complete"] is False
    assert (row["fees"], row["amounts_left_out_for_missing_fx"]) == ("0.00", 1)
    assert any("No FX rate" in n and "USD on 2025-01-20" in n for n in out["notes"])


@pytest.mark.parametrize("tool", ["allocation.py", "drift.py", "performance.py", "fees.py"])
def test_help_text_is_the_module_docstring(tool):
    res = subprocess.run([sys.executable, str(ROOT / "tools" / tool), "--help"], capture_output=True, text=True)
    assert res.returncode == 0 and "Usage: python tools/" + tool in res.stdout


# ---------- unrealised gain: price effect and currency effect ----------

def usd_account_ledger(tmp_path: Path, rebuilt: bool = True) -> Path:
    """A USD account. 10 X bought at 100 USD when 1 EUR = 1.25 USD; today X is 110 USD and 1 EUR = 1.00 USD."""
    lg = Ledger(tmp_path)
    lg.account(1, "Dollar", currency="USD")
    lg.instrument(1, "X", currency="USD")
    lg.fx("2025-01-01", "USD", "1.2500")
    lg.fx("2026-01-01", "USD", "1.0000")
    lg.tx(1, "2025-01-01", "1000.00", "deposit", currency="USD")
    if rebuilt:
        lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "10", currency="USD")
    lg.balance(1, "2025-01-01", "0.00")
    lg.position(1, 1, "2025-01-01", "10", "1000.00")
    lg.price(1, "2025-01-01", "100.00", "USD")
    lg.price(1, "2026-01-01", "110.00", "USD")
    return lg.done()


def test_gain_on_a_foreign_account_is_split_into_price_and_currency(tmp_path):
    out = run("performance.py", usd_account_ledger(tmp_path), "--from", "2025-01-01", "--to", "2026-01-01")
    pos = out["positions"][0]
    # value today      10 x 110 USD = 1100 USD = 1100.00 EUR at 1.00
    # cost today's rate 1000 USD = 1000.00 EUR -> price gain 100.00
    # cost when bought  1000 USD / 1.25 = 800.00 EUR -> total gain 300.00, so the currency added 200.00
    assert (pos["value"], pos["cost_basis"], pos["cost_at_purchase_rates"]) == ("1100.00", "1000.00", "800.00")
    assert (pos["price_gain"], pos["currency_gain"], pos["unrealised_gain"]) == ("100.00", "200.00", "300.00")
    assert pos["gain_basis"] == "split"
    assert pos["unrealised_return"] == pytest.approx(0.375)          # 300 / 800
    # the same total as the account-level gain: start value 800.00 EUR, end value 1100.00 EUR, no flows
    assert out["gain"] == "300.00"
    assert any(n.startswith("gain_basis split") for n in out["notes"])


def test_gain_without_purchase_history_says_the_currency_effect_is_missing(tmp_path):
    # the position came from a snapshot; no buy is in the ledger, so the purchase-date rate is unknown
    out = run("performance.py", usd_account_ledger(tmp_path, rebuilt=False), "--to", "2026-01-01")
    pos = out["positions"][0]
    assert (pos["unrealised_gain"], pos["price_gain"], pos["currency_gain"]) == ("100.00", "100.00", "unknown")
    assert pos["gain_basis"] == "price_only" and "cost_at_purchase_rates" not in pos
    assert any("NOT included" in n for n in out["notes"])


def test_gain_split_uses_average_cost_after_a_partial_sale(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Dollar", currency="USD")
    lg.instrument(1, "X", currency="USD")
    for d, r in (("2025-01-01", "1.2500"), ("2025-06-01", "1.0000"), ("2026-01-01", "1.0000")):
        lg.fx(d, "USD", r)
    lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "10", currency="USD")     # 800.00 EUR
    lg.tx(1, "2025-06-01", "-1000.00", "buy", 1, "10", currency="USD")     # 1000.00 EUR
    lg.tx(1, "2025-07-01", "600.00", "sell", 1, "-5", currency="USD")      # a quarter of the holding
    lg.position(1, 1, "2025-07-01", "15", "1500.00")                       # 2000 USD x 15/20
    lg.price(1, "2026-01-01", "100.00", "USD")
    out = run("performance.py", lg.done(), "--to", "2026-01-01")
    pos = out["positions"][0]
    # cost at purchase rates: (800 + 1000) x 15/20 = 1350.00 EUR; value 15 x 100 = 1500.00 EUR
    assert (pos["cost_at_purchase_rates"], pos["unrealised_gain"]) == ("1350.00", "150.00")
    assert (pos["price_gain"], pos["currency_gain"]) == ("0.00", "150.00")   # 1500 - 1500, then the rest


def test_gain_on_a_base_currency_account_is_unchanged(tmp_path):
    out = run("performance.py", doubling_ledger(tmp_path), "--from", "2025-01-01", "--to", "2026-01-01")
    pos = out["positions"][0]
    assert pos["unrealised_gain"] == "100.00" and pos["gain_basis"] == "base_account"
    assert "price_gain" not in pos and "currency_gain" not in pos


def test_gain_split_resets_after_selling_everything_and_buying_again(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Dollar", currency="USD")
    lg.instrument(1, "X", currency="USD")
    for d, r in (("2025-01-01", "1.2500"), ("2025-03-01", "1.0000"), ("2025-06-01", "2.0000"),
                 ("2026-01-01", "1.6000")):
        lg.fx(d, "USD", r)
    lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "10", currency="USD")
    lg.tx(1, "2025-03-01", "1100.00", "sell", 1, "-10", currency="USD")    # nothing left
    lg.tx(1, "2025-06-01", "-800.00", "buy", 1, "8", currency="USD")       # 800 USD / 2.00 = 400.00 EUR
    lg.position(1, 1, "2025-06-01", "8", "800.00")
    lg.price(1, "2026-01-01", "120.00", "USD")                             # 960 USD / 1.60 = 600.00 EUR
    pos = run("performance.py", lg.done(), "--to", "2026-01-01")["positions"][0]
    # cost at today's rate 800 / 1.60 = 500.00 -> price gain 100.00; total 600 - 400 = 200.00; currency 100.00
    assert (pos["cost_at_purchase_rates"], pos["price_gain"], pos["currency_gain"], pos["unrealised_gain"]) == \
        ("400.00", "100.00", "100.00", "200.00")


def test_gain_split_is_refused_when_the_history_or_the_rate_cannot_be_trusted(tmp_path):
    def build(name, rate_date, oversold):
        lg = Ledger(tmp_path, name)
        lg.account(1, "Dollar", currency="USD")
        lg.instrument(1, "X", currency="USD")
        lg.fx(rate_date, "USD", "1.2500")
        lg.fx("2026-01-01", "USD", "1.0000")
        if oversold:
            lg.tx(1, "2024-12-01", "900.00", "sell", 1, "-10", currency="USD")     # sold before any buy
            lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "10", currency="USD")
        lg.tx(1, "2025-01-01", "-1000.00", "buy", 1, "10", currency="USD")
        lg.position(1, 1, "2025-01-01", "10", "1000.00")
        lg.price(1, "2026-01-01", "110.00", "USD")
        return run("performance.py", lg.done(), "--to", "2026-01-01")["positions"][0]

    assert build("ok.db", "2025-01-01", False)["gain_basis"] == "split"
    assert build("old_rate.db", "2020-01-01", False)["gain_basis"] == "price_only"   # the only rate is 5 years old
    assert build("oversold.db", "2024-12-01", True)["gain_basis"] == "price_only"    # the replay hit a problem
