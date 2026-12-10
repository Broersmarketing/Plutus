"""Tests for the diversification helpers: region weights (allocation.py, goals_targets.py, drift.py),
new money toward targets (drift.py --new-money) and a stress test of a hypothetical mix (stress_test.py --mix).

Every tool is run as a script on a synthetic ledger in pytest's tmp_path, the way the agent runs it.
Expected values are worked out by hand in the comments, never copied from the tool's output.

Demo ledger (tests/fixtures/seed_demo.py) on 2026-09-30, base EUR:
  WLD  etf     136 x 112.00            = 15232.00   domicile IE; look-through below
  ACME equity   10 x 280.00 USD / 1.12 =  2500.00   US
  NLCO equity   60 x  55.00            =  3300.00   NL
  BTC  crypto  0.1 x 74000.00          =  7400.00   no country
  portfolio (positions only)             28432.00
  cash in asset accounts: 14106.64 + 22700.00 + 930.64 + 0.00 = 37737.28
  financial basis = 28432.00 + 37737.28 = 66169.28
  net assets = 228607.98 (home 420000.00, mortgage -257500.00, card -61.30)
  WLD look-through: ACME 10% (US) = 1523.20, NLCO 2% (NL) = 304.64, Rest of US 58% (US) = 8834.56,
                    Rest of Europe 20% (country 'EU') = 3046.40, Rest of Asia 10% (country 'ASIA') = 1523.20
  Seeded target: asset_class etf 0.60 (band 0.50 - 0.70).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools.lib import db  # noqa: E402

AS_OF = "2026-09-30"
NOW = "2026-10-01T00:00:00Z"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.delenv("PLUTUS_DB", raising=False)


@pytest.fixture
def demo(tmp_path) -> Path:
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    return path


def run(tool: str, path: Path, *args: str, ok: bool = True) -> dict:
    res = subprocess.run([sys.executable, str(ROOT / "tools" / tool), *args, "--db", str(path)],
                         capture_output=True, text=True, env=os.environ.copy(), cwd=ROOT)
    out = json.loads(res.stdout)          # exactly one JSON object on stdout, also on failure
    assert out["ok"] is ok, out
    assert (res.returncode == 0) is ok
    return out


def by_bucket(rows: list[dict], key: str = "bucket") -> dict:
    return {r[key]: r for r in rows}


def set_target(path: Path, dimension: str, bucket: str, *values: str) -> dict:
    return run("goals_targets.py", path, "target", "set", "--dimension", dimension, "--bucket", bucket, *values)


# ---------------------------------------------------------------- region weights

def test_demo_region_weights_with_look_through(demo):
    out = run("allocation.py", demo, "--as-of", AS_OF, "--look-through")
    region = by_bucket(out["by"]["region"])
    # north_america = ACME direct 2500.00 + ACME in WLD 1523.20 + Rest of US 8834.56 = 12857.76
    #   -> 12857.76 / 28432 = 0.4522 of the portfolio, 12857.76 / 228607.98 = 0.0562 of net assets
    assert (region["north_america"]["portfolio_value"], region["north_america"]["share_of_portfolio"],
            region["north_america"]["share_of_net_assets"]) == ("12857.76", "0.4522", "0.0562")
    # europe = NLCO direct 3300.00 + NLCO in WLD 304.64 = 3604.64 -> 0.1268
    assert (region["europe"]["portfolio_value"], region["europe"]["share_of_portfolio"]) == ("3604.64", "0.1268")
    # 'EU' and 'ASIA' are not countries: 3046.40 + 1523.20 = 4569.60 -> 0.1607, never guessed
    assert (region["unmapped"]["portfolio_value"], region["unmapped"]["share_of_portfolio"]) == ("4569.60", "0.1607")
    # bitcoin has no country: unknown, as in by.country; 7400 / 28432 = 0.2603
    assert (region["unknown"]["portfolio_value"], region["unknown"]["share_of_portfolio"]) == ("7400.00", "0.2603")
    # cash, home and debts: 228607.98 - 28432.00 = 200175.98, none of it in the portfolio
    assert (region["not_applicable"]["value"], region["not_applicable"]["portfolio_value"]) == ("200175.98", "0.00")
    assert set(region) == {"north_america", "europe", "unmapped", "unknown", "not_applicable"}
    unmapped = by_bucket(out["region_map"]["unmapped_countries"], "country")
    # EU 3046.40 / 28432 = 0.1071 (/ 228607.98 = 0.0133); ASIA 1523.20 / 28432 = 0.0536
    assert (unmapped["EU"]["value"], unmapped["EU"]["share_of_portfolio"], unmapped["EU"]["share_of_net_assets"]) == \
        ("3046.40", "0.1071", "0.0133")
    assert (unmapped["ASIA"]["value"], unmapped["ASIA"]["share_of_portfolio"]) == ("1523.20", "0.0536")
    assert [r["country"] for r in out["region_map"]["unmapped_countries"]] == ["EU", "ASIA"]    # largest first
    assert out["region_map"]["buckets"] == ["north_america", "europe", "japan", "pacific_ex_japan", "emerging", "other"]
    assert "MSCI" in out["region_map"]["source"] and "2025" in out["region_map"]["source"]
    assert any("'unmapped'" in n and "EU" in n and "ASIA" in n for n in out["notes"])


def test_demo_region_weights_without_look_through(demo):
    out = run("allocation.py", demo, "--as-of", AS_OF)
    region = by_bucket(out["by"]["region"])
    # WLD is one line: its country IE is a domicile, so it is not counted as europe. 15232 / 28432 = 0.5357
    assert (region["fund_not_looked_through"]["portfolio_value"],
            region["fund_not_looked_through"]["share_of_portfolio"]) == ("15232.00", "0.5357")
    # only direct ACME is US: 2500 / 28432 = 0.0879 (/ 228607.98 = 0.0109); NLCO 3300 / 28432 = 0.1161
    assert (region["north_america"]["share_of_portfolio"], region["north_america"]["share_of_net_assets"]) == \
        ("0.0879", "0.0109")
    assert (region["europe"]["portfolio_value"], region["europe"]["share_of_portfolio"]) == ("3300.00", "0.1161")
    assert region["unknown"]["portfolio_value"] == "7400.00"
    assert "unmapped" not in region and out["region_map"]["unmapped_countries"] == []
    assert by_bucket(out["by"]["country"])["IE"]["portfolio_value"] == "15232.00"   # by.country is unchanged
    assert any("fund_not_looked_through" in n for n in out["notes"])


def edge_country_ledger(tmp_path: Path) -> Path:
    """Nine stocks of 10 x 10.00 = 100.00 EUR each, in countries where the region is a judgement call."""
    path = tmp_path / "edge.db"
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    src = db.start_source(conn, "seed", "test_allocation_coach.py", "synthetic")
    conn.execute("INSERT INTO institutions(id, name, kind, created_at) VALUES (1, 'TestBroker', 'broker', ?)", (NOW,))
    conn.execute("INSERT INTO accounts(id, institution_id, name, kind, currency, created_at) "
                 "VALUES (1, 1, 'Broker', 'brokerage', 'EUR', ?)", (NOW,))
    for i, country in enumerate(["IL", "KR", "PL", "GR", "JP", "HK", "VN", "ZZ", "us"], start=1):
        conn.execute("INSERT INTO instruments(id, symbol, name, asset_class, currency, country) "
                     "VALUES (?, ?, ?, 'equity', 'EUR', ?)", (i, f"S{i}", f"Stock {i}", country))
        conn.execute("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (?, ?, '10.00', 'EUR', ?)",
                     (i, AS_OF, src))
        conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                     "VALUES (1, ?, ?, '10', '100.00', ?)", (i, AS_OF, src))
    conn.commit()
    conn.close()
    return path


def test_region_edge_countries_and_unmapped_code(tmp_path):
    out = run("allocation.py", edge_country_ledger(tmp_path), "--as-of", AS_OF)
    region = by_bucket(out["by"]["region"])
    # 900.00 in total. KR, PL and GR are MSCI emerging: 300 / 900 = 0.3333. IL (MSCI developed, Europe & Middle
    # East) is europe; JP japan; HK pacific_ex_japan; VN (frontier) other; 'us' is read as US. 100 / 900 = 0.1111
    assert (region["emerging"]["value"], region["emerging"]["share_of_portfolio"]) == ("300.00", "0.3333")
    for name in ("europe", "japan", "pacific_ex_japan", "other", "north_america", "unmapped"):
        assert (region[name]["value"], region[name]["share_of_portfolio"]) == ("100.00", "0.1111"), name
    # ZZ is not in regions.json: it is unmapped and named, not guessed
    assert out["region_map"]["unmapped_countries"] == [
        {"country": "ZZ", "value": "100.00", "share_of_net_assets": "0.1111", "portfolio_value": "100.00",
         "share_of_portfolio": "0.1111"}]


def test_regions_file_is_consistent():
    data = json.loads((ROOT / "tools" / "lib" / "regions.json").read_text(encoding="utf-8"))
    assert data["buckets"] == ["north_america", "europe", "japan", "pacific_ex_japan", "emerging", "other"]
    assert "MSCI" in data["source"] and "2025" in data["source"] and "edit" in data["note"]
    countries = data["countries"]
    assert all(code == code.upper() and len(code) == 2 for code in countries)
    assert set(countries.values()) <= set(data["buckets"])
    # MSCI ACWI as known in 2025: 23 developed and 24 emerging markets, all present
    developed = {"US": "north_america", "CA": "north_america", "JP": "japan",
                 **{c: "europe" for c in ["AT", "BE", "DK", "FI", "FR", "DE", "IE", "IL", "IT", "NL", "NO", "PT",
                                          "ES", "SE", "CH", "GB"]},
                 **{c: "pacific_ex_japan" for c in ["AU", "HK", "NZ", "SG"]}}
    emerging = ["BR", "CL", "CO", "MX", "PE", "CZ", "EG", "GR", "HU", "KW", "PL", "QA", "SA", "ZA", "TR", "AE",
                "CN", "IN", "ID", "KR", "MY", "PH", "TW", "TH"]
    assert (len(developed), len(emerging)) == (23, 24)
    assert all(countries[c] == b for c, b in developed.items())
    assert all(countries[c] == "emerging" for c in emerging)
    assert all(countries[c] == "other" for c in ["VN", "NG", "AR", "RU", "PK", "RO"])   # frontier / standalone


# ---------------------------------------------------------------- region targets

def test_region_target_set_and_refused(demo):
    out = set_target(demo, "region", "Emerging", "--target", "0.10", "--max", "0.20")
    assert (out["status"], out["target"]["dimension"], out["target"]["bucket"]) == ("created", "region", "emerging")
    assert "schema_upgraded" not in out                         # a new ledger already allows region
    assert set_target(demo, "region", "*", "--max", "0.70")["target"]["bucket"] == "*"
    bad = run("goals_targets.py", demo, "target", "set", "--dimension", "region", "--bucket", "mars",
              "--target", "0.1", ok=False)
    assert "unknown region 'mars'" in bad["error"] and "emerging" in bad["regions"]
    # the buckets the tool reports for what it cannot place are not targets one can set
    for word in ("unmapped", "unknown", "fund_not_looked_through"):
        run("goals_targets.py", demo, "target", "set", "--dimension", "region", "--bucket", word,
            "--target", "0.1", ok=False)
    listed = run("goals_targets.py", demo, "target", "list", "--dimension", "region")
    assert [(t["bucket"], t["target"], t["max"]) for t in listed["targets"]] == [("*", None, "0.70"),
                                                                                ("emerging", "0.10", "0.20")]
    assert listed["target_sums"] == {"region": "0.10"}


def test_region_target_on_a_ledger_made_before_region_existed(tmp_path):
    # the targets CHECK of an older ledger has no 'region'; CREATE TABLE IF NOT EXISTS cannot change it
    old_schema = (ROOT / "tools" / "lib" / "schema.sql").read_text(encoding="utf-8") \
        .replace("'country','region','sector'", "'country','sector'")
    assert "('asset_class','currency','country','sector','position','cash_months')" in old_schema
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute("INSERT INTO settings(key, value) VALUES ('base_currency', 'EUR')")
    conn.execute("INSERT INTO targets(id, dimension, bucket, target, min_value, max_value) "
                 "VALUES (7, 'asset_class', 'etf', '0.60', '0.50', '0.70')")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO targets(dimension, bucket, target) VALUES ('region', 'europe', '0.3')")
    conn.close()

    def table_sql() -> str:
        with sqlite3.connect(path) as c:
            return c.execute("SELECT sql FROM sqlite_master WHERE name = 'targets'").fetchone()[0]

    # a refused bucket changes nothing, not even the table
    run("goals_targets.py", path, "target", "set", "--dimension", "region", "--bucket", "mars", "--target", "0.1",
        ok=False)
    assert "'region'" not in table_sql()
    out = set_target(path, "region", "europe", "--target", "0.30")
    assert "'region'" in table_sql()
    assert out["status"] == "created" and "rebuilt" in out["schema_upgraded"]
    again = set_target(path, "region", "japan", "--target", "0.05")
    assert "schema_upgraded" not in again
    rows = {t["id"]: (t["dimension"], t["bucket"], t["target"], t["min"], t["max"])
            for t in run("goals_targets.py", path, "target", "list")["targets"]}
    assert rows[7] == ("asset_class", "etf", "0.60", "0.50", "0.70")         # kept, with its id
    assert {v[:3] for v in rows.values()} == {("asset_class", "etf", "0.60"), ("region", "europe", "0.30"),
                                              ("region", "japan", "0.05")}


# ---------------------------------------------------------------- drift: region rows

def test_drift_region_row_with_and_without_look_through(demo):
    set_target(demo, "region", "north_america", "--target", "0.50", "--min", "0.40", "--max", "0.60")
    looked = run("drift.py", demo, "--as-of", AS_OF, "--look-through")
    row = by_bucket([r for r in looked["rows"] if r["dimension"] == "region"])["north_america"]
    # 12857.76 / 28432 = 0.4522 -> 45.22 - 50 = -4.78 points; 12857.76 - 0.50 x 28432 (14216.00) = -1358.24
    assert (row["actual"], row["actual_value"], row["difference_points"], row["difference_amount"], row["status"]) == \
        ("0.4522", "12857.76", "-4.78", "-1358.24", "within_band")
    untargeted = by_bucket([u for u in looked["untargeted_buckets"] if u["dimension"] == "region"])
    assert untargeted["unmapped"]["actual_value"] == "4569.60" and untargeted["europe"]["actual_value"] == "3604.64"
    assert any("'unmapped'" in n for n in looked["notes"])

    flat = run("drift.py", demo, "--as-of", AS_OF)
    row = by_bucket([r for r in flat["rows"] if r["dimension"] == "region"])["north_america"]
    # without look-through only direct ACME counts: 2500 / 28432 = 0.0879, below the 0.40 minimum by
    # 0.40 x 28432 - 2500 = 11372.80 - 2500 = 8872.80
    assert (row["actual"], row["status"]) == ("0.0879", "below_min")
    assert row["amount_to_band"] == {"amount": "8872.80", "bucket_is": "below band"}
    untargeted = by_bucket([u for u in flat["untargeted_buckets"] if u["dimension"] == "region"])
    assert untargeted["fund_not_looked_through"]["actual_value"] == "15232.00"
    assert any("--look-through" in n and "fund_not_looked_through" in n for n in flat["notes"])


# ---------------------------------------------------------------- drift --new-money

def test_new_money_split_in_proportion_to_shortfalls(demo):
    set_target(demo, "asset_class", "equity", "--target", "0.25")
    set_target(demo, "asset_class", "crypto", "--target", "0.15")
    before = hashlib.sha256(demo.read_bytes()).hexdigest()
    out = run("drift.py", demo, "--as-of", AS_OF, "--new-money", "1000")
    nm = out["new_money"]
    # T = 28432.00, D = 1000.00, T + D = 29432.00
    # etf:    0.60 x 29432 = 17659.20 - 15232.00 = 2427.20 short
    # equity: 0.25 x 29432 =  7358.00 -  5800.00 = 1558.00 short
    # crypto: 0.15 x 29432 =  4414.80 -  7400.00 < 0 -> 0
    # shortfalls 3985.20 > 1000: etf 1000 x 2427.20 / 3985.20 = 609.0535 -> 609.05,
    #                            equity 1000 x 1558.00 / 3985.20 = 390.9465 -> 390.95; 609.05 + 390.95 = 1000.00
    assert (nm["dimension"], nm["basis"], nm["deposit"], nm["basis_total_before"], nm["basis_total_after"]) == \
        ("asset_class", "portfolio", "1000.00", "28432.00", "29432.00")
    assert (nm["method"], nm["shortfall_total"], nm["assigned_total"], nm["left_over"]) == \
        ("split_in_proportion_to_shortfall", "3985.20", "1000.00", "0.00")
    rows = by_bucket(nm["buckets"])
    assert [r["bucket"] for r in nm["buckets"]] == ["etf", "equity", "crypto"]           # largest amount first
    # etf share after = (15232 + 609.05) / 29432 = 0.5382; equity (5800 + 390.95) / 29432 = 0.2103;
    # crypto gets nothing: 7400 / 29432 = 0.2514 (was 7400 / 28432 = 0.2603)
    assert rows["etf"] == {"bucket": "etf", "current_value": "15232.00", "current_share": "0.5357", "target": "0.60",
                           "value_at_target_after_deposit": "17659.20", "shortfall": "2427.20",
                           "amount_from_new_money": "609.05", "share_after": "0.5382"}
    assert (rows["equity"]["shortfall"], rows["equity"]["amount_from_new_money"], rows["equity"]["share_after"]) == \
        ("1558.00", "390.95", "0.2103")
    assert (rows["crypto"]["shortfall"], rows["crypto"]["amount_from_new_money"], rows["crypto"]["current_share"],
            rows["crypto"]["share_after"]) == ("0.00", "0.00", "0.2603", "0.2514")
    assert nm["nothing_sold"] is True and "not orders" in nm["what_this_is"]
    assert any("not orders" in n and "nothing is sold" in n for n in nm["notes"])
    assert not any("Rounding" in n for n in nm["notes"])
    assert all(Decimal(r["amount_from_new_money"]) >= 0 for r in nm["buckets"])
    assert out["rows"] and out["basis_total"] == "28432.00"               # the normal drift result is still there
    assert hashlib.sha256(demo.read_bytes()).hexdigest() == before          # read-only


def test_new_money_one_bucket_and_left_over(demo):
    # only the seeded etf target (0.60). D = 1000: 0.60 x 29432 - 15232 = 2427.20 > 1000, so all 1000 goes to
    # etf: (15232 + 1000) / 29432 = 0.5515
    small = run("drift.py", demo, "--as-of", AS_OF, "--new-money", "1000")["new_money"]
    assert [(r["bucket"], r["amount_from_new_money"], r["share_after"]) for r in small["buckets"]] == \
        [("etf", "1000.00", "0.5515")]
    # untargeted buckets only get thinner: equity 5800 / 29432 = 0.1971
    assert by_bucket(small["buckets_without_target"])["equity"] == \
        {"bucket": "equity", "current_value": "5800.00", "current_share": "0.2040", "share_after": "0.1971"}
    # D = 5000: T + D = 33432; 0.60 x 33432 = 20059.20 - 15232 = 4827.20 < 5000 -> etf gets 4827.20,
    # 5000 - 4827.20 = 172.80 is left over; etf ends exactly on target: 20059.20 / 33432 = 0.6000
    big = run("drift.py", demo, "--as-of", AS_OF, "--new-money", "5000")["new_money"]
    assert big["method"] == "each_shortfall_filled"
    assert [(r["bucket"], r["shortfall"], r["amount_from_new_money"], r["share_after"]) for r in big["buckets"]] == \
        [("etf", "4827.20", "4827.20", "0.6000")]
    assert (big["assigned_total"], big["left_over"]) == ("4827.20", "172.80")
    assert any("172.80" in n and "not assigned" in n for n in big["notes"])


def test_new_money_rounding_cents_add_up_exactly(demo):
    for bucket in ("bond", "commodity", "other"):
        set_target(demo, "asset_class", bucket, "--target", "0.10")
    nm = run("drift.py", demo, "--as-of", AS_OF, "--new-money", "100")["new_money"]
    # T + D = 28532. etf: 0.60 x 28532 = 17119.20 - 15232 = 1887.20 short; bond, commodity, other hold nothing:
    # 0.10 x 28532 = 2853.20 short each. Shortfalls 1887.20 + 3 x 2853.20 = 10446.80.
    # etf 100 x 1887.20 / 10446.80 = 18.0649 -> 18.06; each other 100 x 2853.20 / 10446.80 = 27.3117 -> 27.31
    # 18.06 + 3 x 27.31 = 99.99: the missing cent goes to the largest part; bond, commodity and other tie,
    # so the first by name (bond) gets 27.32
    amounts = {r["bucket"]: r["amount_from_new_money"] for r in nm["buckets"]}
    assert amounts == {"bond": "27.32", "commodity": "27.31", "other": "27.31", "etf": "18.06"}
    assert sum(Decimal(a) for a in amounts.values()) == Decimal("100.00")
    assert (nm["assigned_total"], nm["left_over"]) == ("100.00", "0.00")
    assert any("0.01" in n and "largest part (bond)" in n for n in nm["notes"])

    run("goals_targets.py", demo, "target", "delete", "--dimension", "asset_class", "--bucket", "etf")
    nm = run("drift.py", demo, "--as-of", AS_OF, "--new-money", "100.01")["new_money"]
    # three equal shortfalls (0.10 x 28532.01 = 2853.201 each): 100.01 / 3 = 33.3367 -> 33.34 each,
    # 3 x 33.34 = 100.02, one cent too many: it comes off the largest part, the first by name (bond)
    amounts = {r["bucket"]: r["amount_from_new_money"] for r in nm["buckets"]}
    assert amounts == {"bond": "33.33", "commodity": "33.34", "other": "33.34"}
    assert sum(Decimal(a) for a in amounts.values()) == Decimal("100.01") and nm["left_over"] == "0.00"
    assert any("-0.01" in n and "(bond)" in n for n in nm["notes"])


def test_new_money_refusals(demo):
    for amount, words in [("0", "greater than 0"), ("-50", "greater than 0"), ("abc", "not a number"),
                          ("10.005", "two decimals"), ("1,000", "not a number")]:
        assert words in run("drift.py", demo, "--as-of", AS_OF, "--new-money", amount, ok=False)["error"], amount
    # no region targets are stored in the demo ledger
    out = run("drift.py", demo, "--as-of", AS_OF, "--new-money", "100", "--dimension", "region", ok=False)
    assert "no targets are stored for dimension 'region'" in out["error"]
    assert out["dimensions_with_targets"] == ["asset_class"]
    # a band without a point target cannot be split toward
    set_target(demo, "region", "europe", "--max", "0.40")
    assert "no --target value" in run("drift.py", demo, "--as-of", AS_OF, "--new-money", "100", "--dimension",
                                      "region", ok=False)["error"]
    assert "used with --new-money" in run("drift.py", demo, "--dimension", "region", ok=False)["error"]


# ---------------------------------------------------------------- stress_test --mix

def test_mix_stress_on_the_financial_basis(demo):
    before_hash = hashlib.sha256(demo.read_bytes()).hexdigest()
    out = run("stress_test.py", demo, "--scenario", "equities_down_30", "--as-of", AS_OF,
              "--mix", "asset_class:equity=0.7,bond=0.2,cash=0.1")
    assert out["kind"] == "model_result" and out["scenario"]["hypothetical"] is True
    assert "not a forecast" in out["assumptions"]["what_this_is"]
    mix = out["mix"]
    assert (mix["basis"], mix["value"], mix["weights"]) == ("financial", "66169.28",
                                                           {"equity": "0.7", "bond": "0.2", "cash": "0.1"})
    assert "not what you hold" in mix["what_this_is"]
    hyp = out["hypothetical"]
    # 66169.28 x 0.7 = 46318.496 -> 46318.50; x 0.2 = 13233.856 -> 13233.86; x 0.1 = 6616.928 -> 6616.93;
    # together 66169.29, one cent over: it comes off the largest part, equity -> 46318.49
    # equity -30%: 46318.49 x 0.70 = 32422.943 -> 32422.94, loss 13895.55; bond and cash are not shocked
    # after = 66169.28 - 13895.55 = 52273.73; 13895.55 / 66169.28 = 21.00%
    assert hyp["by_asset_class"]["equity"] == {"weight": "0.7", "before": "46318.49", "shock": "-0.30",
                                               "after": "32422.94", "loss": "13895.55"}
    assert hyp["by_asset_class"]["bond"] == {"weight": "0.2", "before": "13233.86", "shock": None,
                                             "after": "13233.86", "loss": "0.00"}
    assert hyp["by_asset_class"]["cash"]["before"] == "6616.93"
    assert (hyp["before"], hyp["after"], hyp["loss"], hyp["loss_pct_of_basis"]) == \
        ("66169.28", "52273.73", "13895.55", 21.0)
    assert hyp["classes_without_shock"] == ["bond", "cash"]
    assert hyp["shocks_without_match"] == ["asset_class:etf", "asset_class:fund"]
    assert any("largest part (equity)" in n for n in hyp["notes"])
    act = out["actual_holdings"]
    # current holdings of the same basis: WLD 4569.60 + ACME 750.00 + NLCO 990.00 = 6309.60 lost;
    # 66169.28 - 6309.60 = 59859.68; 6309.60 / 66169.28 = 9.54%
    assert (act["before"], act["after"], act["loss"], act["loss_pct_of_basis"]) == \
        ("66169.28", "59859.68", "6309.60", 9.54)
    assert act["loss_by_asset_class"]["cash"] == {"before": "37737.28", "after": "37737.28", "loss": "0.00"}
    assert "real_estate" not in act["loss_by_asset_class"] and "mortgage" not in act["loss_by_asset_class"]
    # 13895.55 - 6309.60 = 7585.95 more lost by the mix
    cmp = out["comparison"]
    assert (cmp["loss_mix"], cmp["loss_actual"], cmp["loss_mix_minus_actual"], cmp["after_mix_minus_actual"]) == \
        ("13895.55", "6309.60", "7585.95", "-7585.95")
    assert out["not_applicable_to_mix"] == []
    assert hashlib.sha256(demo.read_bytes()).hexdigest() == before_hash       # read-only


def test_mix_on_the_portfolio_basis_and_weights_scaled_to_one(demo):
    out = run("stress_test.py", demo, "--scenario", "crypto_down_70", "--as-of", AS_OF,
              "--mix", "asset_class:crypto=0.5,cash=0.5", "--mix-basis", "portfolio")
    # portfolio = 28432.00: crypto 14216.00 -> x 0.30 = 4264.80, loss 9951.20; actual BTC 7400 -> 2220.00, loss 5180.00
    assert (out["mix"]["basis"], out["mix"]["value"]) == ("portfolio", "28432.00")
    assert out["hypothetical"]["by_asset_class"]["crypto"]["after"] == "4264.80"
    assert (out["hypothetical"]["loss"], out["actual_holdings"]["loss"], out["comparison"]["loss_mix_minus_actual"]) == \
        ("9951.20", "5180.00", "4771.20")

    # 0.3333 x 3 = 0.9999 is within 0.001 of 1: each part is 28432 x 0.3333 / 0.9999 = 9477.333 -> 9477.33,
    # 3 x 9477.33 = 28431.99, the missing cent goes to the first of three equal parts by name (bond).
    # equity -30%: 9477.33 x 0.70 = 6634.131 -> 6634.13, loss 2843.20
    out = run("stress_test.py", demo, "--scenario", "equities_down_30", "--as-of", AS_OF,
              "--mix", "asset_class:equity=0.3333,bond=0.3333,cash=0.3333", "--mix-basis", "portfolio")
    by_class = out["hypothetical"]["by_asset_class"]
    assert {c: r["before"] for c, r in by_class.items()} == {"equity": "9477.33", "bond": "9477.34", "cash": "9477.33"}
    assert (by_class["equity"]["after"], out["hypothetical"]["loss"]) == ("6634.13", "2843.20")
    assert any("0.9999" in n for n in out["hypothetical"]["notes"])


def test_mix_lists_shocks_that_cannot_reach_it(demo):
    out = run("stress_test.py", demo, "--shock", "currency:USD=-0.15", "--shock", "country:US=-0.2",
              "--shock", "asset_class:equity=-0.3", "--as-of", AS_OF, "--mix", "asset_class:equity=1",
              "--mix-basis", "portfolio")
    assert out["not_applicable_to_mix"] == ["currency:USD", "country:US"]
    assert [s["applies_to_mix"] for s in out["scenario"]["shocks"]] == [False, False, True]
    # mix: only the equity shock: 28432.00 x 0.30 = 8529.60
    assert out["hypothetical"]["loss"] == "8529.60"
    # actual holdings get every shock: ACME 2500 x 0.70 x 0.80 x 0.85 = 1190.00 (loss 1310.00),
    # NLCO 3300 x 0.70 = 2310.00 (loss 990.00); WLD is an etf, which the equity shock does not name, and a
    # country shock does not reach a fund without --look-through -> total 2300.00
    assert out["actual_holdings"]["loss"] == "2300.00"
    assert any("--look-through" in w and "WLD" in w for w in out["warnings"])

    only_fx = run("stress_test.py", demo, "--scenario", "usd_down_15_vs_eur", "--as-of", AS_OF,
                  "--mix", "asset_class:equity=0.6,bond=0.4")
    assert only_fx["not_applicable_to_mix"] == ["currency:USD"] and only_fx["hypothetical"]["loss"] == "0.00"
    assert any("no shock in this scenario is an asset_class shock" in w for w in only_fx["warnings"])


def test_mix_refuses_bad_weights_and_classes(demo):
    base = ["--scenario", "equities_down_30", "--as-of", AS_OF]
    cases = [("asset_class:equity=0.7,bond=0.2", "add up to 0.9, not 1"),
             ("asset_class:equity=0.7,bond=0.302", "not 1"),                     # 1.002 is outside 0.001
             ("asset_class:equity=70%,bond=0.3", "not a fraction"),
             ("asset_class:equity=-0.5,bond=1.5", "between 0 and 1"),
             ("asset_class:stocks=1", "asset class 'stocks' cannot be part of a mix"),
             ("asset_class:real_estate=1", "asset class 'real_estate' cannot be part of a mix"),
             ("asset_class:equity=0.5,equity=0.5", "appears twice"),
             ("asset_class:equity", "expected class=fraction"),
             ("currency:USD=1", "a mix is given by asset class only"),
             ("equity=1", "a mix is given by asset class only")]
    for mix, words in cases:
        assert words in run("stress_test.py", demo, *base, "--mix", mix, ok=False)["error"], mix
    assert "used with --mix" in run("stress_test.py", demo, *base, "--mix-basis", "portfolio", ok=False)["error"]
    assert "not used with --mix" in run("stress_test.py", demo, *base, "--mix", "asset_class:equity=1",
                                        "--monthly-spending", "2000", ok=False)["error"]
    # the normal stress test is unchanged when --mix is not given
    plain = run("stress_test.py", demo, *base)
    assert plain["loss"] == "6309.60" and "mix" not in plain
