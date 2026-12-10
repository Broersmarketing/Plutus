"""Tests for accounts and file import: account.py, import_bank_file.py, import_broker_file.py,
rebuild_positions.py, build_tax_lots.py and reconcile.py.

Every file and ledger is synthetic and lives in pytest's tmp_path. Expected values are worked out by
hand in the comments next to them, not copied from tool output.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.lib import db as dblib  # noqa: E402
from tools.lib import import_formats as fmts  # noqa: E402
from tools.lib import import_lots as lots  # noqa: E402
from tools.lib import import_utils as iu  # noqa: E402

PY = sys.executable
IBAN = "NL00DEMO0000000001"


# ---------- helpers ----------

@pytest.fixture
def led(tmp_path):
    """An empty ledger in a temp directory plus a runner for the tools."""
    path = tmp_path / "ledger.db"
    conn = dblib.connect(str(path), must_exist=False)
    dblib.init_schema(conn)
    conn.close()
    env = {**os.environ, "PLUTUS_RUN_LOG": str(tmp_path / "run_log.jsonl"), "PLUTUS_DB": str(path)}

    class Ledger:
        db = path
        dir = tmp_path

        def run(self, tool: str, *args, expect_ok: bool = True) -> dict:
            proc = subprocess.run([PY, str(ROOT / "tools" / tool), *map(str, args), "--db", str(path)],
                                  capture_output=True, text=True, env=env, cwd=str(tmp_path))
            try:
                out = json.loads(proc.stdout)
            except ValueError:
                raise AssertionError(f"{tool} did not print JSON:\n{proc.stdout}\n{proc.stderr}")
            if expect_ok:
                assert proc.returncode == 0 and out["ok"], out
            else:
                assert proc.returncode != 0 and out["ok"] is False, out
            return out

        def q(self, sql: str, *params) -> list[sqlite3.Row]:
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            try:
                return c.execute(sql, params).fetchall()
            finally:
                c.close()

        def write(self, name: str, text: str, encoding: str = "utf-8") -> Path:
            f = tmp_path / name
            f.write_text(text, encoding=encoding)
            return f

        def bank(self, kind="checking", name="Checking", ref=IBAN) -> None:
            self.run("account.py", "add-institution", "--name", "TestBank", "--kind", "bank", "--country", "nl")
            self.run("account.py", "add-account", "--institution", "TestBank", "--name", name, "--kind", kind,
                     "--ext-ref", ref)

        def broker(self) -> None:
            self.run("account.py", "add-institution", "--name", "TestBroker", "--kind", "broker")
            self.run("account.py", "add-account", "--institution", "TestBroker", "--name", "Brokerage",
                     "--kind", "brokerage", "--ext-ref", "BRK-12345")

    return Ledger()


def camt(entries: str, opening="1000.00", closing="3334.90", opening_date="2026-03-02",
         closing_date="2026-03-31", iban=IBAN) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
 <BkToCstmrStmt>
  <GrpHdr><MsgId>MSG1</MsgId><CreDtTm>2026-04-01T06:00:00</CreDtTm></GrpHdr>
  <Stmt>
   <Id>STMT-2026-03</Id>
   <Acct><Id><IBAN>{iban}</IBAN></Id><Ccy>EUR</Ccy></Acct>
   <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">{opening}</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>{opening_date}</Dt></Dt></Bal>
   <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">{closing}</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>{closing_date}</Dt></Dt></Bal>
{entries}
  </Stmt>
 </BkToCstmrStmt>
</Document>
"""


def ntry(amount, ind, booked, ref, party="", remit="", status="BOOK", value=None) -> str:
    return f"""   <Ntry><Amt Ccy="EUR">{amount}</Amt><CdtDbtInd>{ind}</CdtDbtInd><Sts>{status}</Sts>
     <BookgDt><Dt>{booked}</Dt></BookgDt><ValDt><Dt>{value or booked}</Dt></ValDt>
     <AcctSvcrRef>{ref}</AcctSvcrRef>
     <NtryDtls><TxDtls><RltdPties>{party}</RltdPties>
       <RmtInf><Ustrd>{remit}</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>"""


SALARY = ntry("2500.00", "CRDT", "2026-03-02", "REF0001", value="2026-03-03", remit="Salary  March",
              party="<Dbtr><Nm>Employer Test BV</Nm></Dbtr><DbtrAcct><Id><IBAN>NL00TEST0000000099</IBAN></Id></DbtrAcct>"
                    "<Cdtr><Nm>Account Holder</Nm></Cdtr>")
GROCER = ntry("45.10", "DBIT", "2026-03-10", "REF0002", remit="Card payment",
              party="<Dbtr><Nm>Account Holder</Nm></Dbtr><Cdtr><Nm>Grocer Test</Nm></Cdtr>"
                    "<CdtrAcct><Id><IBAN>NL00TEST0000000055</IBAN></Id></CdtrAcct>")
ENERGY = ntry("120.00", "DBIT", "2026-03-31", "REF0003", remit="Energy bill",
              party="<Cdtr><Nm>Energy Test NV</Nm></Cdtr>")
PENDING = ntry("9.99", "DBIT", "2026-03-31", "REF0004", remit="Pending card", status="PDNG")


# ---------- unit tests of the helpers ----------

def test_parse_decimal_and_dates():
    assert iu.parse_decimal("1.234,56", ",", ".") == D("1234.56")
    assert iu.parse_decimal("+12,00", ",") == D("12.00")
    assert iu.parse_decimal("-3.50") == D("-3.50")
    assert iu.parse_decimal("(4.00)") == D("-4.00")
    assert iu.parse_decimal("7,25-", ",") == D("-7.25")
    for bad, sep in [("1,5", "."), ("1.5", ","), ("abc", "."), ("", "."), ("NaN", ".")]:
        with pytest.raises(ValueError):
            iu.parse_decimal(bad, sep)
    assert iu.money(D("5")) == "5.00" and iu.money(D("-0.5")) == "-0.50" and iu.money(D("0.123")) == "0.123"
    assert iu.canon(D("10.50")) == iu.canon(D("10.5")) == "10.5" and iu.canon(D("100")) == "100"
    assert iu.parse_date("31-03-2026", ["%Y-%m-%d", "%d-%m-%Y"]) == "2026-03-31"
    with pytest.raises(ValueError):
        iu.parse_date("2026-02-30", "%Y-%m-%d")
    assert iu.day_before("2026-03-01") == "2026-02-28"      # 2026 is not a leap year


def test_dedupe_keys_reference_and_occurrence_counter():
    def keys(rows):
        iu.assign_dedupe_keys(1, rows)
        return [r["dedupe_key"] for r in rows]

    a = {"booked_date": "2026-01-05", "amount": "-2.50", "description": "Coffee", "counterparty": "Cafe"}
    k = keys([dict(a), dict(a), {**a, "booked_date": "2026-01-06"}])
    assert len(set(k)) == 3                                  # identical same-day rows get different keys
    # an overlapping export starting one row later: its 1st occurrence equals our 1st occurrence
    assert keys([dict(a)])[0] == k[0]
    # formatting noise does not change the key: amount -2.5 vs -2.50, case and spacing of text
    assert keys([{**a, "amount": "-2.5", "description": " coffee ", "counterparty": "CAFE"}])[0] == k[0]
    # a bank reference wins over the text: the description may change between exports
    r1 = keys([{**a, "ext_id": "ABC 123", "description": "Coffee"}])[0]
    r2 = keys([{**a, "ext_id": "abc123", "description": "COFFEE BAR AMSTERDAM"}])[0]
    assert r1 == r2 and r1 != k[0]
    # placeholder references are not references
    assert keys([{**a, "ext_id": "NONREF"}])[0] == k[0]
    # another account never collides
    b = [dict(a)]
    iu.assign_dedupe_keys(2, b)
    assert b[0]["dedupe_key"] != k[0]


