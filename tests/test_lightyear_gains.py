"""tools/check_lightyear_gains.py against a synthetic account statement and capital gains statement."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
HEAD = '"Date","Reference","Ticker","ISIN","Type","Quantity","CCY","Price/share","Gross Amount","FX Rate","Fee","Net Amt.","Tax Amt."'
STATEMENT = [  # newest first, as Lightyear exports
    '"12/03/2026 15:00:00","OR-5","ACME","US0000DEMO01","Sell","1.000000000","USD","130.000000000","130.00","","0.13","129.87",""',
    '"10/03/2026 15:00:00","OR-4","ACME","US0000DEMO01","Sell","1.000000000","USD","120.000000000","120.00","","0.12","119.88",""',
    '"10/03/2026 11:00:00","OR-3","WLD","IE00DEMO0001","Sell","1.000000000","EUR","70.000000000","70.00","","1.00","69.00",""',
    '"06/02/2026 09:00:00","OR-2","WLD","IE00DEMO0001","Buy","2.000000000","EUR","60.000000000","121.00","","1.00","120.00",""',
    '"05/02/2026 15:00:00","OR-1","ACME","US0000DEMO01","Buy","4.000000000","USD","100.000000000","400.40","","0.40","400.00",""',
    '"05/02/2026 14:00:00","CN-1","USD","","Conversion","","USD","","440.00","0.90909","","440.00",""',
    '"05/02/2026 14:00:00","CN-1","EUR","","Conversion","","EUR","","-401.40","1.10000","1.40","-400.00",""',
    '"04/02/2026 09:00:00","OR-0","WLD","IE00DEMO0001","Buy","2.000000000","EUR","50.000000000","100.00","","0.00","100.00",""',
    '"03/02/2026 09:00:00","DT-1","","","Deposit","","EUR","","1000.00","","0.00","1000.00",""',
]
GHEAD = ('"Date","Ticker","Name","ISIN","Country","Asset Class","Fees (EUR)","Quantity","Cost Basis (EUR)",'
         '"Proceeds (EUR)","Capital Gains (EUR)"')
# Hand-worked ledger side (ECB USD per EUR: 1.1000 on 2026-02-05, 1.2000 from 2026-03-10):
#   WLD (EUR): bought 2 for 100.00 and 2 for 121.00 (fee included) = 4 for 221.00; average 55.25 a share.
#     Sale of 1: proceeds before fee 69.00 + 1.00 = 70.00; average cost 55.25.
#     FIFO: the first lot, 50.00 a share -> cost 50.00, gain 69.00 - 50.00 = 19.00.
#   ACME (USD): bought 4 for 400.40 USD = 400.40 / 1.1 = 364.00 EUR; average 91.00 EUR (100.10 USD) a share.
#     Sale of 1 on 2026-03-10: proceeds before fee 119.88 + 0.12 = 120.00 USD = 120.00 / 1.2 = 100.00 EUR.
#     FIFO EUR: cost 91.00, gain 119.88 / 1.2 - 91.00 = 99.90 - 91.00 = 8.90.
#     FIFO USD: cost 100.10, gain 119.88 - 100.10 = 19.78.
GAINS = [
    # WLD exactly as the ledger has it: gain 70.00 - 55.25 = 14.75
    '"10/03/2026 11:00:00","WLD","World ETF","IE00DEMO0001","Ireland","equity","1.00","1.000000000","55.25","70.00","14.75"',
    # ACME at Lightyear's own rate: cost 91.50 (0.50 above the ledger, 0.55% of 91.00), proceeds 100.10
    # (0.10 above, 0.10%); gain 100.10 - 91.50 = 8.60
    '"10/03/2026 15:00:00","ACME","Acme","US0000DEMO01","United States","equity","0.10","1.000000000","91.50","100.10","8.60"',
    # a sale the ledger does not have
    '"11/03/2026 10:00:00","GHOST","Ghost","US0000DEMO99","United States","equity","0.10","2.000000000","10.00","12.00","2.00"',
]


def run(tool, *args):
    res = subprocess.run([PY, str(ROOT / "tools" / tool), *args], capture_output=True, text=True)
    return json.loads(res.stdout)


def ledger(tmp_path):
    db_file = str(tmp_path / "l.db")
    run("db_init.py", "--db", db_file)
    st = tmp_path / "statement.csv"
    st.write_text(HEAD + "\n" + "\n".join(STATEMENT) + "\n", encoding="utf-8")
    assert run("import_lightyear.py", "--db", db_file, "--file", str(st))["history_complete"] is True
    conn = sqlite3.connect(db_file)
    conn.executemany("INSERT INTO fx_rates(date, quote, rate) VALUES (?, 'USD', ?)",
                     [("2026-02-05", "1.1000"), ("2026-03-10", "1.2000")])
    conn.commit()
    return db_file


def gains_file(tmp_path, rows=GAINS, name="LightyearCapitalGainsStatement-LY-X-2026-01-01,2026-03-11,en,AVERAGE_COST.csv"):
    f = tmp_path / name
    f.write_text(GHEAD + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return str(f)


def test_each_sale_is_matched_and_compared(tmp_path):
    db_file = ledger(tmp_path)
    out = run("check_lightyear_gains.py", "--db", db_file, "--file", gains_file(tmp_path))
    assert out["ok"] and out["method_in_file"] == "AVERAGE_COST"
    assert out["period"] == {"from": "2026-01-01", "to": "2026-03-11", "source": "file name"}
    assert out["matched"] == 2
    by = {s["ticker"]: s for s in out["sales"]}
    wld, acme = by["WLD"], by["ACME"]
    assert wld["proceeds"] == {"lightyear": "70.00", "ledger": "70.00", "difference": "0.00",
                               "difference_pct": "0.00", "check": "equal"}
    assert wld["cost"]["ledger"] == "55.25" and wld["cost"]["check"] == "equal"
    assert (wld["ledger_fifo_cost"], wld["ledger_fifo_gain"]) == ("50.00", "19.00")
    assert wld["local"] is None
    assert acme["cost"] == {"lightyear": "91.50", "ledger": "91.00", "difference": "0.50",
                            "difference_pct": "0.55", "check": "close"}
    assert acme["proceeds"]["ledger"] == "100.00" and acme["proceeds"]["check"] == "close"
    assert (acme["ledger_fifo_cost"], acme["ledger_fifo_gain"]) == ("91.00", "8.90")
    # USD side: proceeds before fee 120.00, average cost 100.10, FIFO gain 19.78; implied 120.00 / 100.10
    assert acme["local"]["proceeds"] == "120.00" and acme["local"]["average_cost"] == "100.10"
    assert acme["local"]["fifo_gain"] == "19.78" and acme["local"]["implied_rate"] == "1.19880"
    # the ghost sale is reported; the ACME sale of 2026-03-12 is after the period and is not
    assert [x["ticker"] for x in out["not_in_ledger"]] == ["GHOST"] and out["not_in_file"] == []
    assert out["checks"]["cost"] == {"equal": 1, "close": 1, "differs": 0, "unknown": 0}
    # the statement's own totals: proceeds 70.00 + 100.10 + 12.00 = 182.10; gain 14.75 + 8.60 + 2.00 = 25.35
    assert out["statement_totals_by_year"]["2026"]["proceeds"] == "182.10"
    assert out["statement_totals_by_year"]["2026"]["gain"] == "25.35"
    # matched only: Lightyear 14.75 + 8.60 = 23.35; ledger average (70.00 - 55.25) + (100.00 - 91.00) = 23.75;
    # ledger FIFO 19.00 + 8.90 = 27.90
    assert out["matched_totals"] == {"lightyear_gain": "23.35", "ledger_average_cost_gain": "23.75",
                                     "ledger_fifo_gain": "27.90"}
    assert out["complete"] is False and any("not in the ledger" in p for p in out["problems"])


def test_ledger_sale_missing_from_the_statement_and_quantity_mismatch(tmp_path):
    db_file = ledger(tmp_path)
    rows = [GAINS[0].replace('"1.000000000"', '"0.900000000"')]          # WLD with another quantity
    f = gains_file(tmp_path, rows, name="LightyearCapitalGainsStatement-LY-X-2026-01-01,2026-03-31,en,AVERAGE_COST.csv")
    out = run("check_lightyear_gains.py", "--db", db_file, "--file", f)
    assert out["matched"] == 0
    assert "another quantity: 1.000000000" in out["not_in_ledger"][0]["reason"]
    # the period now runs to 2026-03-31, so all three ledger sales should have been in the statement
    assert sorted((x["symbol"], x["date"]) for x in out["not_in_file"]) == [
        ("ACME", "2026-03-10"), ("ACME", "2026-03-12"), ("WLD", "2026-03-10")]


def test_file_self_check_and_missing_rate(tmp_path):
    db_file = ledger(tmp_path)
    sqlite3.connect(db_file).execute("DELETE FROM fx_rates").connection.commit()
    rows = [GAINS[0].replace('"14.75"', '"15.75"'), GAINS[1]]               # 70.00 - 55.25 is 14.75, not 15.75
    out = run("check_lightyear_gains.py", "--db", db_file, "--file", gains_file(tmp_path, rows))
    assert out["file_self_check"] == [{"line": 2, "date": "2026-03-10", "ticker": "WLD",
                                       "proceeds_minus_cost": "14.75", "capital_gains": "15.75"}]
    acme = next(s for s in out["sales"] if s["ticker"] == "ACME")
    assert acme["proceeds"]["check"] == "unknown" and acme["cost"]["check"] == "unknown"
    assert acme["ledger_fifo_gain"] is None and out["matched_totals"]["ledger_fifo_gain"] is None
    assert out["complete"] is False


def test_year_filter_period_arguments_and_bad_files(tmp_path):
    db_file = ledger(tmp_path)
    f = gains_file(tmp_path, GAINS[:2], name="gains.csv")
    assert "period is not in the file name" in run("check_lightyear_gains.py", "--db", db_file, "--file", f)["error"]
    out = run("check_lightyear_gains.py", "--db", db_file, "--file", f, "--from", "2026-03-01", "--to", "2026-03-10")
    assert out["matched"] == 2 and out["not_in_file"] == [] and out["method_in_file"] is None
    assert out["sales"][0]["cost"] is None and any("AVERAGE_COST or FIFO" in p for p in out["problems"])
    none = run("check_lightyear_gains.py", "--db", db_file, "--file", gains_file(tmp_path), "--year", "2025")
    assert none["rows_read"] == 0 and none["matched"] == 0 and none["period"]["to"] == "2025-12-31"
    bad = tmp_path / "x.csv"
    bad.write_text(HEAD + "\n", encoding="utf-8")
    assert "not a Lightyear capital gains statement" in run("check_lightyear_gains.py", "--db", db_file,
                                                            "--file", str(bad), "--from", "2026-01-01",
                                                            "--to", "2026-12-31")["error"]


def test_nothing_is_written(tmp_path):
    db_file = ledger(tmp_path)
    before = sqlite3.connect(db_file).execute("SELECT (SELECT COUNT(*) FROM transactions), (SELECT COUNT(*) FROM "
                                              "import_log)").fetchone()
    run("check_lightyear_gains.py", "--db", db_file, "--file", gains_file(tmp_path))
    after = sqlite3.connect(db_file).execute("SELECT (SELECT COUNT(*) FROM transactions), (SELECT COUNT(*) FROM "
                                             "import_log)").fetchone()
    assert before == after


def test_tax_year_pack_carries_the_statement_and_its_check(tmp_path):
    db_file = ledger(tmp_path)
    f = gains_file(tmp_path, GAINS[:2])
    out = run("tax_year_pack.py", "--db", db_file, "--year", "2026", "--as-of", "2026-03-31",
              "--lightyear-gains", f, "--xlsx", "--pdf", "--out-dir", str(tmp_path / "out"))
    bg = out["broker_gains"]
    assert bg["ok"] and bg["matched"] == 2 and bg["period"]["year"] == 2026
    # Lightyear's totals for 2026: proceeds 70.00 + 100.10 = 170.10, cost 55.25 + 91.50 = 146.75, gain 23.35
    assert {k: bg["statement_totals_by_year"]["2026"][k] for k in ("sales", "proceeds", "cost", "gain")} == {
        "sales": 2, "proceeds": "170.10", "cost": "146.75", "gain": "23.35"}
    # the ACME sale of 2026-03-12 is in the ledger but outside the statement's period (to 2026-03-11): not flagged
    assert bg["not_in_file"] == [] and bg["complete"] is True
    assert Path(out["files"]["xlsx"]).is_file() and Path(out["files"]["pdf"]).is_file()
    missing = run("tax_year_pack.py", "--db", db_file, "--year", "2026", "--as-of", "2026-03-31",
                  "--lightyear-gains", str(tmp_path / "nope.csv"))
    assert any(p.startswith("broker_gains: file not found") for p in missing["problems"])
    assert missing["complete"] is False
