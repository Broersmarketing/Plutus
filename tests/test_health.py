"""tools/health_check.py (blind spots), tools/today.py (what matters today) and the daily digest.

Small hand-built ledgers in a temp folder; every expected number is worked out by hand in a comment.
The tools are run as scripts, the way the agent and the daily job run them.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_insight import Story  # noqa: E402
from tests.test_portfolio import run  # noqa: E402
from tools.lib import db  # noqa: E402

AS_OF = "2026-03-31"
IBAN = "NL00TEST0123456789"


def story(tmp_path: Path) -> Path:
    """Checking 10000.00 (account number IBAN); a broker with XXA 10 x 100 = 1000.00 and YYB 30 x 100 =
    3000.00 (portfolio 4000.00); a position limit of 50%; a car last valued 455 days before AS_OF; 500.00 of
    spending without a category; one fee of 12.50. No cash target, no allocation target, no budgets."""
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.conn.execute("UPDATE accounts SET ext_ref = ? WHERE id = 1", (IBAN,))
    lg.account(2, "Broker")
    lg.instrument(1, "XXA")
    lg.instrument(2, "YYB")
    lg.balance(1, AS_OF, "10000.00")
    lg.balance(2, AS_OF, "0.00")
    lg.position(2, 1, AS_OF, "10", "800.00")
    lg.position(2, 2, AS_OF, "30", "2400.00")
    lg.price(1, "2026-03-30", "90.00")             # XXA 90 -> 100: +11.1%
    lg.price(1, AS_OF, "100.00")
    lg.price(2, "2026-03-30", "100.00")            # YYB unchanged: no move
    lg.price(2, AS_OF, "100.00")
    lg.target("position", "*", hi="0.50")
    lg.asset(1, "Car", "vehicle")
    lg.valuation(1, "2024-12-31", "8000.00")      # 2024-12-31 -> 2026-03-31 = 365 + 90 = 455 days: over a year
    lg.spend(1, "2026-02-10", "-200.00")          # no category
    lg.spend(1, "2026-03-10", "-300.00")          # no category
    lg.spend(1, "2026-03-12", "-40.00", category="Food")
    lg.tx(2, "2026-03-15", "-12.50", "fee")
    return lg.done()


def add_run(path: Path, slug: str, as_of: str, state: str, fp: str, findings: int = 1) -> None:
    conn = db.connect(str(path))
    data = {"status": "failed" if state == "failed" else "ok", "state": state, "data_as_of": as_of,
            "error": "the check tool exited with code 1" if state == "failed" else None,
            "findings": [{"check": 0, "type": "each", "key": f"k{i}", "message": f"{slug} finding {i}",
                          "fields": {}} for i in range(findings if state == "triggered" else 0)]}
    conn.execute("INSERT INTO radar_runs(slug, run_at, as_of, result_json, fingerprint, triggered, alerted, message) "
                 "VALUES (?,?,?,?,?,?,0,NULL)", (slug, "2026-03-31T06:30:00Z", as_of, json.dumps(data), fp,
                                                 int(state == "triggered")))
    conn.commit()
    conn.close()


def mark(path: Path, slug: str, fp: str, status: str) -> None:
    conn = db.connect(str(path))
    conn.execute("INSERT INTO radar_triage(slug, fingerprint, status, noted_at) VALUES (?,?,?,?)",
                 (slug, fp, status, "2026-03-31T07:00:00Z"))
    conn.commit()
    conn.close()


def quiet(tmp_path: Path) -> Path:
    """Only a checking account with a fresh balance and one categorised payment: nothing to say."""
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.balance(1, AS_OF, "1000.00")
    lg.spend(1, "2026-03-05", "-50.00", category="Food")
    return lg.done()


# ---------- health_check ----------

def test_findings_are_ordered_by_euro_and_missing_inputs_are_named(tmp_path):
    path = story(tmp_path)
    out = run("health_check.py", path, "--as-of", AS_OF)
    got = [(f["what"], f["euro"]) for f in out["findings"]]
    assert got == [
        ("stale_valuation", "8000.00"),     # the car's value, last set 455 days ago
        ("concentration", "1000.00"),       # YYB 3000.00 - 0.50 x 4000.00
        ("uncategorised", "500.00"),        # 200.00 + 300.00 without a category (the 40.00 has one)
        ("fees", "12.50"),                  # the one fee transaction
    ]
    assert [f["rank"] for f in out["findings"]] == [1, 2, 3, 4]
    conc = out["findings"][1]
    assert conc["tool"] == "allocation.py concentration" and conc["subject"] == "YYB Corp (YYB)"
    assert conc["field"] == "positions_above_threshold.key=YYB CORP.total_value"     # no ISIN: keyed by name
    assert conc["basis"] == "total_value 3000.00 - limit 0.50 x portfolio_value 4000.00" and conc["as_of"] == AS_OF
    assert "75.0% of the portfolio" in conc["description"] and "EUR 1,000.00 above your limit of 50.0%" in conc["description"]
    car = out["findings"][0]
    assert car["as_of"] == "2024-12-31" and "455 days ago" in car["description"]
    unc = out["findings"][2]
    assert unc["figures"]["months"] == ["2026-02", "2026-03"] and unc["field"] == "total.uncategorised.spending"
    assert out["largest"]["what"] == "stale_valuation"
    reasons = {n["what"]: n["reason"] for n in out["not_checked"]}
    assert set(reasons) == {"idle_cash", "drift", "over_budget"}       # never skipped silently
    assert "no cash target" in reasons["idle_cash"] and "no allocation targets" in reasons["drift"]
    assert "no budgets" in reasons["over_budget"]
    # the old valuation and the uncategorised rows are findings, not repeated as data gaps
    assert not any(g["code"] in ("valuation_stale", "uncategorised") for g in out["data_gaps"])
    assert out["complete"] is True and out["tools_failed"] == []
    for word in ("buy", "sell"):                                       # a gap is described, never a trade
        assert all(word not in f["description"].lower() for f in out["findings"])


def test_no_owner_limit_means_concentration_is_not_checked_and_totals_has_no_names(tmp_path):
    path = story(tmp_path)
    conn = db.connect(str(path))
    conn.execute("DELETE FROM targets")
    conn.commit()
    conn.close()
    out = run("health_check.py", path, "--as-of", AS_OF, "--level", "totals")
    assert [f["what"] for f in out["findings"]] == ["stale_valuation", "uncategorised"]
    assert [(w["what"], w["count"]) for w in out["withheld_at_this_level"]] == [("fees", 1)]   # counted only
    assert any(n["what"] == "concentration" and "no position limit" in n["reason"] for n in out["not_checked"])
    text = json.dumps(out)
    for name in ("XXA", "YYB", "Car", "Checking", "Broker", "TestBroker", IBAN[-4:]):
        assert name not in text, name
    assert out["findings"][0]["description"].startswith("A manual asset (vehicle) was last valued on 2024-12-31")


def test_stale_data_comes_first_as_data_gaps(tmp_path):
    path = story(tmp_path)
    # 2026-06-30: 91 days after the last balance (limit 35) and the last prices (limit 7)
    out = run("health_check.py", path, "--as-of", "2026-06-30")
    codes = [g["code"] for g in out["data_gaps"]]
    assert "account_stale" in codes and "price_stale" in codes
    gap = next(g for g in out["data_gaps"] if g["code"] == "account_stale")
    assert gap["data_date"] == AS_OF and gap["tool"] == "data_quality.py" and gap["days_old"] == 91


# ---------- today ----------

def test_today_ranks_now_items_then_euro_then_later_and_leaves_dismissed_out(tmp_path):
    path = story(tmp_path)
    add_run(path, "alpha", AS_OF, "triggered", "a" * 32)
    mark(path, "alpha", "a" * 32, "dismissed")                  # dismissed: left out
    add_run(path, "beta", AS_OF, "triggered", "0" * 32)         # an earlier run today: replaced by the next one
    add_run(path, "beta", AS_OF, "triggered", "b" * 32, findings=2)
    mark(path, "beta", "b" * 32, "kept")                        # kept: shown, with its status
    add_run(path, "gamma", AS_OF, "failed", "c" * 32)           # could not run: shown first
    add_run(path, "delta", AS_OF, "clear", "d" * 32)            # found nothing: not shown
    add_run(path, "eps", "2026-03-30", "triggered", "e" * 32)   # yesterday's: not today's result
    add_run(path, "zeta", AS_OF, "triggered", "f" * 32)         # no mark: new
    mark(path, "zeta", "9" * 32, "dismissed")                   # a mark on another fingerprint does not count
    run("dates.py", path, "add", "--name", "Insurance renewal", "--date", "2026-04-03")   # in 3 days
    run("dates.py", path, "add", "--name", "Tax return", "--date", "2026-04-10")          # in 10 days
    out = run("today.py", path, "--as-of", AS_OF, "--radars-dir", str(tmp_path / "no_radars"))
    got = [(i["kind"], i.get("radar") or i["euro"] or i["date"]) for i in out["items"]]
    assert got == [
        ("radar", "gamma"),               # now: could not run
        ("radar", "zeta"),                # now: new
        ("radar", "beta"),                # now: kept
        ("date", "2026-01-01"),           # now: passed (the car's valuation review, a year after 2024-12-31)
        ("date", "2026-04-03"),           # now: within 7 days
        ("finding", "8000.00"),           # by amount: the car
        ("finding", "1000.00"),           # YYB above the limit
        ("finding", "500.00"),            # uncategorised (top 3 findings: the 12.50 fee is not among them)
        ("move", "100.00"),               # XXA 90 -> 100: 1000.00 x (100 - 90) / 100
        ("date", "2026-04-10"),           # later: in 10 days
    ]
    beta = next(i for i in out["items"] if i.get("radar") == "beta")
    assert beta["status"] == "kept" and beta["finding_count"] == 2 and "[kept]" in beta["description"]
    assert next(i for i in out["items"] if i.get("radar") == "zeta")["status"] == "new"
    assert out["counts"]["radar_dismissed_left_out"] == 1 and out["nothing_today"] is False
    move = next(i for i in out["items"] if i["kind"] == "move")
    assert move["change_pct"] == "0.1111" and move["previous_date"] == "2026-03-30" and move["date"] == AS_OF
    for it in out["items"]:                                     # every line has its date and its source
        assert it["date"] and it["source"] and it["rank"] == out["items"].index(it) + 1
    assert out["news"] is True


def test_a_quiet_day_is_silent(tmp_path):
    path = quiet(tmp_path)
    out = run("today.py", path, "--as-of", AS_OF)
    assert out["nothing_today"] is True and out["items"] == [] and out["data_gaps"] == []
    assert out["news"] is False and out["complete"] is True
    hc = run("health_check.py", path, "--as-of", AS_OF)
    assert hc["findings"] == [] and hc["largest"] is None
    assert {n["what"] for n in hc["not_checked"]} >= {"concentration", "idle_cash", "drift", "over_budget"}


def job(**over) -> dict:
    """What tools/schedule.py status says after a run in which every step worked, 6 hours ago."""
    base = {"job_file_installed": True, "found": True, "stale": False, "age_hours": 6.0,
            "last_run": {"end": "2026-03-31T06:30:00Z", "ok": True,
                         "steps": [{"name": "fetch_fx", "status": "ok", "error": None},
                                   {"name": "radars", "status": "ok", "error": None}]}}
    return {**base, **over}


def test_the_brief_says_when_the_system_itself_cannot_refresh_check_or_tell_you(tmp_path):
    """A daily job that fails, or alerts that reach nobody, make every other line older than it looks. Found on
    the owner's own setup: 55 runs in a row ended 'failed' at delivery and nothing anywhere said so."""
    from tools import today
    healthy = {"job": job(), "alert_channel": True, "price_source": True}
    assert today.system_lines(healthy, [], AS_OF, True) == []
    # the last run failed at two steps and there is nowhere to send an alert: the failed steps come first
    failed = job(last_run={"end": "2026-03-31T06:30:00Z", "ok": False, "steps": [
        {"name": "fetch_fx", "status": "failed", "error": "could not reach the ECB: ConnectionError"},
        {"name": "snapshot_net_worth", "status": "ok", "error": None},
        {"name": "radars", "status": "failed", "error": "3 Radar alert(s) could not be delivered"}]})
    lines = today.system_lines({"job": failed, "alert_channel": False, "price_source": True}, [], AS_OF, True)
    assert [(x["code"], x["severity"], x.get("step")) for x in lines] == [
        ("job_step_failed", "high", "fetch_fx"), ("job_step_failed", "high", "radars"), ("no_alert_channel", "medium", None)]
    assert lines[1]["description"] == ("The last daily run (2026-03-31) failed at the step radars: 3 Radar alert(s) "
                                       "could not be delivered.")
    assert all(x["date"] == AS_OF and x["source"] for x in lines)
    # without names (--level totals) a failed step is named, its error text is not: an error can quote a name
    bare = today.system_lines({"job": failed, "alert_channel": True, "price_source": True}, [], AS_OF, False)
    assert [x["description"] for x in bare] == ["The last daily run (2026-03-31) failed at the step fetch_fx.",
                                                "The last daily run (2026-03-31) failed at the step radars."]
    # a job that stopped: its last run is from 2026-03-28, the status says 78.5 hours ago; the line carries both
    stopped = today.system_lines({"job": job(stale=True, age_hours=78.5, last_run={"end": "2026-03-28T06:30:00Z", "steps": []}),
                                  "alert_channel": True, "price_source": True}, [], AS_OF, True)
    assert [(x["code"], x["date"], x["age_hours"]) for x in stopped] == [("job_not_running", "2026-03-28", 78.5)]
    # never installed, never ran
    never = today.system_lines({"job": {"job_file_installed": False, "found": False, "stale": True, "last_run": None},
                                "alert_channel": True, "price_source": True}, [], AS_OF, True)
    assert [x["code"] for x in never] == ["job_not_installed", "job_never_ran"]
    # no price source is only said when prices are in fact stale or missing: it explains a gap, it is not a nag
    off = {"job": job(), "alert_channel": True, "price_source": False}
    assert today.system_lines(off, [{"code": "account_stale"}], AS_OF, True) == []
    assert [x["code"] for x in today.system_lines(off, [{"code": "price_stale"}], AS_OF, True)] == ["no_price_source"]

    # in the brief itself: only for today (the job is a fact about now), and then the day is not silent
    path = quiet(tmp_path)
    past = run("today.py", path, "--as-of", AS_OF)                  # AS_OF is not the day the test runs
    assert past["system_checked"] is False and past["system"] == [] and past["nothing_today"] is True
    conn = db.connect(str(path))
    state = {"job": failed, "alert_channel": False, "price_source": False}
    now = today.build(conn, str(path), AS_OF, today=AS_OF, system_fn=lambda: state)
    assert now["system_checked"] is True and now["counts"]["system"] == 3 and now["nothing_today"] is False
    assert now["items"] == [] and now["data_gaps"] == []            # nothing else to say, and still not silent
    assert now["news"] is False     # the job sends its own failure alert: the daily summary is not sent again for it
    fine = today.build(conn, str(path), AS_OF, today=AS_OF, system_fn=lambda: healthy)
    assert fine["system"] == [] and fine["nothing_today"] is True