def test_opening_as_of_rule():
    sys.path.insert(0, str(ROOT / "tools"))
    from tools.import_bank_file import opening_as_of
    # dated on the first booking day -> it is the start-of-day balance -> end of the day before
    assert opening_as_of("2026-03-02", ["2026-03-02", "2026-03-10"], "2026-03-31") == "2026-03-01"
    # dated before the first entry -> already an end-of-day balance
    assert opening_as_of("2026-02-28", ["2026-03-02"], "2026-03-31") == "2026-02-28"
    # no entries: keep it when it is before the closing date, drop it when it is the same day
    assert opening_as_of("2026-03-01", [], "2026-03-31") == "2026-03-01"
    assert opening_as_of("2026-03-31", [], "2026-03-31") is None


def test_mt940_info_field_variants():
    dutch = fmts.parse_info86("/TRTP/SEPA OVERBOEKING/IBAN/NL00TEST0000000099/BIC/TESTNL2A\n"
                              "/NAME/Employer Test BV/REMI/Salary March/EREF/NOTPROVIDED")
    assert dutch == {"description": "Salary March", "counterparty": "Employer Test BV",
                     "counterparty_iban": "NL00TEST0000000099"}
    german = fmts.parse_info86("166?00GUTSCHRIFT?20Rent April?21flat 3?30TESTDEFF?31DE00TEST000000000001"
                               "?32Tenant Te?33st GmbH")
    assert german == {"description": "Rent Aprilflat 3", "counterparty": "Tenant Test GmbH",
                      "counterparty_iban": "DE00TEST000000000001"}
    free = fmts.parse_info86("CARD PAYMENT 1234\nGROCER TEST")
    assert free == {"description": "CARD PAYMENT 1234 GROCER TEST", "counterparty": None,
                    "counterparty_iban": None}


def test_average_cost_and_fifo_with_split():
    def t(i, d, kind, amount, qty, fee=None):
        return {"id": i, "account_id": 1, "booked_date": d, "kind": kind, "amount": amount, "quantity": qty,
                "price": None, "fee": fee, "fx_rate": None, "instrument_id": 7, "symbol": "X", "isin": None,
                "instrument": "X"}
    rows = [t(1, "2026-01-10", "buy", "-1005.00", "10"),     # 10 @ 100.50 (fee in the amount)
            t(2, "2026-02-10", "buy", "-1210.00", "10"),     # 10 @ 121.00
            t(3, "2026-03-01", "split", "0", "2"),           # 2-for-1 -> 20 @ 50.25 and 20 @ 60.50
            t(4, "2026-04-01", "sell", "1795.00", "-25")]    # 25 sold for 1795.00 net
    snaps, problems = lots.average_cost(rows)
    assert problems == []
    assert snaps["2026-02-10"][7] == {"quantity": D("20"), "cost_basis": D("2215.00")}
    assert snaps["2026-03-01"][7] == {"quantity": D("40"), "cost_basis": D("2215.00")}
    # average cost: 2215 / 40 = 55.375 per unit; 15 left -> 15 x 55.375 = 830.625
    assert snaps["2026-04-01"][7] == {"quantity": D("15"), "cost_basis": D("830.625")}
    all_lots, sales, problems = lots.fifo(rows)
    assert problems == []
    # FIFO: 20 x 50.25 = 1005.00 plus 5 x 60.50 = 302.50 -> cost 1307.50, gain 1795.00 - 1307.50 = 487.50
    assert sales[0]["cost"] == D("1307.50") and sales[0]["gain"] == D("487.50")
    assert [m["quantity"] for m in sales[0]["matched_lots"]] == [D("20"), D("5")]
    assert sales[0]["matched_lots"][0]["days_held"] == 81   # 2026-01-10 -> 2026-04-01: 21 + 28 + 31 + 1
    assert [(x["quantity"], x["remaining"], x["cost_per_unit"]) for x in all_lots] == [
        (D("20"), D("0"), D("50.25")), (D("20"), D("15"), D("60.5"))]


def test_fifo_flags_sale_exceeding_lots_and_same_day_order():
    def t(i, d, kind, amount, qty):
        return {"id": i, "account_id": 1, "booked_date": d, "kind": kind, "amount": amount, "quantity": qty,
                "price": None, "fee": None, "fx_rate": None, "instrument_id": 7, "symbol": "X", "isin": None,
                "instrument": "X"}
    # the sell has the lower id (file was newest-first) but buys of a day are replayed before sells
    rows = sorted([t(1, "2026-01-10", "sell", "500.00", "-5"), t(2, "2026-01-10", "buy", "-400.00", "5")],
                  key=lambda r: (r["booked_date"], lots.RANK[r["kind"]], r["id"]))
    _, sales, problems = lots.fifo(rows)
    assert problems == [] and sales[0]["gain"] == D("100.00")
    # selling 8 with only 5 known: 3 uncovered, gain unknown
    _, sales, problems = lots.fifo([t(1, "2026-01-10", "buy", "-400.00", "5"),
                                    t(2, "2026-02-10", "sell", "900.00", "-8")])
    assert sales[0]["gain"] is None and sales[0]["uncovered_quantity"] == D("3")
    assert problems[0]["problem"] == "sale_exceeds_known_lots" and problems[0]["missing_quantity"] == D("3")
    _, problems = lots.average_cost([t(2, "2026-02-10", "sell", "900.00", "-8")])
    assert problems[0]["problem"] == "sale_exceeds_holding"


# ---------- account.py ----------

def test_account_lifecycle(led):
    assert led.run("account.py", "list")["accounts"] == []          # empty ledger
    led.bank()
    again = led.run("account.py", "add-institution", "--name", "testbank", "--kind", "bank")
    assert again["created"] is False
    again = led.run("account.py", "add-account", "--institution", "TestBank", "--name", "Checking",
                    "--kind", "checking")
    assert again["created"] is False
    assert len(led.q("SELECT * FROM institutions")) == 1 and len(led.q("SELECT * FROM accounts")) == 1

    listed = led.run("account.py", "list")
    acc = listed["accounts"][0]
    assert acc["ref"] == "**************0001"                       # 18 characters, last 4 kept
    assert IBAN not in json.dumps(listed)
    assert acc["is_liability"] is False and acc["last_balance"] is None

    ob = led.run("account.py", "opening-balance", "--account", "TestBank/Checking", "--date", "2026-01-31",
                 "--amount", "1500.25")
    assert ob["created"] and ob["balance"]["amount"] == "1500.25"
    assert led.run("account.py", "opening-balance", "--account", IBAN, "--date", "2026-01-31",
                   "--amount", "1500.25")["created"] is False      # same again: no-op
    led.run("account.py", "opening-balance", "--account", "1", "--date", "2026-01-31", "--amount", "99",
            expect_ok=False)                                        # a different one needs --replace
    tx = led.q("SELECT * FROM transactions")
    assert len(tx) == 1 and tx[0]["kind"] == "opening_balance" and tx[0]["amount"] == "1500.25"
    assert [(b["as_of"], b["amount"]) for b in led.q("SELECT * FROM balances")] == [("2026-01-31", "1500.25")]

    sb = led.run("account.py", "set-balance", "--account", "Checking", "--date", "2026-02-28", "--amount", "1400")
    assert sb["balance"]["status"] == "inserted" and sb["balance"]["amount"] == "1400.00"
    sb = led.run("account.py", "set-balance", "--account", "Checking", "--date", "2026-02-28", "--amount", "1450.00")
    assert sb["balance"]["status"] == "updated" and sb["balance"]["previous_amount"] == "1400.00"
    assert len(led.q("SELECT * FROM balances")) == 2
    # the 50.25 difference between 1500.25 and 1450.00 has no transactions behind it: reconcile says so
    rec = led.run("reconcile.py")
    assert rec["all_ok"] is False and rec["accounts"][0]["cash"]["differences"][0]["difference"] == "-50.25"

    closed = led.run("account.py", "close", "--account", "Checking", "--date", "2026-03-01")
    assert closed["closed"] and "warning" in closed
    assert led.run("account.py", "list")["accounts"] == []
    assert led.run("account.py", "list", "--include-closed")["accounts"][0]["closed_at"] == "2026-03-01"
    led.run("account.py", "set-balance", "--account", "Nope", "--date", "2026-02-28", "--amount", "1",
            expect_ok=False)
    led.run("account.py", "set-balance", "--account", "Checking", "--date", "2026-02-30", "--amount", "1",
            expect_ok=False)


