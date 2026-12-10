"""Tests for tools/fetch_fund_holdings.py: look-through data from State Street and Vanguard.

The network is replaced by a stand-in that answers in the layout of the real sites. Every file and figure is
synthetic. The demo ledger (tests/fixtures/seed_demo.py) has one ETF: WLD, Demo World ETF, ISIN IE00DEMO0001,
with its own look-through set on 2026-09-30.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_reference import _seed_module, run  # noqa: E402
from tools import fetch_fund_holdings as ffh  # noqa: E402
from tools.lib import db  # noqa: E402

ISIN = "IE00DEMO0001"


@pytest.fixture
def demo(tmp_path) -> Path:
    path = tmp_path / "ledger" / "demo.db"
    path.parent.mkdir()
    _seed_module().build(str(path))
    return path


def ssga_xlsx(isin: str = ISIN, as_of: str = "02-Oct-2026", rows=None) -> bytes:
    """A holdings file in State Street's layout: preamble, header, holdings, a futures line, a disclaimer."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "holdings"
    for line in [["Fund Name:", "Demo World ETF"], ["ISIN:", isin], ["Ticker Symbol:", "WLD NA"],
                 ["Holdings As Of:", as_of], [],
                 ["ISIN", "SEDOL", "Security Name", "Currency", "Number of Shares", "Percent of Fund",
                  "Trade Country Name", "Local Price", "Sector Classification", "Industry Classification",
                  "Base Market Value"],
                 *(rows if rows is not None else [
                     ["US0000DEMO01", "1", "Acme Corp", "USD", 10, 60.5, "United States", 1,
                      "Information Technology", "Software", 1],
                     ["NL0000DEMO01", "2", "NL Company NV", "EUR", 10, 39.5, "Netherlands", 1, "Financials",
                      "Banks", 1]]),
                 ["Unassigned", "Unassigned", "EURO STOXX 50 Dec26", "EUR", 1, "-", "None", 1, "Unassigned",
                  "Unassigned", 1],
                 [],
                 ["Marketing communication. Past performance does not guarantee future results."]]:
        ws.append(line)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


SSGA_LIST = {"data": {"funds": {"etfs": {"datas": [
    {"fundFilter": "WLD-NA", "fundTicker": "WLD NA^", "keywords": "Demo World ETF, WLD, WLD NA, IE00DEMO0001, Core"},
    {"fundFilter": "OTHR-GY", "fundTicker": "OTHR GY", "keywords": "Other ETF, OTHR, IE00OTHER001"},
    {"fundFilter": "", "keywords": "No file, IE00NOFILE01"}]}}}}


