"""tools/import_lightyear.py against a small synthetic statement in the real column layout."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
HEAD = '"Date","Reference","Ticker","ISIN","Type","Quantity","CCY","Price/share","Gross Amount","FX Rate","Fee","Net Amt.","Tax Amt."'
ROWS = [  # newest first, as Lightyear exports
    '"20/03/2026 10:00:00","DD-3","ACME","US0000DEMO01","Dividend","","USD","","2.00","","","1.70","0.30"',
    '"10/03/2026 15:00:00","OR-2","ACME","US0000DEMO01","Sell","1.000000000","USD","120.000000000","120.00","","0.12","119.88",""',
    '"05/02/2026 15:00:00","OR-1","ACME","US0000DEMO01","Buy","4.000000000","USD","100.000000000","400.40","","0.40","400.00",""',
    '"05/02/2026 14:00:00","CN-1","USD","","Conversion","","USD","","432.00","0.92593","","432.00",""',
    '"05/02/2026 14:00:00","CN-1","EUR","","Conversion","","EUR","","-401.40","1.08000","1.40","-400.00",""',
    '"04/02/2026 09:00:00","OR-0","WLD","IE00DEMO0001","Buy","2.000000000","EUR","50.000000000","100.00","","0.00","100.00",""',
    '"03/02/2026 09:00:00","DT-1","","","Deposit","","EUR","","600.00","","0.00","600.00",""',
]


def run(tool, *args):
    res = subprocess.run([PY, str(ROOT / "tools" / tool), *args], capture_output=True, text=True)
    return json.loads(res.stdout)


def setup(tmp_path, rows=ROWS, name="statement.csv"):
    db_file = str(tmp_path / "l.db")
    run("db_init.py", "--db", db_file)
    f = tmp_path / name
    f.write_text(HEAD + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return db_file, f


def test_complete_history_gives_positions_and_cash(tmp_path):
    db_file, f = setup(tmp_path)
    out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert out["ok"] and out["rows_read"] == 7
    assert out["rows_inserted"] == 8          # the dividend row becomes a dividend and a tax transaction
    assert out["history_complete"] is True and out["cash_balance_stored"] is True
    # EUR cash by hand: +600.00 deposit -100.00 buy WLD -401.40 conversion = 98.60
    # USD cash by hand: +432.00 conversion -400.40 buy +119.88 sell +2.00 dividend -0.30 tax = 153.18
    assert out["cash"]["EUR"]["sum_of_all_rows"] == "98.60"
    assert out["cash"]["USD"]["sum_of_all_rows"] == "153.18"
    conn = sqlite3.connect(db_file)
    qty = dict(conn.execute("SELECT n.symbol, p.quantity FROM positions p JOIN instruments n ON n.id = p.instrument_id "
                            "WHERE p.as_of = (SELECT MAX(as_of) FROM positions q WHERE q.account_id = p.account_id)"))
    assert float(qty["ACME"]) == 3.0 and float(qty["WLD"]) == 2.0   # 4 bought - 1 sold; 2 bought
    groups = conn.execute("SELECT COUNT(*), COUNT(DISTINCT transfer_group_id) FROM transactions WHERE kind = 'transfer'").fetchone()
    assert groups == (2, 1)                    # both conversion legs share one transfer group


def test_same_file_twice_and_overlapping_file_add_nothing(tmp_path):
    db_file, f = setup(tmp_path)
    run("import_lightyear.py", "--db", db_file, "--file", str(f))
    again = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert again["already_imported"] is True and again["rows_inserted"] == 0
    extra = '"25/03/2026 09:00:00","DT-2","","","Deposit","","EUR","","50.00","","0.00","50.00",""'
    f2 = tmp_path / "later.csv"
    f2.write_text(HEAD + "\n" + "\n".join([extra] + ROWS[:3]) + "\n", encoding="utf-8")
    later = run("import_lightyear.py", "--db", db_file, "--file", str(f2))
    assert later["rows_inserted"] == 1 and later["rows_skipped_duplicate"] == 4   # 3 old rows = 4 transactions
    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 9


def test_statement_that_starts_mid_history_is_reported_not_guessed(tmp_path):
    db_file, f = setup(tmp_path, rows=ROWS[:2])   # a sale and a dividend, but the purchase is missing
    out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert out["ok"] and out["history_complete"] is False and out["cash_balance_stored"] is False
    assert any("incomplete" in w for w in out["warnings"])
    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT COUNT(*) FROM balances").fetchone()[0] == 0


def test_interest_and_reward_are_cash_in(tmp_path):
    extra = [
        '"28/03/2026 09:00:00","RW-1","","","Reward","","EUR","","10.00","","","10.00",""',
        '"27/03/2026 09:00:00","IN-2","","","Interest","","USD","","1.00","","","0.80","0.20"',
        '"26/03/2026 09:00:00","IN-1","","","Interest","","EUR","","0.50","","","0.50","0.00"',
    ]
    db_file, f = setup(tmp_path, rows=extra + ROWS)
    out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert out["ok"] and out["rows_read"] == 10
    assert out["rows_inserted"] == 12          # 8 as before + reward + 2 interest + 1 interest tax
    # EUR cash by hand: 98.60 + 10.00 reward + 0.50 interest = 109.10
    # USD cash by hand: 153.18 + 1.00 interest - 0.20 tax = 153.98
    assert out["cash"]["EUR"]["sum_of_all_rows"] == "109.10"
    assert out["cash"]["USD"]["sum_of_all_rows"] == "153.98"
    conn = sqlite3.connect(db_file)
    kinds = dict(conn.execute("SELECT description, kind FROM transactions WHERE ext_id IN ('RW-1','IN-1','IN-2')"))
    assert kinds == {"Reward": "other", "Interest on cash": "interest", "Interest tax withheld": "tax"}


def test_isin_change_keeps_one_instrument_and_other_isin_clash_is_refused(tmp_path):
    rows = [
        '"10/03/2026 15:00:00","OR-2","BLK","US09290D1019","Sell","1.000000000","USD","120.000000000","120.00","","0.00","120.00",""',
        '"05/02/2024 15:00:00","OR-1","BLK","US09247X1019","Buy","2.000000000","USD","100.000000000","200.00","","0.00","200.00",""',
        '"03/02/2024 09:00:00","DT-1","","","Deposit","","USD","","300.00","","0.00","300.00",""',
    ]
    db_file, f = setup(tmp_path, rows=rows)
    out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert out["ok"] and out["history_complete"] is True
    assert [i["isin"] for i in out["instruments_created"]] == ["US09290D1019"]
    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT COUNT(*) FROM instruments").fetchone()[0] == 1
    clash = '"11/03/2026 15:00:00","OR-3","BLK","US0000DEMO99","Buy","1.000000000","USD","1.000000000","1.00","","0.00","1.00",""'
    g = tmp_path / "clash.csv"
    g.write_text(HEAD + "\n" + clash + "\n", encoding="utf-8")
    out = run("import_lightyear.py", "--db", db_file, "--file", str(g))
    assert out["ok"] is False and "already in the ledger with ISIN" in out["error"]


def test_unknown_type_and_wrong_file_are_refused(tmp_path):
    db_file, f = setup(tmp_path, rows=['"01/02/2026 09:00:00","XX-1","","","Merger","","EUR","","1.00","","","1.00",""'])
    out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert out["ok"] is False and "unknown transaction type" in out["error"]
    g = tmp_path / "other.csv"
    g.write_text("a,b\n1,2\n")
    out = run("import_lightyear.py", "--db", db_file, "--file", str(g))
    assert out["ok"] is False and "missing column" in out["error"]


def test_reward_is_not_linked_as_a_transfer_or_counted_as_uncategorised(tmp_path):
    reward = '"28/03/2026 09:00:00","RW-1","","","Reward","","EUR","","10.00","","","10.00",""'
    db_file, f = setup(tmp_path, rows=[reward] + ROWS)
    run("import_lightyear.py", "--db", db_file, "--file", str(f))
    conn = sqlite3.connect(db_file)
    inst = conn.execute("INSERT INTO institutions(name, kind, country, created_at) VALUES ('Other','broker','NL','x')").lastrowid
    acc = conn.execute("INSERT INTO accounts(institution_id, name, kind, currency, created_at) "
                       "VALUES (?, 'Other', 'brokerage', 'EUR', 'x')", (inst,)).lastrowid
    conn.execute("INSERT INTO transactions(account_id, booked_date, amount, currency, kind, dedupe_key) "
                 "VALUES (?, '2026-03-27', '-10.00', 'EUR', 'withdrawal', 'w1')", (acc,))
    conn.commit()
    out = run("match_transfers.py", "--db", db_file)
    assert out["matched_count"] == 0       # same amount, a day apart, but a reward is not a transfer leg
    assert conn.execute("SELECT kind FROM transactions WHERE ext_id = 'RW-1'").fetchone()[0] == "other"
    dq = run("data_quality.py", "--db", db_file, "--as-of", "2026-04-01")
    assert dq["uncategorised"]["count"] == 0 and not [i for i in dq["issues"] if i["code"] == "uncategorised"]


def test_blank_amount_missing_reference_and_repeated_reference_are_refused(tmp_path):
    bad = [
        ('"26/03/2026 09:00:00","IN-1","","","Interest","","EUR","","","","","0.50","0.00"', "nothing in Gross Amount"),
        ('"26/03/2026 09:00:00","RW-1","","","Reward","","EUR","","10.00","","","",""', "nothing in Net Amt."),
        ('"26/03/2026 09:00:00","","","","Interest","","EUR","","0.50","","","0.50","0.00"', "no Reference"),
    ]
    for n, (row, message) in enumerate(bad):
        db_file, f = setup(tmp_path, rows=[row] + ROWS, name=f"bad{n}.csv")
        out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
        assert out["ok"] is False and message in out["error"]
        assert sqlite3.connect(db_file).execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
    twice = ['"26/04/2026 09:00:00","IN-1","","","Interest","","EUR","","0.70","","","0.70","0.00"',
             '"26/03/2026 09:00:00","IN-1","","","Interest","","EUR","","0.50","","","0.50","0.00"']
    db_file, f = setup(tmp_path, rows=twice + ROWS, name="twice.csv")
    out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert out["ok"] is False and "same reference" in out["error"] and "IN-1" in out["error"]


def test_ledger_that_holds_the_old_isin_is_moved_to_the_new_one(tmp_path):
    db_file, f = setup(tmp_path, rows=[
        '"10/03/2026 15:00:00","OR-2","BLK","US09290D1019","Buy","1.000000000","USD","100.000000000","100.00","","0.00","100.00",""',
        '"03/02/2024 09:00:00","DT-1","","","Deposit","","USD","","300.00","","0.00","300.00",""'])
    conn = sqlite3.connect(db_file)
    conn.execute("INSERT INTO instruments(symbol, isin, name, asset_class, currency) "
                 "VALUES ('BLK','US09247X1019','BLK','equity','USD')")
    conn.commit()
    out = run("import_lightyear.py", "--db", db_file, "--file", str(f))
    assert out["ok"] and out["instruments_created"] == []
    assert conn.execute("SELECT isin FROM instruments").fetchall() == [("US09290D1019",)]