def test_liability_account_opening_balance_and_reconcile(led):
    led.bank(kind="credit_card", name="Card", ref="CARD-0001-9999")
    ob = led.run("account.py", "opening-balance", "--account", "Card", "--date", "2026-01-31", "--amount", "250.00")
    assert ob["account"]["is_liability"] is True
    # 250.00 owed: the transaction is a cash effect of -250.00, the balance is the amount owed
    assert led.q("SELECT amount FROM transactions")[0]["amount"] == "-250.00"
    assert led.q("SELECT amount FROM balances")[0]["amount"] == "250.00"
    f = led.write("card.csv", "date,amount,description\n2026-02-03,-40.00,Restaurant\n2026-02-20,250.00,Payment\n")
    led.run("import_bank_file.py", "--account", "Card", "--file", f)
    # owed after February: 250.00 + 40.00 - 250.00 = 40.00
    led.run("account.py", "set-balance", "--account", "Card", "--date", "2026-02-28", "--amount", "40.00")
    rec = led.run("reconcile.py", "--details")
    seg = rec["accounts"][0]["cash"]["segments"]
    assert rec["all_ok"] and [s["expected_balance"] for s in seg] == ["250.00", "40.00"]


# ---------- CAMT.053 ----------

def test_camt053_import_balances_dedupe_and_reconciliation(led):
    led.bank()
    f = led.write("march.xml", camt("\n".join([SALARY, GROCER, ENERGY, PENDING])))
    dry = led.run("import_bank_file.py", "--account", "Checking", "--file", f, "--dry-run")
    assert dry["rows_inserted"] == 3 and led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 0
    assert led.q("SELECT COUNT(*) AS n FROM import_log")[0]["n"] == 0 and not led.q("SELECT * FROM balances")

    out = led.run("import_bank_file.py", "--account", "Checking", "--file", f)
    assert out["format"] == "camt053" and out["already_imported"] is False
    assert (out["rows_read"], out["rows_inserted"], out["rows_skipped_duplicate"]) == (3, 3, 0)
    assert out["date_range"] == {"from": "2026-03-02", "to": "2026-03-31"}
    # file check: 1000.00 + (2500.00 - 45.10 - 120.00 = 2334.90) = 3334.90 = closing balance
    st = out["reconciliation"]["statements"][0]
    assert out["reconciliation"]["ok"] is True
    assert (st["entries_sum"], st["expected_closing"], st["difference"]) == ("2334.90", "3334.90", "0.00")
    assert any("1 not booked" in w for w in out["warnings"])
    assert IBAN not in json.dumps(out) and "NL00TEST0000000099" not in json.dumps(out)
    # opening balance is dated on the first booking day, so it is stored for the day before
    assert [(b["as_of"], b["amount"]) for b in led.q("SELECT * FROM balances ORDER BY as_of")] == [
        ("2026-03-01", "1000.00"), ("2026-03-31", "3334.90")]
    assert out["ledger_check"]["status"] == "ok"

    rows = led.q("SELECT * FROM transactions ORDER BY booked_date")
    assert [(r["booked_date"], r["amount"], r["kind"], r["ext_id"]) for r in rows] == [
        ("2026-03-02", "2500.00", "cash", "REF0001"), ("2026-03-10", "-45.10", "cash", "REF0002"),
        ("2026-03-31", "-120.00", "cash", "REF0003")]
    # credit: counterparty is the debtor; debit: the creditor
    assert (rows[0]["counterparty"], rows[0]["counterparty_iban"]) == ("Employer Test BV", "NL00TEST0000000099")
    assert (rows[1]["counterparty"], rows[1]["counterparty_iban"]) == ("Grocer Test", "NL00TEST0000000055")
    assert rows[0]["value_date"] == "2026-03-03" and rows[0]["description"] == "Salary March"
    assert all(r["source_id"] == out["import_id"] for r in rows)

    # the same file again: no-op that says so
    again = led.run("import_bank_file.py", "--account", "Checking", "--file", f)
    assert again["already_imported"] is True and again["rows_inserted"] == 0
    assert again["import_id"] == out["import_id"]
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 3

    # an overlapping April export repeats the 31 March entry and adds one: 3334.90 - 60.00 = 3274.90,
    # but the file itself opens at 3454.90 (before the repeated 120.00): 3454.90 - 120.00 - 60.00 = 3274.90
    rent = ntry("60.00", "DBIT", "2026-04-02", "REF0005", remit="Insurance")
    g = led.write("overlap.xml", camt("\n".join([ENERGY, rent]), opening="3454.90", closing="3274.90",
                                      opening_date="2026-03-31", closing_date="2026-04-02"))
    over = led.run("import_bank_file.py", "--account", "Checking", "--file", g)
    assert (over["rows_read"], over["rows_inserted"], over["rows_skipped_duplicate"]) == (2, 1, 1)
    assert over["reconciliation"]["ok"] is True and over["ledger_check"]["status"] == "ok"
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 4
    # balances now: 03-01 1000.00, 03-30 3454.90, 03-31 3334.90, 04-02 3274.90 - all consistent
    rec = led.run("reconcile.py", "--details")
    assert rec["all_ok"] and len(rec["accounts"][0]["cash"]["segments"]) == 3
    one = led.run("reconcile.py", "--account", "Checking", "--from", "2026-03-01", "--to", "2026-04-02", "--details")
    seg = one["accounts"][0]["cash"]["segments"][0]
    # 1000.00 + 2500.00 - 45.10 - 120.00 - 60.00 = 3274.90
    assert (seg["transactions_sum"], seg["expected_balance"], seg["ok"]) == ("2274.90", "3274.90", True)


def test_camt053_that_does_not_reconcile_is_reported(led):
    led.bank()
    # GROCER is missing from the file: 1000.00 + 2500.00 - 120.00 = 3380.00, but closing says 3334.90
    f = led.write("gap.xml", camt("\n".join([SALARY, ENERGY])))
    refused = led.run("import_bank_file.py", "--account", "Checking", "--file", f, expect_ok=False)
    assert "does not reconcile with itself" in refused["error"] and refused["reconciliation"]["ok"] is False
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 0      # refused means nothing written
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", f, "--allow-unreconciled")
    st = out["reconciliation"]["statements"][0]
    assert out["reconciliation"]["ok"] is False
    assert (st["expected_closing"], st["difference"], st["reconciled"]) == ("3380.00", "-45.10", False)
    assert out["ledger_check"]["status"] == "differences"
    assert out["ledger_check"]["differences"][0]["difference"] == "-45.10"
    rec = led.run("reconcile.py")
    assert rec["all_ok"] is False and rec["differences"] == 1


