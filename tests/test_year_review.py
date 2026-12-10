"""tools/year_review.py and the year-review page (tools/build_dashboard.py --year-review).

A small ledger is built here that spans exactly 2025; every expected value is worked out by hand below.

  Accounts: 1 Checking (checking), 2 Broker (brokerage). Categories: Salary, Rent, Groceries.
  2024-12-31  opening balances: Checking 1000.00, Broker 500.00 (balance rows on that date too)
  each month of 2025:
      01  Rent       -800.00
      10  Groceries  -300.00   (June: -450.00)
      25  Salary    +2000.00
  2025-07-20  -50.00 with no category
  2025-06-15  Broker: dividend +20.00, tax -3.00
  Budget: Groceries 400.00 a month, set 2024-12-01.
  radar_runs: low-cash 2024-12-15 (outside the year) found; 2025-03-01 found + alerted;
              2025-04-01 nothing; 2025-09-01 found, not alerted.
  Snapshot stored on 2024-12-31 only: net worth 1500.00.

  Checking on 2025-12-31 = 1000 + 12 x 2000 - 12 x 800 - (11 x 300 + 450) - 50
                         = 1000 + 24000 - 9600 - 3750 - 50 = 11600.00
  Broker on 2025-12-31   = 500 + 20 - 3 = 517.00
  Net worth: 1000 + 500 = 1500.00 -> 11600 + 517 = 12117.00; change 10617.00
    income_minus_spending = 24000 - 9600 - 3750 - 50 = 10600.00; investment_result = 517 - 500 = 17.00
  Cash flow: income 24000.00, spending 9600 + 3750 + 50 = 13400.00, kept 10600.00,
    savings rate 10600 / 24000 = 0.44166.. -> 0.4417
  Top spending: Rent 9600.00, Groceries 3750.00, (uncategorised) 50.00
  Largest spending months: June 800 + 450 = 1250.00, July 800 + 300 + 50 = 1150.00, then 1100.00 (ten
    months tie; the latest, December, is listed). Kept least: June 2000 - 1250 = 750.00.
  Income: dividends 20.00, tax withheld 3.00, net 17.00
  Budget Groceries: June 450 > 400, over by 50.00; the other 11 months kept.
  Radars in 2025: 3 runs, 2 found something, 1 alert; first found 2025-03-01, last 2025-09-01.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools.lib import db  # noqa: E402

PY = sys.executable


def build_year_ledger(path: Path) -> Path:
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    now = "2026-01-05T00:00:00Z"
    src = db.start_source(conn, "manual", "test_year_review.py", "synthetic year ledger")
    ex = conn.execute
    ex("INSERT INTO institutions(id, name, kind, country, created_at) VALUES (1, 'TestBank', 'bank', 'NL', ?)", (now,))
    for i, name, kind in [(1, "Checking", "checking"), (2, "Broker", "brokerage")]:
        ex("INSERT INTO accounts(id, institution_id, name, kind, currency, is_liability, sync_method, created_at) "
           "VALUES (?, 1, ?, ?, 'EUR', 0, 'file', ?)", (i, name, kind, now))
    for i, name, kind in [(1, "Salary", "income"), (2, "Rent", "expense"), (3, "Groceries", "expense")]:
        ex("INSERT INTO categories(id, name, kind) VALUES (?,?,?)", (i, name, kind))
    n = [0]

    def tx(acc, d, amount, kind="cash", cat=None, desc="test"):
        n[0] += 1
        ex("INSERT INTO transactions(account_id, booked_date, amount, currency, kind, description, category_id, "
           "category_source, source_id, dedupe_key) VALUES (?,?,?, 'EUR', ?,?,?,?,?,?)",
           (acc, d, amount, kind, desc, cat, "manual" if cat else None, src, db.dedupe_key("yr", n[0])))

    tx(1, "2024-12-31", "1000.00", "opening_balance")
    tx(2, "2024-12-31", "500.00", "opening_balance")
    for m in range(1, 13):
        mm = f"2025-{m:02d}"
        tx(1, f"{mm}-01", "-800.00", cat=2)
        tx(1, f"{mm}-10", "-450.00" if m == 6 else "-300.00", cat=3)
        tx(1, f"{mm}-25", "2000.00", cat=1)
    tx(1, "2025-07-20", "-50.00")
    tx(2, "2025-06-15", "20.00", "dividend")
    tx(2, "2025-06-15", "-3.00", "tax")
    for acc, d, amt in [(1, "2024-12-31", "1000.00"), (2, "2024-12-31", "500.00"),
                        (1, "2025-12-31", "11600.00"), (2, "2025-12-31", "517.00")]:
        ex("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?,?,?,?)", (acc, d, amt, src))
    ex("INSERT INTO budgets(category_id, monthly_limit, created_at) VALUES (3, '400.00', '2024-12-01T00:00:00Z')")
    for d, trig, alert in [("2024-12-15", 1, 0), ("2025-03-01", 1, 1), ("2025-04-01", 0, 0), ("2025-09-01", 1, 0)]:
        ex("INSERT INTO radar_runs(slug, run_at, as_of, result_json, fingerprint, triggered, alerted, message) "
           "VALUES ('low-cash', ?, ?, '{}', 'x', ?, ?, NULL)", (d + "T06:00:00Z", d, trig, alert))
    ex("INSERT INTO snapshots(as_of, base_currency, assets, liabilities, net_worth, breakdown_json, created_at) "
       "VALUES ('2024-12-31', 'EUR', '1500.00', '0.00', '1500.00', '{}', ?)", (now,))
    db.finish_source(conn, src, n[0])
    conn.commit()
    conn.close()
    return path


def run(tool, *args, tmp_path, expect_ok=True):
    env = {**os.environ, "PLUTUS_RUN_LOG": str(tmp_path / "log.jsonl")}
    env.pop("PLUTUS_DB", None)
    res = subprocess.run([PY, str(ROOT / "tools" / tool), *map(str, args)], capture_output=True, text=True, env=env)
    out = json.loads(res.stdout)
    assert (res.returncode == 0) == expect_ok, res.stdout + res.stderr
    return out


@pytest.fixture
def year_db(tmp_path):
    return build_year_ledger(tmp_path / "year.db")


def test_hand_derived_totals_for_a_full_year(year_db, tmp_path):
    r = run("year_review.py", "--db", year_db, "--as-of", "2026-03-31", tmp_path=tmp_path)
    assert r["year"] == 2025 and r["year_to_date"] is False          # default: the last complete year
    assert r["period"] == {"from": "2025-01-01", "to": "2025-12-31", "net_worth_measured_from": "2024-12-31"}
    nw = r["net_worth"]
    assert (nw["net_worth_from"], nw["net_worth_to"], nw["change"]) == ("1500.00", "12117.00", "10617.00")
    assert nw["parts"]["income_minus_spending"] == "10600.00"
    assert nw["parts"]["investment_result"] == "17.00"
    assert nw["parts"]["unexplained"] == "0.00"
    assert nw["snapshots"]["2024-12-31"]["stored"] == "1500.00"
    assert nw["snapshots"]["2024-12-31"]["differs_by"] == "0.00"
    c = r["cash_flow"]
    assert (c["income"], c["spending"], c["kept"], c["savings_rate"]) == ("24000.00", "13400.00", "10600.00", "0.4417")
    assert c["complete"] is True and c["months_without_data"] == []
    top = r["top_spending_categories"]["items"]
    assert [(t["category"], t["amount"]) for t in top] == [("Rent", "9600.00"), ("Groceries", "3750.00"),
                                                            ("(uncategorised)", "50.00")]
    big = r["largest_months"]
    assert [(m["month"], m["spending"]) for m in big["spending"]] == [("2025-06", "1250.00"), ("2025-07", "1150.00"),
                                                                      ("2025-12", "1100.00")]
    assert big["kept_least"] == [{"month": "2025-06", "as_of": "2025-06-30", "kept": "750.00", "partial": False}]
    inc = r["investment_income"]["totals"]
    assert (inc["dividends"], inc["tax_withheld"], inc["net"]) == ("20.00", "3.00", "17.00")
    b = r["budgets"]
    assert b["available"] is True
    assert b["per_budget"][0] == {"category": "Groceries", "monthly_limit": "400.00", "limit_set_on": "2024-12-01",
                                  "kept": 11, "exceeded": 1, "unknown": 0,
                                  "largest_overrun": {"month": "2025-06", "over_by": "50.00"}}
    rad = r["radars"]
    assert (rad["runs"], rad["found_something"], rad["alerts_sent"]) == (3, 2, 1)
    assert rad["per_radar"][0]["first_found"] == "2025-03-01" and rad["per_radar"][0]["last_found"] == "2025-09-01"


def test_uncategorised_and_missing_snapshot_are_gaps(year_db, tmp_path):
    r = run("year_review.py", "--db", year_db, "--year", "2025", "--as-of", "2026-03-31", tmp_path=tmp_path)
    codes = {g["code"]: g for g in r["gaps"]}
    assert codes["uncategorised"]["severity"] == "incomplete" and codes["uncategorised"]["count"] == 1
    assert codes["no_snapshot"]["severity"] == "note" and "2025-12-31" in codes["no_snapshot"]["detail"]
    assert r["top_spending_categories"]["complete"] is False      # depends on the categories
    assert r["cash_flow"]["complete"] is True                     # totals count uncategorised rows by sign
    assert r["complete"] is False and "top_spending_categories" in r["incomplete_blocks"]
    assert r["cash_flow"]["uncategorised"]["share_of_spending"] == "0.0037"   # 50 / 13400 = 0.00373..


def test_year_before_the_data_lists_every_gap(tmp_path):
    # seed_demo starts on 2025-12-31: for 2025 there is no data at the start and no bank month at all
    demo = tmp_path / "demo.db"
    seed_demo.build(str(demo))
    r = run("year_review.py", "--db", demo, "--as-of", "2026-09-30", tmp_path=tmp_path)
    assert r["year"] == 2025
    codes = [g["code"] for g in r["gaps"]]
    assert "no_data_at_year_start" in codes and "months_without_bank_data" in codes
    assert r["gaps"][0]["severity"] == "incomplete"               # the serious ones come first
    assert r["net_worth"]["complete"] is False and r["cash_flow"]["complete"] is False
    assert r["largest_months"]["spending"] == []                  # no covered month to compare
    assert r["budgets"]["available"] is False


def test_year_to_date_on_the_demo_ledger(tmp_path):
    # 2025-12-31: cash 5000 + 20000 + 0 + 0, WLD 100 x 100, NLCO 100 x 50, BTC 0.1 x 60000, home 410000,
    #   mortgage 262000 -> 25000 + 10000 + 5000 + 6000 + 410000 - 262000 = 194000.00
    # 2026-09-30: 228607.98 (see test_dashboard.py) -> change 34607.98
    # spending: 9 x 1142.99 + groceries 1646.00 + dining 621.75 = 12554.66; income 9 x 3200 = 28800.00
    demo = tmp_path / "demo.db"
    seed_demo.build(str(demo))
    r = run("year_review.py", "--db", demo, "--year", "2026", "--as-of", "2026-09-30", tmp_path=tmp_path)
    assert r["year_to_date"] is True and "year to date" in r["label"] and r["period"]["to"] == "2026-09-30"
    assert r["net_worth"]["change"] == "34607.98"
    assert (r["cash_flow"]["income"], r["cash_flow"]["spending"]) == ("28800.00", "12554.66")
    assert r["investment_income"]["totals"]["dividends"] == "45.00"
    assert "year_to_date" in [g["code"] for g in r["gaps"]]


def test_a_later_year_is_refused(year_db, tmp_path):
    out = run("year_review.py", "--db", year_db, "--year", "2027", "--as-of", "2026-03-31",
              tmp_path=tmp_path, expect_ok=False)
    assert "after --as-of" in out["error"]


def test_default_year_on_new_years_eve_is_that_year(year_db, tmp_path):
    r = run("year_review.py", "--db", year_db, "--as-of", "2025-12-31", tmp_path=tmp_path)
    assert r["year"] == 2025 and r["year_to_date"] is False


DATED = ("as_of", "to", "period")


def test_every_block_carries_a_date(year_db, tmp_path):
    r = run("year_review.py", "--db", year_db, "--as-of", "2026-03-31", tmp_path=tmp_path)
    for key in ("net_worth", "cash_flow", "top_spending_categories", "top_income_categories", "months",
                "largest_months", "net_worth_by_month_end", "investment_income", "budgets", "radars"):
        block = r[key]
        assert any(k in block for k in DATED), key
        assert "source" in block, key
    assert all(m["as_of"] for m in r["months"]["items"])
    assert all(p["as_of"] for p in r["net_worth_by_month_end"]["points"])
    assert all(m["as_of"] for m in r["budgets"]["months"])
    for rows in (r["largest_months"]["spending"], r["largest_months"]["income"]):
        assert all(m["as_of"] for m in rows)


def build_page(db_file, tmp_path, *extra):
    out = tmp_path / "out" / "year_review_2025.html"
    res = run("build_dashboard.py", "--db", db_file, "--as-of", "2026-03-31", "--year-review", "2025",
              "--out", out, *extra, tmp_path=tmp_path)
    html = out.read_text(encoding="utf-8")
    data = json.loads(re.search(r"const DATA = (\{.*?\});\nconst \$", html, re.S).group(1))
    return res, html, data


def test_page_is_offline_and_carries_the_review(year_db, tmp_path):
    res, html, data = build_page(year_db, tmp_path)
    assert res["net_worth_change"] == "10617.00" and res["kept"] == "10600.00"
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in html
    assert "default-src 'none'" in html
    assert "<script src" not in html and "<link" not in html
    assert data["review"]["net_worth"]["change"] == "10617.00"
    # the dashboard's visual system is copied in: theme tokens, hide-amounts switch, the shared helpers
    assert "--lint: #154273" in html and ".hide-amounts .amt" in html and 'id="hide"' in html
    assert "function lineChart(" in html and "function initControls(" in html
    assert "/*__SHARED" not in html and "/*__YEAR_REVIEW_DATA__*/" not in html
    assert "renderGaps()" in html


def test_page_shows_gaps_when_data_is_missing(tmp_path):
    demo = tmp_path / "demo.db"
    seed_demo.build(str(demo))
    res, html, data = build_page(demo, tmp_path)
    assert "no_data_at_year_start" in res["gaps"] and res["complete"] is False
    assert data["review"]["gaps"][0]["severity"] == "incomplete"
    assert data["meta"]["synthetic"] is True


def test_page_links_back_to_a_dashboard_next_to_it(year_db, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "dashboard.html").write_text("x", encoding="utf-8")
    _, _, data = build_page(year_db, tmp_path)
    assert data["meta"]["dashboard"] == "dashboard.html"


def test_review_writes_nothing_to_the_ledger(year_db, tmp_path):
    before = sqlite3.connect(year_db).execute("SELECT COUNT(*) FROM import_log").fetchone()[0]
    run("year_review.py", "--db", year_db, "--as-of", "2026-03-31", tmp_path=tmp_path)
    after = sqlite3.connect(year_db).execute("SELECT COUNT(*) FROM import_log").fetchone()[0]
    assert before == after


def test_every_gap_that_makes_figures_incomplete_marks_the_blocks_it_names(year_db, tmp_path):
    # demo 2026 up to 2026-10-15: the bank data ends 2026-09-27 and balances on 2026-09-30, so the
    # end date is stale (stale_at_year_end) and October has no bank data (months_without_bank_data)
    demo = tmp_path / "demo.db"
    seed_demo.build(str(demo))
    runs = [run("year_review.py", "--db", demo, "--year", "2026", "--as-of", "2026-10-15", tmp_path=tmp_path),
            run("year_review.py", "--db", demo, "--year", "2025", "--as-of", "2026-09-30", tmp_path=tmp_path),
            run("year_review.py", "--db", year_db, "--as-of", "2026-03-31", tmp_path=tmp_path)]
    codes = {g["code"] for g in runs[0]["gaps"]}
    assert {"stale_at_year_end", "months_without_bank_data"} <= codes
    assert runs[0]["net_worth"]["complete"] is False and "net_worth" in runs[0]["incomplete_blocks"]
    assert runs[0]["months"]["complete"] is False
    for r in runs:
        for g in r["gaps"]:
            if g["severity"] != "incomplete":
                continue
            for name in g["affects"]:
                block = r[name]
                if block.get("available", True):
                    assert block["complete"] is False, (g["code"], name)
                    assert name in r["incomplete_blocks"], (g["code"], name)
        assert r["complete"] is (not r["incomplete_blocks"])