class Sites:
    """Stand-in for both issuers. Each attribute is what that request answers; `calls` records the requests."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.ssga_list = (200, json.dumps(SSGA_LIST).encode())
        self.ssga_files = {"wld-na": (200, ssga_xlsx())}
        self.vanguard_funds = {}               # ISIN -> list of profiles
        self.vanguard_pages = {}               # (portId, lastItemKey) -> holdings block

    def __call__(self, method, url, *, params=None, body=None, headers=None):
        self.calls.append((method, url, params, body))
        if url == ffh.SSGA_LIST:
            assert params == ffh.SSGA_LIST_PARAMS
            return self.ssga_list
        if url.startswith("https://www.ssga.com/library-content/"):
            slug = url.rsplit("holdings-daily-emea-en-", 1)[1].removesuffix(".xlsx")
            return self.ssga_files.get(slug, (404, b"<html>not found</html>"))
        if url == ffh.VANGUARD:
            assert method == "POST" and headers == ffh.VANGUARD_HEADERS
            v = body["variables"]
            if body["query"].startswith("query Fund"):
                profiles = [p for i in v["isins"] for p in self.vanguard_funds.get(i, [])]
                return 200, json.dumps({"data": {"funds": [{"profile": p} for p in profiles]}}).encode()
            block = self.vanguard_pages[(v["portIds"][0], v["lastItemKey"])]
            return 200, json.dumps({"data": {"borHoldings": [{"holdings": block}]}}).encode()
        raise AssertionError(f"unexpected request {method} {url}")

    def hosts(self) -> list[str]:
        return [c[1].split("/")[2] for c in self.calls]


def fund_rows(conn, as_of: str) -> dict:
    return {r["constituent_key"]: r for r in conn.execute(
        "SELECT * FROM fund_holdings WHERE fund_instrument_id = 1 AND as_of = ?", (as_of,))}


def wld(conn):
    return conn.execute("SELECT * FROM instruments WHERE symbol = 'WLD'").fetchone()


# ---------- State Street ----------

def test_state_street_fund_is_found_by_isin_checked_saved_and_loaded(demo):
    sites = Sites()
    imports = demo.parent / "imports"
    conn = db.connect(str(demo))
    out = ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=sites)
    assert out["errors"] == [] and out["not_supported"] == []
    f = out["funds"][0]
    # the list maps IE00DEMO0001 to the file slug wld-na; 'Holdings As Of: 02-Oct-2026' is the date
    assert (f["fund"], f["issuer"], f["status"], f["holdings_date"]) == ("WLD", "State Street", "loaded", "2026-10-02")
    assert f["url"].endswith("holdings-daily-emea-en-wld-na.xlsx")
    # 60.5 + 39.5 = 100; the futures line has weight '-' and the disclaimer none: both skipped
    assert (f["constituents"], f["weight_sum_pct"], f["gap_pct_points"], f["skipped_count"]) == (2, "100.0000", "0.0000", 2)
    assert f["file"] == "statestreet_wld_holdings_2026-10-02.xlsx"
    assert (imports / f["file"]).read_bytes() == sites.ssga_files["wld-na"][1]
    rows = fund_rows(conn, "2026-10-02")
    assert Decimal(rows["US0000DEMO01"]["weight"]) == Decimal("0.605")       # 60.5% as a fraction
    assert (rows["US0000DEMO01"]["country"], rows["US0000DEMO01"]["sector"]) == ("US", "Information Technology")
    assert (rows["NL0000DEMO01"]["country"], Decimal(rows["NL0000DEMO01"]["weight"])) == ("NL", Decimal("0.395"))
    log = conn.execute("SELECT * FROM import_log WHERE id = ?", (f["source_id"],)).fetchone()
    assert log["tool"] == "fetch_fund_holdings.py" and log["ref"] == f["file"] and f["url"] in log["note"]
    assert len(fund_rows(conn, "2026-09-30")) == 5                             # the seed's own set is untouched
    assert sites.hosts() == ["www.ssga.com", "www.ssga.com"]                  # the list, then the file; no Vanguard
    assert out["sent"] == ["ssga.com: the public list of State Street's European ETFs",
                           "ssga.com: the holdings file wld-na"]

    logs = conn.execute("SELECT COUNT(*) AS n FROM import_log").fetchone()["n"]
    again = ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=sites)
    assert again["funds"][0]["status"] == "unchanged" and again["funds"][0]["source_id"] is None
    assert again["funds"][0]["file"] is None
    assert conn.execute("SELECT COUNT(*) AS n FROM import_log").fetchone()["n"] == logs
    assert sorted(p.name for p in imports.iterdir()) == ["statestreet_wld_holdings_2026-10-02.xlsx"]
    conn.close()


def test_state_street_refusals_store_and_save_nothing(demo):
    imports = demo.parent / "imports"
    conn = db.connect(str(demo))

    other = Sites()
    other.ssga_files["wld-na"] = (200, ssga_xlsx(isin="IE00OTHER001"))
    out = ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=other)
    assert out["funds"] == [] and out["errors"][0]["error"] == \
        "State Street's file is for ISIN IE00OTHER001, not IE00DEMO0001"

    gap = Sites()                              # one holding of 60.5%: 39.5 points short of 100
    gap.ssga_files["wld-na"] = (200, ssga_xlsx(rows=[["US0000DEMO01", "1", "Acme Corp", "USD", 10, 60.5,
                                                      "United States", 1, "Information Technology", "Software", 1]]))
    out = ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=gap)
    err = out["errors"][0]
    assert err["error"].startswith("weights add up to 60.5000%, not 100%") and err["gap_pct_points"] == "39.5000"

    undated = Sites()
    undated.ssga_files["wld-na"] = (200, ssga_xlsx(as_of="soon"))
    assert "no readable holdings date" in ffh.fetch_all(conn, [wld(conn)], imports=imports,
                                                        transport=undated)["errors"][0]["error"]

    html = Sites()                             # a page instead of the file (a moved URL answers 200 with HTML)
    html.ssga_files["wld-na"] = (200, b"<html>moved</html>")
    assert ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=html)["errors"][0]["error"] == \
        "State Street did not return an XLSX file"

    missing = Sites()
    missing.ssga_files = {}
    assert ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=missing)["errors"][0]["error"] == \
        "State Street holdings file: HTTP 404"

    dry = ffh.fetch_all(conn, [wld(conn)], imports=imports, dry_run=True, transport=Sites())
    assert (dry["funds"][0]["status"], dry["funds"][0]["file"], dry["funds"][0]["source_id"]) == ("checked", None, None)

    assert conn.execute("SELECT COUNT(*) AS n FROM fund_holdings WHERE as_of <> '2026-09-30'").fetchone()["n"] == 0
    assert not imports.exists()
    conn.close()


# ---------- Vanguard ----------

def vanguard_item(name, isin, weight, kind, country, sector, day="2026-09-30"):
    return {"securityLongDescription": name, "issuerName": name, "isin": isin, "securityType": kind,
            "gicsSectorDescription": sector, "bloombergIsoCountry": country, "marketValuePercentage": weight,
            "effectiveDate": day}


def vanguard_sites(day2="2026-09-30") -> Sites:
    sites = Sites()
    sites.ssga_list = (200, json.dumps({"data": {"funds": {"etfs": {"datas": []}}}}).encode())
    sites.vanguard_funds[ISIN] = [{"portId": "9999", "fundFullName": "Demo World UCITS ETF (USD) Accumulating",
                                   "identifiers": [{"altIdCode": "CUSP", "altIdValue": "X"},
                                                   {"altIdCode": "ISIN", "altIdValue": ISIN}]}]
    # two pages: 70.25 + 0.75 on the first, 29.00 on the second = 100.00
    sites.vanguard_pages[("9999", None)] = {"totalHoldings": 3, "lastItemKey": "k1", "items": [
        vanguard_item("Acme Corp", "US0000DEMO01", 70.25, "EQ.STOCK", "US", "Information Technology"),
        vanguard_item("US Dollar", None, 0.75, "CRNY", "US", None)]}
    sites.vanguard_pages[("9999", "k1")] = {"totalHoldings": 3, "lastItemKey": None, "items": [
        vanguard_item("Big Japan KK", "JP0000DEMO01", 29.0, "EQ.STOCK", "JP", "Industrials", day2)]}
    return sites


def test_vanguard_fund_is_looked_up_by_isin_and_all_pages_are_loaded(demo):
    sites = vanguard_sites()
    imports = demo.parent / "imports"
    conn = db.connect(str(demo))
    out = ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=sites)
    assert out["errors"] == []
    f = out["funds"][0]
    # 2026-09-30 already holds the seed's own set, so the issuer's set replaces it as one set
    assert (f["issuer"], f["port_id"], f["status"], f["holdings_date"]) == ("Vanguard", "9999", "replaced", "2026-09-30")
    assert (f["constituents"], f["weight_sum_pct"], f["without_isin"]) == (3, "100.0000", 1)
    assert f["file"] == "vanguard_wld_holdings_2026-09-30.json"
    saved = json.loads((imports / f["file"]).read_text())
    assert saved["isin"] == ISIN and saved["port_id"] == "9999" and len(saved["holdings"]) == 3
    rows = fund_rows(conn, "2026-09-30")
    assert set(rows) == {"US0000DEMO01", "JP0000DEMO01", "US DOLLAR"}
    assert Decimal(rows["US0000DEMO01"]["weight"]) == Decimal("0.7025")
    assert (rows["US DOLLAR"]["asset_class"], Decimal(rows["US DOLLAR"]["weight"])) == ("cash", Decimal("0.0075"))
    assert (rows["JP0000DEMO01"]["asset_class"], rows["JP0000DEMO01"]["country"]) == ("equity", "JP")
    queries = [c[3] for c in sites.calls if c[1] == ffh.VANGUARD]
    assert queries[0]["variables"] == {"isins": [ISIN]}
    assert [q["variables"]["lastItemKey"] for q in queries[1:]] == [None, "k1"]
    assert out["sent"][1:] == [f"vanguard.co.uk: ISIN {ISIN}", "vanguard.co.uk: the holdings of fund 9999"]
    conn.close()


def test_vanguard_refusals_and_funds_nobody_lists(demo):
    imports = demo.parent / "imports"
    conn = db.connect(str(demo))
    two_dates = vanguard_sites(day2="2026-08-31")
    assert ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=two_dates)["errors"][0]["error"] == \
        "Vanguard's holdings do not carry one date (2026-08-31, 2026-09-30)"

    short = vanguard_sites()
    short.vanguard_pages[("9999", None)]["totalHoldings"] = 4
    short.vanguard_pages[("9999", "k1")]["totalHoldings"] = 4
    assert ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=short)["errors"][0]["error"] == \
        "Vanguard: 3 of 4 holdings received"

    wrong = vanguard_sites()                   # Vanguard answers with a share class of another ISIN
    wrong.vanguard_funds[ISIN][0]["identifiers"][1]["altIdValue"] = "IE00OTHER001"
    out = ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=wrong)
    assert out["funds"] == [] and out["not_supported"][0]["fund"] == "WLD"

    offline = vanguard_sites()
    offline.ssga_list = (0, b"ConnectionError")
    offline.vanguard_funds = {}
    reason = ffh.fetch_all(conn, [wld(conn)], imports=imports, transport=offline)["not_supported"][0]["reason"]
    assert reason.endswith("(State Street could not be checked: State Street fund list: network error (ConnectionError))")

    no_isin = dict(wld(conn))
    no_isin["isin"] = None
    out = ffh.fetch_all(conn, [no_isin], imports=imports, transport=Sites())
    assert out["not_supported"][0]["reason"].startswith("no ISIN in the ledger") and out["sent"] == []

    seed = fund_rows(conn, "2026-09-30")
    assert len(seed) == 5 and not imports.exists()     # nothing replaced, nothing saved
    conn.close()


# ---------- the command line, the importer and the connections overview ----------

def test_command_line_refuses_a_fund_that_is_not_an_etf(demo):
    out = run("fetch_fund_holdings.py", "--fund", "ACME", db_path=demo, ok=False)
    assert out["error"] == "ACME is a equity, not an etf or fund"
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "fetch_fund_holdings.py"), "--help"],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "State Street" in r.stdout


def test_importer_reads_a_state_street_file_without_named_columns(demo, tmp_path):
    f = tmp_path / "holdings-daily-emea-en-wld-na.xlsx"
    f.write_bytes(ssga_xlsx())
    out = run("import_fund_holdings.py", "--fund", "WLD", "--file", f, "--as-of", "2026-10-02", db_path=demo)
    assert out["status"] == "loaded" and out["constituents"] == 2
    assert out["columns_used"] == {"name": "Security Name", "isin": "ISIN", "weight": "Percent of Fund",
                                   "country": "Trade Country Name", "sector": "Sector Classification"}


def test_connections_lists_the_fund_holdings_route(demo, monkeypatch):
    from tools import connections
    from tools.lib import output_delivery
    monkeypatch.setattr(output_delivery, "load_settings", lambda *a: {})
    monkeypatch.setattr(sys, "argv", ["connections.py", "--db", str(demo), "--as-of", "2026-09-30"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        connections.main()
    svc = {s["service"]: s for s in json.loads(buf.getvalue())["services"]}
    route = svc["Fund holdings from State Street and Vanguard"]
    assert route["on"] is None and route["last_run"] is None and "no amounts" in route["what_leaves_this_mac"]