def test_camt053_wrong_account_currency_and_bad_xml_are_refused(led):
    led.bank()
    f = led.write("other.xml", camt(SALARY, iban="NL00DEMO0000000777"))
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", f, expect_ok=False)
    assert "different account" in out["error"] and out["file_account"] == ["**************0777"]
    usd = led.write("usd.xml", camt(SALARY).replace('Ccy="EUR">2500.00', 'Ccy="USD">2500.00'))
    assert "USD" in led.run("import_bank_file.py", "--account", "Checking", "--file", usd, expect_ok=False)["error"]
    bad = led.write("bad.xml", camt(SALARY).replace("</Stmt>", ""))
    led.run("import_bank_file.py", "--account", "Checking", "--file", bad, expect_ok=False)
    ent = led.write("ent.xml", '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]>' + camt(SALARY)[38:])
    assert "refused" in led.run("import_bank_file.py", "--account", "Checking", "--file", ent,
                                expect_ok=False)["error"]
    led.run("import_bank_file.py", "--account", "Checking", "--file", led.dir / "missing.xml", expect_ok=False)
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 0
    assert led.q("SELECT COUNT(*) AS n FROM import_log")[0]["n"] == 0


def test_camt053_reversal_and_debit_balance():
    # RvslInd only labels the entry: CdtDbtInd already states the real direction (a CRDT reversal is money
    # coming back, e.g. a refunded direct debit). A DBIT closing balance is negative.
    rev = SALARY.replace("<Sts>BOOK</Sts>", "<Sts><Cd>BOOK</Cd></Sts><RvslInd>true</RvslInd>")
    text = camt(rev, opening="100.00", closing="2400.00").replace(
        '2400.00</Amt>\n        <CdtDbtInd>CRDT', '2400.00</Amt>\n        <CdtDbtInd>DBIT')
    s = fmts.parse_camt053(text)[0]
    assert s["entries"][0]["amount"] == D("2500.00")
    assert s["opening"]["amount"] == D("100.00") and s["closing"]["amount"] == D("-2400.00")
    # reversed credit: the other party is the creditor side, which SALARY names 'Account Holder'
    assert s["entries"][0]["counterparty"] == "Account Holder"


# ---------- MT940 ----------

MT940 = """:20:STMT20260331
:25:{iban}EUR
:28C:00003/001
:60F:C260228EUR1000,00
:61:2603020302C2500,00NTRFNONREF//BANKREF001
:86:/TRTP/SEPA OVERBOEKING/IBAN/NL00TEST0000000099/BIC/TESTNL2A
/NAME/Employer Test BV/REMI/Salary March/EREF/NOTPROVIDED
:61:260310D45,10NMSCNONREF
:86:CARD PAYMENT GROCER TEST
:61:260310D45,10NMSCNONREF
:86:CARD PAYMENT GROCER TEST
:61:2604010331D120,00NDDTEREF//BANKREF002
:86:/TRTP/SEPA INCASSO/NAME/Energy Test NV/REMI/Energy bill
:62F:C260331EUR3289,80
:64:C260331EUR3289,80
-
"""


def test_mt940_import(led):
    led.bank()
    f = led.write("march.sta", MT940.format(iban=IBAN))
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", f)
    assert out["format"] == "mt940" and (out["rows_read"], out["rows_inserted"]) == (4, 4)
    # 1000.00 + 2500.00 - 45.10 - 45.10 - 120.00 = 3289.80
    st = out["reconciliation"]["statements"][0]
    assert out["reconciliation"]["ok"] and (st["entries_sum"], st["expected_closing"]) == ("2289.80", "3289.80")
    # :60F: is dated 28 Feb, before the first entry: stored as it is
    assert [(b["as_of"], b["amount"]) for b in led.q("SELECT * FROM balances ORDER BY as_of")] == [
        ("2026-02-28", "1000.00"), ("2026-03-31", "3289.80")]
    rows = led.q("SELECT * FROM transactions ORDER BY id")
    assert [(r["booked_date"], r["value_date"], r["amount"]) for r in rows] == [
        ("2026-03-02", "2026-03-02", "2500.00"), ("2026-03-10", "2026-03-10", "-45.10"),
        ("2026-03-10", "2026-03-10", "-45.10"),         # two identical same-day card payments: both kept
        ("2026-03-31", "2026-04-01", "-120.00")]        # value date 1 April, entry date 0331
    assert (rows[0]["counterparty"], rows[0]["counterparty_iban"], rows[0]["description"], rows[0]["ext_id"]) == (
        "Employer Test BV", "NL00TEST0000000099", "Salary March", "BANKREF001")
    assert rows[1]["ext_id"] is None and rows[1]["description"] == "CARD PAYMENT GROCER TEST"
    assert rows[3]["counterparty"] == "Energy Test NV"
    assert out["ledger_check"]["status"] == "ok"

    # the same statement saved again with different line endings: another file hash, same transactions
    g = led.dir / "march_crlf.sta"
    g.write_bytes(MT940.format(iban=IBAN).replace("\n", "\r\n").encode())
    again = led.run("import_bank_file.py", "--account", "Checking", "--file", g)
    assert again["already_imported"] is False
    assert (again["rows_read"], again["rows_inserted"], again["rows_skipped_duplicate"]) == (4, 0, 4)
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 4
    assert all(b["status"] == "unchanged" for b in again["balances"])

    wrong = led.write("wrong.sta", MT940.format(iban="NL00DEMO0000000777"))
    led.run("import_bank_file.py", "--account", "Checking", "--file", wrong, expect_ok=False)


def test_mt940_year_wrap_and_reversal():
    text = (":20:X\n:25:ACC\n:60F:C251230EUR10,00\n"
            ":61:2512310102D4,00NMSCNONREF\n:86:fee\n"       # value 31 Dec 2025, booked 2 Jan 2026
            ":61:260102RD4,00NMSCNONREF\n:86:fee reversed\n"   # reversal of a debit: money back
            ":62F:C260102EUR10,00\n")
    s = fmts.parse_mt940(text)[0]
    assert [(e["booked_date"], e["amount"]) for e in s["entries"]] == [
        ("2026-01-02", D("-4.00")), ("2026-01-02", D("4.00"))]
    assert s["opening"] == {"date": "2025-12-30", "currency": "EUR", "amount": D("10.00")}


# ---------- CSV ----------

CSV_JAN = """date,amount,description,counterparty,balance
2026-01-05,-2.50,Coffee,Cafe Test,497.50
2026-01-05,-2.50,Coffee,Cafe Test,495.00
2026-01-07,-10.00,Lunch,Cafe Test,485.00
2026-01-25,3200.00,Salary,Employer Test BV,3685.00
"""
CSV_OVERLAP = """date,amount,description,counterparty,balance
2026-01-25,3200.00,Salary,Employer Test BV,3685.00
2026-01-26,-300.00,To savings,Savings,3385.00
"""


