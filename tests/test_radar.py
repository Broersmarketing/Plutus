"""Tests for Radars: the front-matter parser, the three check types, alert decisions, the seven starter
Radars against the synthetic demo ledger, delivery and the spending-pace probe.

Tools run as subprocesses against copies of the demo ledger (tests/fixtures/seed_demo.py, as-of 2026-09-30).
Expected values are worked out by hand from seed_demo.py in the comments. Nothing is sent for real: the
delivery tests use a fake sender or a fake tool runner.

Demo facts used below (see evals/questions.json for the full working):
  portfolio (positions only) = WLD 136 x 112 = 15232.00 + ACME 2500.00 + NLCO 3300.00 + BTC 7400.00 = 28432.00
  look-through of WLD: Rest of US 58% = 8834.56, Rest of Europe 20% = 3046.40, Acme 10% = 1523.20,
                       NL Company 2% = 304.64
  spending per month = 1142.99 fixed + groceries + dining:
      Jun 1320.79   Jul 1423.79   Aug 1486.14   Sep 1375.74
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import radar_run  # noqa: E402
from tools.lib import db as dblib  # noqa: E402
from tools.lib import radar_core as core  # noqa: E402

PY = sys.executable
AS_OF = "2026-09-30"          # a Wednesday; the Monday of that week is 2026-09-28
RADARS = ROOT / "workflows" / "radars"
STARTERS = ["allocation-drift", "budget-over", "concentration", "data-stale", "dates-due", "holding-notes", "idle-cash",
            "large-move", "note-missing", "spending-unusual", "subscriptions", "weekly-spending"]


# ---------- fixtures and helpers ----------

@pytest.fixture(autouse=True)
def private_run_log(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.delenv("PLUTUS_DB", raising=False)


@pytest.fixture(scope="session")
def demo_template(tmp_path_factory) -> Path:
    spec = importlib.util.spec_from_file_location("seed_demo", ROOT / "tests" / "fixtures" / "seed_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    path = tmp_path_factory.mktemp("radar_demo") / "demo.db"
    mod.build(str(path))
    return path


@pytest.fixture
def demo(demo_template, tmp_path) -> Path:
    path = tmp_path / "ledger.db"
    shutil.copy(demo_template, path)
    return path


@pytest.fixture
def empty(tmp_path) -> Path:
    path = tmp_path / "empty.db"
    conn = dblib.connect(str(path), must_exist=False)
    dblib.init_schema(conn)
    conn.close()
    return path


def radar(db: Path, *args: str, expect: int = 0) -> dict:
    proc = subprocess.run([PY, str(ROOT / "tools" / "radar_run.py"), *args, "--db", str(db)],
                          capture_output=True, text=True, env=os.environ.copy())
    assert proc.returncode == expect, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def sql(db: Path, statement: str, params: tuple = ()) -> list:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def add_tx(db: Path, account: int, day: str, amount: str, counterparty: str, description: str) -> None:
    sql(db, "INSERT INTO transactions(account_id, booked_date, amount, currency, kind, description, "
            "counterparty, source_id, dedupe_key) VALUES (?,?,?, 'EUR', 'cash', ?, ?, 1, ?)",
        (account, day, amount, description, counterparty, f"test-{account}-{day}-{amount}-{counterparty}"))


def write_radar(folder: Path, slug: str, front_matter: str, body: str = "# SOP\nExplain it.\n") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{slug}.md"
    path.write_text(f"---\n{front_matter.strip()}\n---\n{body}", encoding="utf-8")
    return path


def by_slug(out: dict) -> dict:
    return {r["radar"]: r for r in out["results"]}


# ---------- front matter ----------

GOOD = """
name: "Drift: test"       # a comment after a quoted value is not supported, so this is on a bare line below
enabled: true
schedule: weekly:mon
check: drift.py
args: [--basis, portfolio, "two words"]
silence_days: 14
message: "{bucket} at {actual:pct}"
find:
  - type: each
    path: outside_band
    key: [dimension, bucket]
    where: "status != within_band"
  - type: threshold
    path: basis_total
    op: "<"
    limit: 1000
    message: "Portfolio is only {value:money}"
