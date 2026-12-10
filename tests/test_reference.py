"""Tests for reference data, manual assets, snapshots, data quality and backup.

Every tool is run as a subprocess against a ledger in pytest's tmp_path, exactly as the agent runs it.
Expected numbers are worked out by hand in the comments (never copied from tool output).
Nothing here touches data/, memory/ or the network; the run log goes to a temp file.

Demo ledger (tests/fixtures/seed_demo.py) on 2026-09-30, derived by hand from the seed script:
  Checking   5000 + 9 x (3200 - 1100 - 13.99 - 29 - 300 - 500 = 1257.01) = 16313.09
             - groceries 1646.00 - card payments (dining Jan..Aug) 560.45            = 14106.64
  Savings    20000 + 9 x 300                                                         = 22700.00
  Brokerage  cash: 15000 - 10000 - 5000 + 9 x 500 - WLD buys (4 x 957 + 9 = 3837)
             - ACME 1928.61 + dividend 45 - tax 6.75 + sale 2158                     =   930.64
  Spot       cash 6000 - 6000                                                        =     0.00
  WLD   136 x 112.00                                                                 = 15232.00
  ACME  10 x 280.00 USD / 1.12                                                       =  2500.00
  NLCO  60 x 55.00                                                                   =  3300.00
  BTC   0.1 x 74000                                                                  =  7400.00
  Home  (valued 2026-06-30)                                                          = 420000.00
  Assets                                                                             = 486169.28
  Credit card owed: dining 621.75 - payments 560.45 = 61.30; mortgage 257500.00
  Liabilities                                                                        = 257561.30
  Net worth                                                                          = 228607.98
"""
from __future__ import annotations

import gzip
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.lib import db, valuation  # noqa: E402

AS_OF = "2026-09-30"


# ---------- helpers ----------

@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.setenv("EODHD_API_KEY", "")       # never pick up a real key
    monkeypatch.delenv("BACKUP_PASSPHRASE", raising=False)
    monkeypatch.delenv("PLUTUS_DB", raising=False)


def run(tool: str, *args, db_path=None, ok: bool = True, env: dict | None = None) -> dict:
    cmd = [sys.executable, str(ROOT / "tools" / tool), *map(str, args)]
    if db_path is not None:
        cmd += ["--db", str(db_path)]
    r = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, **(env or {})}, cwd=ROOT)
    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"{tool} did not print one JSON object.\nstdout: {r.stdout}\nstderr: {r.stderr}")
    if ok:
        assert r.returncode == 0 and out["ok"] is True, out
    else:
        assert r.returncode != 0 and out["ok"] is False, out
    return out


