"""Regression tests for defects found in the independent review of 2026-10-12."""
import json
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

PY = sys.executable


def run(tool, *args):
    res = subprocess.run([PY, str(ROOT / "tools" / tool), *args], capture_output=True, text=True)
    return json.loads(res.stdout)


@pytest.fixture
def demo(tmp_path):
    path = str(tmp_path / "demo.db")
    seed_demo.build(path)
    return path


def test_thousands_separator_only_in_groups_of_three():
    assert iu.parse_decimal("1.234,56", ",", ".") == Decimal("1234.56")
    assert iu.parse_decimal("-12,50", ",", ".") == Decimal("-12.50")
    with pytest.raises(ValueError):          # '-12.50' under an EU profile is NOT 1250.00
        iu.parse_decimal("-12.50", ",", ".")


def test_runway_ignores_months_after_the_data_ends(demo):
    # Demo bank data ends 2026-09-27. Asked on 2026-12-31, October to December are unknown, not zero.
    # The window must stay April to September, exactly as when asked on 2026-09-30.
    sep = run("cashflow.py", "--db", demo, "runway", "--as-of", "2026-09-30")
    dec = run("cashflow.py", "--db", demo, "runway", "--as-of", "2026-12-31")
    assert [m["month"] for m in dec["spending_months"]] == [m["month"] for m in sep["spending_months"]]
    assert dec["average_monthly_spending"] == sep["average_monthly_spending"]
    assert any("left out" in n for n in dec["notes"])


def test_recurring_charges_are_not_called_stopped_because_data_is_old(demo):
    out = run("cashflow.py", "--db", demo, "recurring", "--as-of", "2026-12-31")
    assert out["stopped"] == [] and out["active_count"] == 3
    assert out["active_monthly_cost"] == "1142.99"          # 1100.00 + 29.00 + 13.99


def test_rebuild_starts_from_an_imported_snapshot(tmp_path):
    path = str(tmp_path / "l.db")
    run("db_init.py", "--db", path)
    conn = sqlite3.connect(path)
    now = "2026-01-01T00:00:00Z"
    conn.execute("INSERT INTO institutions(id, name, kind, created_at) VALUES (1, 'B', 'broker', ?)", (now,))
    conn.execute("INSERT INTO accounts(id, institution_id, name, kind, currency, created_at) "
                 "VALUES (1, 1, 'Brk', 'brokerage', 'EUR', ?)", (now,))
    for i, sym in ((1, "AAA"), (2, "BBB")):
        conn.execute("INSERT INTO instruments(id, symbol, name, asset_class, currency) VALUES (?,?,?, 'equity', 'EUR')",
                     (i, sym, sym))
    conn.execute("INSERT INTO import_log(id, kind, tool, started_at) VALUES (1, 'file', 'import_broker_file.py', ?)", (now,))
    for iid, qty, cost in ((1, "10", "1000.00"), (2, "5", "500.00")):
        conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                     "VALUES (1, ?, '2026-06-30', ?, ?, 1)", (iid, qty, cost))
    conn.execute("INSERT INTO transactions(account_id, booked_date, amount, currency, kind, instrument_id, quantity, "
                 "price, source_id, dedupe_key) VALUES (1, '2026-07-10', '-200.00', 'EUR', 'buy', 1, '2', '100', 1, 'k1')")
    conn.commit()
    out = run("rebuild_positions.py", "--db", path, "--account", "Brk", "--as-of", "2026-07-31")
    assert out["started_from_imported_snapshot"] == "2026-06-30" and out["complete"] is True
    held = dict(conn.execute("SELECT instrument_id, quantity FROM positions WHERE as_of = '2026-07-10'"))
    assert held == {1: "12", 2: "5"}         # 10 + 2 bought; the 5 BBB from the snapshot are still there