def test_csv_generic_identical_rows_overlap_and_running_balance(led):
    led.bank()
    f = led.write("jan.csv", CSV_JAN)
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", f)
    assert out["format"] == "csv" and out["profile"] == "generic"
    assert (out["rows_read"], out["rows_inserted"], out["rows_skipped_duplicate"]) == (4, 4, 0)
    # running balance: before the first row 497.50 + 2.50 = 500.00; after the last row 3685.00
    # check: 500.00 - 2.50 - 2.50 - 10.00 + 3200.00 = 3685.00
    st = out["reconciliation"]["statements"][0]
    assert out["reconciliation"]["ok"] and (st["opening_balance"], st["closing_balance"]) == ("500.00", "3685.00")
    assert [(b["as_of"], b["amount"]) for b in led.q("SELECT * FROM balances ORDER BY as_of")] == [
        ("2026-01-04", "500.00"), ("2026-01-25", "3685.00")]
    assert led.q("SELECT COUNT(*) AS n FROM transactions WHERE booked_date = '2026-01-05'")[0]["n"] == 2

    g = led.write("overlap.csv", CSV_OVERLAP)
    over = led.run("import_bank_file.py", "--account", "Checking", "--file", g)
    assert (over["rows_read"], over["rows_inserted"], over["rows_skipped_duplicate"]) == (2, 1, 1)
    # this file's opening (3685.00 - 3200.00 = 485.00) lands on 2026-01-24, where nothing is stored yet
    assert over["ledger_check"]["status"] == "ok"
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 5
    # 500.00 - 15.00 + 3200.00 - 300.00 = 3385.00
    last = led.q("SELECT as_of, amount FROM balances ORDER BY as_of DESC LIMIT 1")[0]
    assert (last["as_of"], last["amount"]) == ("2026-01-26", "3385.00")
    assert led.run("reconcile.py")["all_ok"]

    # the same January rows exported newest-first: other bytes, same keys, nothing new
    lines = CSV_JAN.strip().split("\n")
    h = led.write("jan_desc.csv", "\n".join([lines[0]] + lines[:0:-1]) + "\n")
    desc = led.run("import_bank_file.py", "--account", "Checking", "--file", h)
    assert (desc["rows_inserted"], desc["rows_skipped_duplicate"]) == (0, 4)
    assert desc["reconciliation"]["ok"] and desc["reconciliation"]["statements"][0]["opening_balance"] == "500.00"


def test_csv_bad_rows_and_missing_columns_import_nothing(led):
    led.bank()
    f = led.write("bad.csv", "date,amount,description\n2026-01-05,-2.50,ok\n2026-13-05,-1.00,bad date\n"
                             "2026-01-06,\"1,5\",comma decimal\n")
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", f, expect_ok=False)
    assert "2 row(s)" in out["error"] and [e.split(":")[0] for e in out["errors"]] == ["line 3", "line 4"]
    g = led.write("cols.csv", "when,how much\n2026-01-05,-2.50\n")
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", g, expect_ok=False)
    assert "booked_date" in out["error"] and "amount" in out["error"]
    led.run("import_bank_file.py", "--account", "Checking", "--file", f, "--profile", "nope", expect_ok=False)
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 0
    assert led.q("SELECT COUNT(*) AS n FROM import_log")[0]["n"] == 0
    # a header-only file is not an error: nothing to import, and it says so
    e = led.write("empty.csv", "date,amount,description\n")
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", e)
    assert out["rows_read"] == 0 and out["reconciliation"]["ok"] is None
    assert any("no entries" in w for w in out["warnings"])


def test_csv_profiles_eu_indicator_and_debit_credit(led):
    led.bank()
    eu = led.write("eu.csv", "date;amount;description;balance\n31-01-2026;-1.234,56;Tax;8.765,44\n")
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", eu, "--profile", "generic_eu")
    assert led.q("SELECT amount FROM transactions")[0]["amount"] == "-1234.56"
    # 8765.44 + 1234.56 = 10000.00 before the row
    assert out["reconciliation"]["statements"][0]["opening_balance"] == "10000.00"

    # ING-style layout (profile verified on a real export): unsigned amount plus an Af/Bij column, several accounts' rows
    ing = led.write("ing.csv", (
        '"Datum";"Naam / Omschrijving";"Rekening";"Tegenrekening";"Code";"Af Bij";"Bedrag (EUR)";'
        '"Mutatiesoort";"Mededelingen";"Saldo na mutatie";"Tag"\n'
        f'"20260203";"Werkgever Test BV";"{IBAN}";"NL00TEST0000000099";"OV";"Bij";"3200,00";"Overschrijving";'
        '"Salaris februari";"11965,44";""\n'
        f'"20260201";"Verhuurder Test";"{IBAN}";"NL00TEST0000000055";"IC";"Af";"1100,00";"Incasso";'
        '"Huur februari";"8765,44";""\n'
        '"20260201";"Iemand";"NL00DEMO0000000002";"";"OV";"Bij";"5,00";"Overschrijving";"andere rekening";"5,00";""\n'))
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", ing, "--profile", "ing_nl")
    assert (out["rows_read"], out["rows_inserted"], out["rows_other_account"]) == (2, 2, 1)
    assert not any("unverified" in w for w in out["warnings"])   # verified on a real export, 2026-10-12
    rows = led.q("SELECT * FROM transactions WHERE booked_date >= '2026-02-01' ORDER BY booked_date")
    assert [(r["booked_date"], r["amount"], r["counterparty"]) for r in rows] == [
        ("2026-02-01", "-1100.00", "Verhuurder Test"), ("2026-02-03", "3200.00", "Werkgever Test BV")]
    assert rows[0]["description"] == "Huur februari Incasso"
    # newest-first file: 9865.44 - 1100.00 = 8765.44, + 3200.00 = 11965.44; opening 9865.44 on 31 Jan
    # 31 Jan already holds 8765.44 from the first file -> reported as a conflict, stored value kept
    st = out["reconciliation"]["statements"][0]
    assert (st["opening_balance"], st["closing_balance"], st["reconciled"]) == ("9865.44", "11965.44", True)
    assert [b["status"] for b in out["balances"]] == ["conflict", "inserted"]
    assert out["ledger_check"]["status"] == "differences"            # 8765.44 + 2100.00 != 11965.44

    custom = led.write("profiles.json", json.dumps({"two_col": {
        "kind": "bank", "delimiter": "\t", "decimal": ".", "date_format": "%d/%m/%Y",
        "columns": {"booked_date": "#0", "description": "Text"},
        "sign": {"mode": "debit_credit_columns", "debit": "Debit", "credit": "Credit"}}}))
    tsv = led.write("two.tsv", "Date\tText\tDebit\tCredit\n05/03/2026\tShop\t12.30\t\n06/03/2026\tRefund\t\t2.30\n")
    out = led.run("import_bank_file.py", "--account", "Checking", "--file", tsv, "--profile", "two_col",
                  "--profiles-file", custom)
    assert out["rows_inserted"] == 2
    rows = led.q("SELECT amount FROM transactions WHERE booked_date >= '2026-03-05' ORDER BY booked_date")
    assert [r["amount"] for r in rows] == ["-12.30", "2.30"]
    listed = led.run("import_bank_file.py", "--list-profiles")
    assert {"generic", "generic_eu", "ing_nl", "rabobank_nl"} <= {x["name"] for x in listed["profiles"]}
    verified = {x["name"]: x["verified"] for x in listed["profiles"]}
    assert verified["ing_nl"] is True and verified["rabobank_nl"] is False   # ING checked on a real export


# ---------- broker files ----------

BROKER_TX = """date,type,isin,symbol,name,asset_class,quantity,price,currency,fee,fx_rate,amount,reference,description
2026-01-02,deposit,,,,,,,,,,5000.00,D1,Deposit
2026-01-05,buy,IE00TEST0001,TWLD,Test World ETF,etf,10,100.00,EUR,1.00,,-1001.00,O1,
2026-02-05,buy,IE00TEST0001,TWLD,Test World ETF,etf,10,120.00,EUR,1.00,,,O2,
2026-02-10,buy,US00TEST0002,TACM,Test Acme,,5,220.00,USD,2.00,1.10,,O3,
2026-03-02,split,IE00TEST0001,TWLD,,,2,,,,,,S1,
2026-04-01,sell,IE00TEST0001,TWLD,,,-25,70.00,EUR,1.50,,1748.50,O4,
2026-04-15,dividend,US00TEST0002,TACM,,,,,,,,9.00,V1,Dividend
2026-04-15,tax,US00TEST0002,TACM,,,,,,,,-1.35,V2,Withholding tax
2026-04-30,fee,,,,,,,,,,-2.50,F1,Custody fee
"""


