"""Tests for transaction cleaning, cash flow and debt maths.

Tools are run as subprocesses (the way the agent runs them) against copies of the synthetic demo ledger
(tests/fixtures/seed_demo.py) or tiny ledgers built here. Expected values are worked out by hand from
seed_demo.py in the comments; nothing is copied from tool output.

Demo ledger, per month m = 1..9 of 2026, on Checking unless noted:
  01 rent -1100.00 | 03 StreamCo -13.99 | 05 GymFit -29.00 | 10 groceries (varies) | 25 salary +3200.00
  12 dining on the Credit Card (varies, none in Feb and Jun), paid from Checking on the 15th of the next month
  26 -300.00 to Savings (+300.00 there) | 27 -500.00 to DemoBroker (+500.00 'deposit' there)
  groceries = 182.40 175.10 190.25 168.90 201.35 177.80 185.60 193.15 171.45   (sum 1646.00)
  dining    =  64.00   0     88.50  42.00 120.75   0     95.20 150.00  61.30   (sum  621.75)
  fixed costs per month = 1100.00 + 13.99 + 29.00 = 1142.99
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from decimal import Decimal as Dec
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import debt  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db as dblib  # noqa: E402

AS_OF = "2026-09-30"
RULES = [  # field, match type, pattern, category
    ("counterparty", "contains", "landlord", "Housing"),
    ("counterparty", "equals", "streamco", "Subscriptions"),
    ("description", "contains", "GYMFIT", "Subscriptions"),
    ("counterparty", "contains", "supermarkt", "Groceries"),
    ("description", "regex", "^restaurant", "Dining"),
    ("counterparty", "contains", "werkgever", "Salary"),
]


@pytest.fixture(scope="session")
def demo_template(tmp_path_factory) -> Path:
    spec = importlib.util.spec_from_file_location("seed_demo", ROOT / "tests" / "fixtures" / "seed_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    path = tmp_path_factory.mktemp("demo") / "demo.db"
    mod.build(str(path))
    return path


@pytest.fixture
def demo(demo_template, tmp_path) -> Path:
    path = tmp_path / "ledger.db"
    shutil.copy(demo_template, path)
    return path


@pytest.fixture
def run(tmp_path):
    """run(tool, *args, db=path) -> parsed JSON. The run log goes to a temp file, never to .tmp/."""
    log = tmp_path / "run_log.jsonl"

    def _run(tool: str, *args, db: Path | None = None, expect_ok: bool = True) -> dict:
        env = {**os.environ, "PLUTUS_RUN_LOG": str(log)}
        env.pop("PLUTUS_DB", None)
        cmd = [sys.executable, str(ROOT / "tools" / tool), *map(str, args)]
        if db is not None:
            cmd += ["--db", str(db)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=tmp_path)
        out = json.loads(proc.stdout)  # exactly one JSON object on stdout, also on failure
        if expect_ok:
            assert proc.returncode == 0 and out["ok"] is True, proc.stdout + proc.stderr
        else:
            assert proc.returncode != 0 and out["ok"] is False
        return out

    _run.log = log
    return _run


def sql(path: Path, statement: str, params=()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(statement, params).fetchall()
    conn.commit()
    conn.close()
    return rows


def clean(run, db: Path) -> None:
    """Match transfers, then store and apply the six demo rules."""
    run("match_transfers.py", db=db)
    for field, mt, pattern, cat in RULES:
        run("categorize.py", "add-rule", "--field", field, "--match-type", mt, "--pattern", pattern,
            "--category", cat, "--confirm", db=db)


class Mini:
    """A tiny hand-built ledger: Checking (1), Savings (2), Second savings (3), Brokerage (4), Card (5)."""

    def __init__(self, path: Path):
        self.path, self.n = path, 0
        conn = dblib.connect(str(path), must_exist=False)
        dblib.init_schema(conn)
        now = "2026-01-01T00:00:00Z"
        conn.execute("INSERT INTO institutions(id, name, kind, created_at) VALUES (1, 'TestBank', 'bank', ?)", (now,))
        conn.execute("INSERT INTO institutions(id, name, kind, created_at) VALUES (2, 'TestBroker', 'broker', ?)", (now,))
        for i, inst, name, kind, ref, liab in [
            (1, 1, "Checking", "checking", "NL00TEST0000000001", 0), (2, 1, "Savings", "savings", "NL00TEST0000000002", 0),
            (3, 1, "Second savings", "savings", "NL00TEST0000000003", 0), (4, 2, "Brokerage", "brokerage", "TB-1", 0),
            (5, 1, "Card", "credit_card", "TC-1", 1),
        ]:
            conn.execute("INSERT INTO accounts(id, institution_id, name, kind, currency, ext_ref, is_liability, created_at) "
                         "VALUES (?,?,?,?, 'EUR', ?,?,?)", (i, inst, name, kind, ref, liab, now))
        for name, kind in [("Fun", "expense"), ("Pay", "income"), ("Broker", "investment"), ("Own", "transfer")]:
            conn.execute("INSERT INTO categories(name, kind) VALUES (?,?)", (name, kind))
        conn.commit()
        conn.close()

    def tx(self, acc, d, amount, kind="cash", desc=None, cp=None, iban=None, ccy="EUR") -> int:
        self.n += 1
        sql(self.path, "INSERT INTO transactions(account_id, booked_date, amount, currency, kind, description, "
            "counterparty, counterparty_iban, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?)",
            (acc, d, amount, ccy, kind, desc, cp, iban, f"mini-{self.n}"))
        return self.n

    def balance(self, acc, d, amount) -> None:
        sql(self.path, "INSERT INTO balances(account_id, as_of, amount) VALUES (?,?,?)", (acc, d, amount))


@pytest.fixture
def mini(tmp_path) -> Mini:
    return Mini(tmp_path / "mini.db")


# ====================== helpers ======================

def test_normalise_drops_numbers_and_punctuation():
    assert core.normalise("SUPERMARKT DEMO 1234 pas012 03-01") == "supermarkt demo"
    assert core.normalise("  Café   'De Proef' ") == "café de proef"
    assert core.normalise("12345") == "12345"  # nothing left: fall back to the text itself
    assert core.normalise(None) == ""


def test_rule_matching_is_case_insensitive_and_exact_about_type():
    tx = {"description": "SUPERMARKT Demo", "counterparty": "Supermarkt Demo", "counterparty_iban": "NL00 TEST 0000 0000 02"}
    rule = lambda f, m, p: {"field": f, "match_type": m, "pattern": p}  # noqa: E731
    assert core.rule_matches(rule("description", "contains", "supermarkt"), tx)
    assert not core.rule_matches(rule("description", "equals", "supermarkt"), tx)
    assert core.rule_matches(rule("counterparty", "equals", "supermarkt  demo"), tx)
    assert core.rule_matches(rule("description", "regex", r"^super\w+ demo$"), tx)
    assert core.rule_matches(rule("counterparty_iban", "equals", "nl00test0000000002"), tx)
    assert not core.rule_matches(rule("counterparty", "contains", "x"), {"counterparty": None})


def test_month_helpers():
    assert core.add_months("2026-01", -1) == "2025-12"
    assert core.add_months("2026-11", 2) == "2027-01"
    assert core.month_end("2026-02") == "2026-02-28" and core.month_end("2028-02") == "2028-02-29"
    assert core.month_range("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]
    assert core.last_complete_month("2026-09-30") == "2026-09"
    assert core.last_complete_month("2026-09-29") == "2026-08"


# ====================== match_transfers ======================

def test_match_demo_finds_every_internal_transfer(run, demo):
    # 9 x (Checking -> Savings) + 9 x (Checking -> Brokerage deposit) = 18,
    # plus one card payment for every month with dining in Jan..Aug (7 months minus Feb and Jun = 6) -> 24 pairs.
    dry = run("match_transfers.py", "--dry-run", db=demo)
    assert dry["matched_count"] == 24 and dry["ambiguous_count"] == 0 and dry["weak_count"] == 0
    assert sql(demo, "SELECT COUNT(*) AS n FROM transactions WHERE transfer_group_id IS NOT NULL")[0]["n"] == 0

    out = run("match_transfers.py", db=demo)
    assert out["matched_count"] == 24 and out["unmatched_transfers"]["count"] == 0
    groups = sql(demo, "SELECT transfer_group_id, COUNT(*) AS n, SUM(CAST(amount AS REAL)) AS s FROM transactions "
                       "WHERE transfer_group_id IS NOT NULL GROUP BY 1")
    assert len(groups) == 24 and all(g["n"] == 2 and abs(g["s"]) < 1e-9 for g in groups)
    # the broker leg keeps kind 'deposit'; its bank partner is a 'transfer'
    kinds = sql(demo, "SELECT a.kind AS acc, t.kind, COUNT(*) AS n FROM transactions t JOIN accounts a "
                      "ON a.id = t.account_id WHERE transfer_group_id IS NOT NULL GROUP BY 1, 2")
    assert {(k["acc"], k["kind"]): k["n"] for k in kinds} == {
        ("brokerage", "deposit"): 9, ("checking", "transfer"): 24, ("savings", "transfer"): 9,
        ("credit_card", "transfer"): 6}
    first = out["matched"][0]
    assert first["from"]["account"] == "DemoBank / Checking" and "name" in first["evidence"]
    assert "NL00DEMO" not in json.dumps(out)  # references are masked


def test_match_is_idempotent(run, demo):
    run("match_transfers.py", db=demo)
    before = sql(demo, "SELECT id, kind, transfer_group_id FROM transactions ORDER BY id")
    again = run("match_transfers.py", db=demo)
    assert again["matched_count"] == 0 and again["already_matched_groups"] == 24
    assert [tuple(r) for r in sql(demo, "SELECT id, kind, transfer_group_id FROM transactions ORDER BY id")] == \
           [tuple(r) for r in before]
    # one provenance row for the run that changed something, none for the run that did not
    assert sql(demo, "SELECT COUNT(*) AS n FROM import_log WHERE tool = 'match_transfers.py'")[0]["n"] == 1


def test_match_ambiguous_is_listed_not_matched(run, mini):
    a = mini.tx(1, "2026-03-01", "-100.00", "transfer")
    b = mini.tx(2, "2026-03-01", "100.00", "transfer")
    c = mini.tx(3, "2026-03-02", "100.00", "transfer")
    out = run("match_transfers.py", db=mini.path)
    assert out["matched_count"] == 0 and out["ambiguous_count"] == 3
    entry = next(e for e in out["ambiguous"] if e["transaction"]["id"] == a)
    assert sorted(x["id"] for x in entry["candidates"]) == [b, c]
    assert sql(mini.path, "SELECT COUNT(*) AS n FROM transactions WHERE transfer_group_id IS NOT NULL")[0]["n"] == 0
    assert out["unmatched_transfers"]["count"] == 3


def test_match_prefers_counterparty_that_names_the_other_account(run, mini):
    a = mini.tx(1, "2026-03-01", "-100.00", "transfer", cp="Second savings")
    mini.tx(2, "2026-03-01", "100.00", "transfer")
    c = mini.tx(3, "2026-03-02", "100.00", "transfer")
    out = run("match_transfers.py", db=mini.path)
    assert out["matched_count"] == 1
    assert (out["matched"][0]["from"]["id"], out["matched"][0]["to"]["id"]) == (a, c)
    assert out["matched"][0]["evidence"] == ["name", "kind"] and out["matched"][0]["days_apart"] == 1
    assert out["unmatched_transfers"]["count"] == 1  # the +100 on Savings has no partner left


def test_match_by_iban_beats_name(run, mini):
    a = mini.tx(1, "2026-03-01", "-50.00", "cash", cp="Savings", iban="NL00 TEST 0000 0000 03")
    mini.tx(2, "2026-03-01", "50.00", "cash")
    c = mini.tx(3, "2026-03-01", "50.00", "cash")
    out = run("match_transfers.py", db=mini.path)
    # name points at account 2 (score 2), IBAN points at account 3 (score 4): the IBAN wins
    assert [(m["from"]["id"], m["to"]["id"]) for m in out["matched"]] == [(a, c)]
    assert out["matched"][0]["evidence"] == ["iban"]
    assert [r["kind"] for r in sql(mini.path, "SELECT kind FROM transactions WHERE id IN (?,?)", (a, c))] == \
           ["transfer", "transfer"]


def test_match_weak_pairs_need_allow_weak(run, mini):
    mini.tx(1, "2026-03-01", "-75.00", "cash", desc="Bike shop")
    mini.tx(2, "2026-03-02", "75.00", "cash", desc="Refund")
    out = run("match_transfers.py", db=mini.path)
    assert out["matched_count"] == 0 and out["weak_count"] == 1 and out["weak"][0]["evidence"] == []
    assert sql(mini.path, "SELECT COUNT(*) AS n FROM transactions WHERE transfer_group_id IS NOT NULL")[0]["n"] == 0
    out = run("match_transfers.py", "--allow-weak", db=mini.path)
    assert out["matched_count"] == 1


def test_match_respects_days_window_currency_and_categories(run, mini):
    mini.tx(1, "2026-03-01", "-40.00", "transfer")
    mini.tx(2, "2026-03-06", "40.00", "transfer")            # 5 days apart
    mini.tx(1, "2026-04-01", "-60.00", "transfer", ccy="USD")
    mini.tx(2, "2026-04-01", "60.00", "transfer")            # other currency
    spend = mini.tx(1, "2026-05-01", "-80.00", "transfer")
    mini.tx(2, "2026-05-01", "80.00", "transfer")
    sql(mini.path, "UPDATE transactions SET category_id = (SELECT id FROM categories WHERE name = 'Fun'), "
                   "category_source = 'manual' WHERE id = ?", (spend,))  # declared as real spending
    assert run("match_transfers.py", db=mini.path)["matched_count"] == 0
    out = run("match_transfers.py", "--days", "5", db=mini.path)
    assert out["matched_count"] == 1 and out["matched"][0]["amount"] == "40.00"


def test_unmatch_removes_the_link(run, mini):
    mini.tx(1, "2026-03-01", "-40.00", "transfer")
    mini.tx(2, "2026-03-01", "40.00", "transfer")
    gid = run("match_transfers.py", db=mini.path)["matched"][0]["transfer_group_id"]
    out = run("match_transfers.py", "--unmatch", gid, db=mini.path)
    assert out["transaction_ids"] == [1, 2]
    assert sql(mini.path, "SELECT COUNT(*) AS n FROM transactions WHERE transfer_group_id IS NOT NULL")[0]["n"] == 0
    run("match_transfers.py", "--unmatch", "tg-nope", db=mini.path, expect_ok=False)


def test_match_empty_ledger(run, mini):
    out = run("match_transfers.py", db=mini.path)
    assert out["matched"] == [] and out["ambiguous"] == [] and out["unmatched_transfers"]["count"] == 0


# ====================== categorize ======================

def test_uncategorised_groups_largest_first(run, demo):
    out = run("categorize.py", "uncategorised", "--as-of", AS_OF, db=demo)
    # 9 months x (rent, StreamCo, GymFit, groceries, salary) + 7 dining = 52 transactions.
    assert out["transactions"] == 52 and out["group_count"] == 6
    # salary 9 x 3200 = 28800.00 | rent 9 x 1100 = 9900.00 | groceries 1646.00 | dining 621.75
    # GymFit 9 x 29 = 261.00 | StreamCo 9 x 13.99 = 125.91
    assert [(g["key"], g["count"], g["total"]) for g in out["groups"]] == [
        ("werkgever demo bv", 9, "28800.00"), ("demo landlord bv", 9, "-9900.00"),
        ("supermarkt demo", 9, "-1646.00"), ("restaurant de proef", 7, "-621.75"),
        ("gymfit", 9, "-261.00"), ("streamco", 9, "-125.91")]
    assert out["total_in"] == "28800.00"
    assert out["total_out"] == "12554.66"  # 9900.00 + 1646.00 + 621.75 + 261.00 + 125.91
    # before matching, every leg imported as kind 'transfer' is still unmatched:
    # 9 x 3 (Checking -300, Savings +300, Checking -500) + 6 card payments x 2 legs = 39
    assert out["unmatched_transfers"]["transactions"] == 39


def test_uncategorised_groups_carry_a_rule_that_catches_every_row(run, mini):
    # bank wording: numbers between the words, punctuation in the name, a short name inside other names
    mini.tx(1, "2026-01-05", "-10.00", cp="AH 1234 Amsterdam")
    mini.tx(1, "2026-01-06", "-11.00", cp="AH 5678 AMSTERDAM")
    mini.tx(1, "2026-01-07", "-30.00", cp="T-Mobile")
    mini.tx(1, "2026-01-08", "-4.00", cp="AH")
    mini.tx(1, "2026-01-09", "-80.00", cp="Bahn Tickets")              # contains "ah", is not AH
    mini.tx(1, "2026-01-10", "-1.00", cp="1234 5678")                  # only numbers: grouped on the text itself
    out = run("categorize.py", "uncategorised", "--as-of", "2026-01-31", db=mini.path)
    by = {g["key"]: g for g in out["groups"]}
    assert by["ah amsterdam"]["rule"] == {"field": "counterparty", "match_type": "regex",
                                          "pattern": r"\bah[\W_]+(?:\w*\d\w*[\W_]+)*amsterdam\b"}
    assert by["t mobile"]["rule"]["pattern"] == r"\bt\W+mobile\b"
    # 'contains ah' would also take Bahn; the whole word takes the AH Amsterdam rows too, but never Bahn
    assert by["ah"]["rule"]["pattern"] == r"\bah\b"
    assert by["bahn tickets"]["rule"]["match_type"] == "contains"
    assert by["1234 5678"]["rule"]["match_type"] == "contains"
    # each rule, previewed, takes its whole group; only the plain AH one reaches further (the 2 AH Amsterdam rows)
    for g in out["groups"]:
        r = g["rule"]
        pv = run("categorize.py", "add-rule", f"--field={r['field']}", f"--match-type={r['match_type']}",
                 f"--pattern={r['pattern']}", "--category=Fun", db=mini.path)
        assert pv["would_categorise"]["count"] == g["count"] + (2 if g["key"] == "ah" else 0), g["key"]


def test_add_rule_preview_writes_nothing_then_confirm_applies(run, demo):
    args = ("add-rule", "--field", "counterparty", "--match-type", "contains", "--pattern", "supermarkt",
            "--category", "Groceries")
    preview = run("categorize.py", *args, db=demo)
    assert preview["confirmed"] is False
    assert preview["would_categorise"]["count"] == 9 and preview["would_categorise"]["total"] == "-1646.00"
    assert sql(demo, "SELECT COUNT(*) AS n FROM category_rules")[0]["n"] == 0
    assert sql(demo, "SELECT COUNT(*) AS n FROM transactions WHERE category_id IS NOT NULL")[0]["n"] == 0

    done = run("categorize.py", *args, "--confirm", db=demo)
    assert done["applied"]["categorised"] == 9
    rows = sql(demo, "SELECT c.name, t.category_source, COUNT(*) AS n FROM transactions t JOIN categories c "
                     "ON c.id = t.category_id GROUP BY 1, 2")
    assert [tuple(r) for r in rows] == [("Groceries", "rule", 9)]
    run("categorize.py", *args, "--confirm", db=demo, expect_ok=False)  # the same rule twice is refused


def test_suggest_proposes_a_rule_from_hand_categorised_rows_and_writes_nothing(run, demo):
    run("match_transfers.py", db=demo)
    ids = [r["id"] for r in sql(demo, "SELECT id FROM transactions WHERE counterparty LIKE 'Supermarkt%' ORDER BY id")]
    for i in ids[:2]:                                   # two of the nine grocery payments, by hand
        run("categorize.py", "set", "--id", i, "--category", "Groceries", db=demo)
    out = run("categorize.py", "suggest", db=demo)
    assert out["suggestion_count"] == 1 and out["hand_categorised_groups"] == 1
    sg = out["suggestions"][0]
    assert sg["rule"] == {"field": "counterparty", "match_type": "contains", "pattern": "supermarkt demo",
                          "category": "Groceries"}
    # the other seven: 1646.00 - 182.40 - 175.10 = 1288.50
    assert sg["hand_categorised"] == 2 and sg["would_categorise"]["count"] == 7
    assert sg["would_categorise"]["total_by_currency"] == {"EUR": "-1288.50"}
    assert (sg["would_categorise"]["same_wording"], sg["would_categorise"]["other_wording"]) == (7, 0)
    assert "--confirm" not in sg["preview_command"] and "--created-by suggest" in sg["preview_command"]
    assert sql(demo, "SELECT COUNT(*) AS n FROM category_rules")[0]["n"] == 0
    assert sql(demo, "SELECT COUNT(*) AS n FROM transactions WHERE category_source = 'rule'")[0]["n"] == 0
    assert run("categorize.py", "suggest", "--min-evidence", "3", db=demo)["suggestion_count"] == 0


def test_suggest_skips_mixed_choices_and_what_a_rule_already_covers(run, demo):
    run("match_transfers.py", db=demo)
    rent = [r["id"] for r in sql(demo, "SELECT id FROM transactions WHERE description = 'Rent' ORDER BY id")]
    run("categorize.py", "set", "--id", rent[0], "--category", "Housing", db=demo)
    run("categorize.py", "set", "--id", rent[1], "--category", "Dining", db=demo)     # the owner was not consistent
    out = run("categorize.py", "suggest", db=demo)
    assert out["suggestions"] == []
    assert out["not_suggested"][0]["reason"] == "hand-categorised in more than one category"
    assert out["not_suggested"][0]["categories"] == ["Dining", "Housing"]
    # once a stored rule covers the rest, there is nothing left to suggest for that counterparty
    gym = sql(demo, "SELECT id FROM transactions WHERE description LIKE 'GYMFIT%' ORDER BY id")[0]["id"]
    run("categorize.py", "set", "--id", gym, "--category", "Subscriptions", db=demo)
    assert run("categorize.py", "suggest", db=demo)["suggestion_count"] == 1
    run("categorize.py", "add-rule", "--field", "description", "--match-type", "contains", "--pattern", "GYMFIT",
        "--category", "Subscriptions", "--confirm", db=demo)
    assert run("categorize.py", "suggest", db=demo)["suggestion_count"] == 0


def test_suggest_never_proposes_a_rule_that_only_hits_other_names(run, mini):
    a = mini.tx(1, "2026-01-05", "-12.00", cp="AH")
    mini.tx(1, "2026-01-06", "-80.00", cp="Bahn Tickets")          # contains "ah", is not AH
    mini.tx(1, "2026-01-07", "-500.00", cp="Utah Travel")
    run("categorize.py", "set", "--id", a, "--category", "Fun", db=mini.path)
    assert run("categorize.py", "suggest", db=mini.path)["suggestions"] == []      # no other AH payment waits

    mini.tx(1, "2026-01-08", "-9.00", cp="AH 1234 Amsterdam")       # the word AH, in other wording
    mini.tx(1, "2026-01-09", "-7.00", cp="ah", ccy="USD")
    out = run("categorize.py", "suggest", db=mini.path)
    sg = out["suggestions"][0]
    # 'contains ah' would also hit Bahn and Utah, so the whole-word form is proposed and hits only the shop
    assert sg["rule"]["match_type"] == "regex" and sg["rule"]["pattern"] == r"\bah\b"
    # it matches the other "ah" and, flagged as other wording, "AH 1234 Amsterdam"; never Bahn or Utah
    assert (sg["would_categorise"]["count"], sg["would_categorise"]["other_wording"]) == (2, 1)
    assert sg["would_categorise"]["total_by_currency"] == {"EUR": "-9.00", "USD": "-7.00"}   # never one mixed sum
    assert sg["would_categorise"]["other_wording_examples"][0]["counterparty"] == "AH 1234 Amsterdam"
    # the printed command runs as it is, and previews exactly those two transactions
    import shlex
    argv = shlex.split(sg["preview_command"])
    assert argv[:2] == [".venv/bin/python", "tools/categorize.py"]
    pv = run("categorize.py", *argv[2:], db=mini.path)
    assert pv["confirmed"] is False and pv["would_categorise"]["count"] == 2


def test_suggest_handles_punctuated_names_and_leading_dashes(run, mini):
    a = mini.tx(1, "2026-01-05", "-30.00", cp="T-Mobile")
    mini.tx(1, "2026-02-05", "-30.00", cp="T-MOBILE")
    b = mini.tx(1, "2026-01-06", "-5.00", cp="--kiosk")
    mini.tx(1, "2026-02-06", "-5.00", cp="--kiosk")
    run("categorize.py", "set", "--id", a, "--category", "Fun", db=mini.path)
    run("categorize.py", "set", "--id", b, "--category", "Fun", db=mini.path)
    out = run("categorize.py", "suggest", db=mini.path)
    by = {g["text"]: g for g in out["suggestions"]}
    assert by["t mobile"]["rule"] == {"field": "counterparty", "match_type": "regex",
                                      "pattern": r"\bt\W+mobile\b", "category": "Fun"}
    assert by["t mobile"]["would_categorise"]["count"] == 1
    import shlex
    for g in out["suggestions"]:
        pv = run("categorize.py", *shlex.split(g["preview_command"])[2:], db=mini.path)
        assert pv["would_categorise"]["count"] == 1


def test_apply_is_idempotent_and_never_touches_manual(run, demo):
    clean(run, demo)
    assert sql(demo, "SELECT COUNT(*) AS n FROM transactions WHERE category_source = 'rule'")[0]["n"] == 52
    again = run("categorize.py", "apply", db=demo)
    assert again["categorised"] == 0 and again["changed"] == 0 and again["still_uncategorised"] == 0

    rent = sql(demo, "SELECT id FROM transactions WHERE description = 'Rent' ORDER BY id LIMIT 1")[0]["id"]
    out = run("categorize.py", "set", "--id", rent, "--category", "Dining", db=demo)
    assert out["before"] == {"category": "Housing", "category_source": "rule"}
    assert out["transaction"]["category"] == "Dining" and out["transaction"]["category_source"] == "manual"
    re = run("categorize.py", "apply", "--recategorise", db=demo)
    assert re["changed"] == 0 and re["manual_left_untouched"] == 1
    row = sql(demo, "SELECT c.name, t.category_source FROM transactions t JOIN categories c ON c.id = t.category_id "
                    "WHERE t.id = ?", (rent,))[0]
    assert tuple(row) == ("Dining", "manual")
    # a preview of a new matching rule also reports that the manual one stays
    pv = run("categorize.py", "add-rule", "--field", "description", "--match-type", "equals", "--pattern", "rent",
             "--category", "Subscriptions", "--priority", "1", db=demo)
    assert pv["manual_left_untouched"] == 1 and pv["would_change_on_recategorise"]["count"] == 8


def test_rule_priority_lowest_number_wins(run, demo):
    run("match_transfers.py", db=demo)  # so the 'DemoBroker' transfer legs are out of reach of the rules
    add = lambda pattern, cat, prio: run(  # noqa: E731
        "categorize.py", "add-rule", "--field", "counterparty", "--match-type", "contains", "--pattern", pattern,
        "--category", cat, "--priority", prio, "--confirm", db=demo)
    add("demo", "Dining", 200)        # matches 'Supermarkt Demo', 'Demo Landlord BV', 'Werkgever Demo BV'
    late = run("categorize.py", "add-rule", "--field", "counterparty", "--match-type", "contains", "--pattern",
               "supermarkt", "--category", "Groceries", "--priority", "50", db=demo)
    # already categorised as Dining by the broad rule: nothing new, but 9 would change on --recategorise
    assert late["would_categorise"]["count"] == 0 and late["would_change_on_recategorise"]["count"] == 9
    add("supermarkt", "Groceries", 50)
    out = run("categorize.py", "apply", "--recategorise", db=demo)
    assert out["changed"] == 9
    names = sql(demo, "SELECT c.name, COUNT(*) AS n FROM transactions t JOIN categories c ON c.id = t.category_id "
                      "GROUP BY 1 ORDER BY 1")
    assert [tuple(r) for r in names] == [("Dining", 18), ("Groceries", 9)]  # rent 9 + salary 9 stay with 'demo'
    assert [r["pattern"] for r in run("categorize.py", "rules", db=demo)["rules"]] == ["supermarkt", "demo"]


def test_recategorise_clears_what_a_removed_rule_set(run, demo):
    rule = run("categorize.py", "add-rule", "--field", "counterparty", "--match-type", "equals", "--pattern",
               "GymFit", "--category", "Subscriptions", "--confirm", db=demo)["rule"]
    assert run("categorize.py", "remove-rule", "--id", rule["id"], db=demo)["confirmed"] is False
    assert sql(demo, "SELECT COUNT(*) AS n FROM category_rules")[0]["n"] == 1
    run("categorize.py", "remove-rule", "--id", rule["id"], "--confirm", db=demo)
    assert run("categorize.py", "apply", db=demo)["categorised"] == 0  # plain apply leaves them
    assert sql(demo, "SELECT COUNT(*) AS n FROM transactions WHERE category_id IS NOT NULL")[0]["n"] == 9
    assert run("categorize.py", "apply", "--recategorise", db=demo)["cleared"] == 9
    assert sql(demo, "SELECT COUNT(*) AS n FROM transactions WHERE category_id IS NOT NULL")[0]["n"] == 0


def test_rules_skip_trades_opening_balances_and_matched_transfers(run, demo):
    run("match_transfers.py", db=demo)
    out = run("categorize.py", "add-rule", "--field", "description", "--match-type", "regex", "--pattern", ".",
              "--category", "Dining", "--confirm", db=demo)
    # everything has a description. Eligible: the 52 cash rows + dividend + withholding tax = 54.
    # Not eligible: 4 opening balances, 14 buys/sells (3 + 9 + ACME + NLCO sale), 48 matched transfer legs = 66.
    assert out["applied"]["categorised"] == 54 and out["matching_but_not_eligible"] == 66


def test_categorize_errors_and_categories(run, demo):
    base = ("add-rule", "--field", "description", "--match-type")
    assert "unknown category" in run("categorize.py", *base, "contains", "--pattern", "x", "--category", "Nope",
                                     db=demo, expect_ok=False)["error"]
    assert "invalid regex" in run("categorize.py", *base, "regex", "--pattern", "(", "--category", "Dining",
                                  db=demo, expect_ok=False)["error"]
    run("categorize.py", "set", "--id", 99999, "--category", "Dining", db=demo, expect_ok=False)

    listed = run("categorize.py", "categories", db=demo)
    assert listed["count"] == 8
    added = run("categorize.py", "categories", "add", "--name", "Takeaway", "--kind", "expense", "--parent",
                "Dining", db=demo)
    assert added["count"] == 9
    assert next(c for c in added["categories"] if c["name"] == "Takeaway")["parent"] == "Dining"
    run("categorize.py", "categories", "add", "--name", "takeaway", "--kind", "expense", db=demo, expect_ok=False)


# ====================== cashflow summary ======================

def test_summary_demo_months(run, demo):
    clean(run, demo)
    out = run("cashflow.py", "summary", "--as-of", AS_OF, db=demo)
    assert out["period"] == {"from": "2026-01", "to": "2026-09"} and out["complete"] is True
    assert out["data_through"] == "2026-09-30"
    jan, feb, jun = out["months"][0], out["months"][1], out["months"][5]

    # January: 1100.00 + (13.99 + 29.00) + 182.40 + 64.00 = 1389.39; net 3200 - 1389.39 = 1810.61
    # savings rate 1810.61 / 3200 = 0.56582 -> 0.5658
    assert jan["income"] == "3200.00" and jan["income_by_category"] == {"Salary": "3200.00"}
    assert jan["spending"] == "1389.39" and jan["net"] == "1810.61" and jan["savings_rate"] == "0.5658"
    assert jan["spending_by_category"] == {"Housing": "1100.00", "Groceries": "182.40", "Dining": "64.00",
                                           "Subscriptions": "42.99"}
    assert list(jan["spending_by_category"]) == ["Housing", "Groceries", "Dining", "Subscriptions"]  # largest first
    assert jan["uncategorised"] == {"income": "0.00", "spending": "0.00", "count": 0}
    # 300 to savings is internal; 500 reached the broker; inside the broker: 4 WLD x 102 + 1 = 409.00
    # and 10 ACME = 1928.61 -> buys -2337.61
    assert jan["transfers"]["internal_moved"] == "300.00" and jan["transfers"]["to_investments"] == "500.00"
    assert jan["transfers"]["unmatched_count"] == 0
    assert jan["investment_accounts"] == {"buy": "-2337.61"}

    # February: no dining. 1142.99 + 175.10 = 1318.09. Internal: 300 + January's card bill 64.00 = 364.00
    assert feb["spending"] == "1318.09" and feb["net"] == "1881.91"
    assert feb["transfers"]["internal_moved"] == "364.00"

    # June: no dining. 1142.99 + 177.80 = 1320.79. The NLCO dividend (45.00) and its withholding tax (-6.75)
    # happen inside the brokerage account and are NOT income/spending. Buy: 4 x 108 + 1 = 433.00.
    # Internal: 300 + May's card bill 120.75 = 420.75
    assert jun["income"] == "3200.00" and jun["spending"] == "1320.79"
    assert jun["investment_accounts"] == {"buy": "-433.00", "dividend": "45.00", "tax": "-6.75"}
    assert jun["transfers"]["internal_moved"] == "420.75"

    # Total: income 9 x 3200 = 28800.00; spending 9 x 1142.99 + 1646.00 + 621.75 = 12554.66
    # net 16245.34; rate 16245.34 / 28800 = 0.56407 -> 0.5641; average spending 12554.66 / 9 = 1394.96
    # internal: 9 x 300 + card bills for Jan..Aug dining (621.75 - 61.30 = 560.45) = 3260.45
    tot = out["total"]
    assert (tot["income"], tot["spending"], tot["net"], tot["savings_rate"]) == \
           ("28800.00", "12554.66", "16245.34", "0.5641")
    assert tot["average_monthly_spending"] == "1394.96" and tot["months"] == 9
    assert tot["spending_by_category"] == {"Housing": "9900.00", "Groceries": "1646.00", "Dining": "621.75",
                                           "Subscriptions": "386.91"}
    assert tot["transfers"]["internal_moved"] == "3260.45" and tot["transfers"]["to_investments"] == "4500.00"
    assert all(m["partial"] is False for m in out["months"])


def test_summary_before_cleaning_hides_nothing(run, demo):
    out = run("cashflow.py", "summary", "--as-of", AS_OF, "--from", "2026-01", "--to", "2026-01", db=demo)
    jan = out["months"][0]
    # same money, but all of it on the uncategorised line: 6 transactions (rent, 2 subscriptions, groceries,
    # dining, salary)
    assert jan["spending"] == "1389.39" and jan["spending_by_category"] == {"(uncategorised)": "1389.39"}
    assert jan["uncategorised"] == {"income": "3200.00", "spending": "1389.39", "count": 6}
    # unmatched: Checking -300 and -500 out, Savings +300 in. The broker-side deposit already counts as invested.
    assert jan["transfers"]["unmatched_out"] == "800.00" and jan["transfers"]["unmatched_in"] == "300.00"
    assert jan["transfers"]["unmatched_count"] == 3 and jan["transfers"]["to_investments"] == "500.00"
    assert jan["transfers"]["internal_moved"] == "0.00"
    assert len(out["notes"]) == 2  # unmatched transfers + uncategorised


def test_summary_partial_month_and_explicit_range(run, demo):
    clean(run, demo)
    out = run("cashflow.py", "summary", "--as-of", "2026-09-15", "--months", "2", db=demo)
    assert [m["month"] for m in out["months"]] == ["2026-08", "2026-09"]
    sep = out["months"][1]
    # up to 15 September: rent, both subscriptions, groceries 171.45, dining 61.30 = 1375.74; salary comes on the 25th
    assert sep["partial"] is True and sep["income"] == "0.00" and sep["spending"] == "1375.74"
    assert sep["savings_rate"] is None and sep["net"] == "-1375.74"
    assert out["data_through"] == "2026-09-15"
    # the unfinished September counts in the totals but not in the averages: they are August alone
    # (1142.99 + 193.15 + 150.00 = 1486.14 spending, 3200.00 income), not (August + half a September) / 2
    tot = out["total"]
    assert tot["months"] == 2 and tot["average_months"] == 1 and tot["average_months_left_out"] == ["2026-09"]
    assert tot["average_monthly_spending"] == "1486.14" and tot["average_monthly_income"] == "3200.00"

    rng = run("cashflow.py", "summary", "--as-of", AS_OF, "--from", "2026-03", "--to", "2026-04", db=demo)
    # March 1142.99 + 190.25 + 88.50 = 1421.74; April 1142.99 + 168.90 + 42.00 = 1353.89; together 2775.63
    assert [m["spending"] for m in rng["months"]] == ["1421.74", "1353.89"]
    assert rng["total"]["spending"] == "2775.63"


def test_summary_refund_category_kinds_and_rollup(run, mini):
    fun = mini.tx(1, "2026-02-03", "-50.00", desc="Concert")
    refund = mini.tx(1, "2026-02-10", "20.00", desc="Concert refund")
    pay = mini.tx(1, "2026-02-25", "1000.00", desc="Wages")
    brk = mini.tx(1, "2026-02-26", "-200.00", desc="To external broker")     # broker not in the ledger
    own = mini.tx(1, "2026-02-27", "-30.00", desc="To an account not in ledger")
    run("categorize.py", "categories", "add", "--name", "Concerts", "--kind", "expense", "--parent", "Fun", db=mini.path)
    for tx, cat in [(fun, "Concerts"), (refund, "Concerts"), (pay, "Pay"), (brk, "Broker"), (own, "Own")]:
        run("categorize.py", "set", "--id", tx, "--category", cat, db=mini.path)
    out = run("cashflow.py", "summary", "--as-of", "2026-02-28", db=mini.path)
    feb = out["months"][0]
    # the refund lowers spending (50 - 20 = 30) instead of counting as income
    assert feb["income"] == "1000.00" and feb["spending"] == "30.00" and feb["savings_rate"] == "0.9700"
    assert feb["spending_by_category"] == {"Concerts": "30.00"}
    assert feb["transfers"]["to_investments"] == "200.00"
    assert feb["transfers"]["categorised_as_transfer_net"] == "-30.00"
    rolled = run("cashflow.py", "summary", "--as-of", "2026-02-28", "--rollup", db=mini.path)
    assert rolled["months"][0]["spending_by_category"] == {"Fun": "30.00"}


def test_summary_missing_fx_rate_is_reported_not_guessed(run, mini):
    mini.tx(1, "2026-02-03", "-50.00", desc="Shop")
    odd = mini.tx(1, "2026-02-04", "-10.00", desc="Shop abroad", ccy="GBP")   # no GBP rate in the ledger
    out = run("cashflow.py", "summary", "--as-of", "2026-02-28", db=mini.path)
    assert out["complete"] is False and out["months"][0]["spending"] == "50.00"
    assert [(u["transaction_id"], u["missing"]) for u in out["unconverted"]] == [(odd, "fx rate GBP")]
    # with a rate (1 EUR = 0.80 GBP) the 10 GBP becomes 12.50 EUR
    sql(mini.path, "INSERT INTO fx_rates(date, quote, rate) VALUES ('2026-02-01', 'GBP', '0.8000')")
    out = run("cashflow.py", "summary", "--as-of", "2026-02-28", db=mini.path)
    assert out["complete"] is True and out["months"][0]["spending"] == "62.50"


def test_summary_empty_ledger(run, mini):
    out = run("cashflow.py", "summary", "--as-of", AS_OF, db=mini.path)
    assert out["months"] == [] and out["period"] == {"from": None, "to": None}
    assert out["total"]["income"] == "0.00" and out["total"]["average_monthly_spending"] is None
    assert out["total"]["savings_rate"] is None and out["data_through"] is None


def test_summary_twice_gives_identical_output(run, demo):
    clean(run, demo)
    a = run("cashflow.py", "summary", "--as-of", AS_OF, db=demo)
    b = run("cashflow.py", "summary", "--as-of", AS_OF, db=demo)
    assert a == b
    lines = [json.loads(x) for x in run.log.read_text().splitlines()]
    assert lines[-1]["result"] == b and lines[-1]["argv"][0] == "summary"  # logged for verify_answer


# ====================== recurring ======================

def test_recurring_demo(run, demo):
    out = run("cashflow.py", "recurring", "--as-of", AS_OF, "--include-income", db=demo)
    # rent, GymFit and StreamCo repeat monthly with a fixed amount. Groceries change every month by more
    # than 1% and dining skips months, so neither is a recurring charge. Transfers are not charges.
    assert [(r["name"], r["cadence"], r["monthly_cost"], r["last_date"]) for r in out["recurring"]] == [
        ("Demo Landlord BV", "monthly", "1100.00", "2026-09-01"),
        ("GymFit", "monthly", "29.00", "2026-09-05"),
        ("StreamCo", "monthly", "13.99", "2026-09-03")]
    assert out["active_monthly_cost"] == "1142.99" and out["active_annual_cost"] == "13715.88"  # x 12
    assert out["stopped"] == [] and out["with_price_changes"] == []
    assert out["recurring"][2]["next_expected"] == "2026-10-03" and out["recurring"][2]["occurrences"] == 9
    assert [(r["name"], r["monthly_amount"]) for r in out["recurring_income"]] == [("Werkgever Demo BV", "3200.00")]


def test_recurring_price_change_and_stopped(run, demo):
    sql(demo, "UPDATE transactions SET amount = '-15.99' WHERE counterparty = 'StreamCo' AND booked_date >= '2026-07-01'")
    sql(demo, "DELETE FROM transactions WHERE counterparty = 'GymFit' AND booked_date >= '2026-07-01'")
    out = run("cashflow.py", "recurring", "--as-of", AS_OF, db=demo)
    stream = next(r for r in out["recurring"] if r["name"] == "StreamCo")
    # 13.99 -> 15.99 on 3 July: +2.00, 2.00 / 13.99 = 0.14296 -> 0.1430
    assert stream["price_changes"] == [{"date": "2026-07-03", "from": "13.99", "to": "15.99", "change": "2.00",
                                        "change_pct": "0.1430"}]
    assert stream["monthly_cost"] == "15.99" and out["with_price_changes"] == ["StreamCo"]
    # GymFit: last charge 5 June, 117 days before 30 September, more than 1.5 x 30 days -> stopped
    assert [(s["name"], s["last_date"], s["days_since_last"]) for s in out["stopped"]] == [("GymFit", "2026-06-05", 117)]
    assert out["active_monthly_cost"] == "1115.99"  # 1100.00 + 15.99, the stopped one is not counted
    # one month after the last charge it is not yet "stopped": 5 June -> 10 July is 35 days
    early = run("cashflow.py", "recurring", "--as-of", "2026-07-10", db=demo)
    assert early["stopped"] == [] and "GymFit" in [r["name"] for r in early["recurring"]]


def test_recurring_tolerance_and_quarterly(run, mini):
    for d, amt in [("2026-01-10", "-90.00"), ("2026-02-10", "-97.00"), ("2026-03-10", "-104.00"), ("2026-04-10", "-98.00")]:
        mini.tx(1, d, amt, cp="Energy Co")           # varies about 7% each month
    for d in ["2025-10-01", "2026-01-02", "2026-04-01"]:
        mini.tx(1, d, "-60.00", cp="Water Board 2026")   # gaps of 93 and 89 days
    out = run("cashflow.py", "recurring", "--as-of", "2026-04-30", db=mini.path)
    # quarterly 60.00 -> 20.00 a month; the energy bill is not steady within 1%
    assert [(r["name"], r["cadence"], r["monthly_cost"], r["next_expected"]) for r in out["recurring"]] == [
        ("Water Board 2026", "quarterly", "20.00", "2026-07-01")]
    wide = run("cashflow.py", "recurring", "--as-of", "2026-04-30", "--amount-tolerance", "0.10", db=mini.path)
    assert [r["name"] for r in wide["recurring"]] == ["Energy Co", "Water Board 2026"]  # 98.00 before 20.00
    assert run("cashflow.py", "recurring", "--as-of", AS_OF, "--amount-tolerance", "x", db=mini.path,
               expect_ok=False)["ok"] is False


def test_recurring_empty_ledger(run, mini):
    out = run("cashflow.py", "recurring", "--as-of", AS_OF, db=mini.path)
    assert out["recurring"] == [] and out["active_monthly_cost"] == "0.00"


# ====================== runway ======================

def test_runway_demo(run, demo):
    out = run("cashflow.py", "runway", "--as-of", AS_OF, db=demo)
    # Checking: 5000 + 9 x (3200 - 1142.99 - 300 - 500) - groceries 1646.00 - card bills 560.45
    #         = 5000 + 11313.09 - 1646.00 - 560.45 = 14106.64.   Savings: 20000 + 9 x 300 = 22700.00
    assert out["liquid_cash"] == "36806.64"
    assert [(a["account"], a["value"]) for a in out["accounts_counted"]] == [
        ("DemoBank / Checking", "14106.64"), ("DemoBank / Savings", "22700.00")]
    assert {a["account_kind"] for a in out["cash_not_counted"]} == {"brokerage", "crypto", "credit_card"}
    assert out["card_debt"] == "61.30"  # September dining, not yet paid
    # Apr..Sep spending: 1353.89 + 1465.09 + 1320.79 + 1423.79 + 1486.14 + 1375.74 = 8425.44 -> 1404.24 a month
    assert [m["spending"] for m in out["spending_months"]] == ["1353.89", "1465.09", "1320.79", "1423.79",
                                                               "1486.14", "1375.74"]
    assert out["average_monthly_spending"] == "1404.24"
    assert out["runway_months"] == "26.2"  # 36806.64 / 1404.24 = 26.21
    assert out["target"] == {"target_months": "6", "min_months": "3", "max_months": None, "status": "within_range"}
    assert out["complete"] is True and "NL00DEMO" not in json.dumps(out)


def test_runway_options(run, demo):
    out = run("cashflow.py", "runway", "--as-of", AS_OF, "--months", "3", db=demo)
    # Jul..Sep: 1423.79 + 1486.14 + 1375.74 = 4285.67 -> 1428.56 a month; 36806.64 / 1428.5567 = 25.76 -> 25.8
    assert out["average_monthly_spending"] == "1428.56" and out["runway_months"] == "25.8"
    only = run("cashflow.py", "runway", "--as-of", AS_OF, "--liquid-kinds", "checking", db=demo)
    assert only["liquid_cash"] == "14106.64" and only["runway_months"] == "10.0"  # 14106.64 / 1404.24 = 10.05
    # mid-month: September is not complete, so the window is Mar..Aug:
    # 1421.74 + 1353.89 + 1465.09 + 1320.79 + 1423.79 + 1486.14 = 8471.44 -> 1411.91
    mid = run("cashflow.py", "runway", "--as-of", "2026-09-20", db=demo)
    assert [m["month"] for m in mid["spending_months"]][0] == "2026-03" and mid["average_monthly_spending"] == "1411.91"
    # balances are month-end snapshots: on 20 September the latest stored balance is 31 August
    assert mid["accounts_counted"][0]["data_date"] == "2026-08-31"


def test_runway_short_history_and_empty(run, demo, mini):
    short = run("cashflow.py", "runway", "--as-of", "2026-02-28", db=demo)
    # only January and February exist: (1389.39 + 1318.09) / 2 = 1353.74
    assert short["average_monthly_spending"] == "1353.74" and len(short["spending_months"]) == 2
    assert any("Only 2 complete month" in n for n in short["notes"])
    empty = run("cashflow.py", "runway", "--as-of", AS_OF, db=mini.path)
    assert empty["runway_months"] is None and empty["liquid_cash"] == "0.00" and empty["accounts_counted"] == []


# ====================== compare ======================

def test_compare_demo(run, demo):
    clean(run, demo)
    out = run("cashflow.py", "compare", "--as-of", AS_OF, db=demo)
    assert out["current_period"] == {"from": "2026-09", "to": "2026-09"}
    assert out["previous_period"] == {"from": "2026-08", "to": "2026-08"}
    # dining 61.30 vs 150.00 = -88.70 (-59.13%); groceries 171.45 vs 193.15 = -21.70; the rest unchanged
    assert [(c["category"], c["change"]) for c in out["spending_changes"]] == [
        ("Dining", "-88.70"), ("Groceries", "-21.70"), ("Housing", "0.00"), ("Subscriptions", "0.00")]
    assert out["spending_changes"][0]["change_pct"] == "-0.5913"
    assert out["spending"] == {"current": "1375.74", "previous": "1486.14", "change": "-110.40", "change_pct": "-0.0743"}
    assert out["net"]["change"] == "110.40" and out["income"]["change"] == "0.00"

    q = run("cashflow.py", "compare", "--as-of", AS_OF, "--months", "3", db=demo)
    # Jul-Sep 4285.67 against Apr-Jun 1353.89 + 1465.09 + 1320.79 = 4139.77 -> +145.90
    assert q["previous_period"] == {"from": "2026-04", "to": "2026-06"} and q["spending"]["change"] == "145.90"
    # dining: 95.20 + 150.00 + 61.30 = 306.50 against 42.00 + 120.75 = 162.75 -> +143.75, the biggest change
    assert (q["spending_changes"][0]["category"], q["spending_changes"][0]["change"]) == ("Dining", "143.75")


def test_compare_new_category_and_empty(run, demo, mini):
    clean(run, demo)
    out = run("cashflow.py", "compare", "--as-of", AS_OF, "--end", "2026-03", db=demo)
    # February had no dining: 88.50 against 0.00 has no percentage
    dining = next(c for c in out["spending_changes"] if c["category"] == "Dining")
    assert (dining["current"], dining["previous"], dining["change_pct"]) == ("88.50", "0.00", None)
    empty = run("cashflow.py", "compare", "--as-of", AS_OF, db=mini.path)
    assert empty["spending_changes"] == [] and empty["spending"]["change"] == "0.00" and len(empty["notes"]) == 1


# ====================== check ======================

def test_check_demo_reconciles(run, demo):
    out = run("cashflow.py", "check", "--as-of", AS_OF, "--all", db=demo)
    # 5 accounts x 9 month-to-month intervals (Dec -> Jan ... Aug -> Sep)
    assert out["checked"] == 45 and out["mismatch_count"] == 0 and out["all_ok"] is True
    assert all(o["unexplained"] == "0.00" for o in out["opening"]) and out["not_checkable"] == []
    jan_card = next(r for r in out["intervals"] if r["account"] == "DemoBank / Credit Card" and r["month"] == "2026-01")
    # the card balance is the amount owed: a -64.00 purchase raises it by 64.00
    assert (jan_card["balance_change"], jan_card["transactions_sum"], jan_card["ok"]) == ("64.00", "64.00", True)


def test_check_finds_missing_and_extra_transactions(run, demo):
    sql(demo, "DELETE FROM transactions WHERE description = 'SUPERMARKT DEMO' AND booked_date = '2026-03-10'")
    sql(demo, "INSERT INTO transactions(account_id, booked_date, amount, currency, kind, description, dedupe_key) "
              "VALUES (5, '2026-05-20', '-10.00', 'EUR', 'cash', 'Duplicate', 'dup-1')")
    out = run("cashflow.py", "check", "--as-of", AS_OF, db=demo)
    assert out["mismatch_count"] == 2 and out["checked"] == 45 and out["all_ok"] is False
    got = {(m["account"], m["month"]): m for m in out["mismatches"]}
    # March groceries (-190.25) missing: the balance fell 190.25 more than the transactions explain
    assert got[("DemoBank / Checking", "2026-03")]["difference"] == "-190.25"
    # an extra 10.00 card purchase: transactions say 10.00 more is owed than the balance shows
    assert got[("DemoBank / Credit Card", "2026-05")]["difference"] == "-10.00"
    one = run("cashflow.py", "check", "--as-of", AS_OF, "--account", "1", db=demo)
    assert one["checked"] == 9 and one["mismatch_count"] == 1
    run("cashflow.py", "check", "--account", "77", db=demo, expect_ok=False)


def test_check_gaps_opening_and_empty(run, mini):
    assert run("cashflow.py", "check", "--as-of", AS_OF, db=mini.path)["checked"] == 0
    mini.balance(1, "2026-01-31", "1000.00")      # history starts with 1000 already on the account
    mini.tx(1, "2026-02-10", "-100.00")
    mini.tx(1, "2026-03-10", "-50.00")
    mini.balance(1, "2026-03-15", "999.00")       # superseded by the later March balance
    mini.balance(1, "2026-03-31", "850.00")       # no February balance: one interval over two months
    mini.tx(2, "2026-03-01", "5.00")              # an account with transactions but no balance at all
    out = run("cashflow.py", "check", "--as-of", AS_OF, "--all", db=mini.path)
    assert out["checked"] == 1 and out["all_ok"] is True
    row = out["intervals"][0]
    assert (row["from_date"], row["to_date"], row["months_spanned"], row["transactions_sum"]) == \
           ("2026-01-31", "2026-03-31", 2, "-150.00")
    assert out["opening"][0]["unexplained"] == "1000.00"
    assert [(n["account_id"], n["transactions"]) for n in out["not_checkable"] if n["transactions"]] == [(2, 1)]


# ====================== debt ======================

def test_linear_schedule_by_hand():
    # 1200 over 12 months at 12% a year (1% a month): repayment 100 a month,
    # interest 12, 11, ... 1 = 78 in total; first payment 112, last 101
    rows = debt.build_schedule(Dec("1200"), Dec("0.12"), 12, "linear")
    assert [r["interest"] for r in rows] == [Dec(n) for n in range(12, 0, -1)]
    assert all(r["principal"] == Dec("100.00") for r in rows) and rows[-1]["balance"] == 0
    s = debt.summarise(rows, "2026-01")
    assert (s["total_interest"], s["first_payment"], s["last_payment"], s["payoff_month"]) == \
           (Dec("78.00"), Dec("112.00"), Dec("101.00"), "2026-12")


def test_annuity_schedule_by_hand():
    # 1000 over 2 months at 1% a month: payment = 1000 x 0.01 / (1 - 1.01^-2) = 10 / 0.0197040 = 507.51
    # month 1: interest 10.00, repay 497.51, balance 502.49
    # month 2: interest 5.02 (5.0249), repay 502.49, payment 507.51
    assert debt.annuity_payment(Dec("1000"), Dec("0.12"), 2) == Dec("507.51")
    rows = debt.build_schedule(Dec("1000"), Dec("0.12"), 2, "annuity")
    assert [(r["interest"], r["principal"], r["balance"]) for r in rows] == [
        (Dec("10.00"), Dec("497.51"), Dec("502.49")), (Dec("5.02"), Dec("502.49"), Dec("0.00"))]
    assert debt.annuity_payment(Dec("1200"), Dec("0"), 12) == Dec("100.00")  # no interest: principal / months


def test_annuity_30_year_invariants():
    p, rate, n = Dec("250000"), Dec("0.0385"), 360
    rows = debt.build_schedule(p, rate, n, "annuity")
    # independent check of the payment with the closed formula in floats: about 1172.0
    r = 0.0385 / 12
    expected = 250000 * r / (1 - (1 + r) ** -360)
    assert abs(float(rows[0]["payment"]) - expected) < 0.005
    assert len(rows) == 360 and rows[-1]["balance"] == 0
    assert sum(x["principal"] for x in rows) == p
    assert len({x["payment"] for x in rows[:-1]}) == 1                   # level payments
    assert abs(rows[-1]["payment"] - rows[0]["payment"]) < Dec("2")     # last one only absorbs rounding
    assert all(a["principal"] < b["principal"] for a, b in zip(rows[:-2], rows[1:-1]))  # repayment grows


def test_extra_and_lump_sum_by_hand():
    # linear 1200 / 12 months / 1% a month with 100 extra: 200 off every month -> 6 months,
    # interest 12 + 10 + 8 + 6 + 4 + 2 = 42 (36 less than 78)
    rows = debt.build_schedule(Dec("1200"), Dec("0.12"), 12, "linear", extra=Dec("100"))
    assert len(rows) == 6 and sum(r["interest"] for r in rows) == Dec("42.00")
    # lump sum 600 with the first payment: balance 1200 -> 500 after month 1 (interest 12),
    # then 5 months of 100 with interest 5 + 4 + 3 + 2 + 1 -> 27 in total, 6 months
    rows = debt.build_schedule(Dec("1200"), Dec("0.12"), 12, "linear", lump_sum=Dec("600"))
    assert len(rows) == 6 and sum(r["interest"] for r in rows) == Dec("27.00") and rows[0]["extra"] == Dec("600")
    # extra larger than the debt is capped: 1200 debt, 5000 extra -> one payment of 1200 + 12 interest
    rows = debt.build_schedule(Dec("1200"), Dec("0.12"), 12, "linear", extra=Dec("5000"))
    assert len(rows) == 1 and rows[0]["payment"] == Dec("1212.00")


def test_schedule_rejects_impossible_inputs():
    with pytest.raises(debt.DebtError):      # 5.00 a month does not cover 10.00 interest
        debt.build_schedule(Dec("1000"), Dec("0.12"), None, "annuity", payment=Dec("5"))
    with pytest.raises(debt.DebtError):      # 3.85 instead of 0.0385
        debt.build_schedule(Dec("1000"), Dec("3.85"), 12)
    with pytest.raises(debt.DebtError):
        debt.build_schedule(Dec("0"), Dec("0.03"), 12)
    with pytest.raises(debt.DebtError):
        debt.build_schedule(Dec("1000"), Dec("0.03"), 0)
    # fixed payment decides the term: 1000 at 1% a month with 507.51 -> the same 2 months as above
    assert len(debt.build_schedule(Dec("1000"), Dec("0.12"), None, "annuity", payment=Dec("507.51"))) == 2


def test_debt_cli_schedule_and_payoff(run):
    loan = ("--principal", "1200", "--rate", "0.12", "--months", "12", "--type", "linear", "--start", "2026-01")
    out = run("debt.py", "schedule", *loan, "--full")
    assert out["summary"]["total_interest"] == "78.00" and out["summary"]["payoff_month"] == "2026-12"
    assert out["summary"]["total_paid"] == "1278.00" and len(out["schedule"]) == 12
    assert out["schedule"][0] == {"month": "2026-01", "n": 1, "interest": "12.00", "principal": "100.00",
                                  "extra": "0.00", "payment": "112.00", "balance": "1100.00"}
    assert out["yearly"] == [{"year": "2026", "payments": 12, "interest": "78.00", "principal": "1200.00",
                              "extra": "0.00", "paid": "1278.00", "end_balance": "0.00"}]
    assert "schedule" not in run("debt.py", "schedule", *loan)

    pay = run("debt.py", "payoff", *loan, "--extra", "100")
    assert pay["without_extra"]["payoff_month"] == "2026-12" and pay["with_extra"]["payoff_month"] == "2026-06"
    assert pay["difference"] == {"months_sooner": 6, "interest_saved": "36.00"}
    assert "nothing to compare" in run("debt.py", "payoff", *loan, expect_ok=False)["error"]
    assert "does not cover" in run("debt.py", "schedule", "--principal", "1000", "--rate", "0.12", "--payment", "5",
                                   expect_ok=False)["error"]
    assert run("debt.py", "schedule", "--principal", "1000", expect_ok=False)["ok"] is False


def test_prepay_vs_invest_by_hand(run):
    loan = ("--principal", "1200", "--rate", "0.12", "--months", "12", "--type", "linear", "--start", "2026-01",
            "--extra", "100")
    # With a 0% return nothing grows, so the comparison is pure bookkeeping.
    # Outlay in both scenarios: scheduled payments 1278 + 12 x 100 extra = 2478.
    # Prepay: the loan costs 1200 + 42 interest = 1242 -> 2478 - 1242 = 1236 left to invest.
    # Invest: 12 x 100 = 1200 invested. Difference = -36 = exactly the interest saved.
    zero = run("debt.py", "prepay-vs-invest", *loan, "--return", "0")
    assert zero["prepay"]["end_value"] == "1236.00" and zero["invest"]["end_value"] == "1200.00"
    assert zero["end_value_invest_minus_prepay"] == "-36.00" and zero["horizon_months"] == 12
    assert zero["prepay"]["debt_free_month"] == "2026-06" and zero["invest"]["debt_free_month"] == "2026-12"
    # after 6 months: 600 invested against 600 still owed (1200 - 6 x 100)
    assert zero["at_prepay_payoff"]["invest_portfolio"] == "600.00"
    assert zero["at_prepay_payoff"]["invest_remaining_debt"] == "600.00"
    # Repaying early earns the loan rate: 1% a month = 1.01^12 - 1 = 12.68% a year. That is the break-even.
    assert abs(Dec(zero["breakeven_annual_return"]) - Dec("0.126825")) < Dec("0.0005")
    at_be = run("debt.py", "prepay-vs-invest", *loan, "--return", "0.126825")
    assert abs(Dec(at_be["end_value_invest_minus_prepay"])) < Dec("0.05")
    high = run("debt.py", "prepay-vs-invest", *loan, "--return", "0.20")
    assert Dec(high["end_value_invest_minus_prepay"]) > 0
    # the output states its assumptions and gives no advice
    names = [a["assumption"] for a in high["assumptions"]]
    assert "assumed annual investment return" in names and "taxes, penalties, fees" in names
    assert high["note"].startswith("No recommendation")
    assert "recommend" not in json.dumps({k: v for k, v in high.items() if k != "note"}).lower()


def test_prepay_vs_invest_one_month_growth():
    # 2 months, lump sum 500 on a 1000 linear loan at 1% a month, return 21% a year.
    # Baseline: month 1 pays 500 + 10, month 2 pays 500 + 5.
    # Prepay: month 1 pays 500 + 500 + 10 and the loan is gone; in month 2 the freed 505 is invested -> 505.
    # Invest: 500 invested at the end of month 1 grows one month: 500 x 1.21^(1/12).
    base = debt.build_schedule(Dec("1000"), Dec("0.12"), 2, "linear")
    fast = debt.build_schedule(Dec("1000"), Dec("0.12"), 2, "linear", lump_sum=Dec("500"))
    assert len(fast) == 1
    res = debt.prepay_vs_invest(base, fast, Dec("0"), Dec("500"), Dec("0.21"))
    assert res["prepay_end_value"] == Dec("505.00")
    assert abs(float(res["invest_end_value"]) - 500 * 1.21 ** (1 / 12)) < 1e-6


def test_debt_from_asset(run, demo):
    out = run("debt.py", "schedule", "--from-asset", "Home mortgage", "--as-of", AS_OF, db=demo)
    # stored: 257500.00 owed on 2026-09-30, 2.5%, ends 2051-06 -> (2051 - 2026) x 12 + (6 - 9) = 297 months
    a = {x["assumption"]: x["value"] for x in out["assumptions"]}
    assert a["loan balance"] == "257500.00" and a["annual interest rate"] == "0.0250"
    assert a["remaining term in months"] == 297 and a["first payment month"] == "2026-10"
    assert out["stored_loan"]["balance_date"] == "2026-09-30" and out["summary"]["months"] == 297
    assert out["summary"]["payoff_month"] == "2051-06" and out["summary"]["total_repaid"] == "257500.00"
    r = 0.025 / 12
    assert abs(float(out["summary"]["first_payment"]) - 257500 * r / (1 - (1 + r) ** -297)) < 0.005
    # the demo's stored payment (1050.00) is not what these terms give: that is flagged, not hidden
    assert out["payment_check"]["stored_monthly_payment"] == "1050.00"

    # earlier as-of: the June valuation (259000.00) is used and the term is 3 months longer
    june = run("debt.py", "schedule", "--from-asset", "Home mortgage", "--as-of", "2026-06-30", db=demo)
    a = {x["assumption"]: x["value"] for x in june["assumptions"]}
    assert a["loan balance"] == "259000.00" and a["remaining term in months"] == 300
    # explicit arguments win over the stored values
    over = run("debt.py", "schedule", "--from-asset", "Home mortgage", "--as-of", AS_OF, "--months", "120",
               "--rate", "0.03", "--type", "linear", db=demo)
    assert over["summary"]["months"] == 120 and over["summary"]["first_payment"] == "2789.58"  # 2145.83 + 643.75
    stored = run("debt.py", "schedule", "--from-asset", "Home mortgage", "--as-of", AS_OF, "--use-stored-payment",
                 db=demo)
    assert stored["summary"]["first_payment"] == "1050.00" and stored["summary"]["months"] > 297

    assert "not a liability" in run("debt.py", "schedule", "--from-asset", "Home", db=demo, expect_ok=False)["error"]
    missing = run("debt.py", "schedule", "--from-asset", "Car loan", db=demo, expect_ok=False)
    assert missing["liabilities"] == ["Home mortgage"]


def test_help_text_is_the_docstring(tmp_path):
    for tool in ("categorize.py", "match_transfers.py", "cashflow.py", "debt.py"):
        proc = subprocess.run([sys.executable, str(ROOT / "tools" / tool), "--help"], capture_output=True, text=True,
                              cwd=tmp_path)
        assert proc.returncode == 0 and "Usage:" in proc.stdout and f"tools/{tool}" in proc.stdout