"""


def test_front_matter_parses_the_supported_subset(tmp_path):
    front = GOOD.replace('       # a comment after a quoted value is not supported, so this is on a bare line below', "")
    r = core.load_radar(write_radar(tmp_path, "drift-test", front))
    assert r["name"] == "Drift: test" and r["enabled"] is True and r["slug"] == "drift-test"
    assert r["schedule_parsed"] == {"kind": "weekly", "weekday": 0}
    assert r["check"] == "drift.py" and r["args"] == ["--basis", "portfolio", "two words"]
    assert r["silence_days"] == 14
    each, threshold = r["find"]
    assert each["type"] == "each" and each["key"] == ["dimension", "bucket"]
    assert each["where"] == [{"field": "status", "op": "!=", "value": "within_band"}]
    assert each["message"] == "{bucket} at {actual:pct}"          # falls back to the top-level template
    assert threshold["op"] == "<" and str(threshold["limit"]) == "1000"
    assert threshold["message"] == "Portfolio is only {value:money}"


def test_the_body_below_the_front_matter_is_never_read(tmp_path):
    # the body holds lines that would be errors inside front matter (tab, unknown key, bad schedule)
    body = "# SOP\n\tindented with a tab\nschedule: every full moon\nnonsense: [unclosed\n---\nmore: text\n"
    path = write_radar(tmp_path, "body", "name: Body\nschedule: daily\ncheck: net_worth.py\n"
                                         "find:\n  - type: threshold\n    path: net_worth\n    op: \"<\"\n"
                                         "    limit: 0\n    message: \"negative\"", body)
    r = core.load_radar(path)
    assert r["schedule"] == "daily" and len(r["find"]) == 1
    assert core.read_front_matter(path)[-1][1].strip() == 'message: "negative"'


@pytest.mark.parametrize("front, needle", [
    ("name: X\nschedule: daily\ncheck: net_worth.py\ncolour: blue\nfind:\n  - type: threshold", "unknown key"),
    ("name: X\nschedule: hourly\ncheck: net_worth.py\nmessage: m\nfind:\n  - type: threshold\n    path: a\n"
     "    op: \">\"\n    limit: 1", "schedule"),
    ("name: X\nschedule: daily\ncheck: ../evil.py\nmessage: m\nfind:\n  - type: threshold\n    path: a\n"
     "    op: \">\"\n    limit: 1", "'check' must be the file name"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nargs: [--db, other.db]\nmessage: m\nfind:\n"
     "  - type: threshold\n    path: a\n    op: \">\"\n    limit: 1", "may not contain --db"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nmessage: m\nfind:\n  - type: sometimes\n    path: a",
     "type must be one of"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nmessage: m\nfind:\n  - type: threshold\n    path: a\n"
     "    op: \">\"\n    limit: many", "must be a number"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nfind:\n  - type: threshold\n    path: a\n    op: \">\"\n"
     "    limit: 1", "no message template"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nmessage: \"{a:euros}\"\nfind:\n  - type: threshold\n"
     "    path: a\n    op: \">\"\n    limit: 1", "unknown format"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nmessage: m\nfind:\n  - type: changed\n    path: a",
     "by_pct"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nmessage: m\nfind:\n  - type: each\n    path: a",
     "key"),
    ("name: X\nschedule: daily\ncheck: net_worth.py\nmessage: |\n  long text\nfind:\n  - type: each",
     "multi-line"),
    ("name: X\nschedule: daily\ncheck: radar_run.py\nargs: [triage, set, --slug, idle-cash, --fingerprint, ab,"
     " --status, dismissed]\nmessage: m\nfind:\n  - type: threshold\n    path: a\n    op: \">\"\n    limit: 1",
     "can also change the ledger"),
    ("name: X\n\tschedule: daily", "tabs"),
    ("name: \"X\nschedule: daily", "unterminated"),
    ("name: X\nname: Y", "twice"),
])
def test_front_matter_errors_are_reported_not_guessed(tmp_path, front, needle):
    with pytest.raises(core.RadarError) as e:
        core.load_radar(write_radar(tmp_path, "bad", front))
    assert needle in str(e.value)


def test_front_matter_must_be_closed(tmp_path):
    path = tmp_path / "open.md"
    path.write_text("---\nname: X\nschedule: daily\n", encoding="utf-8")
    with pytest.raises(core.RadarError, match="not closed"):
        core.load_radar(path)
    path.write_text("name: X\n", encoding="utf-8")
    with pytest.raises(core.RadarError, match="must start with"):
        core.load_radar(path)


# ---------- paths, conditions, schedule ----------

def test_dotted_paths():
    data = {"a": {"b": [{"k": "x", "v": "1.5"}, {"k": "y", "v": "2.5"}]}, "n": None, "year": [{"year": 2026, "f": 3}]}
    assert core.get_path(data, "a.b.0.v") == (True, "1.5")
    assert core.get_path(data, "a.b.-1.k") == (True, "y")
    assert core.get_path(data, "a.b.k=y.v") == (True, "2.5")
    assert core.get_path(data, "year.year=2026.f") == (True, 3)      # numbers are matched as text
    assert core.get_path(data, "n") == (True, None)                   # present but null
    assert core.get_path(data, "a.b.5.v") == (False, None)
    assert core.get_path(data, "a.b.k=z.v") == (False, None)
    assert core.get_path(data, "a.missing") == (False, None)


def test_conditions_compare_numbers_as_numbers_and_never_order_text():
    assert core.compare("10.0", ">", "9") is True                     # 10 > 9 numerically, not as text
    assert core.compare("0.10", "==", 0.1) is True
    assert core.compare(None, ">", "1") is False and core.compare(None, "<", "1") is False
    assert core.compare("high", "==", "high") is True and core.compare("high", "!=", "low") is True
    assert core.compare("high", ">", "low") is False                  # ordering text is never true
    assert core.compare(True, "==", True) is True and core.compare(None, "==", None) is True
    assert core.parse_condition("share_of_portfolio >= 0.25") == {
        "field": "share_of_portfolio", "op": ">=", "value": "0.25"}
    assert core.parse_condition('status != "within band"')["value"] == "within band"
    with pytest.raises(core.RadarError):
        core.parse_condition("status is bad")


def test_schedule_periods():
    # 2026-09-30 is a Wednesday: Mon 28, Tue 29, Wed 30; the Thursday before is the 24th
    assert core.period_start(core.parse_schedule("daily"), AS_OF) == "2026-09-30"
    assert core.period_start(core.parse_schedule("weekly:mon"), AS_OF) == "2026-09-28"
    assert core.period_start(core.parse_schedule("weekly:wed"), AS_OF) == "2026-09-30"
    assert core.period_start(core.parse_schedule("weekly:thu"), AS_OF) == "2026-09-24"
    assert core.period_start(core.parse_schedule("monthly:1"), AS_OF) == "2026-09-01"
    assert core.period_start(core.parse_schedule("monthly:15"), "2026-09-14") == "2026-08-15"
    # day 31 means the last day of a shorter month: 30 September, and 28 February 2026
    assert core.period_start(core.parse_schedule("monthly:31"), AS_OF) == "2026-09-30"
    assert core.period_start(core.parse_schedule("monthly:31"), "2026-09-29") == "2026-08-31"
    assert core.period_start(core.parse_schedule("monthly:31"), "2026-03-05") == "2026-02-28"
    assert core.period_start(core.parse_schedule("monthly:5"), "2026-01-03") == "2025-12-05"
    for bad in ("weekly", "weekly:monday", "monthly:0", "monthly:32", "yearly"):
        with pytest.raises(core.RadarError):
            core.parse_schedule(bad)


# ---------- the three check types ----------

def _radar(find: list[dict]) -> dict:
    raw = {"name": "T", "schedule": "daily", "check": "net_worth.py", "message": "m", "find": find}
    return core.validate(raw, "t")


def test_threshold_check():
    r = _radar([{"type": "threshold", "path": "runway_months", "op": ">", "limit": "12"}])
    hit = core.evaluate(r, {"runway_months": "26.2"}, None)
    assert [f["fields"] for f in hit["findings"]] == [
        {"value": "26.2", "limit": "12", "op": ">", "path": "runway_months"}]
    assert core.evaluate(r, {"runway_months": "12"}, None)["findings"] == []      # 12 is not above 12
    null = core.evaluate(r, {"runway_months": None}, None)
    assert null["findings"] == [] and "not a number" in null["notes"][0]
    with pytest.raises(core.RadarError, match="has no 'runway_months'"):        # a renamed key is an error
        core.evaluate(r, {"runway": "26.2"}, None)


def test_each_check_and_fingerprint_ignores_values():
    r = _radar([{"type": "each", "path": "rows", "key": ["dim", "bucket"], "where": "share > 0.10",
                 "fingerprint_fields": "status"}])
    rows = [{"dim": "asset_class", "bucket": "etf", "share": "0.31", "status": "above_max", "nested": {"x": 1}},
            {"dim": "asset_class", "bucket": "bond", "share": "0.05", "status": "ok"},
            {"dim": "currency", "bucket": "USD", "share": None, "status": "ok"}]      # null share: no match
    found = core.evaluate(r, {"rows": rows}, None)["findings"]
    assert [f["key"] for f in found] == ["asset_class / etf"]
    assert "nested" not in found[0]["fields"] and found[0]["fields"]["share"] == "0.31"
    fp1 = core.fingerprint(found)
    rows[0]["share"] = "0.33"                                      # same finding, different value
    fp2 = core.fingerprint(core.evaluate(r, {"rows": rows}, None)["findings"])
    rows[0]["status"] = "below_min"                                # a fingerprint field changed
    fp3 = core.fingerprint(core.evaluate(r, {"rows": rows}, None)["findings"])
    assert fp1 == fp2 and fp3 != fp1
    assert core.fingerprint([]) != fp1
    with pytest.raises(core.RadarError, match="not a list"):
        core.evaluate(r, {"rows": {"a": 1}}, None)
    with pytest.raises(core.RadarError, match="not unique"):
        core.evaluate(r, {"rows": [rows[0], dict(rows[0])]}, None)


def test_changed_check_on_one_value():
    r = _radar([{"type": "changed", "path": "net_worth", "by_pct": "5"}])
    first = core.evaluate(r, {"net_worth": "200000.00"}, None)
    assert first["findings"] == [] and first["observed"]["0"]["value"] == "200000.00"
    assert "no earlier run" in first["notes"][0]
    base = {"as_of": "2026-09-29", "observed": first["observed"]}
    # +5.0% exactly (210000) is not MORE than 5%; 210000.01 is
    assert core.evaluate(r, {"net_worth": "210000.00"}, base)["findings"] == []
    up = core.evaluate(r, {"net_worth": "210000.01"}, base)["findings"]
    assert len(up) == 1 and up[0]["fields"]["direction"] == "up"
    # 200000 -> 188000 = -12000 = -6.00%
    down = core.evaluate(r, {"net_worth": "188000.00"}, base)["findings"][0]["fields"]
    assert (down["previous"], down["current"], down["change"], down["change_pct"], down["direction"],
            down["previous_as_of"]) == ("200000.00", "188000.00", "-12000.00", "-0.0600", "down", "2026-09-29")
    # by_abs: more than 5000 in either direction
    r2 = _radar([{"type": "changed", "path": "net_worth", "by_abs": "5000"}])
    assert core.evaluate(r2, {"net_worth": "205000.00"}, base)["findings"] == []
    assert len(core.evaluate(r2, {"net_worth": "194999.99"}, base)["findings"]) == 1


def test_changed_check_per_item_and_membership():
    per_item = _radar([{"type": "changed", "over": "lines", "key": "label", "where": "type == position",
                        "path": "price", "by_pct": "10"}])
    day1 = {"lines": [{"label": "BTC", "type": "position", "price": "74000.00"},
                      {"label": "WLD", "type": "position", "price": "112.00"},
                      {"label": "Checking cash", "type": "cash", "price": None}]}
    obs = core.evaluate(per_item, day1, None)["observed"]
    assert obs["0"]["items"] == {"BTC": "74000.00", "WLD": "112.00"}
    base = {"as_of": "2026-09-30", "observed": obs}
    # BTC 74000 -> 59200 = -20.00%; WLD 112 -> 120 = +7.14% (below 10%); a new holding has no baseline
    day2 = {"lines": [{"label": "BTC", "type": "position", "price": "59200.00"},
                      {"label": "WLD", "type": "position", "price": "120.00"},
                      {"label": "NEW", "type": "position", "price": "10.00"}]}
    found = core.evaluate(per_item, day2, base)["findings"]
    assert [(f["key"], f["fields"]["change_pct"]) for f in found] == [("BTC", "-0.2000")]

    members = _radar([{"type": "changed", "over": "recurring", "key": "key"}])
    earlier = {"recurring": [{"key": "gymfit", "name": "GymFit"}, {"key": "streamco", "name": "StreamCo"}]}
    before = {"as_of": "2026-09-01", "observed": core.evaluate(members, earlier, None)["observed"]}
    now = {"recurring": [{"key": "streamco", "name": "StreamCo"}, {"key": "newsco", "name": "NewsCo"}]}
    found = core.evaluate(members, now, before)["findings"]
    assert [(f["key"], f["fields"]["change"]) for f in found] == [("gymfit", "disappeared"), ("newsco", "appeared")]
    assert found[1]["fields"]["name"] == "NewsCo"
    only_new = _radar([{"type": "changed", "over": "recurring", "key": "key", "report": "appeared"}])
    assert [f["key"] for f in core.evaluate(only_new, now, before)["findings"]] == ["newsco"]
    # after the definition is edited (another list), old observations are not compared with new ones
    edited = _radar([{"type": "changed", "over": "stopped", "key": "key"}])
    fresh = core.evaluate(edited, {"stopped": [{"key": "gymfit"}]}, before)
    assert fresh["findings"] == [] and "no earlier run" in fresh["notes"][0]


def test_message_rendering():
    fields = {"name": "Rest of US", "share": "0.3107", "value": "8834.56", "ratio": "1.3301", "none": None,
              "flag": True, "neg": "-0.2"}
    text = core.render("{name}: {share:pct} / {share:pct0} / {share:pct2} = {value:money} {result.base}; "
                       "{ratio:pct0}; {none}; {flag}; {neg:abspct}; {neg:pct}; {radar} {as_of}; {value:int}",
                       fields, {"base": "EUR"}, {"radar": "R", "as_of": AS_OF})
    # 0.3107 -> 31.07% -> 31.1% / 31% / 31.07%; 1.3301 -> 133%; 8834.56 -> 8,835 as a whole number
    assert text == ("Rest of US: 31.1% / 31% / 31.07% = 8,834.56 EUR; 133%; n/a; yes; 20.0%; -20.0%; "
                    "R 2026-09-30; 8,835")
    with pytest.raises(core.RadarError, match="no such field"):
        core.render("{missing}", fields, {}, {})


def test_alert_decision_rules():
    def run(as_of, state, fp, alerted):
        return {"as_of": as_of, "state": state, "fingerprint": fp, "alerted": alerted, "status": "ok", "run_id": 1}
    decide = radar_run.decide
    assert decide("clear", "x", 30, AS_OF, []) == (False, "nothing found")
    assert decide("triggered", "a", 30, AS_OF, [])[0] is True                       # first alert
    hist = [run("2026-09-20", "triggered", "a", True)]
    assert decide("triggered", "a", 30, AS_OF, hist)[0] is False                    # same, 10 days < 30
    assert "silent until 2026-10-20" in decide("triggered", "a", 30, AS_OF, hist)[1]
    assert decide("triggered", "b", 30, AS_OF, hist)[0] is True                     # different findings
    assert decide("triggered", "a", 10, AS_OF, hist)[0] is True                     # 10 days >= silence 10
    assert decide("triggered", "a", 0, "2026-09-20", hist)[0] is True               # 0 = every run
    cleared = [run("2026-09-25", "clear", "c", False)] + hist
    assert decide("triggered", "a", 30, AS_OF, cleared)[0] is True                  # came back after clear
    quiet = [run("2026-09-25", "triggered", "a", False)] + hist
    assert decide("triggered", "a", 30, AS_OF, quiet)[0] is False
    assert decide("failed", core.FAILED_FINGERPRINT, 30, AS_OF, hist)[0] is True    # failure after findings


# ---------- the starter Radars on the demo ledger ----------

def test_all_starter_radars_are_valid():
    assert sorted(p.stem for p in RADARS.glob("*.md")) == STARTERS
    for path in RADARS.glob("*.md"):
        r = core.load_radar(path)
        assert r["enabled"] and (ROOT / "tools" / r["check"]).is_file()
        assert len(path.read_text(encoding="utf-8").split("\n---\n", 1)[1].strip()) > 200   # has an SOP body


def test_starter_radars_run_green_on_the_demo_ledger_and_stay_silent_when_rerun(demo):
    listing = radar(demo, "list", "--as-of", AS_OF)
    assert listing["count"] == 12 and listing["invalid"] == 0 and listing["due"] == 12
    periods = {r["radar"]: r["period_start"] for r in listing["radars"]}
    assert periods["data-stale"] == "2026-09-30" and periods["concentration"] == "2026-09-28"
    assert periods["idle-cash"] == "2026-09-01"

    out = radar(demo, "run-due", "--as-of", AS_OF)
    assert (out["ran"], out["failed"], out["undelivered"]) == (12, 0, 0)
    res = by_slug(out)
    assert all(r["status"] == "ok" for r in res.values())
    # Two standing facts of the demo ledger trigger; the other seven are clear (no budgets, no date within 30 days).
    assert sorted(s for s, r in res.items() if r["triggered"]) == ["concentration", "idle-cash"]
    assert out["alerts"] == 2

    # Concentration, shares of the 28432.00 portfolio after look-through, limit 10% from the targets table:
    #   Rest of US 8834.56 = 31.07%; Bitcoin 7400.00 = 26.03%; Acme 2500.00 + 1523.20 = 4023.20 = 14.15%;
    #   NL Company 3300.00 + 304.64 = 3604.64 = 12.68%; Rest of Europe 3046.40 = 10.71%
    assert res["concentration"]["message"].splitlines() == [
        "Radar: Concentration (data as of 2026-09-30)",
        "5 findings:",
        "- Rest of US is 31.1% of the portfolio (8,834.56 EUR); the limit is 10.0%",
        "- Bitcoin is 26.0% of the portfolio (7,400.00 EUR); the limit is 10.0%",
        "- Acme Corp is 14.2% of the portfolio (4,023.20 EUR); the limit is 10.0%",
        "- NL Company NV is 12.7% of the portfolio (3,604.64 EUR); the limit is 10.0%",
        "- Rest of Europe is 10.7% of the portfolio (3,046.40 EUR); the limit is 10.0%",
        "To have this explained, ask the agent about the 'concentration' Radar.",
    ]
    # Idle cash: 14106.64 + 22700.00 = 36806.64; average spending Apr-Sep 8425.44 / 6 = 1404.24; 26.2 months > 12
    assert ("Liquid cash of 36,806.64 EUR covers 26.2 months of spending (average 1,404.24 a month); "
            "this Radar's limit is 12 months") in res["idle-cash"]["message"]
    # the 'changed' Radars only record a starting point on their first run
    assert res["large-move"]["notes"] and res["subscriptions"]["notes"]
    assert sql(demo, "SELECT COUNT(*), SUM(triggered), SUM(alerted) FROM radar_runs") == [(12, 2, 2)]

    # Same day again: nothing is due, nothing is stored twice.
    again = radar(demo, "run-due", "--as-of", AS_OF)
    assert again["ran"] == 0 and len(again["skipped"]) == 12
    assert sql(demo, "SELECT COUNT(*) FROM radar_runs") == [(12,)]

    # Forcing one: still triggered, but the fingerprint is unchanged so there is no second alert.
    forced = radar(demo, "run", "concentration", "--as-of", AS_OF)
    assert forced["triggered"] is True and forced["alert"] is False and forced["message"] is None
    assert forced["fingerprint"] == res["concentration"]["fingerprint"]
    assert "silent until 2026-10-30" in forced["alert_reason"]            # 30 September + 30 days
    assert sql(demo, "SELECT triggered, alerted FROM radar_runs WHERE slug='concentration' ORDER BY id") == [
        (1, 1), (1, 0)]

    # Next day: only the daily Radars are due. The weekly ones wait for Monday 5 October.
    nxt = radar(demo, "run-due", "--as-of", "2026-10-01")
    assert sorted(by_slug(nxt)) == ["data-stale", "idle-cash", "large-move"]   # idle-cash: new month, day 1
    assert nxt["alerts"] == 0                                                   # idle-cash: same finding
    monday = radar(demo, "run-due", "--as-of", "2026-10-05")
    assert sorted(by_slug(monday)) == ["allocation-drift", "budget-over", "concentration", "data-stale", "dates-due",
                                       "holding-notes", "large-move", "note-missing", "spending-unusual", "subscriptions",
                                       "weekly-spending"]
    assert monday["alerts"] == 0 and monday["failed"] == 0


def test_allocation_drift_triggers_on_a_seeded_change_only(demo):
    # ETF share = 15232.00 / 28432.00 = 53.57%, inside the seeded band 50%-70%: silent.
    first = radar(demo, "run", "allocation-drift", "--as-of", AS_OF)
    assert (first["state"], first["alert"], first["finding_count"]) == ("clear", False, 0)
    # Seeded change: raise the lower edge of the band to 55%. 53.57% is now below it.
    sql(demo, "UPDATE targets SET min_value = '0.55' WHERE dimension = 'asset_class' AND bucket = 'etf'")
    hit = radar(demo, "run", "allocation-drift", "--as-of", AS_OF)
    assert (hit["state"], hit["alert"], hit["finding_count"]) == ("triggered", True, 1)
    assert hit["findings"][0]["key"] == "asset_class / etf"
    assert hit["findings"][0]["message"] == ("asset_class 'etf' is 53.6% of the portfolio (below_min); "
                                             "band 55.0% to 70.0%, target 60.0%")
    # Nothing changed since: found again, not alerted again.
    same = radar(demo, "run", "allocation-drift", "--as-of", "2026-10-01")
    assert (same["state"], same["alert"]) == ("triggered", False)
    # Band restored: clear. Broken again later: alerts again although the fingerprint is the old one.
    sql(demo, "UPDATE targets SET min_value = '0.50' WHERE dimension = 'asset_class' AND bucket = 'etf'")
    assert radar(demo, "run", "allocation-drift", "--as-of", "2026-10-02")["state"] == "clear"
    sql(demo, "UPDATE targets SET min_value = '0.55' WHERE dimension = 'asset_class' AND bucket = 'etf'")
    back = radar(demo, "run", "allocation-drift", "--as-of", "2026-10-03")
    assert back["alert"] is True and back["fingerprint"] == hit["fingerprint"]
    assert "back after a clear run" in back["alert_reason"]


def test_data_stale_triggers_when_a_price_goes_missing(demo):
    assert radar(demo, "run", "data-stale", "--as-of", AS_OF)["state"] == "clear"
    sql(demo, "DELETE FROM prices WHERE instrument_id = 4")           # BTC has no price at all any more
    hit = radar(demo, "run", "data-stale", "--as-of", AS_OF)
    assert (hit["state"], hit["alert"]) == ("triggered", True)
    assert [f["key"] for f in hit["findings"]] == ["price_missing / BTC"]
    assert hit["findings"][0]["message"].startswith("BTC: no price on or before 2026-09-30")
    assert radar(demo, "run", "data-stale", "--as-of", AS_OF)["alert"] is False


def test_subscriptions_reports_a_price_change_a_new_and_a_stopped_charge(demo):
    base = radar(demo, "run", "subscriptions", "--as-of", AS_OF)
    assert base["state"] == "clear" and len(base["notes"]) == 3        # first run: baseline only
    # Seeded changes in October: StreamCo goes from 13.99 to 15.99; rent and gym continue as before.
    add_tx(demo, 1, "2026-10-01", "-1100.00", "Demo Landlord BV", "Rent")
    add_tx(demo, 1, "2026-10-03", "-15.99", "StreamCo", "STREAMCO subscription")
    add_tx(demo, 1, "2026-10-05", "-29.00", "GymFit", "GYMFIT membership")
    hit = radar(demo, "run", "subscriptions", "--as-of", "2026-10-06")
    assert (hit["state"], hit["alert"], hit["compared_with"]) == ("triggered", True, AS_OF)
    assert [f["message"] for f in hit["findings"]] == [
        "StreamCo changed price: from 13.99 to 15.99 EUR (monthly, last charged 2026-10-03)"]
    # Same day again: same finding, no second alert. The day after: compared with the 6th, nothing changed.
    assert radar(demo, "run", "subscriptions", "--as-of", "2026-10-06")["alert"] is False
    assert radar(demo, "run", "subscriptions", "--as-of", "2026-10-07")["state"] == "clear"

    # GymFit is not charged in November or December: by 2026-12-31 it is 87 days since 5 October,
    # more than 1.5 monthly intervals, so it moves to the stopped list. Rent and StreamCo continue.
    for month in ("11", "12"):
        add_tx(demo, 1, f"2026-{month}-01", "-1100.00", "Demo Landlord BV", "Rent")
        add_tx(demo, 1, f"2026-{month}-03", "-15.99", "StreamCo", "STREAMCO subscription")
    # and a new monthly charge appears: NewsCo 9.50 in October, November and December (3 occurrences)
    for month in ("10", "11", "12"):
        add_tx(demo, 1, f"2026-{month}-08", "-9.50", "NewsCo", "NEWSCO digital")
    late = radar(demo, "run", "subscriptions", "--as-of", "2026-12-31")
    assert sorted(f["message"] for f in late["findings"]) == [
        "GymFit seems to have stopped: last charge of 29.00 EUR on 2026-10-05",
        "New recurring charge: NewsCo, 9.50 EUR monthly (about 114.00 a year)",      # 12 x 9.50
    ]
    assert late["alert"] is True


def test_large_move_reports_a_price_jump_since_the_previous_run(demo):
    assert radar(demo, "run", "large-move", "--as-of", AS_OF)["state"] == "clear"
    # Seeded change: BTC closes at 59200.00 on 1 October = 74000.00 x 0.80, a fall of exactly 20%.
    # Net worth falls by 0.1 x 14800 = 1480.00 on 228607.98 = 0.65%: below the 5% limit, no second finding.
    sql(demo, "INSERT INTO prices(instrument_id, date, close, currency, source_id) "
              "VALUES (4, '2026-10-01', '59200.00', 'EUR', 1)")
    hit = radar(demo, "run", "large-move", "--as-of", "2026-10-01")
    assert (hit["state"], hit["alert"], hit["finding_count"]) == ("triggered", True, 1)
    assert hit["findings"][0]["key"] == "Spot / BTC"
    assert hit["findings"][0]["message"] == (
        "BTC price moved down 20.0% since 2026-09-30: from 74000.00 to 59200.00 EUR; "
        "the holding is now worth 5,920.00 EUR")
    # Run again for the same day: still compared with 30 September, same finding, no second alert.
    again = radar(demo, "run", "large-move", "--as-of", "2026-10-01")
    assert (again["state"], again["alert"], again["compared_with"]) == ("triggered", False, AS_OF)
    # The day after, with no new price: compared with 1 October, nothing moved.
    assert radar(demo, "run", "large-move", "--as-of", "2026-10-02")["state"] == "clear"


def test_weekly_spending_triggers_on_an_unusual_month(demo):
    # September 1375.74 against the average of Aug 1486.14, Jul 1423.79, Jun 1320.79 = 4230.72 / 3 = 1410.24:
    # ratio 0.9755, below 1.25.
    assert radar(demo, "run", "weekly-spending", "--as-of", AS_OF)["state"] == "clear"
    # Seeded change: one extra payment of 500.00 on 20 September. 1875.74 / 1410.24 = 1.3301 -> 133%.
    add_tx(demo, 1, "2026-09-20", "-500.00", "Garage Demo", "Car repair")
    hit = radar(demo, "run", "weekly-spending", "--as-of", AS_OF)
    assert (hit["state"], hit["alert"]) == ("triggered", True)
    assert hit["findings"][0]["message"] == (
        "Spending so far in 2026-09 is 1,875.74 EUR: 133% of the usual 1,410.24 by day 30 of the month "
        "(average of the previous 3 months)")


def test_spending_pace_probe_numbers(demo, empty):
    # Month end: 30 September is compared with 31 August, 31 July and 30 June (full months).
    end = radar(demo, "probe", "spending-pace", "--as-of", AS_OF)
    assert [(m["month"], m["through"], m["spending_to_date"]) for m in end["previous_months"]] == [
        ("2026-08", "2026-08-31", "1486.14"), ("2026-07", "2026-07-31", "1423.79"),
        ("2026-06", "2026-06-30", "1320.79")]
    assert (end["spending_to_date"], end["average_to_date"], end["difference"], end["ratio"]) == (
        "1375.74", "1410.24", "-34.50", "0.9755")
    # Mid month, the 11th: rent (1st), StreamCo (3rd), GymFit (5th) and groceries (10th) are in; dining
    # (12th) is not. Sep 1142.99 + 171.45 = 1314.44; Aug 1142.99 + 193.15 = 1336.14;
    # Jul 1142.99 + 185.60 = 1328.59; Jun 1142.99 + 177.80 = 1320.79. Average 3985.52 / 3 = 1328.51.
    # 1314.44 / 1328.51 = 0.9894; difference -14.07.
    mid = radar(demo, "probe", "spending-pace", "--as-of", "2026-09-11")
    assert (mid["spending_to_date"], mid["average_to_date"], mid["difference"], mid["ratio"]) == (
        "1314.44", "1328.51", "-14.07", "0.9894")
    assert mid["day_of_month"] == 11 and mid["months_used"] == 3
    # January 2026: December only holds opening balances and November nothing, so one month is left out
    # at a time from the old end. As of 2026-02-28: Jan 1142.99 + 182.40 + 64.00 = 1389.39 is the only
    # earlier month with spending. Feb = 1142.99 + 175.10 = 1318.09; ratio 1318.09 / 1389.39 = 0.9487.
    feb = radar(demo, "probe", "spending-pace", "--as-of", "2026-02-28")
    assert (feb["months_used"], feb["average_to_date"], feb["ratio"]) == (1, "1389.39", "0.9487")
    # Empty ledger: nothing to compare with, ratio null, and the Radar is clear with a note (not failed).
    nothing = radar(empty, "probe", "spending-pace", "--as-of", AS_OF)
    assert (nothing["spending_to_date"], nothing["months_used"], nothing["ratio"]) == ("0.00", 0, None)


def test_empty_ledger_runs_every_radar_without_failing(empty):
    out = radar(empty, "run-due", "--as-of", AS_OF)
    assert (out["ran"], out["failed"], out["triggered"], out["alerts"]) == (12, 0, 0, 0)
    res = by_slug(out)
    assert "not a number" in res["idle-cash"]["notes"][0]            # runway is null without spending
    assert "not a number" in res["weekly-spending"]["notes"][0]


# ---------- failures are reported, never skipped ----------

FAILING = """
name: Broken check
schedule: daily
check: drift.py
args: [--basis, bogus]
silence_days: 30
message: "{bucket}"
find:
  - type: each
    path: outside_band
    key: bucket