def test_broker_transactions_positions_lots_and_reconcile(led):
    led.broker()
    f = led.write("tx.csv", BROKER_TX)
    out = led.run("import_broker_file.py", "--account", "Brokerage", "--file", f, "--type", "transactions")
    assert (out["rows_read"], out["rows_inserted"], out["rows_skipped_duplicate"]) == (9, 9, 0)
    assert out["inserted_by_kind"] == {"buy": 3, "deposit": 1, "dividend": 1, "fee": 1, "sell": 1, "split": 1,
                                       "tax": 1}
    assert out["amounts_computed"] == 2
    created = {i["isin"]: i for i in out["instruments_created"]}
    assert created["IE00TEST0001"]["asset_class"] == "etf" and created["IE00TEST0001"]["needs_review"] is False
    assert created["US00TEST0002"]["asset_class"] == "other" and created["US00TEST0002"]["needs_review"] is True
    assert created["US00TEST0002"]["currency"] == "USD" and len(created) == 2
    assert "BRK-12345" not in json.dumps(out)

    tx = {r["ext_id"]: r for r in led.q("SELECT * FROM transactions")}
    # O2: 10 x 120.00 + 1.00 fee = 1201.00 out
    assert (tx["O2"]["amount"], tx["O2"]["quantity"], tx["O2"]["fee"]) == ("-1201.00", "10", "1.00")
    # O3: 5 x 220.00 USD = 1100.00 USD / 1.10 = 1000.00 EUR + 2.00 fee = 1002.00 out
    assert (tx["O3"]["amount"], tx["O3"]["fx_rate"], tx["O3"]["price"]) == ("-1002.00", "1.10", "220.00")
    assert (tx["O4"]["amount"], tx["O4"]["quantity"], tx["O4"]["kind"]) == ("1748.50", "-25", "sell")
    assert (tx["S1"]["kind"], tx["S1"]["quantity"], tx["S1"]["amount"]) == ("split", "2", "0.00")
    assert tx["V1"]["instrument_id"] == tx["O3"]["instrument_id"] and tx["V1"]["quantity"] is None
    assert tx["F1"]["instrument_id"] is None and tx["D1"]["kind"] == "deposit"

    again = led.run("import_broker_file.py", "--account", "Brokerage", "--file", f, "--type", "transactions")
    assert again["already_imported"] is True
    # a second export overlapping the first (other bytes): only the new row is added
    g = led.write("tx2.csv", BROKER_TX.splitlines()[0] + "\n" + BROKER_TX.splitlines()[-1] + "\n"
                  + "2026-05-04,deposit,,,,,,,,,,100.00,D2,Deposit\n")
    over = led.run("import_broker_file.py", "--account", "Brokerage", "--file", g, "--type", "transactions")
    assert (over["rows_read"], over["rows_inserted"], over["rows_skipped_duplicate"]) == (2, 1, 1)
    assert over["instruments_created"] == [] and len(led.q("SELECT * FROM instruments")) == 2

    # --- positions from transactions (average cost) ---
    reb = led.run("rebuild_positions.py", "--account", "Brokerage", "--as-of", "2026-06-30")
    assert reb["complete"] and reb["problems"] == []
    assert reb["snapshot_dates"] == ["2026-01-05", "2026-02-05", "2026-02-10", "2026-03-02", "2026-04-01"]
    latest = {x["isin"]: x for x in reb["latest_snapshot"]["positions"]}
    # TWLD: cost 1001.00 + 1201.00 = 2202.00 for 20, split -> 40 units; sell 25 -> 15 left
    #       average cost 2202.00 / 40 = 55.05; 15 x 55.05 = 825.75
    assert (latest["IE00TEST0001"]["quantity"], latest["IE00TEST0001"]["cost_basis"]) == ("15", "825.75")
    assert (latest["US00TEST0002"]["quantity"], latest["US00TEST0002"]["cost_basis"]) == ("5", "1002.00")
    snap = led.q("SELECT as_of, quantity, cost_basis FROM positions p JOIN instruments n ON n.id = p.instrument_id "
                 "WHERE n.isin = 'IE00TEST0001' ORDER BY as_of")
    assert [(s["as_of"], s["quantity"], s["cost_basis"]) for s in snap] == [
        ("2026-01-05", "10", "1001.00"), ("2026-02-05", "20", "2202.00"), ("2026-02-10", "20", "2202.00"),
        ("2026-03-02", "40", "2202.00"), ("2026-04-01", "15", "825.75")]
    n_rows = led.q("SELECT COUNT(*) AS n FROM positions")[0]["n"]
    assert n_rows == 1 + 1 + 2 + 2 + 2                                # one row per held instrument per date
    reb2 = led.run("rebuild_positions.py", "--account", "Brokerage", "--as-of", "2026-06-30")
    assert reb2["previous_derived_rows_replaced"] == n_rows           # re-run replaces, never duplicates
    assert led.q("SELECT COUNT(*) AS n FROM positions")[0]["n"] == n_rows

    # --- tax lots (FIFO) ---
    tl = led.run("build_tax_lots.py", "--as-of", "2026-06-30")
    assert tl["complete"] and tl["lots_written"] == 3
    sale = tl["realised"][0]
    # lots after the split: 20 @ 50.05 (1001.00 / 20) and 20 @ 60.05 (1201.00 / 20)
    # sell 25: 20 x 50.05 = 1001.00 + 5 x 60.05 = 300.25 -> cost 1301.25; gain 1748.50 - 1301.25 = 447.25
    assert (sale["proceeds"], sale["cost"], sale["gain"], sale["quantity"]) == ("1748.50", "1301.25", "447.25", "25")
    assert [(m["acquired_date"], m["quantity"], m["cost"]) for m in sale["matched_lots"]] == [
        ("2026-01-05", "20", "1001.00"), ("2026-02-05", "5", "300.25")]
    assert tl["realised_totals"] == [{"year": "2026", "currency": "EUR", "sales": 1, "proceeds": "1748.50",
                                      "cost": "1301.25", "gain": "447.25", "sales_without_known_cost": 0}]
    open_lots = {(x["isin"], x["acquired_date"]): x for x in tl["open_lots"]}
    # remaining: 15 x 60.05 = 900.75 of TWLD, and 5 TACM at 1002.00 / 5 = 200.40
    assert open_lots[("IE00TEST0001", "2026-02-05")]["remaining_cost"] == "900.75"
    assert open_lots[("US00TEST0002", "2026-02-10")]["cost_per_unit"] == "200.40000000"
    assert len(open_lots) == 2
    stored = led.q("SELECT acquired_date, quantity, remaining_quantity, cost_per_unit FROM tax_lots ORDER BY id")
    assert [tuple(s) for s in stored] == [("2026-01-05", "20", "0", "50.05000000"),
                                          ("2026-02-05", "20", "15", "60.05000000"),
                                          ("2026-02-10", "5", "5", "200.40000000")]
    led.run("build_tax_lots.py", "--as-of", "2026-06-30")
    assert led.q("SELECT COUNT(*) AS n FROM tax_lots")[0]["n"] == 3   # rebuilt, not duplicated
    assert led.run("build_tax_lots.py", "--year", "2025")["realised"] == []

    # --- a portfolio export that agrees, then one that does not ---
    rec = led.run("reconcile.py")
    assert rec["accounts"][0]["positions"]["status"] == "no_imported_snapshot"   # only derived snapshots so far
    p = led.write("pos.csv", "isin,symbol,name,quantity,currency,cost_basis\n"
                             "IE00TEST0001,TWLD,Test World ETF,15,EUR,825.75\nUS00TEST0002,TACM,Test Acme,5,USD,1002.00\n")
    led.run("import_broker_file.py", "--account", "Brokerage", "--file", p, "--type", "positions", expect_ok=False)
    pos = led.run("import_broker_file.py", "--account", "Brokerage", "--file", p, "--type", "positions",
                  "--as-of", "2026-04-30")
    assert pos["positions_written"] == 2 and pos["instruments_created"] == []
    rec = led.run("reconcile.py")
    assert rec["all_ok"] and rec["accounts"][0]["positions"]["instruments_matched"] == 2
    assert rec["accounts"][0]["positions"]["snapshot_date"] == "2026-04-30"

    p2 = led.write("pos2.csv", "isin,quantity,currency,date\nIE00TEST0001,18,EUR,2026-05-31\n"
                               "XX00TEST0009,3,EUR,2026-05-31\n")
    pos2 = led.run("import_broker_file.py", "--account", "Brokerage", "--file", p2, "--type", "positions")
    assert pos2["as_of"] == "2026-05-31" and pos2["instruments_created"][0]["asset_class"] == "other"
    assert [d["isin"] for d in pos2["no_longer_held_since_previous"]] == ["US00TEST0002"]
    assert led.q("SELECT cost_basis FROM positions WHERE as_of = '2026-05-31'")[0]["cost_basis"] is None
    rec = led.run("reconcile.py")
    diffs = {d["isin"]: d for d in rec["accounts"][0]["positions"]["differences"]}
    assert rec["all_ok"] is False and rec["differences"] == 3
    # derived 15 vs snapshot 18; derived 5 vs gone; nothing derived vs 3 held
    assert (diffs["IE00TEST0001"]["derived_quantity"], diffs["IE00TEST0001"]["difference"]) == ("15", "3")
    assert diffs["US00TEST0002"]["difference"] == "-5" and diffs["XX00TEST0009"]["difference"] == "3"
    # rebuild leaves the imported snapshot dates alone
    reb3 = led.run("rebuild_positions.py", "--account", "Brokerage", "--as-of", "2026-06-30")
    assert reb3["dates_skipped_imported_snapshot"] == []              # no trade was booked on those dates
    assert led.q("SELECT COUNT(*) AS n FROM positions WHERE as_of IN ('2026-04-30','2026-05-31')")[0]["n"] == 4