def test_bad_arguments_are_refused(tmp_path):
    path = quiet(tmp_path)
    assert "--move-pct" in run("today.py", path, "--move-pct", "lots", expect_ok=False)["error"]
    assert "--as-of" in run("health_check.py", path, "--as-of", "2026-02-31", expect_ok=False)["error"]


# ---------- the daily digest ----------

def test_daily_digest_is_sent_once_on_a_day_with_news_and_not_on_a_quiet_day(tmp_path):
    from tools import digest
    (tmp_path / "busy").mkdir()
    (tmp_path / "still").mkdir()
    busy = story(tmp_path / "busy")
    add_run(busy, "gamma", AS_OF, "failed", "c" * 32)
    still = quiet(tmp_path / "still")
    env = tmp_path / "d.env"
    env.write_text("DIGEST=weekly,daily\n")
    sent = []

    def deliver(subject, text, dry_run):
        sent.append((subject, text))
        return {"delivered": True, "channels": [{"channel": "telegram", "sent": True}]}

    def due(path, as_of=AS_OF):
        conn = db.connect(str(path))
        try:
            out = digest.cmd_run_due(conn, argparse.Namespace(as_of=as_of, send=True), str(path), deliver, env)
            return out, {d["kind"]: d for d in out["digests"]}
        finally:
            conn.close()

    out, by_kind = due(busy)
    assert out["enabled"] == ["weekly", "daily"] and by_kind["daily"]["status"] == "sent"
    subject, text = next(s for s in sent if "daily" in s[0])
    assert subject == f"Plutus daily: what matters on {AS_OF}"
    lines = text.splitlines()
    assert lines[0] == f"Plutus daily: what matters on {AS_OF}"
    # built at level totals: no names of instruments or assets, no prices, moves only counted
    assert lines[2].startswith("1. Radar 'gamma' could not run") and f"[{AS_OF}, radar_runs id" in lines[2]
    assert lines[3].startswith("2. PASSED 2026-01-01: a valuation review (valuation review) [2026-01-01, dates.py")
    assert lines[4].startswith("3. 1 holding(s) moved by 5% or more since the price before")
    assert lines[5].startswith("4. A manual asset (vehicle) was last valued on 2024-12-31") and "EUR 8,000.00" in lines[5]
    assert "[2024-12-31, manual_asset.py list (items.id=1.value_base) via health_check.py]" in lines[5]
    for name in ("Car", "XXA", "YYB", "Checking", "Broker", "100.00", "90.00", "3,000.00"):
        assert name not in text, name
    assert IBAN not in text and IBAN[-10:] not in text
    n = len(sent)
    assert due(busy)[1]["daily"]["status"] == "already sent" and len(sent) == n
    out, by_kind = due(still)
    assert by_kind["daily"]["status"] == "not sent: nothing new today" and out["undelivered"] == 0
    assert all("daily" not in s[0] for s in sent[n:])
    conn = db.connect(str(still))
    assert db.get_setting(conn, "digest.last_daily") is None
    conn.close()