LY_HEAD = '"Date","Reference","Ticker","ISIN","Type","Quantity","CCY","Price/share","Gross Amount","FX Rate","Fee","Net Amt.","Tax Amt."'
LY_ROWS = [
    '"10/06/2026 10:00:00","OR-2","AAA","US0000000001","Buy","3.000000000","EUR","10.000000000","30.00","","0.00","30.00",""',
    '"06/01/2026 10:00:00","OR-1","AAA","US0000000001","Buy","5.000000000","EUR","100.000000000","500.00","","0.00","500.00",""',
    '"05/01/2026 09:00:00","DT-1","","","Deposit","","EUR","","1000.00","","0.00","1000.00",""',
]


def test_importing_an_older_lightyear_file_does_not_roll_positions_back(tmp_path):
    path = str(tmp_path / "l.db")
    run("db_init.py", "--db", path)
    full = tmp_path / "full.csv"
    full.write_text(LY_HEAD + "\n" + "\n".join(LY_ROWS) + "\n")
    january = tmp_path / "january.csv"
    january.write_text(LY_HEAD + "\n" + "\n".join(LY_ROWS[1:]) + "\n")
    run("import_lightyear.py", "--db", path, "--file", str(full))
    second = run("import_lightyear.py", "--db", path, "--file", str(january))
    assert second["rows_inserted"] == 0
    conn = sqlite3.connect(path)
    # still 8 held (5 + 3), and the balance is 1000 - 500 - 30 = 470.00 on the date of the LATEST row
    latest = conn.execute("SELECT as_of, quantity FROM positions ORDER BY as_of DESC LIMIT 1").fetchone()
    assert latest[0] == "2026-06-10" and Decimal(latest[1]) == Decimal("8")
    assert conn.execute("SELECT as_of, amount FROM balances ORDER BY as_of DESC LIMIT 1").fetchone() == ("2026-06-10", "470.00")


# ---------- answer verification, delivery guards, dashboard data (third review) ----------

from tools.lib import output_delivery as delivery  # noqa: E402
from tools.lib import verify_core as vc  # noqa: E402

LOG = [{"at": "2026-10-01T00:00:00Z", "argv": ["summary", "--as-of", "2026-09-30"], "tool": "cashflow.py",
        "result": {"tool": "cashflow.py", "as_of": "2026-09-30", "spending": "1375.74", "runway_months": "26.2"}}]
BLOCK = "\n```figures\nSpending September | 1375.74 | EUR | cashflow.py summary | 2026-09-30\n```\n"


def test_amount_after_a_month_name_is_checked():
    assert vc.verify("Spending in September was EUR 1,375.74." + BLOCK, LOG)["verified"] is True
    assert vc.verify("In September 9,999.99 went to rent alone." + BLOCK, LOG)["verified"] is False


def test_money_amounts_that_look_like_years_or_counts_are_checked():
    assert vc.verify("Your net worth is about 2000 EUR." + BLOCK, LOG)["verified"] is False
    assert vc.verify("Costs are 1950 a year." + BLOCK, LOG)["verified"] is False
    assert vc.verify("The fee is 9%." + BLOCK, LOG)["verified"] is False
    assert vc.verify("This covers 2026 so far." + BLOCK, LOG)["verified"] is True        # a bare year is fine


def test_units_must_agree_and_report_builders_are_not_a_source(tmp_path):
    block = "\n```figures\nRunway | 26.2 | months | cashflow.py summary | 2026-09-30\n```\n"
    assert vc.verify("The runway is 26.2 months." + block, LOG)["verified"] is True
    assert vc.verify("Fees were EUR 26.2." + block, LOG)["verified"] is False
    assert vc.verify("It returned 26.2%." + block, LOG)["verified"] is False
    log = tmp_path / "run_log.jsonl"       # a report builder echoing a number it was given
    log.write_text(json.dumps({"at": "2026-10-01T00:00:00Z", "argv": [], "result": {
        "ok": True, "tool": "build_xlsx.py", "total": "300000.00", "as_of": "2026-09-30"}}) + "\n")
    laundered, _ = vc.load_log(log)
    bad = "Real net worth is EUR 300,000.00.\n```figures\nNet worth | 300000.00 | EUR | build_xlsx.py | 2026-09-30\n```\n"
    assert vc.verify(bad, laundered)["verified"] is False