def test_broker_incomplete_history_is_flagged_not_written(led):
    led.broker()
    f = led.write("tx.csv", "date,type,isin,quantity,price,amount\n2026-01-05,buy,IE00TEST0001,5,10.00,-50.00\n"
                            "2026-02-05,sell,IE00TEST0001,8,12.00,96.00\n")
    led.run("import_broker_file.py", "--account", "Brokerage", "--file", f, "--type", "transactions")
    assert led.q("SELECT quantity FROM transactions WHERE kind = 'sell'")[0]["quantity"] == "-8"
    reb = led.run("rebuild_positions.py", "--account", "Brokerage", "--as-of", "2026-06-30")
    assert reb["complete"] is False and reb["written"] is False
    assert reb["problems"][0]["problem"] == "sale_exceeds_holding" and reb["problems"][0]["missing_quantity"] == "3"
    assert led.q("SELECT COUNT(*) AS n FROM positions")[0]["n"] == 0
    tl = led.run("build_tax_lots.py", "--as-of", "2026-06-30")
    assert tl["complete"] is False and tl["realised"][0]["gain"] is None
    assert tl["realised"][0]["uncovered_quantity"] == "3"
    assert tl["problems"][0]["problem"] == "sale_exceeds_known_lots"
    assert tl["realised_totals"][0]["sales_without_known_cost"] == 1 and tl["realised_totals"][0]["gain"] == "0"
    forced = led.run("rebuild_positions.py", "--account", "Brokerage", "--as-of", "2026-06-30", "--force")
    assert forced["written"] and forced["latest_snapshot"]["positions"][0]["quantity"] == "-3"