def _seed_module():
    spec = importlib.util.spec_from_file_location("seed_demo", ROOT / "tests" / "fixtures" / "seed_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def demo(tmp_path) -> Path:
    path = tmp_path / "demo.db"
    _seed_module().build(str(path))
    return path


@pytest.fixture
def empty(tmp_path) -> Path:
    path = tmp_path / "empty.db"
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    conn.close()
    return path


def sql(path: Path, query: str, params=()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def add_unpriced_position(path: Path) -> None:
    """5 units of NOPX (no price, no cost basis) in the brokerage account on 2026-09-30."""
    sql(path, "INSERT INTO instruments(id, symbol, name, asset_class, currency) "
              "VALUES (10, 'NOPX', 'No Price Corp', 'equity', 'EUR')")
    sql(path, "INSERT INTO positions(account_id, instrument_id, as_of, quantity) VALUES (3, 10, ?, '5')", (AS_OF,))


# ---------- instrument.py ----------

def test_instrument_add_is_idempotent_and_reports_differences(empty):
    args = ["add", "--symbol", "vwce", "--isin", "IE00BK5BQT80", "--name", "World ETF", "--asset-class", "etf",
            "--currency", "eur", "--price-symbol", "VWCE.XETRA"]
    first = run("instrument.py", *args, db_path=empty)
    assert first["created"] is True
    inst = first["instrument"]
    # symbol and currency are upper-cased; defaults are 1 and 1
    assert (inst["symbol"], inst["currency"], inst["quote_factor"], inst["multiplier"]) == ("VWCE", "EUR", "1", "1")
    assert first["warnings"] == []  # IE00BK5BQT80 is a real, valid ISIN (check digit 0)

    again = run("instrument.py", *args, db_path=empty)
    assert again["created"] is False and again["differences"] == {}
    assert sql(empty, "SELECT COUNT(*) AS n FROM instruments")[0]["n"] == 1

    args[args.index("World ETF")] = "Renamed ETF"
    diff = run("instrument.py", *args, db_path=empty)
    assert diff["created"] is False
    assert diff["differences"] == {"name": {"stored": "World ETF", "given": "Renamed ETF"}}
    assert sql(empty, "SELECT name FROM instruments")[0]["name"] == "World ETF"  # add never overwrites


def test_instrument_same_isin_in_two_currencies_and_ambiguity(empty):
    base = ["add", "--isin", "IE00BK5BQT80", "--name", "World ETF", "--asset-class", "etf"]
    run("instrument.py", *base, "--symbol", "VWCE", "--currency", "EUR", db_path=empty)
    run("instrument.py", *base, "--symbol", "VWRA", "--currency", "USD", db_path=empty)
    assert sql(empty, "SELECT COUNT(*) AS n FROM instruments")[0]["n"] == 2
    # the ISIN alone now names two listings: update must refuse to pick one
    amb = run("instrument.py", "update", "--instrument", "IE00BK5BQT80", "--sector", "Global", db_path=empty, ok=False)
    assert len(amb["candidates"]) == 2
    upd = run("instrument.py", "update", "--instrument", "IE00BK5BQT80", "--currency", "USD",
              "--sector", "Global", "--quote-factor", "0.01", db_path=empty)
    assert upd["changed"] == {"sector": {"from": None, "to": "Global"}, "quote_factor": {"from": "1", "to": "0.01"}}
    # clearing an optional field with ""
    cleared = run("instrument.py", "update", "--instrument", "VWRA", "--sector", "", db_path=empty)
    assert cleared["instrument"]["sector"] is None
    # renaming VWRA to VWCE in EUR would collide with the other listing
    run("instrument.py", "update", "--instrument", "VWRA", "--set-symbol", "VWCE", "--set-currency", "EUR",
        db_path=empty, ok=False)


def test_instrument_validation(empty):
    common = ["--name", "X", "--asset-class", "equity", "--currency", "EUR"]
    run("instrument.py", "add", *common, db_path=empty, ok=False)                         # no symbol, no ISIN
    run("instrument.py", "add", *common, "--isin", "NOTANISIN", db_path=empty, ok=False)  # wrong shape
    run("instrument.py", "add", *common, "--symbol", "X", "--multiplier", "0", db_path=empty, ok=False)
    # right shape, wrong check digit (the valid one is ...T80): stored, but flagged
    warn = run("instrument.py", "add", *common, "--isin", "IE00BK5BQT81", db_path=empty)
    assert warn["created"] is True and "check digit" in warn["warnings"][0]
    assert sql(empty, "SELECT COUNT(*) AS n FROM instruments")[0]["n"] == 1


def test_instrument_list_and_find(demo, empty):
    assert run("instrument.py", "list", db_path=empty)["count"] == 0
    held = run("instrument.py", "list", "--held", "--as-of", AS_OF, db_path=demo)
    assert sorted(i["symbol"] for i in held["instruments"]) == ["ACME", "BTC", "NLCO", "WLD"]
    wld = next(i for i in held["instruments"] if i["symbol"] == "WLD")
    assert (wld["last_price"], wld["last_price_date"]) == ("112.00", AS_OF)
    # before the first ACME purchase (2026-01-31) only three instruments are held
    early = run("instrument.py", "list", "--held", "--as-of", "2026-01-15", db_path=demo)
    assert sorted(i["symbol"] for i in early["instruments"]) == ["BTC", "NLCO", "WLD"]
    assert run("instrument.py", "list", "--asset-class", "etf", db_path=demo)["count"] == 1
    found = run("instrument.py", "find", "company", db_path=demo)   # partial match on the name
    assert [(m["symbol"], m["match"]) for m in found["matches"]] == [("NLCO", "partial")]
    exact = run("instrument.py", "find", "us0000demo01", db_path=demo)  # ISIN, any case
    assert [(m["symbol"], m["match"]) for m in exact["matches"]] == [("ACME", "exact")]
    assert run("instrument.py", "find", "zzz", db_path=demo)["count"] == 0


# ---------- fetch_fx.py ----------

ECB_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
<gesmes:subject>Reference rates</gesmes:subject>
<gesmes:Sender><gesmes:name>European Central Bank</gesmes:name></gesmes:Sender>
<Cube>
<Cube time="2026-09-30"><Cube currency="USD" rate="1.1000"/><Cube currency="GBP" rate="0.85000"/><Cube currency="JPY" rate="160.50"/></Cube>
<Cube time="2026-09-29"><Cube currency="USD" rate="1.0950"/><Cube currency="GBP" rate="0.84900"/><Cube currency="JPY" rate="161.00"/></Cube>
</Cube>
</gesmes:Envelope>
"""


def test_fetch_fx_from_file_then_rerun(empty, tmp_path):
    f = tmp_path / "ecb.xml"
    f.write_text(ECB_SAMPLE)
    out = run("fetch_fx.py", "--from-file", f, db_path=empty)
    # 2 days x 3 currencies = 6 rows
    assert (out["inserted"], out["updated"], out["unchanged"]) == (6, 0, 0)
    assert (out["first_date"], out["latest_date"], out["days"]) == ("2026-09-29", "2026-09-30", 2)
    assert out["currencies"] == ["GBP", "JPY", "USD"]
    assert out["latest_rates"] == {"GBP": "0.85000", "JPY": "160.50", "USD": "1.1000"}
    rows = sql(empty, "SELECT * FROM fx_rates WHERE quote = 'USD' ORDER BY date")
    assert [(r["date"], r["rate"]) for r in rows] == [("2026-09-29", "1.0950"), ("2026-09-30", "1.1000")]
    assert all(r["source_id"] == out["source_id"] for r in rows)
    log = sql(empty, "SELECT * FROM import_log WHERE id = ?", (out["source_id"],))[0]
    assert (log["kind"], log["tool"], log["row_count"], log["status"]) == ("file", "fetch_fx.py", 6, "ok")
    assert log["file_hash"] == db.file_sha256(f)

    # the stored rate is what valuation uses: 110 USD at 1.10 USD per EUR = 100 EUR
    conn = db.connect(str(empty))
    assert valuation.convert(conn, Decimal("110"), "USD", "EUR", "2026-09-30")[0] == Decimal("100")
    # a Saturday falls back to the latest earlier rate
    assert valuation.fx_rate(conn, "USD", "2026-10-03") == (Decimal("1.1000"), "2026-09-30")
    conn.close()

    again = run("fetch_fx.py", "--from-file", f, db_path=empty)
    assert (again["inserted"], again["updated"], again["unchanged"], again["source_id"]) == (0, 0, 6, None)
    assert sql(empty, "SELECT COUNT(*) AS n FROM fx_rates")[0]["n"] == 6
    assert sql(empty, "SELECT COUNT(*) AS n FROM import_log")[0]["n"] == 1  # nothing written, nothing logged


def test_fetch_fx_list_is_read_only_and_names_each_convertible_currency(empty, tmp_path):
    # empty ledger: only the reference currency (EUR, also the base) and no rate dates
    out = run("fetch_fx.py", "--list", db_path=empty)
    assert out["base_currency"] == "EUR"
    assert [(c["code"], c["latest_rate_date"]) for c in out["currencies"]] == [("EUR", None)]
    f = tmp_path / "ecb.xml"
    f.write_text(ECB_SAMPLE)
    run("fetch_fx.py", "--from-file", f, db_path=empty)
    logged = sql(empty, "SELECT COUNT(*) AS n FROM import_log")[0]["n"]
    out = run("fetch_fx.py", "--list", db_path=empty)
    # the sample holds GBP, JPY and USD on 2026-09-29 and 2026-09-30: latest is 2026-09-30 for each
    assert [(c["code"], c["latest_rate_date"]) for c in out["currencies"]] == [
        ("EUR", None), ("GBP", "2026-09-30"), ("JPY", "2026-09-30"), ("USD", "2026-09-30")]
    assert sql(empty, "SELECT COUNT(*) AS n FROM import_log")[0]["n"] == logged  # listing writes nothing


def test_fetch_fx_filters_revision_and_dry_run(empty, tmp_path):
    f = tmp_path / "ecb.xml"
    f.write_text(ECB_SAMPLE)
    dry = run("fetch_fx.py", "--from-file", f, "--dry-run", db_path=empty)
    assert dry["inserted"] == 6 and sql(empty, "SELECT COUNT(*) AS n FROM fx_rates")[0]["n"] == 0
    # only USD, only from the 30th: 1 row; CHF is asked for but not in the file
    out = run("fetch_fx.py", "--from-file", f, "--currencies", "usd,CHF,EUR", "--since", "2026-09-30", db_path=empty)
    assert out["inserted"] == 1 and out["currencies"] == ["USD"] and out["currencies_not_in_file"] == ["CHF"]
    # a revised file: USD on the 30th changes, the other five rows are new or the same
    g = tmp_path / "ecb_revised.xml"
    g.write_text(ECB_SAMPLE.replace('rate="1.1000"', 'rate="1.1010"'))
    rev = run("fetch_fx.py", "--from-file", g, db_path=empty)
    assert (rev["inserted"], rev["updated"], rev["unchanged"]) == (5, 1, 0)
    assert rev["changed_rates"] == [{"date": "2026-09-30", "currency": "USD", "old": "1.1000", "new": "1.1010"}]
    assert sql(empty, "SELECT rate FROM fx_rates WHERE date='2026-09-30' AND quote='USD'")[0]["rate"] == "1.1010"


def test_fetch_fx_reports_ledger_currency_without_rate(demo, tmp_path):
    sql(demo, "INSERT INTO manual_assets(name, kind, currency, created_at) VALUES ('Chalet', 'property', 'CHF', 'x')")
    f = tmp_path / "ecb.xml"
    f.write_text(ECB_SAMPLE)
    out = run("fetch_fx.py", "--from-file", f, "--since", "2026-09-29", db_path=demo)
    # demo currencies are EUR, USD (has rates) and now CHF (not in the sample file)
    assert out["ledger_currencies_without_rate"] == ["CHF"]
    # the seed already holds USD 1.1200 on 2026-09-30; the file says 1.1000 -> 1 update, 5 inserts
    assert (out["inserted"], out["updated"]) == (5, 1)


def test_fetch_fx_rejects_bad_files(empty, tmp_path):
    bad = tmp_path / "bad.xml"
    bad.write_text("this is not xml")
    assert "not valid XML" in run("fetch_fx.py", "--from-file", bad, db_path=empty, ok=False)["error"]
    other = tmp_path / "other.xml"
    other.write_text("<root><item>1</item></root>")
    assert "not an ECB" in run("fetch_fx.py", "--from-file", other, db_path=empty, ok=False)["error"]
    bomb = tmp_path / "bomb.xml"
    bomb.write_text('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
    assert "DOCTYPE" in run("fetch_fx.py", "--from-file", bomb, db_path=empty, ok=False)["error"]
    run("fetch_fx.py", "--from-file", tmp_path / "missing.xml", db_path=empty, ok=False)
    # one bad rate does not sink the file: it is listed, the other 5 rows load
    part = tmp_path / "part.xml"
    part.write_text(ECB_SAMPLE.replace('rate="160.50"', 'rate="N/A"'))
    out = run("fetch_fx.py", "--from-file", part, db_path=empty)
    assert out["inserted"] == 5 and len(out["rejected"]) == 1 and "JPY" in out["rejected"][0]
    assert sql(empty, "SELECT COUNT(*) AS n FROM fx_rates")[0]["n"] == 5


# ---------- fetch_prices.py ----------

def test_fetch_prices_csv(demo, tmp_path):
    # OLD is known but not held; ZZZZ is unknown
    sql(demo, "INSERT INTO instruments(id, symbol, name, asset_class, currency) VALUES (11, 'OLD', 'Old Co', 'equity', 'EUR')")
    f = tmp_path / "prices.csv"
    f.write_text(
        "symbol,isin,date,close,currency\n"
        "WLD,,2026-10-01,113.50,EUR\n"            # ok
        ",US0000DEMO01,2026-10-01,281.25,USD\n"   # ok, matched by ISIN (ACME)
        "NLCO,,2026-10-01,55.10,USD\n"            # rejected: NLCO is quoted in EUR
        "BTC,,2026-10-01,\"74,100.00\",EUR\n"     # rejected: thousands separator, not guessed
        "BTC,,01-10-2026,74100.00,EUR\n"          # rejected: date is not ISO
        "BTC,,2026-10-01,0,EUR\n"                 # rejected: zero is not a price
        "OLD,,2026-10-01,9.99,EUR\n"              # skipped: not held
        "ZZZZ,,2026-10-01,1.00,EUR\n"             # unknown instrument
        "\n")
    out = run("fetch_prices.py", "csv", "--from-file", f, "--as-of", "2026-10-01", db_path=demo)
    assert (out["inserted"], out["updated"], out["unchanged"]) == (2, 0, 0)
    assert out["rejected_count"] == 4
    assert [r["line"] for r in out["rejected"]] == [4, 5, 6, 7]
    assert out["skipped_not_held"] == {"OLD": 1} and out["unknown_instruments"] == {"ZZZZ": 1}
    rows = sql(demo, "SELECT instrument_id, close, currency, source_id FROM prices WHERE date = '2026-10-01' ORDER BY instrument_id")
    assert [(r["instrument_id"], r["close"], r["currency"]) for r in rows] == [(1, "113.50", "EUR"), (2, "281.25", "USD")]
    assert {r["source_id"] for r in rows} == {out["source_id"]}

    again = run("fetch_prices.py", "csv", "--from-file", f, "--as-of", "2026-10-01", db_path=demo)
    assert (again["inserted"], again["updated"], again["unchanged"], again["source_id"]) == (0, 0, 2, None)
    # --all also loads the instrument that is not held
    everything = run("fetch_prices.py", "csv", "--from-file", f, "--as-of", "2026-10-01", "--all", db_path=demo)
    assert (everything["inserted"], everything["unchanged"]) == (1, 2)
    assert sql(demo, "SELECT COUNT(*) AS n FROM prices WHERE date = '2026-10-01'")[0]["n"] == 3
    # 136 WLD x 113.50 = 15436.00 in the valuation of 2026-10-01
    conn = db.connect(str(demo))
    wld = next(ln for ln in valuation.holdings(conn, "2026-10-01") if ln.get("symbol") == "WLD")
    conn.close()
    assert wld["value_base"] == Decimal("15436.00")


def test_fetch_prices_csv_formats_and_revision(demo, tmp_path):
    f = tmp_path / "koersen.csv"
    f.write_text("Ticker;Datum;Koers\nWLD;02-10-2026;1.113,75\nWLD;03-10-2026;114,00\n")
    out = run("fetch_prices.py", "csv", "--from-file", f, "--as-of", "2026-10-03", "--decimal-comma",
              "--date-format", "%d-%m-%Y", db_path=demo)
    assert out["inserted"] == 2 and out["rows_without_currency"] == 2
    rows = sql(demo, "SELECT date, close FROM prices WHERE instrument_id = 1 AND date > '2026-09-30' ORDER BY date")
    assert [(r["date"], r["close"]) for r in rows] == [("2026-10-02", "1113.75"), ("2026-10-03", "114.00")]
    # correcting the typo: the changed price is updated and listed with the old value
    f.write_text("Ticker;Datum;Koers\nWLD;02-10-2026;113,75\n")
    fix = run("fetch_prices.py", "csv", "--from-file", f, "--as-of", "2026-10-03", "--decimal-comma",
              "--date-format", "%d-%m-%Y", db_path=demo)
    assert (fix["inserted"], fix["updated"]) == (0, 1)
    assert fix["changed_prices"] == [{"instrument": "WLD", "date": "2026-10-02", "old": "1113.75", "new": "113.75"}]
    # a file without the needed columns stops with a clear error
    g = tmp_path / "nocols.csv"
    g.write_text("a,b\n1,2\n")
    assert "header" in run("fetch_prices.py", "csv", "--from-file", g, db_path=demo, ok=False)["error"]


def test_fetch_prices_pence_and_ambiguous_listing(empty, tmp_path):
    run("instrument.py", "add", "--symbol", "LSEX", "--name", "London Co", "--asset-class", "equity",
        "--currency", "GBP", "--quote-factor", "0.01", db_path=empty)
    run("instrument.py", "add", "--symbol", "DUAL", "--name", "Dual", "--asset-class", "equity", "--currency", "EUR", db_path=empty)
    run("instrument.py", "add", "--symbol", "DUAL", "--name", "Dual", "--asset-class", "equity", "--currency", "USD", db_path=empty)
    f = tmp_path / "p.csv"
    f.write_text("symbol,date,close,currency\n"
                 "LSEX,2026-09-30,1250,GBX\n"     # ok: pence for a pence-quoted listing
                 "LSEX,2026-09-29,12.40,GBP\n"    # rejected: pounds where pence are expected
                 "DUAL,2026-09-30,20.00,USD\n"    # ok: currency picks the USD listing
                 "DUAL,2026-09-30,18.00,\n")      # rejected: two listings and no currency
    out = run("fetch_prices.py", "csv", "--from-file", f, "--all", "--as-of", AS_OF, db_path=empty)
    assert out["inserted"] == 2 and [r["line"] for r in out["rejected"]] == [3, 5]
    rows = sql(empty, "SELECT n.symbol, n.currency, p.close FROM prices p JOIN instruments n ON n.id = p.instrument_id ORDER BY n.id")
    assert [(r["symbol"], r["currency"], r["close"]) for r in rows] == [("LSEX", "GBP", "1250"), ("DUAL", "USD", "20.00")]


def test_fetch_prices_set_and_held_without_price(demo):
    add_unpriced_position(demo)
    # nothing to load, but the report names the held instrument that has no price
    before = run("fetch_prices.py", "set", "--instrument", "WLD", "--date", AS_OF, "--close", "112.00",
                 "--note", "same as stored", db_path=demo)
    assert (before["inserted"], before["unchanged"]) == (0, 1)
    run("fetch_prices.py", "set", "--instrument", "NOPX", "--date", AS_OF, "--close", "0", "--note", "x", db_path=demo, ok=False)
    run("fetch_prices.py", "set", "--instrument", "NOPX", "--date", AS_OF, "--close", "-1", "--note", "x", db_path=demo, ok=False)
    run("fetch_prices.py", "set", "--instrument", "NOPX", "--date", "30-09-2026", "--close", "1", "--note", "x", db_path=demo, ok=False)
    run("fetch_prices.py", "set", "--instrument", "NOPE", "--date", AS_OF, "--close", "1", "--note", "x", db_path=demo, ok=False)
    assert sql(demo, "SELECT COUNT(*) AS n FROM prices WHERE instrument_id = 10")[0]["n"] == 0
    out = run("fetch_prices.py", "set", "--instrument", "NOPX", "--date", AS_OF, "--close", "12.50",
              "--note", "broker app screenshot", db_path=demo)
    assert out["inserted"] == 1
    row = sql(demo, "SELECT p.close, l.kind, l.note FROM prices p JOIN import_log l ON l.id = p.source_id WHERE instrument_id = 10")[0]
    assert (row["close"], row["kind"], row["note"]) == ("12.50", "manual", "broker app screenshot")
    zero = run("fetch_prices.py", "set", "--instrument", "NOPX", "--date", AS_OF, "--close", "0", "--note", "bankrupt",
               "--allow-zero", db_path=demo)
    assert zero["updated"] == 1


def test_fetch_prices_reports_held_without_price(demo, tmp_path):
    add_unpriced_position(demo)
    f = tmp_path / "p.csv"
    f.write_text("symbol,date,close\nWLD,2026-09-30,112.00\n")
    out = run("fetch_prices.py", "csv", "--from-file", f, "--as-of", AS_OF, db_path=demo)
    assert out["unchanged"] == 1
    assert out["held_without_price"] == [{"instrument": "NOPX", "instrument_id": 10, "isin": None}]


def test_fetch_prices_eodhd_needs_key(demo):
    out = run("fetch_prices.py", "eodhd", "--as-of", AS_OF, db_path=demo, ok=False)
    assert "EODHD_API_KEY" in out["error"]


def test_eodhd_provider_with_fake_transport(demo, monkeypatch):
    """The EODHD code path with a stand-in for the HTTP call (the real API needs a paid key)."""
    from tools import fetch_prices as fp
    monkeypatch.setenv("EODHD_API_KEY", "FAKE-TEST-TOKEN")
    sql(demo, "UPDATE instruments SET price_symbol = 'WLD.AS' WHERE symbol = 'WLD'")
    sql(demo, "UPDATE instruments SET price_symbol = 'ACME.US' WHERE symbol = 'ACME'")
    calls = []

    def fake_get(symbol, params):
        calls.append((symbol, params))
        if symbol == "ACME.US":
            return 404, "Ticker Not Found"
        return 200, json.dumps([
            {"date": "2026-10-01", "open": 112.1, "high": 114, "low": 112, "close": 113.5, "adjusted_close": 110.2, "volume": 1000},
            {"date": "2026-10-02", "open": 113.5, "high": 114, "low": 113, "close": 113.75, "adjusted_close": 110.4, "volume": 900},
            {"date": "2026-10-03", "open": 0, "high": 0, "low": 0, "close": 0, "adjusted_close": 0, "volume": 0},
        ])

    class Args:
        date_from = None
        date_to = None

    conn = db.connect(str(demo))
    held = [r for r in conn.execute("SELECT * FROM instruments ORDER BY id")]
    quotes, info = fp.fetch_eodhd_quotes(conn, Args(), held, "2026-10-05", http_get=fake_get)
    conn.close()
    # WLD: the unadjusted close is used and the zero bar is dropped -> 2 quotes, exact decimals
    assert [(q.instrument_id, q.day, q.close) for q in quotes] == [
        (1, "2026-10-01", Decimal("113.5")), (1, "2026-10-02", Decimal("113.75"))]
    # the request starts the day after the last stored price (2026-09-30) and ends on as-of
    assert calls[0] == ("WLD.AS", {"api_token": "FAKE-TEST-TOKEN", "fmt": "json", "from": "2026-10-01", "to": "2026-10-05"})
    assert info["errors"] == [{"instrument": "ACME", "price_symbol": "ACME.US", "error": "HTTP 404"}]
    # NLCO and BTC have no price_symbol: skipped, never guessed
    assert sorted(s["instrument"] for s in info["skipped"]) == ["BTC", "NLCO"]
    assert "FAKE-TEST-TOKEN" not in json.dumps(info)
    with pytest.raises(ValueError):
        fp.parse_eodhd('{"error": "Unauthenticated"}')


def test_yahoo_provider_with_fake_transport(demo):
    """The Yahoo code path with a stand-in for the HTTP call, in the layout of a real chart answer."""
    from tools import fetch_prices as fp
    sql(demo, "UPDATE instruments SET price_symbol = 'WLD.AS' WHERE symbol = 'WLD'")
    sql(demo, "UPDATE instruments SET price_symbol = 'ACME' WHERE symbol = 'ACME'")
    day0 = 1790812800                      # 2026-10-01 00:00 UTC; the exchange opens 09:00 at UTC+2 = 07:00 UTC
    opens = [day0 + 25200 + n * 86400 for n in (0, 1, 2, 4)]          # 1, 2, 3 and 5 October
    calls = []

    def answer(currency, closes):
        return json.dumps({"chart": {"error": None, "result": [{
            "meta": {"currency": currency, "longName": "Demo World ETF", "fullExchangeName": "Amsterdam",
                     "instrumentType": "ETF", "gmtoffset": 7200,
                     "currentTradingPeriod": {"regular": {"start": opens[3], "end": opens[3] + 30600}}},
            "timestamp": opens, "indicators": {"quote": [{"close": closes}]}}]}})

    def fake_get(symbol, params):
        calls.append((symbol, params))
        if symbol == "ACME":               # a listing in the wrong currency for the USD instrument
            return 200, answer("EUR", [250.0, 251.0, 252.0, 253.0])
        return 200, answer("EUR", [113.5, 113.76000213623047, None, 114.01999664306641])

    class Args:
        date_from = None
        date_to = None

    conn = db.connect(str(demo))
    held = [r for r in conn.execute("SELECT * FROM instruments ORDER BY id")]
    noon = day0 + 4 * 86400 + 43200        # 2026-10-05 12:00 UTC: the session of the 5th is still open
    quotes, info = fp.fetch_yahoo_quotes(conn, Args(), held, "2026-10-05", http_get=fake_get, now=noon)
    conn.close()
    # single-precision noise is rounded to 7 significant digits; the day without a trade is dropped
    assert [(q.instrument_id, q.day, q.close) for q in quotes] == [
        (1, "2026-10-01", Decimal("113.5")), (1, "2026-10-02", Decimal("113.76")), (1, "2026-10-05", Decimal("114.02"))]
    # asked from the last stored price (2026-09-30) to as-of, with a day of margin: 29 Sep .. 7 Oct, 00:00 UTC
    assert calls[0] == ("WLD.AS", {"period1": day0 - 2 * 86400, "period2": day0 + 6 * 86400, "interval": "1d",
                                    "events": "split"})
    assert info["live_bars"] == [{"instrument": "WLD", "date": "2026-10-05"}]
    assert [e["error"] for e in info["errors"]] == ["price is in EUR but the instrument is quoted in USD"]
    assert sorted(s["instrument"] for s in info["skipped"]) == ["BTC", "NLCO"]   # no price_symbol: never guessed
    # at the scheduled end the closing auction is still to come; half an hour later the bar is a close
    assert fp.parse_yahoo(answer("EUR", [1.0, 1.0, 1.0, 1.0]), now=opens[3] + 30600)[2] == "2026-10-05"
    assert fp.parse_yahoo(answer("EUR", [1.0, 1.0, 1.0, 1.0]), now=opens[3] + 30600 + 1800)[2] is None
    with pytest.raises(ValueError):
        fp.parse_yahoo('{"chart": {"result": null, "error": {"description": "No data found"}}}', now=noon)


def test_yahoo_rounding_time_zones_and_splits():
    from tools import fetch_prices as fp
    day0 = 1790812800                      # 2026-10-01 00:00 UTC

    def answer(meta, stamps, closes, events=None):
        return json.dumps({"chart": {"error": None, "result": [{
            "meta": {"currency": "USD", **meta}, "timestamp": stamps, "events": events or {},
            "indicators": {"quote": [{"close": closes}]}}]}})

    # 7 significant digits: a sub-cent coin keeps its price (never 0), an index loses the float noise
    _, bars, _ = fp.parse_yahoo(answer({"gmtoffset": 0}, [day0, day0 + 86400, day0 + 2 * 86400],
                                       [4.84000020151143e-06, 7765.35986328125, 1e-12]), now=day0 + 40 * 86400)
    assert bars == [("2026-10-01", Decimal("0.00000484")), ("2026-10-02", Decimal("7765.36")),
                    ("2026-10-03", Decimal("1E-12"))]
    # bars stamped at New York midnight: 04:00 UTC in summer time, 05:00 UTC after 1 November. The answer
    # carries one offset (winter, -5h) for all bars; each bar must still land on its own day
    stamps = [day0 + 21 * 86400 + 14400, day0 + 22 * 86400 + 14400, day0 + 32 * 86400 + 18000]
    _, bars, _ = fp.parse_yahoo(answer({"gmtoffset": -18000, "exchangeTimezoneName": "America/New_York"},
                                       stamps, [101.0, 102.0, 103.0]), now=day0 + 40 * 86400)
    assert [d for d, _ in bars] == ["2026-10-22", "2026-10-23", "2026-11-02"]
    # a 10-for-1 split on 2 October: Yahoo shows the close of the 1st as 12.0, it traded at 120
    split = {"splits": {str(day0 + 86400 + 48600): {"date": day0 + 86400 + 48600, "numerator": 10, "denominator": 1}}}
    _, bars, _ = fp.parse_yahoo(answer({"gmtoffset": 0}, [day0 + 48600, day0 + 86400 + 48600], [12.0, 12.1], split),
                                now=day0 + 40 * 86400)
    assert bars == [("2026-10-01", Decimal("120")), ("2026-10-02", Decimal("12.1"))]


# ---------- import_fund_holdings.py ----------

HOLDINGS_CSV = (
    "Fund Holdings as of,30/Sep/2026\n"
    ",\n"
    "Ticker,Name,Sector,Asset Class,Weight (%),Location,ISIN\n"
    "ACME,Acme Corp,Technology,Equity,10.50,United States,US0000DEMO01\n"
    "NLCO,NL Company NV,Financials,Equity,2.25,Netherlands,NL0000DEMO01\n"
    "BIGJ,Big Japan KK,Industrials,Equity,37.25,Japan,JP0000DEMO01\n"
    "EURC,EUR Cash,Cash and/or Derivatives,Cash,0.40,Atlantis,-\n"
    "EURC,EUR Cash,Cash and/or Derivatives,Cash,0.10,Atlantis,-\n"
    "REST,Rest of World,Diversified,Equity,49.50,--,\n"
    "\n"
    "\"Holdings are subject to change. This is a disclaimer line.\",,,,,,\n"
)
# weights: 10.50 + 2.25 + 37.25 + 0.40 + 0.10 + 49.50 = 100.00; the two EUR Cash rows merge into 0.50


def test_import_fund_holdings_csv(demo, tmp_path):
    f = tmp_path / "holdings.csv"
    f.write_text(HOLDINGS_CSV)
    out = run("import_fund_holdings.py", "--fund", "WLD", "--file", f, "--as-of", "2026-10-05", db_path=demo)
    assert out["status"] == "loaded" and out["constituents"] == 5 and out["merged_duplicate_rows"] == 1
    assert out["weight_sum_pct"] == "100.0000" and out["gap_pct_points"] == "0.0000" and out["within_tolerance"]
    assert out["without_isin"] == 2 and out["unmapped_countries"] == ["Atlantis"]
    assert out["top_holdings"][0] == {"name": "Rest of World", "isin": None, "weight_pct": "49.5000"}
    rows = {r["constituent_key"]: r for r in sql(demo, "SELECT * FROM fund_holdings WHERE fund_instrument_id = 1 AND as_of = '2026-10-05'")}
    assert set(rows) == {"US0000DEMO01", "NL0000DEMO01", "JP0000DEMO01", "EUR CASH", "REST OF WORLD"}
    acme = rows["US0000DEMO01"]
    assert Decimal(acme["weight"]) == Decimal("0.105")           # 10.50% as a fraction
    assert (acme["country"], acme["sector"], acme["asset_class"]) == ("US", "Technology", "equity")
    assert Decimal(rows["EUR CASH"]["weight"]) == Decimal("0.005")  # 0.40% + 0.10%
    assert rows["EUR CASH"]["asset_class"] == "cash" and rows["EUR CASH"]["constituent_isin"] is None
    assert rows["JP0000DEMO01"]["country"] == "JP" and rows["REST OF WORLD"]["country"] is None
    assert sum(Decimal(r["weight"]) for r in rows.values()) == Decimal("1")
    # the seed's own look-through for 2026-09-30 is untouched
    assert sql(demo, "SELECT COUNT(*) AS n FROM fund_holdings WHERE as_of = '2026-09-30'")[0]["n"] == 5

    logs = sql(demo, "SELECT COUNT(*) AS n FROM import_log")[0]["n"]
    again = run("import_fund_holdings.py", "--fund", "IE00DEMO0001", "--file", f, "--as-of", "2026-10-05", db_path=demo)
    assert again["status"] == "unchanged" and again["source_id"] is None
    assert sql(demo, "SELECT COUNT(*) AS n FROM import_log")[0]["n"] == logs
    assert sql(demo, "SELECT COUNT(*) AS n FROM fund_holdings WHERE as_of = '2026-10-05'")[0]["n"] == 5


def test_import_fund_holdings_gap_and_units(demo, tmp_path):
    f = tmp_path / "truncated.csv"
    f.write_text(HOLDINGS_CSV.replace("REST,Rest of World,Diversified,Equity,49.50,--,\n", ""))
    # without the 49.50% row the weights add up to 50.50%: gap 49.50 points
    bad = run("import_fund_holdings.py", "--fund", "WLD", "--file", f, "--as-of", "2026-10-05", db_path=demo, ok=False)
    assert bad["weight_sum_pct"] == "50.5000" and bad["gap_pct_points"] == "49.5000"
    assert sql(demo, "SELECT COUNT(*) AS n FROM fund_holdings WHERE as_of = '2026-10-05'")[0]["n"] == 0
    ok = run("import_fund_holdings.py", "--fund", "WLD", "--file", f, "--as-of", "2026-10-05", "--allow-gap", db_path=demo)
    assert ok["status"] == "loaded" and ok["constituents"] == 4 and ok["within_tolerance"] is False and ok["warnings"]
    assert sql(demo, "SELECT status FROM import_log WHERE id = ?", (ok["source_id"],))[0]["status"] == "partial"
    # a complete file for the same date replaces the partial set
    f.write_text(HOLDINGS_CSV)
    rep = run("import_fund_holdings.py", "--fund", "WLD", "--file", f, "--as-of", "2026-10-05", db_path=demo)
    assert rep["status"] == "replaced" and rep["previous_constituents"] == 4
    assert sql(demo, "SELECT COUNT(*) AS n FROM fund_holdings WHERE as_of = '2026-10-05'")[0]["n"] == 5

    # fractions read as percentages add up to 1%: refused with a hint, accepted with the right unit
    g = tmp_path / "fractions.csv"
    g.write_text("Name,ISIN,Weight\nAcme Corp,US0000DEMO01,0.6\nRest,,0.4\n")
    hint = run("import_fund_holdings.py", "--fund", "WLD", "--file", g, "--as-of", "2026-10-06", db_path=demo, ok=False)
    assert "--weight-unit fraction" in hint["error"]
    fr = run("import_fund_holdings.py", "--fund", "WLD", "--file", g, "--as-of", "2026-10-06",
             "--weight-unit", "fraction", db_path=demo)
    assert fr["weight_sum_pct"] == "100.0000"
    assert Decimal(sql(demo, "SELECT weight FROM fund_holdings WHERE as_of='2026-10-06' AND constituent_key='REST'")[0]["weight"]) == Decimal("0.4")

    # ACME is an equity, not a fund
    assert "not an etf or fund" in run("import_fund_holdings.py", "--fund", "ACME", "--file", g, "--as-of", "2026-10-06",
                                       db_path=demo, ok=False)["error"]


def test_import_fund_holdings_dutch_csv_and_xlsx(demo, tmp_path):
    f = tmp_path / "nl.csv"
    f.write_text("Naam;ISIN;Weging (%);Land\nAcme Corp;US0000DEMO01;60,5;Verenigde Staten\nRest;;39,5;\n", encoding="utf-8")
    out = run("import_fund_holdings.py", "--fund", "WLD", "--file", f, "--as-of", "2026-10-07", "--decimal-comma", db_path=demo)
    assert out["weight_sum_pct"] == "100.0000" and out["columns_used"]["weight"] == "Weging (%)"
    assert out["unmapped_countries"] == ["Verenigde Staten"]  # kept as written, and reported
    # the same numbers without --decimal-comma are not guessed: no usable rows
    run("import_fund_holdings.py", "--fund", "WLD", "--file", f, "--as-of", "2026-10-08", db_path=demo, ok=False)

    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Demo World ETF"])
    ws.append([])
    ws.append(["Holding", "ISIN", "% of net assets", "Country", "Custom Sector"])
    ws.append(["Acme Corp", "US0000DEMO01", 62.5, "US", "Tech"])
    ws.append(["NL Company NV", "NL0000DEMO01", 37.5, "NL", "Banks"])
    x = tmp_path / "holdings.xlsx"
    wb.save(x)
    xo = run("import_fund_holdings.py", "--fund", "WLD", "--file", x, "--as-of", "2026-10-09",
             "--sector-col", "Custom Sector", db_path=demo)
    assert xo["constituents"] == 2 and xo["weight_sum_pct"] == "100.0000" and xo["columns_missing"] == ["asset_class"]
    row = sql(demo, "SELECT * FROM fund_holdings WHERE as_of = '2026-10-09' AND constituent_key = 'NL0000DEMO01'")[0]
    assert (Decimal(row["weight"]), row["sector"], row["country"]) == (Decimal("0.375"), "Banks", "NL")


# ---------- manual_asset.py ----------

def test_manual_asset_lifecycle(empty):
    add = ["add", "--name", "Car", "--kind", "vehicle", "--value", "18000", "--as-of", "2026-01-15",
           "--method", "market_listing", "--note", "average of three listings", "--acquired-cost", "25000",
           "--acquired-date", "2023-03-01"]
    first = run("manual_asset.py", *add, db_path=empty)
    assert first["created"] is True and first["asset"]["is_liability"] is False
    assert first["valuation"]["status"] == "added" and first["valuation"]["previous"] is None
    assert run("manual_asset.py", *add, db_path=empty)["created"] is False
    assert sql(empty, "SELECT COUNT(*) AS n FROM manual_assets")[0]["n"] == 1
    assert sql(empty, "SELECT COUNT(*) AS n FROM valuations")[0]["n"] == 1

    # 18000 -> 16200 is -1800, which is -10.00%
    rev = run("manual_asset.py", "revalue", "--asset", "car", "--value", "16200", "--as-of", "2026-07-01",
              "--method", "user_estimate", "--note", "own estimate after a year", db_path=empty)
    assert (rev["status"], rev["change"], rev["change_pct"]) == ("added", "-1800.00", "-10.00")
    assert rev["previous"] == {"as_of": "2026-01-15", "value": "18000.00", "method": "market_listing"}
    same = run("manual_asset.py", "revalue", "--asset", "Car", "--value", "16200.00", "--as-of", "2026-07-01",
               "--method", "user_estimate", "--note", "own estimate after a year", db_path=empty)
    assert same["status"] == "unchanged"
    # a different value on the same date is refused unless --replace
    clash = ["revalue", "--asset", "Car", "--value", "16500", "--as-of", "2026-07-01", "--method", "appraisal",
             "--note", "dealer quote"]
    assert "--replace" in run("manual_asset.py", *clash, db_path=empty, ok=False)["error"]
    rep = run("manual_asset.py", *clash, "--replace", db_path=empty)
    assert (rep["status"], rep["change"]) == ("replaced", "-1500.00")
    assert sql(empty, "SELECT COUNT(*) AS n FROM valuations")[0]["n"] == 2

    hist = run("manual_asset.py", "history", "--asset", "Car", db_path=empty)
    assert [(v["as_of"], v["value"], v["change"]) for v in hist["valuations"]] == [
        ("2026-01-15", "18000.00", None), ("2026-07-01", "16500.00", "-1500.00")]
    assert hist["since_acquisition"]["change"] == "-8500.00"   # 16500 - 25000

    listed = run("manual_asset.py", "list", "--as-of", "2026-08-01", db_path=empty)
    assert listed["count"] == 1 and listed["net"] == "16500.00"
    assert listed["items"][0]["age_days"] == 31 and listed["items"][0]["note"] == "dealer quote"
    # before the second valuation the first one is used
    assert run("manual_asset.py", "list", "--as-of", "2026-03-01", db_path=empty)["net"] == "18000.00"

    closed = run("manual_asset.py", "close", "--asset", "Car", "--date", "2026-09-01", "--note", "sold", db_path=empty)
    assert closed["changed"] is True and closed["asset"]["closed_at"] == "2026-09-01"
    assert run("manual_asset.py", "close", "--asset", "Car", "--date", "2026-09-01", db_path=empty)["changed"] is False
    assert run("manual_asset.py", "list", "--as-of", "2026-09-15", db_path=empty)["count"] == 0
    with_closed = run("manual_asset.py", "list", "--as-of", "2026-09-15", "--include-closed", db_path=empty)
    assert with_closed["items"][0]["status"] == "closed" and with_closed["net"] == "0.00"
    assert run("manual_asset.py", "list", "--as-of", "2026-08-31", db_path=empty)["net"] == "16500.00"  # still owned then
    run("manual_asset.py", "revalue", "--asset", "Car", "--value", "1", "--as-of", "2026-09-02", "--method", "other",
        "--note", "x", db_path=empty, ok=False)


def test_manual_liability_link_and_validation(demo):
    listed = run("manual_asset.py", "list", "--as-of", AS_OF, db_path=demo)
    # Home 420000 (2026-06-30) minus mortgage 257500 (2026-09-30) = 162500
    assert (listed["total_assets"], listed["total_liabilities"], listed["net"]) == ("420000.00", "257500.00", "162500.00")
    mort = next(i for i in listed["items"] if i["name"] == "Home mortgage")
    assert (mort["value"], mort["value_base"], mort["linked_to"], mort["is_liability"]) == ("257500.00", "-257500.00", "Home", True)
    home = next(i for i in listed["items"] if i["name"] == "Home")
    assert home["age_days"] == 92 and home["stale"] is False   # 2026-06-30 to 2026-09-30

    loan = run("manual_asset.py", "add", "--name", "Car loan", "--kind", "loan", "--value", "8000", "--as-of", AS_OF,
               "--method", "statement", "--note", "lender statement", "--interest-rate", "0.059",
               "--monthly-payment", "250", "--linked-to", "Home", db_path=demo)
    assert loan["asset"]["is_liability"] is True and loan["asset"]["interest_rate"] == "0.059"
    after = run("manual_asset.py", "list", "--as-of", AS_OF, db_path=demo)
    assert (after["total_liabilities"], after["net"]) == ("265500.00", "154500.00")
    upd = run("manual_asset.py", "update", "--asset", "Car loan", "--interest-rate", "0.049", "--linked-to", "", db_path=demo)
    assert upd["changed"]["interest_rate"] == {"from": "0.059", "to": "0.049"} and upd["asset"]["linked_to"] is None

    # refused: negative amount owed, rate given as a percentage, liability fields on an asset, value without method
    run("manual_asset.py", "revalue", "--asset", "Car loan", "--value", "-5", "--method", "statement", "--note", "x",
        "--as-of", AS_OF, db_path=demo, ok=False)
    run("manual_asset.py", "update", "--asset", "Car loan", "--interest-rate", "4.9", db_path=demo, ok=False)
    run("manual_asset.py", "add", "--name", "Boat", "--kind", "vehicle", "--interest-rate", "0.05", db_path=demo, ok=False)
    run("manual_asset.py", "add", "--name", "Boat", "--kind", "vehicle", "--value", "100", db_path=demo, ok=False)
    run("manual_asset.py", "revalue", "--asset", "Nope", "--value", "5", "--method", "statement", "--note", "x", db_path=demo, ok=False)
    run("manual_asset.py", "revalue", "--asset", "Home", "--value", "5", "--method", "statement", "--note", "  ",
        "--as-of", AS_OF, db_path=demo, ok=False)
    assert sql(demo, "SELECT COUNT(*) AS n FROM manual_assets")[0]["n"] == 3


def test_manual_asset_without_value_or_fx_is_listed_as_unvalued(empty):
    out = run("manual_asset.py", "add", "--name", "Art", "--kind", "collectible", db_path=empty)
    assert out["valuation"] is None and out["warnings"]
    run("manual_asset.py", "add", "--name", "Chalet", "--kind", "property", "--currency", "CHF", "--value", "300000",
        "--as-of", "2026-06-01", "--method", "appraisal", "--note", "appraisal report", db_path=empty)
    listed = run("manual_asset.py", "list", "--as-of", AS_OF, db_path=empty)
    assert listed["net"] == "0.00"
    assert sorted((u["name"], u["missing"][0]) for u in listed["unvalued"]) == [("Art", "valuation"), ("Chalet", "fx rate CHF")]
    chalet = next(i for i in listed["items"] if i["name"] == "Chalet")
    assert chalet["value"] == "300000.00" and chalet["value_base"] is None


# ---------- goals_targets.py ----------

def test_goals(empty):
    assert run("goals_targets.py", "goal", "list", db_path=empty)["count"] == 0
    g = run("goals_targets.py", "goal", "set", "--name", "House deposit", "--amount", "60000", "--date", "2029-01-01", db_path=empty)
    assert g["status"] == "created" and g["goal"]["currency"] == "EUR" and g["goal"]["target_amount"] == "60000.00"
    assert run("goals_targets.py", "goal", "set", "--name", "House deposit", "--amount", "60000.00", "--date", "2029-01-01",
               db_path=empty)["status"] == "unchanged"
    upd = run("goals_targets.py", "goal", "set", "--name", "house deposit", "--amount", "75000", "--date", "2029-01-01", db_path=empty)
    assert upd["status"] == "updated" and upd["goal"]["target_amount"] == "75000.00"
    run("goals_targets.py", "goal", "set", "--name", "Sabbatical", "--amount", "20000", "--currency", "usd", "--date", "2028-06-01", db_path=empty)
    listed = run("goals_targets.py", "goal", "list", db_path=empty)
    assert [(x["name"], x["currency"]) for x in listed["goals"]] == [("Sabbatical", "USD"), ("House deposit", "EUR")]  # by date
    run("goals_targets.py", "goal", "set", "--name", "Bad", "--amount", "0", db_path=empty, ok=False)
    run("goals_targets.py", "goal", "set", "--name", "Bad", "--amount", "10", "--date", "2029-13-01", db_path=empty, ok=False)
    assert run("goals_targets.py", "goal", "delete", "--name", "Sabbatical", db_path=empty)["deleted"] is True
    assert run("goals_targets.py", "goal", "delete", "--name", "Sabbatical", db_path=empty)["deleted"] is False
    assert sql(empty, "SELECT COUNT(*) AS n FROM goals")[0]["n"] == 1


def test_targets(empty, demo):
    t = run("goals_targets.py", "target", "set", "--dimension", "asset_class", "--bucket", "Equity",
            "--target", "0.6", "--min", "0.5", "--max", "0.7", db_path=empty)
    assert t["status"] == "created"
    assert t["target"] == {"id": 1, "dimension": "asset_class", "bucket": "equity", "target": "0.6", "min": "0.5",
                           "max": "0.7", "unit": "fraction of portfolio"}
    assert run("goals_targets.py", "target", "set", "--dimension", "asset_class", "--bucket", "equity",
               "--target", "0.60", "--min", "0.50", "--max", "0.70", db_path=empty)["status"] == "unchanged"
    # 0.6 + 0.5 = 1.1 -> more than 100%: stored, with a warning
    over = run("goals_targets.py", "target", "set", "--dimension", "asset_class", "--bucket", "bond", "--target", "0.5", db_path=empty)
    assert over["target_sums"] == {"asset_class": "1.1"} and len(over["warnings"]) == 1
    fixed = run("goals_targets.py", "target", "set", "--dimension", "asset_class", "--bucket", "bond", "--target", "0.4", db_path=empty)
    assert fixed["status"] == "updated" and fixed["target_sums"] == {"asset_class": "1.0"} and fixed["warnings"] == []
    cm = run("goals_targets.py", "target", "set", "--dimension", "cash_months", "--bucket", "*", "--target", "6", "--min", "3", db_path=empty)
    assert cm["target"]["unit"] == "months of spending" and cm["target"]["max"] is None
    bad = [("asset_class", "equity", ["--target", "60"]),            # a percentage, not a fraction
           ("asset_class", "equity", ["--min", "0.7", "--max", "0.5"]),
           ("asset_class", "equity", ["--target", "0.9", "--max", "0.5"]),
           ("asset_class", "equity", []),                            # nothing given
           ("cash_months", "EUR", ["--target", "6"]),
           ("position", "*", ["--max", "-0.1"])]
    for dim, bucket, extra in bad:
        run("goals_targets.py", "target", "set", "--dimension", dim, "--bucket", bucket, *extra, db_path=empty, ok=False)
    assert run("goals_targets.py", "target", "list", db_path=empty)["count"] == 3
    assert run("goals_targets.py", "target", "list", "--dimension", "cash_months", db_path=empty)["count"] == 1
    assert run("goals_targets.py", "target", "delete", "--dimension", "asset_class", "--bucket", "BOND", db_path=empty)["deleted"] is True
    assert run("goals_targets.py", "target", "delete", "--dimension", "asset_class", "--bucket", "bond", db_path=empty)["deleted"] is False
    # the demo ledger's three seeded targets read back unchanged
    seeded = run("goals_targets.py", "target", "list", db_path=demo)
    assert [(x["dimension"], x["bucket"], x["target"], x["min"], x["max"]) for x in seeded["targets"]] == [
        ("asset_class", "etf", "0.60", "0.50", "0.70"), ("cash_months", "*", "6", "3", None), ("position", "*", None, None, "0.10")]


def test_profile(empty):
    assert run("goals_targets.py", "profile", "get", db_path=empty)["profile"] == {}
    s = run("goals_targets.py", "profile", "set", "--key", "Tax_Country", "--value", "NL", db_path=empty)
    assert (s["status"], s["key"], s["previous"]) == ("created", "tax_country", None)
    assert sql(empty, "SELECT value FROM settings WHERE key = 'profile.tax_country'")[0]["value"] == "NL"
    assert run("goals_targets.py", "profile", "set", "--key", "profile.tax_country", "--value", "NL", db_path=empty)["status"] == "unchanged"
    assert run("goals_targets.py", "profile", "set", "--key", "tax_country", "--value", "BE", db_path=empty)["previous"] == "NL"
    run("goals_targets.py", "profile", "set", "--key", "birth_year", "--value", "1990", db_path=empty)
    allp = run("goals_targets.py", "profile", "get", db_path=empty)
    assert allp["profile"] == {"birth_year": "1990", "tax_country": "BE"} and allp["base_currency"] == "EUR"
    one = run("goals_targets.py", "profile", "get", "--key", "birth_year", db_path=empty)
    assert (one["value"], one["found"]) == ("1990", True)
    assert run("goals_targets.py", "profile", "get", "--key", "nothing", db_path=empty)["found"] is False
    run("goals_targets.py", "profile", "set", "--key", "bad key!", "--value", "x", db_path=empty, ok=False)
    # base_currency is a setting too, but not a profile value: it cannot be reached through this tool
    assert run("goals_targets.py", "profile", "delete", "--key", "base_currency", db_path=empty)["deleted"] is False
    assert sql(empty, "SELECT value FROM settings WHERE key = 'base_currency'")[0]["value"] == "EUR"
    assert run("goals_targets.py", "profile", "delete", "--key", "birth_year", db_path=empty)["deleted"] is True
    assert run("goals_targets.py", "profile", "get", db_path=empty)["count"] == 1


# ---------- snapshot_net_worth.py ----------

def test_snapshot_matches_hand_calculation_and_is_idempotent(demo):
    out = run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=demo)
    # see the derivation in the module docstring
    assert (out["assets"], out["liabilities"], out["net_worth"]) == ("486169.28", "257561.30", "228607.98")
    assert out["status"] == "stored" and out["complete"] is True
    row = sql(demo, "SELECT * FROM snapshots WHERE as_of = ?", (AS_OF,))[0]
    assert (row["base_currency"], row["assets"], row["liabilities"], row["net_worth"]) == ("EUR", "486169.28", "257561.30", "228607.98")
    b = json.loads(row["breakdown_json"])
    assert b["complete"] is True and b["unvalued"] == []
    # cash = 14106.64 + 22700.00 + 930.64 + 0.00 = 37737.28; ETF 15232; equity 2500 + 3300 = 5800
    assert b["by_asset_class"] == {"real_estate": "420000.00", "mortgage": "-257500.00", "cash": "37737.28",
                                   "etf": "15232.00", "crypto": "7400.00", "equity": "5800.00", "credit_card": "-61.30"}
    assert b["by_currency"] == {"EUR": "226107.98", "USD": "2500.00"}   # 228607.98 - 2500
    # the snapshot equals net_worth.py for the same date
    nw = run("net_worth.py", "--as-of", AS_OF, db_path=demo)
    assert nw["net_worth"] == out["net_worth"]

    created = row["created_at"]
    again = run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=demo)
    assert again["status"] == "unchanged"
    rows = sql(demo, "SELECT * FROM snapshots")
    assert len(rows) == 1 and rows[0]["created_at"] == created

    # a late correction (mortgage statement says 257000) updates the stored row: net +500
    run("manual_asset.py", "revalue", "--asset", "Home mortgage", "--value", "257000", "--as-of", AS_OF,
        "--method", "statement", "--note", "corrected statement", "--replace", db_path=demo)
    upd = run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=demo)
    assert (upd["status"], upd["net_worth"], upd["previous_net_worth"]) == ("updated", "229107.98", "228607.98")
    assert sql(demo, "SELECT net_worth FROM snapshots")[0]["net_worth"] == "229107.98"


def test_snapshot_refuses_incomplete_unless_allowed(demo):
    add_unpriced_position(demo)
    refused = run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=demo, ok=False)
    assert refused["complete"] is False and refused["unvalued"][0]["label"] == "NOPX"
    assert sql(demo, "SELECT COUNT(*) AS n FROM snapshots")[0]["n"] == 0
    dry = run("snapshot_net_worth.py", "--as-of", AS_OF, "--allow-incomplete", "--dry-run", db_path=demo)
    assert dry["status"] == "would be stored" and sql(demo, "SELECT COUNT(*) AS n FROM snapshots")[0]["n"] == 0
    out = run("snapshot_net_worth.py", "--as-of", AS_OF, "--allow-incomplete", db_path=demo)
    # the unpriced position adds nothing: totals equal the complete ledger, but the gap is recorded
    assert (out["status"], out["net_worth"], out["complete"]) == ("stored", "228607.98", False)
    b = json.loads(sql(demo, "SELECT breakdown_json FROM snapshots")[0]["breakdown_json"])
    assert b["complete"] is False
    assert b["unvalued"] == [{"label": "NOPX", "account": "DemoBroker / Brokerage", "missing": ["price", "cost basis"]}]
    # once the price exists (5 x 12.50 = 62.50) the snapshot becomes complete and is updated
    run("fetch_prices.py", "set", "--instrument", "NOPX", "--date", AS_OF, "--close", "12.50", "--note", "broker app", db_path=demo)
    fixed = run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=demo)
    assert (fixed["status"], fixed["net_worth"], fixed["complete"]) == ("updated", "228670.48", True)


def test_snapshot_backfill(demo):
    out = run("snapshot_net_worth.py", "--backfill", "2025-11-15", "2026-09-30", db_path=demo)
    # month ends 2025-11-30 .. 2026-09-30 = 11 dates; 2025-11-30 predates every valuation of the
    # home and mortgage (first one 2025-12-31), so it is refused; the other 10 are stored
    assert out["backfill"]["dates"] == 11
    assert (out["stored"], out["refused"], out["skipped_no_data"], out["all_stored"]) == (10, 1, 0, False)
    assert [r["as_of"] for r in out["refused_dates"]] == ["2025-11-30"]
    snaps = {s["as_of"]: s for s in out["snapshots"]}
    # 2025-12-31: cash 5000 + 20000; WLD 100 x 100; NLCO 100 x 50; BTC 0.1 x 60000; home 410000 = 456000
    #             mortgage 262000 -> net 194000
    assert (snaps["2025-12-31"]["assets"], snaps["2025-12-31"]["liabilities"], snaps["2025-12-31"]["net_worth"]) == (
        "456000.00", "262000.00", "194000.00")
    assert snaps[AS_OF]["net_worth"] == "228607.98"
    assert sql(demo, "SELECT COUNT(*) AS n FROM snapshots")[0]["n"] == 10

    again = run("snapshot_net_worth.py", "--backfill", "2025-11-15", "2026-09-30", db_path=demo)
    assert (again["stored"], again["updated"], again["unchanged"], again["refused"]) == (0, 0, 10, 1)
    # daily over one week adds the 6 days that are not month ends (24..29 Sept)
    daily = run("snapshot_net_worth.py", "--backfill", "2026-09-24", "2026-09-30", "--freq", "daily", db_path=demo)
    assert (daily["stored"], daily["unchanged"]) == (6, 1)
    assert sql(demo, "SELECT COUNT(*) AS n FROM snapshots")[0]["n"] == 16
    # --allow-incomplete stores the early date too, marked incomplete
    inc = run("snapshot_net_worth.py", "--backfill", "2025-11-30", "2025-11-30", "--allow-incomplete", db_path=demo)
    assert (inc["stored"], inc["incomplete_stored"]) == (1, 1)


def test_snapshot_asset_bought_later_does_not_block_earlier_dates(demo):
    run("manual_asset.py", "add", "--name", "Boat", "--kind", "vehicle", "--acquired-date", "2026-08-10",
        "--value", "9000", "--as-of", "2026-08-10", "--method", "purchase_price", "--note", "invoice", db_path=demo)
    july = run("snapshot_net_worth.py", "--as-of", "2026-07-31", db_path=demo)
    assert july["status"] == "stored" and july["complete"] is True
    sept = run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=demo)
    assert sept["net_worth"] == "237607.98"   # 228607.98 + 9000


def test_snapshot_edge_cases(empty, demo):
    out = run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=empty)
    assert out["status"] == "skipped"
    assert sql(empty, "SELECT COUNT(*) AS n FROM snapshots")[0]["n"] == 0
    bf = run("snapshot_net_worth.py", "--backfill", "2026-01-01", "2026-03-31", db_path=empty)
    assert (bf["skipped_no_data"], bf["stored"], bf["snapshots"]) == (3, 0, [])
    run("snapshot_net_worth.py", "--as-of", "2999-01-01", db_path=demo, ok=False)                 # future
    run("snapshot_net_worth.py", "--backfill", "2026-09-30", "2026-01-01", db_path=demo, ok=False)  # reversed
    run("snapshot_net_worth.py", "--as-of", AS_OF, "--backfill", "2026-01-01", "2026-02-01", db_path=demo, ok=False)
    run("snapshot_net_worth.py", "--as-of", "yesterday", db_path=demo, ok=False)
    run("snapshot_net_worth.py", "--as-of", AS_OF, db_path=demo.parent / "missing.db", ok=False)

    from tools import snapshot_net_worth as snw
    assert snw.month_ends("2024-01-31", "2024-03-30") == ["2024-01-31", "2024-02-29"]   # leap year, TO before month end
    assert snw.month_ends("2026-02-10", "2026-02-20") == []


# ---------- data_quality.py ----------

def codes(report: dict) -> list[tuple[str, str, str]]:
    return [(i["code"], i["severity"], i["subject"]) for i in report["issues"]]


def test_data_quality_clean_demo(demo):
    out = run("data_quality.py", "--as-of", AS_OF, db_path=demo)
    # everything is dated 2026-09-30; the only finding is that nothing has been categorised yet:
    # 9 months x 5 (rent, streaming, gym, groceries, salary) + 7 restaurant bills = 52 'cash' transactions
    assert codes(out) == [("uncategorised", "medium", "transactions")]
    assert out["uncategorised"]["count"] == 52 and out["uncategorised"]["of"] == 52
    assert out["issue_counts"] == {"high": 0, "medium": 1, "low": 0} and out["status"] == "attention"
    assert out["net_worth_complete"] is True and len(out["accounts"]) == 5
    chk = next(a for a in out["accounts"] if a["account"] == "DemoBank / Checking")
    assert (chk["last_balance_date"], chk["last_position_date"], chk["last_transaction_date"], chk["days_old"], chk["stale"]) == (
        AS_OF, None, "2026-09-27", 0, False)
    assert chk["account_ref"] == "**************0001"   # IBAN masked
    assert "NL00DEMO" not in json.dumps(out)
    assert all(i["how_to_fix"] for i in out["issues"])
    hidden = run("data_quality.py", "--as-of", AS_OF, "--min-severity", "high", db_path=demo)
    assert hidden["issues"] == [] and hidden["issues_hidden"] == 1 and hidden["issue_counts"]["medium"] == 1

    # once 47 of the 52 are categorised, 5 remain: 5/52 = 9.6% -> below 20% -> low, status ok
    ids = [r["id"] for r in sql(demo, "SELECT id FROM transactions WHERE kind = 'cash' ORDER BY id LIMIT 47")]
    sql(demo, f"UPDATE transactions SET category_id = 1, category_source = 'manual' WHERE id IN ({','.join(map(str, ids))})")
    low = run("data_quality.py", "--as-of", AS_OF, db_path=demo)
    assert codes(low) == [("uncategorised", "low", "transactions")]
    assert (low["uncategorised"]["count"], low["uncategorised"]["share_pct"], low["status"]) == (5, "9.6", "ok")


def test_data_quality_finds_each_gap(demo):
    add_unpriced_position(demo)                                              # price_missing + cost_basis_missing
    sql(demo, "DELETE FROM fund_holdings")                                   # lookthrough_missing (WLD)
    sql(demo, "DELETE FROM transactions WHERE account_id = 1 AND booked_date LIKE '2026-02-%'")  # transaction_gap
    sql(demo, "INSERT INTO accounts(id, institution_id, name, kind, currency, created_at) VALUES (6, 1, 'Yen', 'savings', 'JPY', 'x')")
    sql(demo, "INSERT INTO balances(account_id, as_of, amount) VALUES (6, ?, '100000')", (AS_OF,))   # fx_missing JPY
    sql(demo, "INSERT INTO accounts(id, institution_id, name, kind, currency, created_at) VALUES (7, 1, 'Unused', 'savings', 'EUR', 'x')")  # account_no_data
    sql(demo, "INSERT INTO manual_assets(name, kind, currency, created_at) VALUES ('Art', 'collectible', 'EUR', 'x')")  # valuation_missing
    out = run("data_quality.py", "--as-of", AS_OF, db_path=demo)
    # February on the checking account had 5 'cash' rows (dining was 0 that month): 52 - 5 = 47 left
    assert codes(out) == [
        ("account_no_data", "high", "DemoBank / Unused"),
        ("fx_missing", "high", "JPY"),
        ("price_missing", "high", "NOPX"),
        ("valuation_missing", "high", "Art"),
        ("lookthrough_missing", "medium", "WLD"),
        ("transaction_gap", "medium", "DemoBank / Checking"),
        ("uncategorised", "medium", "transactions"),
        ("cost_basis_missing", "low", "NOPX in DemoBroker / Brokerage"),
    ]
    assert out["issue_counts"] == {"high": 4, "medium": 3, "low": 1} and out["status"] == "problems"
    assert out["net_worth_complete"] is False and out["unvalued_items"] == 3   # Yen cash, NOPX, Art
    gap = next(i for i in out["issues"] if i["code"] == "transaction_gap")
    assert gap["months"] == ["2026-02"]
    assert out["uncategorised"]["count"] == 47


def test_data_quality_staleness(demo):
    # 2026-09-30 -> 2026-12-15 is 31 + 30 + 15 = 76 days
    out = run("data_quality.py", "--as-of", "2026-12-15", db_path=demo)
    got = codes(out)
    # prices: 76 > 30 days -> high for all four instruments
    assert [g for g in got if g[0] == "price_stale"] == [("price_stale", "high", s) for s in ("ACME", "BTC", "NLCO", "WLD")]
    # accounts: 76 > 35 but not > 105 -> medium for all five
    stale_accounts = [g for g in got if g[0] == "account_stale"]
    assert len(stale_accounts) == 5 and {g[1] for g in stale_accounts} == {"medium"}
    assert ("fx_stale", "medium", "USD") in got
    assert ("lookthrough_stale", "low", "WLD") in got          # 76 > 45
    # October and November are complete months without transactions; December is still running
    gap = next(i for i in out["issues"] if i["code"] == "transaction_gap")
    assert gap["months"] == ["2026-10", "2026-11"]
    assert out["issue_counts"] == {"high": 4, "medium": 8, "low": 1}   # medium: 5 accounts + fx + gap + uncategorised
    acc = next(a for a in out["accounts"] if a["account"] == "DemoBroker / Brokerage")
    assert (acc["days_old"], acc["stale"]) == (76, True)
    # the same 13 issues per kind, worst first then by code, without a single name: 4 prices, 5 accounts, 1 rate,
    # 1 gap (a gap has no data date), 1 uncategorised (its date is the last uncategorised transaction), 1 look-through
    assert out["issue_summary"] == [
        {"code": "price_stale", "severity": "high", "count": 4, "oldest_data_date": "2026-09-30"},
        {"code": "account_stale", "severity": "medium", "count": 5, "oldest_data_date": "2026-09-30"},
        {"code": "fx_stale", "severity": "medium", "count": 1, "oldest_data_date": "2026-09-30"},
        {"code": "transaction_gap", "severity": "medium", "count": 1, "oldest_data_date": None},
        {"code": "uncategorised", "severity": "medium", "count": 1, "oldest_data_date": "2026-09-25"},
        {"code": "lookthrough_stale", "severity": "low", "count": 1, "oldest_data_date": "2026-09-30"},
    ]
    assert sum(r["count"] for r in out["issue_summary"]) == sum(out["issue_counts"].values()) == 13
    text = json.dumps(out["issue_summary"])
    assert not any(name in text for name in ("ACME", "WLD", "DemoBank", "Checking", "USD"))
    # more than three times the limit (35 x 3 = 105): 2027-01-14 is 106 days -> high
    late = run("data_quality.py", "--as-of", "2027-01-14", db_path=demo)
    assert {i["severity"] for i in late["issues"] if i["code"] == "account_stale"} == {"high"}

    # the home was valued on 2026-06-30: 365 days later is 2027-06-30 (not yet stale), 370 days is 2027-07-05
    edge = run("data_quality.py", "--as-of", "2027-06-30", db_path=demo)
    assert [i for i in edge["issues"] if i["code"] == "valuation_stale"] == []
    old = run("data_quality.py", "--as-of", "2027-07-05", db_path=demo)
    stale_vals = [(i["subject"], i["days_old"]) for i in old["issues"] if i["code"] == "valuation_stale"]
    assert stale_vals == [("Home", 370)]                         # mortgage (2026-09-30) is 278 days: fine

    # price 8 days old -> medium; 7 days -> no issue
    assert ("price_stale", "medium", "WLD") in codes(run("data_quality.py", "--as-of", "2026-10-08", db_path=demo))
    assert not [c for c in codes(run("data_quality.py", "--as-of", "2026-10-07", db_path=demo)) if c[0] == "price_stale"]


def test_data_quality_balance_behind_transactions_and_early_date(demo):
    sql(demo, "INSERT INTO transactions(account_id, booked_date, amount, currency, description, dedupe_key) "
              "VALUES (2, '2026-10-03', '50.00', 'EUR', 'late interest', 'test-late-1')")
    out = run("data_quality.py", "--as-of", "2026-10-05", db_path=demo)
    assert ("balance_behind_transactions", "medium", "DemoBank / Savings") in codes(out)
    # as-of semantics: on 2026-09-30 that later transaction does not exist yet
    assert "balance_behind_transactions" not in [c[0] for c in codes(run("data_quality.py", "--as-of", AS_OF, db_path=demo))]
    # before any data: every account exists but has nothing -> 5 x account_no_data, 2 x valuation_missing
    early = run("data_quality.py", "--as-of", "2025-06-30", db_path=demo)
    assert early["issue_counts"] == {"high": 7, "medium": 0, "low": 0}


def test_data_quality_empty_ledger(empty):
    out = run("data_quality.py", "--as-of", AS_OF, db_path=empty)
    assert out["issues"] == [] and out["accounts"] == [] and out["status"] == "ok"
    assert out["uncategorised"]["count"] == 0 and out["uncategorised"]["share_pct"] == "0.0"
    assert out["last_net_worth_snapshot"] is None


# ---------- backup_ledger.py ----------

def test_backup_create_verify_and_prune(demo, tmp_path):
    out_dir = tmp_path / "backups"
    before = db.file_sha256(demo)
    first = run("backup_ledger.py", "create", "--out", out_dir, "--keep", "2", db_path=demo)
    backup = Path(first["backup"])
    assert backup.parent == out_dir and backup.name.startswith("ledger-") and backup.name.endswith(".db.gz")
    assert first["integrity_ok"] is True and first["encrypted"] is False and first["removed"] == []
    assert (backup.stat().st_mode & 0o777) == 0o600
    assert db.file_sha256(demo) == before                      # the live ledger is not modified
    # the seed writes 120 transactions (4 opening + 13 buys + 52 cash + 39 transfers + 9 deposits
    # + dividend + tax + sale), 5 accounts and 2 manual assets
    assert first["row_counts"]["transactions"] == 120 and first["row_counts"]["accounts"] == 5
    assert first["row_counts"]["manual_assets"] == 2 and first["last_transaction_date"] == AS_OF

    ver = run("backup_ledger.py", "verify", backup)
    assert ver["valid"] is True and ver["integrity_check"] == "ok" and ver["row_counts"] == first["row_counts"]
    assert ver["database_sha256"] == first["database_sha256"]
    # the unpacked backup holds the same data as the original
    restored = tmp_path / "restored.db"
    with gzip.open(backup, "rb") as fin, open(restored, "wb") as fout:
        shutil.copyfileobj(fin, fout)
    assert sql(restored, "SELECT SUM(CAST(amount AS REAL)) AS s FROM balances")[0]["s"] == \
        sql(demo, "SELECT SUM(CAST(amount AS REAL)) AS s FROM balances")[0]["s"]

    # three backups with --keep 2: the oldest is removed (same-second names get a counter)
    second = run("backup_ledger.py", "create", "--out", out_dir, "--keep", "2", db_path=demo)
    third = run("backup_ledger.py", "create", "--out", out_dir, "--keep", "2", db_path=demo)
    assert second["removed"] == [] and third["removed"] == [backup.name] and third["kept"] == 2
    listing = run("backup_ledger.py", "list", "--out", out_dir)
    assert [b["file"] for b in listing["backups"]] == [Path(third["backup"]).name, Path(second["backup"]).name]
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(b["file"] for b in listing["backups"])  # no temp files left
    # files that are not backups are never pruned
    (out_dir / "notes.txt").write_text("keep me")
    run("backup_ledger.py", "create", "--out", out_dir, "--keep", "1", db_path=demo)
    assert (out_dir / "notes.txt").exists() and run("backup_ledger.py", "list", "--out", out_dir)["count"] == 1


def test_backup_refusals_and_damage(demo, tmp_path):
    inside = ROOT / ".tmp" / f"test_backup_{os.getpid()}"
    try:
        out = run("backup_ledger.py", "create", "--out", inside, db_path=demo, ok=False)
        assert "inside the project" in out["error"] and not inside.exists()
        local = run("backup_ledger.py", "create", "--out", inside, "--allow-local", db_path=demo)
        assert local["local_only"] is True and len(local["warnings"]) == 2
    finally:
        shutil.rmtree(inside, ignore_errors=True)
    run("backup_ledger.py", "create", "--out", tmp_path / "b", db_path=tmp_path / "missing.db", ok=False)
    run("backup_ledger.py", "create", "--out", tmp_path / "b", "--keep", "0", db_path=demo, ok=False)
    assert not (tmp_path / "b").exists()

    good = Path(run("backup_ledger.py", "create", "--out", tmp_path / "b", db_path=demo)["backup"])
    data = good.read_bytes()
    truncated = tmp_path / "b" / "ledger-20260101T000000Z.db.gz"
    truncated.write_bytes(data[: len(data) // 2])
    assert "damaged" in run("backup_ledger.py", "verify", truncated, ok=False)["error"]
    not_gzip = tmp_path / "plain.db.gz"
    not_gzip.write_text("hello")
    run("backup_ledger.py", "verify", not_gzip, ok=False)
    not_db = tmp_path / "text.db.gz"
    with gzip.open(not_db, "wb") as f:
        f.write(b"this is not a database" * 100)
    run("backup_ledger.py", "verify", not_db, ok=False)
    other_db = tmp_path / "other.db"
    sql(other_db, "CREATE TABLE t(x)")
    with open(other_db, "rb") as fin, gzip.open(tmp_path / "other.db.gz", "wb") as fout:
        shutil.copyfileobj(fin, fout)
    assert run("backup_ledger.py", "verify", tmp_path / "other.db.gz", ok=False)["is_ledger"] is False
    run("backup_ledger.py", "verify", tmp_path / "nothing.gz", ok=False)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl binary not available")
def test_backup_encrypted_round_trip(demo, tmp_path):
    out_dir = tmp_path / "enc"
    # no passphrase configured: refused before anything is written
    assert "BACKUP_PASSPHRASE" in run("backup_ledger.py", "create", "--out", out_dir, "--encrypt", db_path=demo, ok=False)["error"]
    run("backup_ledger.py", "create", "--out", out_dir, "--encrypt", db_path=demo, ok=False, env={"BACKUP_PASSPHRASE": "short"})
    assert not out_dir.exists()
    secret = {"BACKUP_PASSPHRASE": "synthetic-test-passphrase-123"}
    made = run("backup_ledger.py", "create", "--out", out_dir, "--encrypt", db_path=demo, env=secret)
    backup = Path(made["backup"])
    assert made["encrypted"] is True and backup.name.endswith(".db.gz.enc")
    assert backup.read_bytes()[:8] == b"Salted__"                 # openssl's salted format, not gzip
    assert "synthetic-test-passphrase-123" not in json.dumps(made)
    assert [p.name for p in out_dir.iterdir()] == [backup.name]    # the unencrypted temp files are gone
    ver = run("backup_ledger.py", "verify", backup, env=secret)
    assert ver["valid"] is True and ver["row_counts"]["transactions"] == 120
    assert ver["database_sha256"] == made["database_sha256"]
    wrong = run("backup_ledger.py", "verify", backup, ok=False, env={"BACKUP_PASSPHRASE": "another-wrong-passphrase"})
    assert "passphrase" in wrong["error"]
    run("backup_ledger.py", "verify", backup, ok=False)            # no passphrase at all


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl binary not available")
def test_backup_to_a_synced_folder_must_be_encrypted(demo, tmp_path):
    secret = {"BACKUP_PASSPHRASE": "synthetic-test-passphrase-123"}
    home = tmp_path / "home"
    icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "backups"
    for folder in (icloud, home / "Library" / "CloudStorage" / "Dropbox" / "b", home / "Dropbox" / "b"):
        out = run("backup_ledger.py", "create", "--out", folder, db_path=demo, ok=False, env={"HOME": str(home)})
        assert "syncs to a cloud service" in out["error"] and not folder.exists()   # refused before writing
    made = run("backup_ledger.py", "create", "--out", icloud, "--encrypt", db_path=demo,
               env={**secret, "HOME": str(home)})
    assert made["encrypted"] is True
    # Desktop counts as synced only when iCloud keeps a Desktop folder (Desktop & Documents sync on)
    desktop = home / "Desktop" / "b"
    run("backup_ledger.py", "create", "--out", desktop, db_path=demo, env={"HOME": str(home)})
    (home / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Desktop").mkdir()
    out = run("backup_ledger.py", "create", "--out", desktop, db_path=demo, ok=False, env={"HOME": str(home)})
    assert "iCloud syncs" in out["error"]


# ---------- shared parsing ----------

def test_strict_number_parsing():
    from tools.lib import reference_util as ru
    assert ru.to_decimal("1234.50") == Decimal("1234.50")
    assert ru.to_decimal(" 7.12 % ") == Decimal("7.12")
    assert ru.to_decimal("1.234,56", decimal_comma=True) == Decimal("1234.56")
    assert ru.to_decimal(0.1) == Decimal("0.1")                   # spreadsheet float, no binary noise
    assert ru.dec_str(Decimal("1E+3")) == "1000" and ru.dec_str(Decimal("1.1000")) == "1.1000"
    for bad in ("1,234.56", "", "abc", "1e5", "12 000", None, True, float("nan")):
        with pytest.raises(ValueError):
            ru.to_decimal(bad)
    assert ru.country_code("United States") == ("US", True) and ru.country_code("nl") == ("NL", True)
    assert ru.country_code("Atlantis") == ("Atlantis", False) and ru.country_code("-") == (None, True)
    assert ru.sniff_delimiter("a;b;c\n1,5;2;3\n") == ";"


def test_every_tool_has_help_and_writes_the_run_log(demo, tmp_path):
    for tool in ("instrument.py", "fetch_fx.py", "fetch_prices.py", "import_fund_holdings.py", "manual_asset.py",
                 "goals_targets.py", "snapshot_net_worth.py", "data_quality.py", "backup_ledger.py"):
        r = subprocess.run([sys.executable, str(ROOT / "tools" / tool), "--help"], capture_output=True, text=True)
        assert r.returncode == 0 and "Usage:" in r.stdout, tool
    run("data_quality.py", "--as-of", AS_OF, db_path=demo)
    log = Path(os.environ["PLUTUS_RUN_LOG"]).read_text().strip().splitlines()
    assert json.loads(log[-1])["result"]["tool"] == "data_quality.py"
    # --db is accepted before the subcommand as well as after it
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "manual_asset.py"), "--db", str(demo), "list", "--as-of", AS_OF],
                       capture_output=True, text=True)
    assert json.loads(r.stdout)["count"] == 2


def test_wrong_arguments_are_a_json_refusal_like_any_other(demo):
    """A missing or misspelled argument used to print usage text on stderr only, so the app, the MCP server and
    the daily job saw "no result". Now it is one JSON object with ok false; the exit code stays argparse's 2."""
    for tool, args, says in (("net_worth.py", ["--nope"], "unrecognized arguments: --nope"),
                             ("cashflow.py", ["summary", "--months", "x"], "invalid int value"),     # a subcommand
                             ("fi_date.py", [], "--monthly-saving"),
                             ("radar_run.py", ["history"], "slug"),
                             ("history_check.py", [], "cmd")):                                      # its own parser
        r = subprocess.run([sys.executable, str(ROOT / "tools" / tool), *args, *([] if tool == "history_check.py"
                                                                                else ["--db", str(demo)])],
                           capture_output=True, text=True, cwd=ROOT)
        out = json.loads(r.stdout)
        assert r.returncode == 2 and out["ok"] is False and r.stderr == "", (tool, r.stderr)
        assert out["error"].startswith("wrong arguments: ") and says in out["error"]
        assert out["usage"].startswith("usage: " + tool) and out["help"].startswith(tool)
    # a refusal is not a result: nothing of it reaches the run log that vouches for figures
    log = Path(os.environ["PLUTUS_RUN_LOG"])
    assert not log.exists() or "wrong arguments" not in log.read_text()
    # --help still prints the usage and ends with 0
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "net_worth.py"), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.startswith("usage: net_worth.py")

