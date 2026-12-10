"""Tests for tools/house_index.py: the CBS existing-homes price index and the index estimate of a property.

Every expected number is worked out by hand in a comment. The index is synthetic; the CBS API is mocked.
Also covers the rule in dates.py and data_quality.py that an index estimate never counts as a valuation.
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_portfolio import NOW, Ledger, run  # noqa: E402
from tools import house_index  # noqa: E402
from tools.lib import db  # noqa: E402

SERIES = "cbs_existing_homes:NL01"


def home_ledger(tmp_path, value="400000.00", on="2025-03-15") -> Path:
    lg = Ledger(tmp_path)
    lg.conn.execute("INSERT INTO manual_assets(id, name, kind, currency, is_liability, created_at) "
                    "VALUES (1, 'Home', 'property', 'EUR', 0, ?)", (NOW,))
    lg.conn.execute("INSERT INTO manual_assets(id, name, kind, currency, is_liability, created_at) "
                    "VALUES (2, 'Home mortgage', 'mortgage', 'EUR', 1, ?)", (NOW,))
    lg.conn.execute("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_note, source_id) "
                    "VALUES (1, ?, ?, 'user_estimate', 'own estimate', ?)", (on, value, lg.src))
    lg.conn.execute("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_note, source_id) "
                    "VALUES (2, '2026-01-31', '250000.00', 'statement', 'bank', ?)", (lg.src,))
    lg.conn.commit()
    return lg.path


def csv_file(tmp_path, name, text) -> str:
    f = tmp_path / name
    f.write_text(text)
    return str(f)


MONTHLY = "period,value,status\n2025-03,100.0,\n2025-06,104.0,\n2026-02,108.5,voorlopig\n"


def rows(path, sql, *params):
    conn = db.connect(str(path))
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


# ---------- estimate ----------

def test_estimate_previews_then_writes_once_and_remembers_the_region(tmp_path):
    path = home_ledger(tmp_path)
    imp = run("house_index.py", path, "import", "--file", csv_file(tmp_path, "i.csv", MONTHLY), "--series", SERIES)
    assert (imp["added"], imp["granularity"], imp["provisional_periods"]) == (3, "month", ["2026-02"])

    prev = run("house_index.py", path, "estimate", "--asset", "Home", "--region", "NL01", "--as-of", "2026-03-10")
    # base 400000.00 on 2025-03-15 -> period 2025-03 (100.0); latest on or before 2026-03 is 2026-02 (108.5)
    # 400000.00 x 108.5 / 100.0 = 434000.00, change 34000.00, 8.50 %
    assert (prev["action"], prev["written"], prev["estimate"], prev["change"], prev["change_pct"]) == \
        ("preview", False, "434000.00", "34000.00", "8.50")
    assert prev["label"] == "estimate from a published price index, not a valuation"
    ix = prev["index"]
    assert (ix["base_period"], ix["base_index"], ix["index_period"], ix["index_value"], ix["index_period_ends"]) == \
        ("2025-03", "100.0", "2026-02", "108.5", "2026-02-28")
    assert ix["provisional_periods_used"] == ["2026-02"] and any("provisional" in w for w in prev["warnings"])
    assert any("lag" in n and "2026-02" in n for n in prev["notes"])
    for part in (SERIES, "2026-02", "2025-03", "2025-03-15", "user_estimate", "400000.00"):
        assert part in prev["source_note"]
    # a preview writes nothing: no valuation, no remembered region
    assert len(rows(path, "SELECT * FROM valuations WHERE manual_asset_id = 1")) == 1
    assert rows(path, "SELECT * FROM settings WHERE key = 'house_index_region:1'") == []

    out = run("house_index.py", path, "estimate", "--asset", "Home", "--region", "NL01", "--as-of", "2026-03-10",
              "--confirm")
    assert (out["action"], out["written"], out["estimate"]) == ("added", True, "434000.00")
    v = rows(path, "SELECT * FROM valuations WHERE manual_asset_id = 1 AND as_of = '2026-03-10'")
    assert (v[0]["value"], v[0]["method"], v[0]["source_note"]) == ("434000.00", "index_adjusted", out["source_note"])
    log = rows(path, "SELECT kind, tool, row_count FROM import_log WHERE id = ?", out["source_id"])[0]
    assert (log["kind"], log["tool"], log["row_count"]) == ("derived", "house_index.py", 1)

    # no --region: the remembered one is used; the same estimate again changes nothing
    again = run("house_index.py", path, "estimate", "--asset", "Home", "--as-of", "2026-03-10", "--confirm")
    assert (again["action"], again["index"]["region_from"]) == ("unchanged", "remembered for this asset")
    assert len(rows(path, "SELECT * FROM valuations WHERE manual_asset_id = 1")) == 2

    # CBS revises 2026-02 to 109.0 (now final): the estimate on that date is replaced, not duplicated
    rev = run("house_index.py", path, "import", "--file",
              csv_file(tmp_path, "r.csv", "period,value\n2026-02,109.0\n"), "--series", SERIES)
    assert (rev["revised"], rev["provisional_periods"]) == (1, [])
    new = run("house_index.py", path, "estimate", "--asset", "Home", "--as-of", "2026-03-10", "--confirm")
    # 400000.00 x 109.0 / 100.0 = 436000.00
    assert (new["action"], new["estimate"], new["previous_estimate_on_this_date"]["value"]) == \
        ("replaced", "436000.00", "434000.00")
    assert len(rows(path, "SELECT * FROM valuations WHERE manual_asset_id = 1")) == 2

    # a later estimate starts from the REAL valuation of 2025-03-15, never from the estimate of 2026-03-10
    later = run("house_index.py", path, "estimate", "--asset", "Home", "--as-of", "2026-03-20")
    assert (later["base_valuation"]["as_of"], later["estimate"]) == ("2025-03-15", "436000.00")


def test_quarterly_series_store_a_quarter_under_its_first_month(tmp_path):
    path = home_ledger(tmp_path, on="2025-02-10")
    run("house_index.py", path, "import", "--file",
        csv_file(tmp_path, "q.csv", "period,value\n2025-Q1,100.0\n2025-Q2,103.0\n2025KW03,106.0\n"),
        "--series", "cbs_existing_homes:PV26")
    out = run("house_index.py", path, "estimate", "--asset", "Home", "--region", "pv26", "--as-of", "2025-12-01")
    # 2025-02-10 is in Q1 (stored as 2025-01, 100.0); latest on or before 2025-12 is Q3 (2025-07, 106.0)
    # 400000.00 x 106.0 / 100.0 = 424000.00; Q3 covers up to 2025-09-30
    ix = out["index"]
    assert (out["estimate"], ix["granularity"], ix["base_period"], ix["index_period"], ix["index_period_ends"]) == \
        ("424000.00", "quarter", "2025-01", "2025-07", "2025-09-30")
    listed = run("house_index.py", path, "list")["series"][0]
    assert (listed["points"], listed["first_period"], listed["latest_period"]) == (3, "2025-01", "2025-07")
    run("house_index.py", path, "import", "--file", csv_file(tmp_path, "m.csv", "period,value\n2025-08,107.0\n"),
        "--series", "cbs_existing_homes:PV26", expect_ok=False)          # months do not mix into a quarterly series


def test_estimate_refusals(tmp_path):
    path = home_ledger(tmp_path)
    run("house_index.py", path, "import", "--file", csv_file(tmp_path, "i.csv", MONTHLY), "--series", SERIES)
    est = lambda *a, **k: run("house_index.py", path, "estimate", *a, **k)  # noqa: E731
    assert "region" in est("--asset", "Home", "--as-of", "2026-03-10", expect_ok=False)["error"]
    assert "property" in est("--asset", "Home mortgage", "--region", "NL01", "--as-of", "2026-03-10",
                             expect_ok=False)["error"]
    assert "future" in est("--asset", "Home", "--region", "NL01", "--as-of", "2999-01-01", expect_ok=False)["error"]
    assert "fetch" in est("--asset", "Home", "--region", "PV27", "--as-of", "2026-03-10", expect_ok=False)["error"]
    # as-of 2025-04-01: the latest period is 2025-03, the base's own period: nothing to move
    assert "nothing to move" in est("--asset", "Home", "--region", "NL01", "--as-of", "2025-04-01",
                                    expect_ok=False)["error"]
    # a real valuation on the as-of date is never overwritten
    run("manual_asset.py", path, "revalue", "--asset", "Home", "--value", "430000", "--method", "official_valuation",
        "--note", "WOZ letter", "--as-of", "2026-03-10")
    out = est("--asset", "Home", "--region", "NL01", "--as-of", "2026-03-10", "--confirm", expect_ok=False)
    assert "never replaces a real valuation" in out["error"]
    assert rows(path, "SELECT value, method FROM valuations WHERE as_of = '2026-03-10'") == \
        [{"value": "430000", "method": "official_valuation"}]


def test_base_valuation_older_than_the_series_is_refused(tmp_path):
    path = home_ledger(tmp_path, on="2024-12-01")                         # series starts 2025-03
    run("house_index.py", path, "import", "--file", csv_file(tmp_path, "i.csv", MONTHLY), "--series", SERIES)
    out = run("house_index.py", path, "estimate", "--asset", "Home", "--region", "NL01", "--as-of", "2026-03-10",
              expect_ok=False)
    assert "older than the index series" in out["error"]


def test_import_refuses_bad_rows_and_is_idempotent(tmp_path):
    path = home_ledger(tmp_path)
    bad = csv_file(tmp_path, "b.csv", "period,value\n2025-03,100.0\n2025 maart,101\n")
    assert "not a period" in run("house_index.py", path, "import", "--file", bad, "--series", SERIES,
                                 expect_ok=False)["error"]
    assert run("house_index.py", path, "import", "--file", bad, "--series", "Bad Name", expect_ok=False)
    good = csv_file(tmp_path, "g.csv", "period;value\n2025MM03;100.0\n")              # StatLine keys, ; delimiter
    assert run("house_index.py", path, "import", "--file", good, "--series", SERIES)["added"] == 1
    second = run("house_index.py", path, "import", "--file", good, "--series", SERIES)
    assert (second["added"], second["unchanged"]) == (0, 1)
    assert len(rows(path, "SELECT * FROM price_index")) == 1


# ---------- dates.py and data_quality.py: an estimate never counts as a valuation ----------

def test_index_estimate_never_silences_the_reminder_to_revalue(tmp_path):
    path = home_ledger(tmp_path)
    run("house_index.py", path, "import", "--file", csv_file(tmp_path, "i.csv", MONTHLY), "--series", SERIES)
    run("house_index.py", path, "estimate", "--asset", "Home", "--region", "NL01", "--as-of", "2026-03-10", "--confirm")
    out = run("dates.py", path, "list", "--as-of", "2026-03-20")
    # real valuation 2025-03-15 + 366 days = 2026-03-16, 4 days before 2026-03-20: overdue
    # (counting from the estimate of 2026-03-10 it would wrongly be 2027-03-11)
    home = [i for i in out["overdue"] if i["kind"] == "valuation_review" and i["name"] == "Home"]
    assert [(i["date"], i["days_until"]) for i in home] == [("2026-03-16", -4)]
    assert "does not count" in home[0]["note"]

    dq = run("data_quality.py", path, "--as-of", "2026-03-20")
    by = {(i["code"], i["subject"]): i for i in dq["issues"]}
    stale = by[("valuation_stale", "Home")]
    # 2025-03-15 to 2026-03-20 = 370 days
    assert (stale["data_date"], stale["days_old"], stale["severity"]) == ("2025-03-15", 370, "medium")
    est = by[("valuation_index_estimate", "Home")]
    assert (est["severity"], est["data_date"], est["real_valuation_date"]) == ("low", "2026-03-10", "2025-03-15")


def test_only_index_estimates_means_the_review_is_due_now(tmp_path):
    path = home_ledger(tmp_path)
    conn = db.connect(str(path))
    conn.execute("UPDATE valuations SET method = 'index_adjusted' WHERE manual_asset_id = 1")
    conn.commit()
    conn.close()
    out = run("dates.py", path, "list", "--as-of", "2026-03-20")
    home = [i for i in out["items"] if i["kind"] == "valuation_review" and i["name"] == "Home"]
    assert [(i["date"], i["days_until"]) for i in home] == [("2026-03-20", 0)]
    dq = run("data_quality.py", path, "--as-of", "2026-03-20")
    assert {(i["code"], i["subject"]) for i in dq["issues"]} >= {("valuation_stale", "Home"),
                                                                  ("valuation_index_estimate", "Home")}


# ---------- fetch, with the CBS API mocked ----------

class FakeCBS:
    """Answers the three GETs fetch makes, and records each request."""

    def __init__(self, data, statuses, regions=None, page=None):
        self.data, self.statuses, self.regions, self.page, self.calls = data, statuses, regions, page, []

    def __call__(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/RegioS"):
            return {"value": [{"Key": k.ljust(6), "Title": t} for k, t in self.regions.items()]}
        if url.endswith("/Perioden"):
            return {"value": [{"Key": k, "Status": s} for k, s in self.statuses.items()]}
        if url == "next-page":
            return {"value": self.page}
        rows = [{"Perioden": k, house_index.TOPIC: v} for k, v in self.data]
        return {"value": rows, **({"odata.nextLink": "next-page"} if self.page else {})}


def call_tool(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["house_index.py", *argv])
    buf = io.StringIO()
    with redirect_stdout(buf):
        try:
            house_index.main()
        except SystemExit:
            pass
    return json.loads(buf.getvalue())


def test_fetch_regional_quarters_marks_provisional_and_is_idempotent(tmp_path, monkeypatch):
    path = home_ledger(tmp_path)
    fake = FakeCBS(data=[("2025KW04", Decimal("150.2")), ("2025JJ00", Decimal("149.0")),
                         ("2026KW01", Decimal("152.0")), ("2026KW02", None)],
                   statuses={"2025KW04": "Definitief", "2025JJ00": "Definitief", "2026KW01": "Voorlopig",
                             "2026KW02": "Voorlopig"},
                   regions={"NL01": "Nederland", "PV26": "Utrecht (PV)"},
                   page=[{"Perioden": "2026KW03", house_index.TOPIC: Decimal("153.5")}])
    monkeypatch.setattr(house_index, "http_get", fake)
    out = call_tool(monkeypatch, "fetch", "--region", "pv26", "--db", str(path))
    # quarters only (the year row is skipped), the empty 2026KW02 is skipped, the second page is read
    assert (out["series"], out["table"], out["granularity"], out["region_title"]) == \
        ("cbs_existing_homes:PV26", "85792NED", "quarter", "Utrecht (PV)")
    assert (out["added"], out["periods_without_figure"], out["provisional_periods"]) == (3, 1, ["2026-01"])
    assert rows(path, "SELECT period, value FROM price_index ORDER BY period") == [
        {"period": "2025-10", "value": "150.2"}, {"period": "2026-01", "value": "152.0"},
        {"period": "2026-07", "value": "153.5"}]
    # what was sent: table paths and the region code, nothing from the ledger
    data_call = [c for c in fake.calls if c[0].endswith("/TypedDataSet")][0]
    assert data_call[1]["$filter"] == "RegioS eq 'PV26  '"
    assert all(set(p) <= {"$format", "$select", "$filter"} for _, p in fake.calls)
    log = rows(path, "SELECT kind, tool FROM import_log WHERE id = ?", out["source_id"])[0]
    assert (log["kind"], log["tool"]) == ("api", "house_index.py")

    again = call_tool(monkeypatch, "fetch", "--region", "PV26", "--db", str(path))
    assert (again["added"], again["revised"], again["unchanged"]) == (0, 0, 3)
    fake.data[0] = ("2025KW04", Decimal("150.4"))                         # CBS revises a figure
    rev = call_tool(monkeypatch, "fetch", "--region", "PV26", "--db", str(path))
    assert (rev["revised"], rev["revisions"]) == (1, [{"period": "2025-10", "from": "150.2", "to": "150.4"}])

    unknown = call_tool(monkeypatch, "fetch", "--region", "PV99", "--db", str(path))
    assert unknown["ok"] is False and "no region PV99" in unknown["error"]


def test_fetch_national_keeps_months_only(tmp_path, monkeypatch):
    path = home_ledger(tmp_path)
    fake = FakeCBS(data=[("2026MM07", Decimal("156.1")), ("2026KW02", Decimal("155.5")),
                         ("2026MM08", 156)], statuses={"2026MM08": "Voorlopig"})
    monkeypatch.setattr(house_index, "http_get", fake)
    out = call_tool(monkeypatch, "fetch", "--db", str(path))
    assert (out["series"], out["table"], out["granularity"], out["added"]) == (SERIES, "85773NED", "month", 2)
    assert out["provisional_periods"] == ["2026-08"]
    assert not any(c[0].endswith("/RegioS") for c in fake.calls)
    assert "$filter" not in [c for c in fake.calls if c[0].endswith("/TypedDataSet")][0][1]
    assert call_tool(monkeypatch, "fetch", "--region", "XX12", "--db", str(path))["ok"] is False


def test_connections_lists_the_cbs_route(tmp_path, monkeypatch):
    from tools import connections
    from tools.lib import output_delivery
    path = home_ledger(tmp_path)
    monkeypatch.setattr(output_delivery, "load_settings", lambda *a: {})
    monkeypatch.setattr(sys, "argv", ["connections.py", "--db", str(path), "--as-of", "2026-03-20"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        connections.main()
    svc = {s["service"]: s for s in json.loads(buf.getvalue())["services"]}
    cbs = svc["CBS house price index"]
    assert cbs["on"] is None and cbs["last_run"] is None and "nothing from the ledger" in cbs["what_leaves_this_mac"]
    assert "scope" in svc["MCP server"]


# ---------- valuation.holdings: staleness is measured from the latest REAL valuation ----------

def estimated_home(tmp_path) -> Path:
    """Home valued 400000.00 on 2025-03-15 (user_estimate), index estimate 434000.00 confirmed on 2026-03-10."""
    path = home_ledger(tmp_path)
    run("house_index.py", path, "import", "--file", csv_file(tmp_path, "i.csv", MONTHLY), "--series", SERIES)
    run("house_index.py", path, "estimate", "--asset", "Home", "--region", "NL01", "--as-of", "2026-03-10", "--confirm")
    return path


def test_net_worth_still_lists_the_home_as_stale_after_an_estimate(tmp_path):
    path = estimated_home(tmp_path)
    # 2026-03-20: real valuation 370 days old (> 365), estimate 10 days old -> stale; the value is the estimate
    out = run("net_worth.py", path, "--as-of", "2026-03-20", "--lines")
    home = [s for s in out["stale"] if s["label"] == "Home"]
    assert home == [{"label": "Home", "account": "Manual / Home", "data_date": "2026-03-10", "price_date": None,
                     "value_is_index_estimate": True, "real_valuation_date": "2025-03-15"}]
    line = [ln for ln in out["lines"] if ln.get("label") == "Home"][0]
    assert (line["value_base"], line["valuation_method"], line["stale"]) == ("434000.00", "index_adjusted", True)
    # 2026-03-01, before the estimate: the real valuation is 351 days old, so not stale (unchanged behaviour)
    early = run("net_worth.py", path, "--as-of", "2026-03-01")
    assert [s for s in early["stale"] if s["label"] == "Home"] == []


def test_manual_asset_list_and_health_check_keep_the_stale_valuation(tmp_path):
    path = estimated_home(tmp_path)
    ma = run("manual_asset.py", path, "list", "--as-of", "2026-03-20")
    home = [i for i in ma["items"] if i["name"] == "Home"][0]
    assert (home["stale"], home["method"], home["value_base"]) == (True, "index_adjusted", "434000.00")
    assert "Home" in ma["stale"]
    # the value in use is the estimate of 2026-03-10; the age is that of the real valuation:
    # 2025-03-15 to 2026-03-20 = 370 days (from the estimate it would wrongly be 10)
    assert (home["valued_on"], home["real_valuation_date"], home["age_days"]) == ("2026-03-10", "2025-03-15", 370)
    mortgage = [i for i in ma["items"] if i["name"] == "Home mortgage"][0]
    # a statement is a real valuation: its own date, 2026-01-31 to 2026-03-20 = 48 days (unchanged behaviour)
    assert (mortgage["valued_on"], mortgage["real_valuation_date"], mortgage["age_days"]) == ("2026-01-31", "2026-01-31", 48)
    hc = run("health_check.py", path, "--as-of", "2026-03-20")
    stale = [f for f in hc["findings"] if f["what"] == "stale_valuation"]
    # euro = the value net worth rests on: 434000.00
    assert [(f.get("subject"), f["euro"]) for f in stale] == [("Home", "434000.00")]