def test_broker_bad_rows_and_wrong_sign(led):
    led.broker()
    f = led.write("bad.csv", "date,type,isin,quantity,price,currency,amount\n"
                             "2026-01-05,buy,IE00TEST0001,5,10.00,EUR,50.00\n"      # positive amount on a buy
                             "2026-01-06,swap,IE00TEST0001,5,10.00,EUR,\n"          # unknown type
                             "2026-01-07,buy,US00TEST0002,5,10.00,USD,\n"           # foreign, no fx, no amount
                             "2026-01-08,buy,,5,10.00,EUR,\n"                       # no instrument
                             "2026-01-09,dividend,IE00TEST0001,,,,\n")              # no amount
    out = led.run("import_broker_file.py", "--account", "Brokerage", "--file", f, "--type", "transactions",
                  expect_ok=False)
    assert "5 row(s)" in out["error"] and len(out["errors"]) == 5
    assert led.q("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 0
    assert led.q("SELECT COUNT(*) AS n FROM instruments")[0]["n"] == 0
    dry = led.write("ok.csv", "date,type,isin,quantity,price,currency\n2026-01-05,buy,IE00TEST0001,5,10.00,EUR\n")
    out = led.run("import_broker_file.py", "--account", "Brokerage", "--file", dry, "--type", "transactions",
                  "--dry-run")
    assert out["rows_inserted"] == 1 and led.q("SELECT COUNT(*) AS n FROM instruments")[0]["n"] == 0


def test_broker_degiro_style_profile_with_unnamed_columns(led):
    """The unverified DEGIRO profile reads the layout it was written for (synthetic sample, not a real export)."""
    led.broker()
    f = led.write("Transactions.csv", (
        "Datum,Tijd,Product,ISIN,Beurs,Uitvoeringsplaats,Aantal,Koers,,Lokale waarde,,Waarde,,Wisselkoers,"
        "Transactiekosten en/of kosten van derden,,Totaal,,Order ID\n"
        '05-01-2026,09:04,TEST WORLD ETF,IE00TEST0001,EAM,XAMS,10,"100,0000",EUR,"-1000,00",EUR,"-1000,00",EUR,,'
        '"-1,00",EUR,"-1001,00",EUR,aaaa-1111\n'
        '10-02-2026,15:31,TEST ACME,US00TEST0002,NDQ,XNAS,5,"220,0000",USD,"-1100,00",USD,"-1000,00",EUR,"1,1000",'
        '"-2,00",EUR,"-1002,00",EUR,bbbb-2222\n'
        '01-04-2026,10:00,TEST WORLD ETF,IE00TEST0001,EAM,XAMS,-4,"105,0000",EUR,"420,00",EUR,"420,00",EUR,,'
        '"-1,00",EUR,"419,00",EUR,cccc-3333\n'))
    out = led.run("import_broker_file.py", "--account", "Brokerage", "--file", f, "--type", "transactions",
                  "--profile", "degiro_nl")
    assert out["profile"] == "degiro_nl_transactions" and any("unverified" in w for w in out["warnings"])
    assert out["inserted_by_kind"] == {"buy": 2, "sell": 1}
    rows = led.q("SELECT t.*, n.currency AS icur FROM transactions t JOIN instruments n ON n.id = t.instrument_id "
                 "ORDER BY booked_date")
    assert [(r["booked_date"], r["kind"], r["amount"], r["quantity"], r["price"], r["fee"], r["fx_rate"], r["icur"])
            for r in rows] == [
        ("2026-01-05", "buy", "-1001.00", "10", "100.0000", "1.00", None, "EUR"),
        ("2026-02-10", "buy", "-1002.00", "5", "220.0000", "2.00", "1.1000", "USD"),
        ("2026-04-01", "sell", "419.00", "-4", "105.0000", "1.00", None, "EUR")]


# ---------- the shared demo ledger ----------

@pytest.fixture
def demo(tmp_path, led):
    sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
    import seed_demo
    seed_demo.build(str(led.db))
    return led


def test_demo_ledger_reconciles_to_the_cent(demo):
    rec = demo.run("reconcile.py", "--details")
    assert rec["all_ok"] and rec["accounts_checked"] == 5 and rec["differences"] == 0
    by = {a["account"]["name"]: a for a in rec["accounts"]}
    # ten month-end balances: 9 month-to-month checks, plus a check of the first balance against the
    # opening_balance transaction where there is one (the credit card has none, so its first is a given)
    assert {k: len(a["cash"]["segments"]) for k, a in by.items()} == {
        "Checking": 10, "Savings": 10, "Brokerage": 10, "Spot": 10, "Credit Card": 9}
    assert any("not checked" in n for n in by["Credit Card"]["cash"]["notes"])
    assert by["Brokerage"]["positions"]["status"] == "ok" and by["Brokerage"]["positions"]["instruments_matched"] == 3
    assert by["Spot"]["positions"]["status"] == "ok" and "positions" not in by["Checking"]
    # January on the checking account: -1100.00 - 13.99 - 29.00 - 182.40 + 3200.00 - 300.00 - 500.00 = 1074.61
    jan = by["Checking"]["cash"]["segments"][1]
    assert (jan["from"], jan["to"], jan["transactions_sum"], jan["expected_balance"]) == (
        "2025-12-31", "2026-01-31", "1074.61", "6074.61")
    # the credit card owes January's dinner: 64.00
    card = by["Credit Card"]["cash"]["segments"][0]
    assert (card["to"], card["transactions_sum"], card["stored_balance"]) == ("2026-01-31", "-64.00", "64.00")
    assert "NL00DEMO0000000001" not in json.dumps(rec)

    # break one balance by 0.01 and one position by 1 unit: both are found, with the exact difference
    c = sqlite3.connect(demo.db)
    c.execute("UPDATE balances SET amount = '6074.62' WHERE account_id = 1 AND as_of = '2026-01-31'")
    c.execute("UPDATE positions SET quantity = '61' WHERE account_id = 3 AND as_of = '2026-09-30' AND instrument_id = 3")
    c.commit()
    c.close()
    rec = demo.run("reconcile.py")
    by = {a["account"]["name"]: a for a in rec["accounts"]}
    assert rec["all_ok"] is False and rec["differences"] == 3
    # the wrong January balance breaks two neighbouring checks: +0.01 into it and -0.01 out of it
    assert [d["difference"] for d in by["Checking"]["cash"]["differences"]] == ["0.01", "-0.01"]
    diff = by["Brokerage"]["positions"]["differences"][0]
    # NLCO: 100 bought, 40 sold -> 60 derived; the snapshot now says 61
    assert (diff["symbol"], diff["derived_quantity"], diff["snapshot_quantity"], diff["difference"]) == (
        "NLCO", "60", "61", "1")
    assert by["Savings"]["ok"] and by["Checking"]["ok"] is False


def test_demo_ledger_tax_lots(demo):
    tl = demo.run("build_tax_lots.py", "--as-of", "2026-09-30")
    assert tl["complete"] and tl["problems"] == []
    # one sale: 40 NLCO on 2026-08-31 for 2158.00 net; FIFO cost 40 x 50.00 = 2000.00; gain 158.00
    assert len(tl["realised"]) == 1
    s = tl["realised"][0]
    assert (s["symbol"], s["date"], s["proceeds"], s["cost"], s["gain"]) == (
        "NLCO", "2026-08-31", "2158.00", "2000.00", "158.00")
    assert s["matched_lots"][0]["days_held"] == 243          # 2025-12-31 -> 2026-08-31: 31+28+31+30+31+30+31+31
    lots_by = {}
    for x in tl["open_lots"]:
        lots_by.setdefault(x["symbol"], []).append(x)
    # WLD: the opening lot of 100 plus nine monthly lots of 4; NLCO: 60 left of 100; ACME 10; BTC 0.1
    assert len(lots_by["WLD"]) == 10 and sum(D(x["remaining_quantity"]) for x in lots_by["WLD"]) == D("136")
    assert lots_by["NLCO"][0]["remaining_quantity"] == "60" and lots_by["NLCO"][0]["remaining_cost"] == "3000.00"
    # ACME: 1928.61 for 10 -> 192.861 per unit; January WLD lot: (4 x 102.00 + 1.00) / 4 = 102.25
    assert lots_by["ACME"][0]["cost_per_unit"] == "192.86100000"
    assert lots_by["WLD"][1]["cost_per_unit"] == "102.25000000"
    assert lots_by["BTC"][0]["remaining_cost"] == "6000.00"
    assert tl["lots_written"] == 13
    # the derived average-cost basis equals the seed's own snapshot: nothing to write on imported dates
    reb = demo.run("rebuild_positions.py", "--account", "Brokerage", "--as-of", "2026-09-30")
    latest = {x["symbol"]: x for x in reb["latest_snapshot"]["positions"]}
    seed = {r["symbol"]: r for r in demo.q(
        "SELECT n.symbol, p.quantity, p.cost_basis FROM positions p JOIN instruments n ON n.id = p.instrument_id "
        "WHERE p.account_id = 3 AND p.as_of = '2026-09-30'")}
    assert {k: (v["quantity"], v["cost_basis"]) for k, v in latest.items()} == {
        k: (v["quantity"], v["cost_basis"]) for k, v in seed.items()}
    # the seed's own snapshot of 2026-09-30 is the starting point and no trade follows it: nothing to derive
    assert reb["snapshots_written"] == 0 and reb["started_from_imported_snapshot"] == "2026-09-30"
    assert demo.q("SELECT COUNT(*) AS n FROM import_log l JOIN positions p ON p.source_id = l.id "
                  "WHERE l.tool = 'rebuild_positions.py'")[0]["n"] == 0


def test_empty_ledger(led):
    rec = led.run("reconcile.py")
    assert rec["accounts"] == [] and rec["all_ok"] is True
    tl = led.run("build_tax_lots.py")
    assert tl["lots_written"] == 0 and tl["realised"] == [] and tl["open_lots"] == [] and tl["complete"]
    led.broker()
    reb = led.run("rebuild_positions.py", "--account", "Brokerage")
    assert reb["trades_read"] == 0 and reb["snapshots_written"] == 0 and reb["latest_snapshot"] is None
    rec = led.run("reconcile.py")
    assert rec["accounts_without_balance"] == [1] and rec["accounts"][0]["cash"]["status"] == "no_balances"
    missing = subprocess.run([PY, str(ROOT / "tools" / "reconcile.py"), "--db", str(led.dir / "nope.db")],
                             capture_output=True, text=True,
                             env={**os.environ, "PLUTUS_RUN_LOG": str(led.dir / "run_log.jsonl")})
    assert missing.returncode != 0 and json.loads(missing.stdout)["ok"] is False
    assert not (led.dir / "nope.db").exists()