def test_daily_digest_show_prints_the_ranked_list(tmp_path):
    path = story(tmp_path)
    assert "Car" not in run("digest.py", path, "show", "daily", "--as-of", AS_OF)["text"]   # totals by default
    out = run("digest.py", path, "show", "daily", "--as-of", AS_OF, "--level", "full")
    assert (out["from"], out["to"]) == (AS_OF, AS_OF) and out["send_blocker"] is None and out["level"] == "full"
    lines = out["text"].splitlines()
    assert lines[2].startswith("1. PASSED 2026-01-01: Car (valuation review)")
    assert lines[3].startswith("2. Car was last valued on 2024-12-31")


@pytest.mark.parametrize("tool", ["health_check.py", "today.py"])
def test_radars_may_run_the_new_tools(tool):
    from tools.lib import radar_core
    assert tool in radar_core.READ_ONLY_CHECKS


def test_recurring_charges_price_changes_and_budgets(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.balance(1, AS_OF, "500.00")
    for n, (d, amount) in enumerate([("2025-12-20", "-10.00"), ("2026-01-20", "-10.00"), ("2026-02-20", "-10.00"),
                                     ("2026-03-20", "-12.00")], start=1):
        lg.conn.execute("INSERT INTO transactions(account_id, booked_date, amount, currency, kind, counterparty, "
                        "category_id, category_source, source_id, dedupe_key) VALUES (1,?,?,'EUR','cash','StreamX',"
                        "4,'manual',?,?)", (d, amount, lg.src, db.dedupe_key("rec", n)))
    lg.spend(1, "2026-03-12", "-40.00", category="Food")
    path = lg.done()
    run("budget.py", path, "set", "--category", "Food", "--monthly", "30")
    out = run("health_check.py", path, "--as-of", AS_OF)
    got = [(f["what"], f["euro"]) for f in out["findings"]]
    assert got == [
        ("recurring", "144.00"),               # StreamX, monthly, last amount 12.00: 12 x 12.00 a year
        ("recurring_price_change", "24.00"),   # 10.00 -> 12.00 on 2026-03-20: 2.00 x 12 charges a year
        ("over_budget", "10.00"),              # Food: 40.00 spent against 30.00
    ]
    change = out["findings"][1]
    assert change["as_of"] == "2026-03-20" and "StreamX went from 10.00 to 12.00 EUR on 2026-03-20" in change["description"]
    assert "over_budget" not in {n["what"] for n in out["not_checked"]}


def test_totals_level_gives_no_per_holding_figure(tmp_path):
    from tests.fixtures import seed_demo
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    hc = run("health_check.py", path, "--as-of", "2026-09-30", "--level", "totals")
    td = run("today.py", path, "--as-of", "2026-09-30", "--level", "totals", "--move-pct", "3")
    text = json.dumps([hc, td])
    # per-holding figures of the demo (seed_demo.py): BTC 0.1 x 74000 = 7400.00 (26.03%), Rest of US
    # 0.58 x 15232.00 = 8834.56 (31.07%), its excess 8834.56 - 2843.20 = 5991.36, ACME 2500.00 / 4023.20,
    # NLCO 3604.64, overlap 7627.84, BTC move 300.00, ACME move 89.29, prices 74000 / 71000 / 280 / 270,
    # fees 13.00, recurring 13715.88 / 1142.99 / 1100.00 / 29.00 / 13.99 a year or month
    for figure in ("7400.00", "7,400.00", "0.2603", "26.0%", "8834.56", "8,834.56", "0.3107", "31.1%", "5991.36",
                   "5,991.36", "4556.80", "2500.00", "2,500.00", "4023.20", "3604.64", "7627.84", "7,627.84",
                   "300.00", "89.29", "74000", "71000", "280.00", "270.00", "\"13.00\"", "EUR 13.00", "13715.88",
                   "13,715.88", "1142.99", "1,142.99", "1100.00", "1,100.00", "29.00", "13.99", "change_pct",
                   "previous_price", "total_value"):
        assert figure not in text, figure
    assert {w["what"]: w["count"] for w in hc["withheld_at_this_level"]} == {
        "concentration": 5, "fund_overlap": 2, "fees": 1, "recurring": 3}
    [move] = [i for i in td["items"] if i["kind"] == "move"]
    assert move["count"] == 2 and move["euro"] is None and td["counts"]["move"] == 2    # BTC and ACME, >= 3%
    # the aggregates the totals-scope MCP tools already give stay: liquid cash 36806.64 - 6 x 1404.24
    assert hc["findings"][0]["euro"] == "28381.20"


def test_a_lasting_gap_is_sent_once_and_again_when_it_changes(tmp_path):
    from tools import digest
    path = story(tmp_path)
    env = tmp_path / "d.env"
    env.write_text("DIGEST=daily\n")
    sent = []

    def due(as_of):
        conn = db.connect(str(path))
        try:
            out = digest.cmd_run_due(conn, argparse.Namespace(as_of=as_of, send=True), str(path),
                                     lambda s, t, d: sent.append(t) or {"delivered": True, "channels": []}, env)
            return out["digests"][0]["status"]
        finally:
            conn.close()

    # prices of 2026-03-31: 15 days old on 2026-04-15 (stale after 7: medium), 16 days on the 16th (still
    # medium, same data date), 35 days on 2026-05-05 (over 30: high) -> a different gap
    assert due("2026-04-15") == "sent" and "price stale: 2 item(s) (oldest data 2026-03-31" in sent[-1]
    assert due("2026-04-16") == "not sent: nothing new since the last daily summary" and len(sent) == 1
    assert due("2026-05-05") == "sent" and len(sent) == 2


def test_an_empty_ledger_is_never_nothing_missing(tmp_path):
    path = tmp_path / "empty.db"
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    conn.close()
    hc = run("health_check.py", path, "--as-of", AS_OF)
    assert hc["data_gaps"][0]["code"] == "no_data" and hc["complete"] is False and hc["findings"] == []
    td = run("today.py", path, "--as-of", AS_OF)
    assert td["nothing_today"] is False and td["data_gaps"][0]["code"] == "no_data" and td["news"] is True


def test_an_index_estimate_does_not_make_an_old_valuation_fresh(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.balance(1, AS_OF, "100.00")
    lg.spend(1, "2026-03-05", "-50.00", category="Food")
    lg.asset(1, "Car", "vehicle")
    lg.valuation(1, "2025-03-15", "8000.00")                     # the last real valuation
    lg.conn.execute("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_id) "
                    "VALUES (1, '2026-03-10', '8200.00', 'index_adjusted', ?)", (lg.src,))
    path = lg.done()
    out = run("health_check.py", path, "--as-of", AS_OF)
    [car] = [f for f in out["findings"] if f["what"] == "stale_valuation"]
    # 2025-03-15 -> 2026-03-15 = 365 days, + 16 to 2026-03-31 = 381; the value in use is the estimate, 8200.00
    assert car["euro"] == "8200.00" and car["as_of"] == "2025-03-15"
    assert car["description"].startswith("Car had its last real valuation on 2025-03-15, 381 days ago; the "
                                         "current value is an index estimate from 2026-03-10")