"""


def test_a_failing_check_tool_is_a_failed_run_with_its_own_alert(demo, tmp_path):
    folder = tmp_path / "radars"
    path = write_radar(folder, "broken-check", FAILING)
    out = radar(demo, "run", "broken-check", "--radars-dir", str(folder), "--as-of", AS_OF)
    assert (out["status"], out["state"], out["triggered"], out["alert"]) == ("failed", "failed", False, True)
    assert out["message"].startswith("Radar: Broken check could not run (as of 2026-09-30).")
    assert "drift.py" in out["error"]
    assert sql(demo, "SELECT triggered, alerted FROM radar_runs WHERE slug = 'broken-check'") == [(0, 1)]
    # still failing the next day: run again by run-due (a failed run does not close the period), one alert only
    due = radar(demo, "run-due", "--radars-dir", str(folder), "--as-of", "2026-10-01")
    assert (due["ran"], due["failed"], due["alerts"]) == (1, 1, 0)
    # fixed: runs clear. Broken again: a new alert.
    path.write_text(path.read_text().replace("bogus", "portfolio"), encoding="utf-8")
    assert radar(demo, "run", "broken-check", "--radars-dir", str(folder), "--as-of", "2026-10-02")["state"] == "clear"
    path.write_text(path.read_text().replace("portfolio", "bogus"), encoding="utf-8")
    assert radar(demo, "run", "broken-check", "--radars-dir", str(folder), "--as-of", "2026-10-03")["alert"] is True


def test_broken_definitions_and_misfitting_results_are_failed_runs(demo, tmp_path):
    folder = tmp_path / "radars"
    write_radar(folder, "bad-file", "name: Bad\nschedule: daily\ncheck: net_worth.py\ncolour: blue")
    write_radar(folder, "bad-path", "name: Bad path\nschedule: daily\ncheck: net_worth.py\nmessage: m\n"
                                    "find:\n  - type: threshold\n    path: networth\n    op: \">\"\n    limit: 1")
    write_radar(folder, "bad-template", "name: Bad template\nschedule: daily\ncheck: net_worth.py\n"
                                        "message: \"{no_such_field}\"\nfind:\n  - type: threshold\n"
                                        "    path: net_worth\n    op: \">\"\n    limit: 1")
    write_radar(folder, "no-tool", "name: No tool\nschedule: daily\ncheck: does_not_exist.py\nmessage: m\n"
                                   "find:\n  - type: threshold\n    path: a\n    op: \">\"\n    limit: 1")
    write_radar(folder, "off", "name: Off\nenabled: false\nschedule: daily\ncheck: net_worth.py\nmessage: m\n"
                               "find:\n  - type: threshold\n    path: net_worth\n    op: \">\"\n    limit: 1")
    listing = radar(demo, "list", "--radars-dir", str(folder), "--as-of", AS_OF)
    # bad-file and no-tool are invalid (a Radar may only run a known read-only tool); 'off' is disabled
    assert listing["invalid"] == 2 and listing["due"] == 2
    out = radar(demo, "run-due", "--radars-dir", str(folder), "--as-of", AS_OF)
    res = by_slug(out)
    assert sorted(res) == ["bad-file", "bad-path", "bad-template", "no-tool"]
    assert out["failed"] == 4 and out["alerts"] == 4
    assert out["skipped"] == [{"radar": "off", "reason": "disabled"}]
    assert "unknown key" in res["bad-file"]["error"]
    assert "has no 'networth'" in res["bad-path"]["error"]
    assert "no_such_field" in res["bad-template"]["error"]
    assert "read-only tools" in res["no-tool"]["error"]
    assert all(r["message"].startswith("Radar: ") and "could not run" in r["message"] for r in res.values())
    # the same day again: every one is tried again or noted, none alerts twice
    again = radar(demo, "run-due", "--radars-dir", str(folder), "--as-of", AS_OF)
    assert again["alerts"] == 0 and {"radar": "bad-file", "reason": "broken definition, already reported today"} \
        in again["skipped"]
    # a disabled Radar can still be run by name; an unknown name is an error, not a stored run
    assert radar(demo, "run", "off", "--radars-dir", str(folder), "--as-of", AS_OF)["state"] == "triggered"
    missing = radar(demo, "run", "nope", "--radars-dir", str(folder), expect=1)
    assert missing["ok"] is False and "no Radar 'nope'" in missing["error"]
    assert sql(demo, "SELECT COUNT(*) FROM radar_runs WHERE slug = 'nope'") == [(0,)]


def test_history_and_dry_run(demo):
    dry = radar(demo, "run", "idle-cash", "--as-of", AS_OF, "--dry-run")
    assert dry["triggered"] is True and dry["run_id"] is None and dry["dry_run"] is True
    assert sql(demo, "SELECT COUNT(*) FROM radar_runs") == [(0,)]
    radar(demo, "run", "idle-cash", "--as-of", AS_OF)
    radar(demo, "run", "idle-cash", "--as-of", "2026-10-01")
    hist = radar(demo, "history", "idle-cash")
    assert hist["count"] == 2
    assert [(r["as_of"], r["triggered"], r["alerted"]) for r in hist["runs"]] == [
        ("2026-10-01", True, False), ("2026-09-30", True, True)]      # newest first
    assert hist["runs"][0]["findings"][0]["key"] == "runway_months"
    assert radar(demo, "history", "nope", expect=1)["ok"] is False



# ---------- triage (the inbox) ----------

def test_triage_marks_one_finding_set_and_never_changes_alerting(demo):
    first = radar(demo, "run", "idle-cash", "--as-of", AS_OF)
    assert first["triggered"] is True and first["alert"] is True
    box = radar(demo, "triage", "list")
    assert box["counts"] == {"new": 1, "kept": 0, "dismissed": 0, "adviser": 0} and box["total"] == 1
    item = box["items"][0]
    assert (item["radar"], item["name"], item["status"], item["runs"], item["fingerprint"]) == (
        "idle-cash", "Idle cash", "new", 1, first["fingerprint"])
    out = radar(demo, "triage", "set", "--slug", "idle-cash", "--fingerprint", first["fingerprint"], "--status", "dismissed")
    assert (out["previous"], out["status"], out["changed"]) == ("new", "dismissed", True)
    sql(demo, "UPDATE radar_triage SET noted_at = '2026-09-30T00:00:00Z'")    # noted before the next run
    # the next run finds the same thing: the alert decision is the one it would be without the mark
    again = radar(demo, "run", "idle-cash", "--as-of", "2026-10-01")
    assert again["alert"] is False and again["alert_reason"].startswith("same findings as the alert on 2026-09-30")
    item = radar(demo, "triage", "list", "--status", "dismissed")["items"][0]
    assert (item["runs"], item["first_found"], item["last_found"], item["found_again_since_noted"]) == (
        2, AS_OF, "2026-10-01", True)
    assert radar(demo, "triage", "list", "--status", "new")["items"] == []
    assert [r["triage"] for r in radar(demo, "history", "idle-cash")["runs"]] == ["dismissed", "dismissed"]
    listed = {r["radar"]: r for r in radar(demo, "list", "--as-of", "2026-10-01")["radars"]}
    assert listed["idle-cash"]["last_run"]["triage"] == "dismissed"
    # the same status again changes nothing; 'new' removes the mark
    assert radar(demo, "triage", "set", "--slug", "idle-cash", "--fingerprint", first["fingerprint"],
                 "--status", "dismissed")["changed"] is False
    radar(demo, "triage", "set", "--slug", "idle-cash", "--fingerprint", first["fingerprint"], "--status", "new")
    assert sql(demo, "SELECT COUNT(*) FROM radar_triage") == [(0,)]
    # only a fingerprint of a stored run that found something can be marked
    for fp in ("0" * 32, "not-a-fingerprint", first["fingerprint"].upper()):
        assert radar(demo, "triage", "set", "--slug", "idle-cash", "--fingerprint", fp, "--status", "kept",
                     expect=1)["ok"] is False
    assert radar(demo, "triage", "set", "--slug", "data-stale", "--fingerprint", first["fingerprint"], "--status", "kept",
                 expect=1)["ok"] is False


def test_triage_works_on_a_ledger_made_before_the_inbox_existed(demo):
    first = radar(demo, "run", "idle-cash", "--as-of", AS_OF)
    sql(demo, "DROP TABLE radar_triage")
    assert radar(demo, "triage", "list")["items"][0]["status"] == "new"           # no table: everything is new
    assert radar(demo, "history", "idle-cash")["runs"][0]["triage"] == "new"
    radar(demo, "triage", "set", "--slug", "idle-cash", "--fingerprint", first["fingerprint"], "--status", "adviser")
    assert sql(demo, "SELECT slug, status FROM radar_triage") == [("idle-cash", "adviser")]   # created on first use


# ---------- alert text and delivery ----------

LEAKY = """
name: Leaky
schedule: daily
check: net_worth.py
args: [--lines]
message: "{label} at {account_ref} holds {value_base:money}"
find:
  - type: each
    path: lines
    key: label
    where: "label == Checking cash"