def test_account_number_guard_sees_through_separators_and_case():
    for text in ("nl91 abna 0417 1643 00", "NL91-ABNA-0417-1643-00", "IBAN NL91ABNA\n0417164300",
                 "NL91 ABNA 0417164300", "<IBAN>NL91ABNA0417164300</IBAN>"):
        assert delivery.find_account_numbers(text), text
    assert delivery.find_account_numbers("Net worth rose by 4,210.84 on 2026-09-30.") == []


def test_secrets_and_ledger_files_are_never_sent(tmp_path):
    assert delivery.refuse_private(ROOT / ".env") and delivery.refuse_private(ROOT / "data" / "ledger.db")
    assert delivery.refuse_private(tmp_path / "report.txt") is None
    with pytest.raises(PermissionError):
        delivery.read_body(str(ROOT / ".env"))


def test_dashboard_data_cannot_break_out_of_its_script(tmp_path, demo):
    conn = sqlite3.connect(demo)
    conn.execute("UPDATE transactions SET counterparty = 'GymFit <!--<script>alert(1)</script>' WHERE counterparty = 'GymFit'")
    conn.commit()
    out = tmp_path / "d.html"
    res = run("build_dashboard.py", "--db", demo, "--as-of", "2026-09-30", "--out", str(out))
    assert res["ok"]
    html = out.read_text()
    data = html[html.index("const DATA = ") + 13: html.index(";\nconst $")]
    assert "<" not in data and "GymFit" in data
    assert json.loads(data)["meta"]["as_of"] == "2026-09-30"


def test_month_end_balances_are_derived_between_reconciled_statement_balances(tmp_path):
    path = str(tmp_path / "l.db")
    run("db_init.py", "--db", path)
    run("account.py", "--db", path, "add-institution", "--name", "Bank", "--kind", "bank")
    run("account.py", "--db", path, "add-account", "--institution", "Bank", "--name", "Main", "--kind", "checking",
        "--ext-ref", "NL00TEST0000000001")
    f = tmp_path / "s.csv"   # newest first, running balance after each row: opening 100.00
    f.write_text('"Date";"Name / Description";"Account";"Counterparty";"Code";"Debit/credit";"Amount (EUR)";'
                 '"Transaction type";"Notifications";"Resulting balance";"Tag"\n'
                 '"20260310";"Shop";"NL00TEST0000000001";"";"BA";"Debit";"30,00";"Payment terminal";"x";"220,00";""\n'
                 '"20260215";"Employer";"NL00TEST0000000001";"";"OV";"Credit";"200,00";"Transfer";"x";"250,00";""\n'
                 '"20260120";"Shop";"NL00TEST0000000001";"";"BA";"Debit";"50,00";"Payment terminal";"x";"50,00";""\n')
    out = run("import_bank_file.py", "--db", path, "--account", "Main", "--file", str(f), "--profile", "ing_nl")
    assert out["ok"] and out["reconciliation"]["ok"] is True and out["month_end_balances_derived"] == 2
    conn = sqlite3.connect(path)
    got = dict(conn.execute("SELECT as_of, amount FROM balances ORDER BY as_of"))
    # by hand: opening 100.00; January 100 - 50 = 50.00; February 50 + 200 = 250.00; closing 220.00 on 10 March
    assert got["2026-01-31"] == "50.00" and got["2026-02-28"] == "250.00" and got["2026-03-10"] == "220.00"
    assert run("reconcile.py", "--db", path)["all_ok"] is True


def test_tests_never_read_the_owners_env_file(monkeypatch):
    # conftest sets PLUTUS_NO_ENV: no test sees real keys or the real recipient, even when .env is filled in
    from tools.lib import db as _db, output_delivery as _delivery
    assert _db.env_file() is None and _delivery.load_settings() == {}
    monkeypatch.delenv("PLUTUS_NO_ENV")
    assert _db.env_file() == _db.ROOT / ".env"     # the switch can only turn .env off, never point elsewhere