"""


def test_alert_text_never_contains_account_references(demo, tmp_path):
    folder = tmp_path / "radars"
    write_radar(folder, "leaky", LEAKY)
    out = radar(demo, "run", "leaky", "--radars-dir", str(folder), "--as-of", AS_OF)
    # net_worth.py prints the masked reference **************0001; even that is removed
    assert out["findings"][0]["message"] == "Checking cash at [account] holds 14,106.64"
    assert "0001" not in out["message"] and "[account]" in out["message"]
    stored = sql(demo, "SELECT message, result_json FROM radar_runs WHERE slug = 'leaky'")[0]
    assert "0001" not in stored[0] and "NL00DEMO" not in stored[1]
    conn = dblib.connect(str(demo))
    text = radar_run.scrub(conn, "paid from NL00DEMO0000000001, broker DEMO-BRK-1, card 1234 5678 9012 3456, "
                                 "IBAN NL91 ABNA 0417 1643 00, on 2026-09-30 for 1,234.56")
    conn.close()
    assert text == ("paid from [account], broker [account], card ************3456, "
                    "IBAN **************4300, on 2026-09-30 for 1,234.56")


def run_main(monkeypatch, capsys, argv, deliver_fn):
    """radar_run.main in-process with a fake sender. Returns (exit code, output)."""
    code = 0
    try:
        radar_run.main(argv, deliver_fn=deliver_fn)
    except SystemExit as e:
        code = e.code
    return code, json.loads(capsys.readouterr().out)


def test_send_delivers_each_alert_once_and_retries_when_undelivered(demo, monkeypatch, capsys):
    sent = []

    def ok_sender(subject, text, dry_run=False):
        sent.append((subject, text, dry_run))
        return {"delivered": not dry_run, "dry_run": dry_run, "channels": [{"channel": "email", "sent": True}]}

    def broken_sender(subject, text, dry_run=False):
        return {"delivered": False, "dry_run": dry_run, "channels": [], "error": "smtp down"}

    base = ["--db", str(demo), "--as-of", AS_OF]
    # dry run: the sender is called in dry-run mode, nothing is stored
    code, out = run_main(monkeypatch, capsys, ["run", "idle-cash", "--send", "--dry-run", *base], ok_sender)
    assert code == 0 and sent[-1][2] is True and sql(demo, "SELECT COUNT(*) FROM radar_runs") == [(0,)]
    # the sender fails: stored as undelivered, exit code 1, and not counted as alerted
    code, out = run_main(monkeypatch, capsys, ["run", "idle-cash", "--send", *base], broken_sender)
    assert code == 1 and out["status"] == "undelivered" and out["delivery"]["error"] == "smtp down"
    assert sql(demo, "SELECT alerted FROM radar_runs WHERE slug = 'idle-cash'") == [(0,)]
    # run-due tries it again (an undelivered run does not close the period) and now it goes out
    sent.clear()
    code, out = run_main(monkeypatch, capsys, ["run-due", "--send", *base], ok_sender)
    assert code == 0 and out["undelivered"] == 0 and out["alerts"] == 2
    subjects = sorted(s for s, _, _ in sent)
    assert subjects == ["Plutus Radar: Concentration", "Plutus Radar: Idle cash"]
    assert all(text.startswith("Radar: ") for _, text, _ in sent)
    # nothing is sent twice
    sent.clear()
    code, out = run_main(monkeypatch, capsys, ["run", "idle-cash", "--send", *base], ok_sender)
    assert code == 0 and out["alert"] is False and sent == []
    # without --send the sender is never called and the alert counts as seen
    code, out = run_main(monkeypatch, capsys, ["run", "data-stale", *base], broken_sender)
    assert code == 0 and out["delivery"] is None


def test_deliver_uses_the_send_tools_and_never_passes_a_recipient(tmp_path):
    calls = []

    def fake_runner(tool, args, timeout=0):
        calls.append((tool, list(args), Path(args[args.index("--body-file") + 1]).read_text()))
        return {"sent": "--dry-run" not in args, "ok": True}, None

    env = tmp_path / ".env"
    env.write_text("")
    none = radar_run.deliver("S", "text", env_path=env, runner=fake_runner)
    assert none["delivered"] is False and "no alert channel is configured" in none["error"] and calls == []

    env.write_text("ALERT_EMAIL_TO=owner@example.invalid\nSMTP_HOST=smtp.example.invalid\n"
                   "TELEGRAM_BOT_TOKEN=123:abc\nTELEGRAM_CHAT_ID=42\n")
    out = radar_run.deliver("Subject line", "Radar: text", env_path=env, runner=fake_runner)
    assert out["delivered"] is True and [c["channel"] for c in out["channels"]] == ["email", "telegram"]
    assert [c[0] for c in calls] == ["send_email.py", "send_telegram.py"]
    assert calls[0][1][:2] == ["--subject", "Subject line"] and calls[0][2] == "Radar: text"
    flat = " ".join(a for _, args, _ in calls for a in args)
    assert "example.invalid" not in flat and "123:abc" not in flat and "42" not in calls[1][1]
    calls.clear()
    dry = radar_run.deliver("S", "t", dry_run=True, env_path=env, runner=fake_runner)
    assert dry["delivered"] is False and all("--dry-run" in args for _, args, _ in calls)

    # one channel failing is fine as long as another delivers; all failing is an error
    def half(tool, args, timeout=0):
        return (None, "send_email.py: connection refused") if tool == "send_email.py" else ({"sent": True}, None)
    out = radar_run.deliver("S", "t", env_path=env, runner=half)
    assert out["delivered"] is True and out["channels"][0]["error"] == "send_email.py: connection refused"
    out = radar_run.deliver("S", "t", env_path=env, runner=lambda *a: (None, "down"))
    assert out["delivered"] is False and out["error"] == "down; down"


def test_real_send_tools_refuse_cleanly_without_configuration(tmp_path):
    # The real send tools read the project's .env. When that file configures no channel (the state of
    # this repository), deliver() reports it without calling them. Skipped if the owner has set one up.
    from tools.lib import output_delivery
    if any(not output_delivery.missing(output_delivery.load_settings(), keys)
           for _, keys in radar_run.CHANNELS.values()):
        pytest.skip("a real alert channel is configured in .env; not touching it from a test")
    out = radar_run.deliver("S", "text")
    assert out["delivered"] is False and out["channels"] == []
