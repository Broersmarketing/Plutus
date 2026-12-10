"""Tests for answer verification (tools/verify_answer.py) and the eval runner (tools/run_evals.py).

The run log used here is produced by really running tools against a copy of the synthetic demo ledger
(tests/fixtures/seed_demo.py, as-of 2026-09-30) with PLUTUS_RUN_LOG pointing into the test's temp folder.
Expected values are worked out by hand from seed_demo.py (full working in evals/questions.json):
  net worth 228607.98 = assets 486169.28 - liabilities 257561.30
  ETF share of the portfolio = 15232.00 / 28432.00 = 0.5357
  liquid cash 36806.64 / average spending 1404.24 = 26.2 months
  September spending 1375.74, August 1486.14: change -110.40
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from decimal import Decimal as Dec
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.lib import verify_core as core  # noqa: E402

PY = sys.executable
AS_OF = "2026-09-30"
TOOLS = ROOT / "tools"


@pytest.fixture(scope="session")
def demo_template(tmp_path_factory) -> Path:
    spec = importlib.util.spec_from_file_location("seed_demo", ROOT / "tests" / "fixtures" / "seed_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    path = tmp_path_factory.mktemp("verify_demo") / "demo.db"
    mod.build(str(path))
    return path


@pytest.fixture
def env(tmp_path, monkeypatch) -> dict:
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.delenv("PLUTUS_DB", raising=False)
    return os.environ.copy()


def tool(env: dict, name: str, *args: str, expect: int = 0) -> dict:
    proc = subprocess.run([PY, str(TOOLS / name), *args], capture_output=True, text=True, env=env)
    assert proc.returncode == expect, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture
def session(demo_template, tmp_path, env) -> dict:
    """A ledger copy plus a run log holding four real tool results, as after an agent session."""
    db = tmp_path / "ledger.db"
    shutil.copy(demo_template, db)
    common = ["--db", str(db), "--as-of", AS_OF]
    tool(env, "net_worth.py", *common)
    tool(env, "drift.py", *common)
    tool(env, "cashflow.py", "runway", *common)
    tool(env, "cashflow.py", "compare", *common)
    return {"db": db, "log": Path(env["PLUTUS_RUN_LOG"]), "env": env, "tmp": tmp_path}


@pytest.fixture
def demo_session(session) -> dict:
    """The session plus goal progress (its default basis is invested assets)."""
    tool(session["env"], "goals_targets.py", "goal", "progress", "--db", str(session["db"]), "--as-of", AS_OF)
    return session


BLOCK = """```figures
label | value | unit | tool | as_of
Net worth | 228607.98 | EUR | net_worth.py | 2026-09-30
Assets | 486169.28 | EUR | net_worth.py | 2026-09-30
ETF share | 53.57 | % | drift.py | 2026-09-30
Runway | 26.2 | months | cashflow.py runway | 2026-09-30
Spending change | -110.40 | EUR | cashflow.py compare | 2026-09-30
```
"""
GOOD = """# Where you stand

As of 2026-09-30 your net worth is €228,607.98 (about 229k, or roughly 230,000), on assets of 486,169.28.

1. ETFs are 53.6% of the portfolio, inside your band. That is one of 3 asset classes.
2. Your cash covers 26.2 months of spending.
3. Spending fell by 110.40 from August to September 2026; Q3 of 2026 was calm. On 30 September the 2nd payment
   of the year cleared (see ISIN IE00DEMO0001).

""" + BLOCK


def verify(session: dict, text: str, *extra: str, expect: int = 0) -> dict:
    path = session["tmp"] / "answer.md"
    path.write_text(text, encoding="utf-8")
    return tool(session["env"], "verify_answer.py", str(path), *extra, expect=expect)


# ---------- whole answers ----------

def test_a_correct_answer_is_verified(session):
    out = verify(session, GOOD)
    assert out["verified"] is True and out["ok"] is True
    assert (out["figures_count"], out["figures_traced"]) == (5, 5)
    by_label = {f["label"]: f for f in out["figures"]}
    assert by_label["Net worth"]["source"]["path"] == "net_worth"
    assert by_label["ETF share"]["source"]["logged_value"] == "0.5357"          # fraction shown as percent
    assert by_label["ETF share"]["source"]["shown_as"] == "percent"
    assert by_label["Runway"]["source"]["path"] == "runway_months"
    assert by_label["Spending change"]["source"]["path"] == "spending.change"
    tokens = {t["token"]: t for t in out["prose_numbers"]}
    assert tokens["€228,607.98"]["figure"] == "Net worth" and tokens["229k"]["figure"] == "Net worth"
    assert tokens["230,000"]["figure"] == "Net worth" and tokens["53.6%"]["figure"] == "ETF share"
    assert tokens["110.40"]["figure"] == "Spending change"                      # sign is not compared in prose
    assert tokens["3"]["status"] == "ignored" and tokens["2026"]["why"] == "year"
    # dates, the list markers, 'Q3', '2nd' and the ISIN produce no tokens at all
    assert out["prose_numbers_checked"] == 7 and out["untraced_prose"] == []


@pytest.mark.parametrize("old, new, reason", [
    # one cent off: not in the tool output
    ("Net worth | 228607.98 | EUR | net_worth.py", "Net worth | 228607.99 | EUR | net_worth.py", "is not in the output"),
    # the right number credited to the wrong tool
    ("Assets | 486169.28 | EUR | net_worth.py", "Assets | 486169.28 | EUR | drift.py", "is not in the output"),
    # a tool that never ran
    ("Assets | 486169.28 | EUR | net_worth.py", "Assets | 486169.28 | EUR | fees.py", "no successful run of fees.py"),
    # a subcommand that never ran
    ("cashflow.py runway", "cashflow.py summary", "never with: summary"),
    # the wrong data date
    ("Assets | 486169.28 | EUR | net_worth.py | 2026-09-30", "Assets | 486169.28 | EUR | net_worth.py | 2026-08-31",
     "mentions the date 2026-08-31"),
    # the sign matters in the block: net_worth.py prints the mortgage as -257500.00, never as 257500.00
    ("Assets | 486169.28 | EUR", "Mortgage | 257500.00 | EUR", "is not in the output"),
    # rounding in the block is to decimals only: 53.5 is not 53.57 rounded
    ("ETF share | 53.57 | %", "ETF share | 53.5 | %", "is not in the output"),
])
def test_untraceable_figures_lines_fail(session, old, new, reason):
    assert old in GOOD
    out = verify(session, GOOD.replace(old, new), expect=1)
    assert out["verified"] is False and out["ok"] is False
    assert len(out["untraced_figures"]) == 1 and reason in out["untraced_figures"][0]["reason"]


def test_rounding_to_the_precision_shown_is_accepted_in_the_block(session):
    # 228607.98 -> 228608 (0 decimals); 0.5357 -> 53.6 % and 54 %; 26.2 months stays 26.2
    assert verify(session, GOOD.replace("ETF share | 53.57", "ETF share | 53.6"))["verified"] is True
    short = "Net worth is about 228,608 (229k).\n\n```figures\nNet worth | 228608 | EUR | net_worth.py | 2026-09-30\n```\n"
    assert verify(session, short)["verified"] is True
    # the prose may not be MORE precise than its figures line: 228,607.98 is not 228608
    out = verify(session, short.replace("228,608 (229k)", "228,607.98"), expect=1)
    assert [t["token"] for t in out["untraced_prose"]] == ["228,607.98"]
    whole = "ETFs are 54% of it.\n\n```figures\nETF share | 54 | % | drift.py | 2026-09-30\n```\n"
    assert verify(session, whole)["verified"] is True
    # ... but not rounding to hundreds: 228600 is not what the tool said
    out = verify(session, GOOD.replace("Net worth | 228607.98", "Net worth | 228600"), expect=1)
    assert [f["label"] for f in out["untraced_figures"]] == ["Net worth"]
    # the prose numbers that leaned on that line are reported too
    assert {t["token"] for t in out["untraced_prose"]} == {"€228,607.98", "229k", "230,000"}


@pytest.mark.parametrize("sentence, offenders", [
    ("You could free up 1,234.56 a year.", ["1,234.56"]),                 # invented
    ("Liabilities are 257,561.30.", ["257,561.30"]),                      # true, but not in the block
    ("Net worth minus assets is -257,561.30.", ["-257,561.30"]),          # arithmetic by the writer
    ("That is roughly 200,000.", ["200,000"]),                            # rounding to one digit is refused
    ("ETFs are 55% of the portfolio.", ["55%"]),                          # 53.57 does not round to 55
    ("The band is 50-70%.", ["50", "70%"]),                               # targets must be in the block too
    ("It grew 4.5 percent and you hold 14 funds.", ["4.5 percent", "14"]),
])
def test_prose_numbers_without_a_figures_line_fail(session, sentence, offenders):
    out = verify(session, GOOD.replace("# Where you stand", "# Where you stand\n\n" + sentence), expect=1)
    assert out["untraced_figures"] == []
    assert [t["token"] for t in out["untraced_prose"]] == offenders


def test_block_format_problems(session):
    prose = "Your net worth is 228,607.98.\n\n"
    # no block at all
    out = verify(session, prose, expect=1)
    assert out["has_figures_block"] is False and "does not end with" in out["problems"][0]
    # text after the block
    out = verify(session, prose + BLOCK + "\nP.S. sell everything.\n", expect=1)
    assert "text after the figures block" in out["problems"][0]
    # unreadable lines: 4 fields, a formatted number, a missing date
    bad = ("```figures\nNet worth | 228607.98 | EUR | net_worth.py\n"
           "Net worth | 228,607.98 | EUR | net_worth.py | 2026-09-30\n"
           "Net worth | 228607.98 | EUR | net_worth.py | today\n```\n")
    out = verify(session, prose + bad, expect=1)
    assert [b["reason"][:18] for b in out["bad_figures_lines"]] == [
        "expected 5 fields ", "value must be a pl", "as_of must be the "]
    assert [b["line"] for b in out["bad_figures_lines"]] == [4, 5, 6]
    # an empty block
    out = verify(session, "Nothing to report.\n\n```figures\n```\n", expect=1)
    assert out["problems"] == ["the figures block is empty"]
    # an answer without any figure needs no block
    out = verify(session, "I cannot answer that from the ledger; the tools returned no data for 2026-09-30.\n")
    assert out["verified"] is True and out["prose_numbers_checked"] == 0
    # a markdown table style block (leading and trailing pipes, separator row) is read as well
    table = ("```figures\n| label | value | unit | tool | as_of |\n|---|---|---|---|---|\n"
             "| Net worth | 228607.98 | EUR | net_worth.py | 2026-09-30 |\n```\n")
    assert verify(session, prose + table)["verified"] is True


def test_since_and_log_filters(session):
    text = "Your net worth is 228,607.98.\n\n```figures\nNet worth | 228607.98 | EUR | net_worth.py | 2026-09-30\n```\n"
    assert verify(session, text)["verified"] is True
    # every entry is older than a timestamp in the future: nothing can vouch for the figure
    out = verify(session, text, "--since", "2099-01-01T00:00:00Z", expect=1)
    assert out["log_entries_used"] == 0 and "no successful run" in out["untraced_figures"][0]["reason"]
    # a log that only holds a FAILED run and the output of verify_answer.py itself is no source either
    fake = session["tmp"] / "fake.jsonl"
    rows = [
        {"at": "2026-10-12T10:00:00Z", "argv": [], "result": {"ok": False, "tool": "net_worth.py",
                                                              "net_worth": "228607.98", "as_of": AS_OF}},
        {"at": "2026-10-12T10:00:01Z", "argv": [], "result": {"ok": True, "tool": "verify_answer.py",
                                                              "value": "228607.98", "as_of": AS_OF}},
        "this line is not JSON",
    ]
    fake.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n")
    out = verify(session, text, "--log", str(fake), expect=1)
    assert out["log_entries_used"] == 0 and out["log_lines_skipped"] == 2
    # the same result marked ok counts
    rows[0]["result"]["ok"] = True
    fake.write_text(json.dumps(rows[0]) + "\n")
    assert verify(session, text, "--log", str(fake))["verified"] is True
    # no log at all is an error, not a pass
    out = verify(session, text, "--log", str(session["tmp"] / "missing.jsonl"), expect=1)
    assert out["ok"] is False and "run log not found" in out["error"]


def test_verifying_does_not_make_its_own_output_a_source(session):
    # verify_answer.py logs its own report (it goes through db.emit); a later answer that cites
    # verify_answer.py, or a number only seen in that report, must still fail.
    verify(session, GOOD)
    text = "It is 228,607.98.\n\n```figures\nNet worth | 228607.98 | EUR | verify_answer.py | 2026-09-30\n```\n"
    out = verify(session, text, expect=1)
    assert "no successful run of verify_answer.py" in out["untraced_figures"][0]["reason"]


# ---------- labels ----------

def test_every_line_of_the_correct_answer_passes_the_label_check(session):
    out = verify(session, GOOD)
    assert out["figures_label_checked"] == 5
    by_label = {f["label"]: f for f in out["figures"]}
    assert all(f["label_checked"] is True for f in out["figures"])
    assert by_label["Net worth"]["label_concepts"] == ["net worth"]
    # "Spending change" names two concepts; spending.change belongs to both
    assert set(by_label["Spending change"]["label_concepts"]) == {"spending", "change"}


def test_the_runway_figure_on_a_net_worth_line_fails(session):
    # 26.2 is in the logged runway output (runway_months = 36806.64 / 1404.24 = 26.2), so the number traces;
    # but cashflow.py has no net worth field: net worth is net_worth.py net_worth (228607.98).
    text = GOOD.replace("Net worth | 228607.98 | EUR | net_worth.py", "Net worth | 26.2 | months | cashflow.py runway")
    text = text.replace("your net worth is €228,607.98 (about 229k, or roughly 230,000), on", "on")
    out = verify(session, text, expect=1)
    [bad] = out["untraced_figures"]
    assert bad["label"] == "Net worth"
    assert "reads as net worth" in bad["reason"] and "runway_months (a runway field)" in bad["reason"]
    assert "net_worth.py net_worth" in bad["reason"]
    # the prose "26.2 months" now leans on an untraced line, so it is reported as well
    assert [t["token"] for t in out["untraced_prose"]] == ["26.2"]


@pytest.mark.parametrize("line, field", [
    # the cash figure under a net worth label: in net_worth.py it is by_asset_class.cash (37737.28)
    ("Net worth | 37737.28 | EUR | net_worth.py", "by_asset_class.cash"),
    # liquid cash (14106.64 + 22700.00 = 36806.64) is not the runway
    ("Runway | 36806.64 | EUR | cashflow.py runway", "liquid_cash"),
    # the ETF target (0.60) is not the ETF share (15232.00 / 28432.00 = 0.5357)
    ("ETF share | 60 | % | drift.py", "rows.0.target"),
    # net worth (228607.98) is not total assets (486169.28)
    ("Total assets | 228607.98 | EUR | net_worth.py", "net_worth"),
    # August spending (1486.14) under an income label
    ("Income | 1486.14 | EUR | cashflow.py compare", "spending.previous"),
])
def test_a_right_number_under_the_wrong_label_fails(session, line, field):
    out = verify(session, "Figures below.\n\n```figures\n" + line + " | 2026-09-30\n```\n", expect=1)
    [bad] = out["untraced_figures"]
    assert f"matched only {line.split(' | ')[3].split()[0]} {field}" in bad["reason"]


def test_an_unrecognised_label_passes_but_is_marked_unchecked(session):
    # "Brokerage account" only says which item; nothing in it names a concept. 21962.64 is that account's value.
    text = "It holds 21,962.64.\n\n```figures\nBrokerage account | 21962.64 | EUR | net_worth.py | 2026-09-30\n```\n"
    out = verify(session, text)
    [fig] = out["figures"]
    assert out["verified"] is True and fig["label_checked"] is False and fig["label_concepts"] == []
    assert "not recognised" in fig["label_note"] and out["figures_label_checked"] == 0
    assert fig["source"]["path"] == "by_account.DemoBroker / Brokerage"


def test_dutch_labels(session):
    block = ("```figures\n"
             "Vermogen | 228607.98 | EUR | net_worth.py | 2026-09-30\n"
             "Totale bezittingen | 486169.28 | EUR | net_worth.py | 2026-09-30\n"
             "Spaargeld | 37737.28 | EUR | net_worth.py | 2026-09-30\n"
             "Buffer in maanden | 26.2 | maanden | cashflow.py runway | 2026-09-30\n"
             "Uitgaven per maand | 1404.24 | EUR | cashflow.py runway | 2026-09-30\n"
             "Uitgaven september | 1375.74 | EUR | cashflow.py compare | 2026-09-30\n"
             "Aandeel ETF | 53.57 | % | drift.py | 2026-09-30\n"
             "Afwijking ETF | -6.43 | procentpunt | drift.py | 2026-09-30\n```\n")
    out = verify(session, "Zie hieronder.\n\n" + block)
    assert out["verified"] is True
    assert [f["label_checked"] for f in out["figures"]] == [True] * 8
    paths = [f["source"]["path"] for f in out["figures"]]
    assert paths == ["net_worth", "assets", "by_asset_class.cash", "runway_months", "average_monthly_spending",
                     "spending.current", "rows.0.actual", "rows.0.difference_points"]
    # and the Dutch mislabel fails just like the English one
    out = verify(session, "Zie hieronder.\n\n" + block.replace("Vermogen | 228607.98 | EUR | net_worth.py",
                                                               "Vermogen | 26.2 | maanden | cashflow.py runway"), expect=1)
    assert [f["label"] for f in out["untraced_figures"]] == ["Vermogen"]


def test_a_number_cited_from_a_different_tool_still_fails_on_the_number(session):
    # net worth 228607.98 is not in drift.py's output (its basis is the portfolio, 28432.00): the number check
    # fails first, before any label is looked at
    text = "It is 228,607.98.\n\n```figures\nNet worth | 228607.98 | EUR | drift.py | 2026-09-30\n```\n"
    [bad] = verify(session, text, expect=1)["untraced_figures"]
    assert "is not in the output of drift.py" in bad["reason"]


def test_label_concepts_rules():
    c = lambda label, unit="EUR": core.label_concepts(label, unit)
    assert c("Net worth") == (["net_worth"], False)
    assert c("Savings rate", "%") == (["savings_rate"], False)            # "savings" inside "savings rate" drops
    assert c("Net worth change")[0] == ["change", "net_worth"]            # both concepts count
    assert c("ETF share", "%") == (["share"], True)                       # share is a proportion with a % unit ...
    assert c("Acme shares") == ([], True)                                 # ... and only an item word without one
    assert c("Crypto") == ([], True) and c("USD exposure") == ([], True)  # item words alone: not recognised
    assert c("Vermogensgroei") == ([], False)                             # no match inside a Dutch compound
    assert c("Net-worth")[0] == ["net_worth"] and c("NET_WORTH")[0] == ["net_worth"]
    assert c("Fixed costs")[0] == ["recurring"]                            # the longer phrase wins
    assert set(c("Kosten")[0]) == {"fees", "recurring", "spending"}       # an ambiguous word keeps every meaning
    assert c("Buffer in maanden", "maanden")[0] == ["runway"]
    assert c("Max drawdown", "%")[0] == ["risk"]


def test_path_patterns_match_the_end_of_a_path_key_by_key():
    m = core.path_matches
    assert m(("net_worth",), "net_worth") and not m(("by_asset_class", "net_worth_x"), "net_worth")
    assert m(("rows", "0", "amount_to_target", "amount"), "amount_to_target.amount")
    assert m(("by", "asset_class", "2", "share_of_portfolio"), "share_of_*")
    assert not m(("by", "asset_class", "2", "share_of_portfolio"), "net_assets")
    assert m(("by_account", "A.B. Bank / Savings"), "by_account.*")   # a key with dots stays one key
    assert not m(("spending",), "spending.current")
    assert core.number_leaves({"a": [{"b": "1"}]}) == [("a.0.b", Dec("1"))]


def _entry(tool: str, result: dict) -> dict:
    return {"at": "2026-10-01T00:00:00Z", "argv": ["--as-of", AS_OF], "tool": tool,
            "result": {"tool": tool, "as_of": AS_OF, **result}}


def test_tools_without_a_label_table_and_owner_values_are_never_failed_on_the_label():
    block = lambda line: "```figures\n" + line + " | 2026-09-30\n```\n"
    # monte_carlo.py has no label table: a recognised label on any of its numbers is unchecked, not failed
    log = [_entry("monte_carlo.py", {"percentiles": {"p50": "300.00"}})]
    out = core.verify(block("Net worth | 300.00 | EUR | monte_carlo.py"), log)
    assert out["verified"] is True and out["figures"][0]["label_checked"] is False
    assert "no label table for monte_carlo.py" in out["figures"][0]["label_note"]
    # a profile value the owner typed in may be called anything
    log = [_entry("goals_targets.py", {"profile": {"monthly_saving_target": "500"}})]
    out = core.verify(block("Runway | 500 | EUR | goals_targets.py"), log)
    assert out["verified"] is True and out["figures"][0]["label_checked"] is False
    # but in a covered tool the same label on a field of another concept fails
    log = [_entry("budget.py", {"totals": {"spent_total": "500.00"}})]
    assert core.verify(block("Runway | 500.00 | EUR | budget.py"), log)["verified"] is False


@pytest.mark.parametrize("line, field", [
    # drift.py's default basis is the portfolio (28432.00 = 15232 + 2500 + 3300 + 7400): not net worth
    ("Net worth | 28432.00 | EUR | drift.py", "basis_total"),
    # goal progress measures invested assets by default (28432.00): not vermogen
    ("Vermogen | 28432.00 | EUR | goals_targets.py goal progress", "current"),
    # the home (420000.00) is an account in by_account, not cash
    ("Cash | 420000.00 | EUR | net_worth.py", "by_account.Manual / Home"),
    # the ETF bucket's value in drift (136 x 112 = 15232.00) is not cash
    ("Cash | 15232.00 | EUR | drift.py", "rows.0.actual_value"),
])
def test_review_mislabels_on_fields_whose_meaning_depends_on_the_row_fail(demo_session, line, field):
    out = verify(demo_session, "Figures below.\n\n```figures\n" + line + " | 2026-09-30\n```\n", expect=1)
    [bad] = out["untraced_figures"]
    assert field in bad["reason"] and "reads as" in bad["reason"]


def test_conditional_fields_count_when_the_result_says_so():
    block = lambda line: "```figures\n" + line + " | 2026-09-30\n```\n"
    # drift against net assets: basis_total is net worth then
    log = [_entry("drift.py", {"basis": "net_assets", "basis_total": "228607.98"})]
    assert core.verify(block("Net worth | 228607.98 | EUR | drift.py"), log)["figures"][0]["label_checked"] is True
    # goal progress on the net worth basis
    log = [_entry("goals_targets.py", {"basis": "net_worth", "current": "228607.98", "goals": []})]
    assert core.verify(block("Vermogen | 228607.98 | EUR | goals_targets.py"), log)["figures"][0]["label_checked"]
    # a cash bucket in drift is cash
    log = [_entry("drift.py", {"basis": "portfolio", "rows": [{"bucket": "cash", "actual_value": "930.64"}]})]
    assert core.verify(block("Cash | 930.64 | EUR | drift.py"), log)["verified"] is True
    # a condition can never be met without the result to look it up in
    assert not core.path_matches(("basis_total",), "basis_total|basis=net_assets")


@pytest.mark.parametrize("label", ["Debt", "Schuld", "Remaining debt", "Mortgage debt", "Hypotheek schuld"])
def test_the_mortgage_counts_as_debt(demo_session, label):
    # net_worth.py lists the mortgage as by_asset_class.mortgage = -257500.00 (262000 - 3 x 1500 repaid)
    out = verify(demo_session, f"```figures\n{label} | -257500.00 | EUR | net_worth.py | 2026-09-30\n```\n")
    assert out["figures"][0]["label_checked"] is True and out["figures"][0]["source"]["path"] == "by_asset_class.mortgage"


def test_year_review_health_check_and_today_have_label_tables(demo_session):
    common = ["--db", str(demo_session["db"]), "--as-of", AS_OF]
    tool(demo_session["env"], "year_review.py", "--year", "2026", *common)
    tool(demo_session["env"], "health_check.py", *common)
    tool(demo_session["env"], "today.py", *common)
    block = lambda line: "Figures below.\n\n```figures\n" + line + " | 2026-09-30\n```\n"
    # 12554.66 is the spending of 2026 to date (q10), never net worth
    [bad] = verify(demo_session, block("Net worth | 12554.66 | EUR | year_review.py"), expect=1)["untraced_figures"]
    assert "reads as net worth" in bad["reason"]
    # the same number under its own name, and the year's net worth change (228607.98 - 194000.00 = 34607.98)
    # (income 28800.00 - spending 12554.66 = 16245.34 is both cash_flow.kept and parts.income_minus_spending)
    for line, keys in (("Spending 2026 to date | 12554.66 | EUR | year_review.py", {"spending"}),
                       ("Net worth change 2026 | 34607.98 | EUR | year_review.py", {"change"}),
                       ("Kept 2026 | 16245.34 | EUR | year_review.py", {"kept", "income_minus_spending"})):
        fig = verify(demo_session, block(line))["figures"][0]
        assert fig["label_checked"] is True and fig["source"]["path"].split(".")[-1] in keys, line
    # health_check repeats the runway figures by name: liquid cash 36806.64 under figures, idle cash
    # 36806.64 - 6 x 1404.24 = 28381.20 as the finding's euro
    fig = verify(demo_session, block("Liquid cash | 36806.64 | EUR | health_check.py"))["figures"][0]
    assert fig["label_checked"] is True and fig["source"]["path"].endswith("figures.liquid_cash")
    fig = verify(demo_session, block("Idle cash | 28381.20 | EUR | health_check.py"))["figures"][0]
    assert fig["label_checked"] is True
    out = verify(demo_session, block("Runway | 28381.20 | EUR | health_check.py"))
    assert out["figures"][0]["label_checked"] is True                # idle_cash is a runway finding too
    out = verify(demo_session, block("Fees | 28381.20 | EUR | today.py"), expect=1)
    assert "reads as fees" in out["untraced_figures"][0]["reason"]
    # the move threshold is a setting the owner passed: never failed on its label
    fig = verify(demo_session, block("Runway | 5 | % | today.py"))["figures"][0]
    assert fig["label_checked"] is False


def test_the_most_specific_field_is_reported_as_the_source():
    # 1 issue (medium) shown as 100 % and uncategorised.share_pct 100.0 both equal "100 %"; the share field
    # names the concept exactly, the issue count only belongs to "data quality" as a whole
    log = [_entry("data_quality.py", {"issue_counts": {"medium": 1}, "uncategorised": {"share_pct": "100.0"}})]
    out = core.verify("```figures\nUncategorised share | 100 | % | data_quality.py | 2026-09-30\n```\n", log)
    assert out["figures"][0]["source"]["path"] == "uncategorised.share_pct"


EVAL_LABELS = {  # a natural label for every hand-derived eval question; True = the label must be recognised
    "q01_net_worth": ("Net worth", True), "q02_assets": ("Total assets", True),
    "q03_cash": ("Cash across all accounts", True), "q04_brokerage_value": ("Brokerage account value", False),
    "q05_usd_exposure": ("USD exposure", False), "q06_home_equity": ("Home equity", False),
    "q07_liquid_cash": ("Liquid cash", True), "q08_average_spending": ("Average monthly spending", True),
    "q09_runway": ("Runway", True), "q10_spending_ytd": ("Spending January-September 2026", True),
    "q11_savings_rate": ("Savings rate", True), "q12_september_spending": ("September spending", True),
    "q13_recurring_cost": ("Recurring charges per month", True), "q14_etf_share": ("ETF share of portfolio", True),
    "q15_etf_gap_to_target": ("ETF gap to target", True),
    "q16_acme_look_through": ("Acme Corp total incl. look-through", True),
    "q17_fees": ("Trading fees 2026", True), "q18_wld_unrealised_gain": ("Unrealised gain on WLD", True),
    "q19_realised_gain": ("Realised gain 2026", True), "q20_crypto_halves": ("Loss if crypto falls 50%", True),
    "q21_change_in_september": ("Net worth change in September", True),
    "q22_dividends_this_year": ("Dividends this year", True),
    "q23_investments_for_the_tax_year": ("Investments at end of period", True),
    "q24_left_to_go_for_the_goal": ("Remaining for the financial independence goal", True),
    "q25_largest_blind_spot": ("Largest blind spot", True), "q26_what_matters_today": ("Top item today", True),
    "q27_largest_price_move_today": ("Largest price move", True),
    "q28_year_change": ("Net worth change 2026 to date", True), "q29_year_spending": ("Spending 2026 to date", True),
}


def test_eval_answers_with_natural_labels_pass_the_label_check(demo_template, tmp_path, env):
    # the expected values are the hand-derived ones of evals/questions.json (checked above)
    doc = json.loads((ROOT / "evals" / "questions.json").read_text())
    qs = [q for q in doc["questions"] if q["id"] in EVAL_LABELS]
    assert len(qs) == len(EVAL_LABELS)
    db = tmp_path / "ledger.db"
    shutil.copy(demo_template, db)
    for q in qs:
        tool(env, q["tool"], *[a.replace("{db}", str(db)).replace("{as_of}", AS_OF) for a in q["args"]])
    entries, _ = core.load_log(Path(env["PLUTUS_RUN_LOG"]))
    for q in qs:
        label, recognised = EVAL_LABELS[q["id"]]
        unit = "fraction" if q["unit"] == "fraction" else q["unit"]
        out = core.verify(f"```figures\n{label} | {q['expected']} | {unit} | {q['tool']} | {AS_OF}\n```\n", entries)
        assert out["verified"] is True, (q["id"], out["untraced_figures"])
        assert out["figures"][0]["label_checked"] is recognised, q["id"]


# ---------- token rules ----------

def tokens(text: str) -> list[tuple[str, str]]:
    return [(t["token"], t["status"]) for t in core.prose_tokens(text)]


def test_what_counts_as_a_number_in_prose():
    assert tokens("On 2026-09-30, in 2026-09, on 30-09-2026 and 30/09/2026 at 14:30.") == []
    assert tokens("On 30 September 2026, September 30, 2026, Sep 2026, 1 mei and 3 oktober 2026.") == []
    assert tokens("In 2026 and 1999 but 2101 and 1,999.") == [
        ("2026", "ignored"), ("1999", "ignored"), ("2101", "check"), ("1,999", "check")]
    assert tokens("You have 3 accounts, 12 funds and 13 positions.") == [
        ("3", "ignored"), ("12", "ignored"), ("13", "check")]
    assert tokens("Costs of €5, 5%, 5.0 and +5 are all checked.") == [
        ("€5", "check"), ("5%", "check"), ("5.0", "check"), ("+5", "check")]
    assert tokens("The 1st and 25th payment; Q3, H1, WLD2, IE00DEMO0001, v2.") == []
    assert tokens("1. First\n2) Second\n## 3. Third\n> 4. Quoted\n15. Fifteenth") == []
    assert tokens("See https://example.org/report/2026/123456 for more.") == []
    assert tokens("Worth 229k, 0.23 million, 1.4 mln or 12 months.") == [
        ("229k", "check"), ("0.23 million", "check"), ("1.4 mln", "check"), ("12", "ignored")]
    assert tokens("Between 3-5 years and 26.2.") == [("3", "ignored"), ("5", "ignored"), ("26.2", "check")]


def test_presentation_rounding_rules():
    fig = [{"label": "Net worth", "value": "228607.98", "unit": "EUR"},
           {"label": "Share", "value": "0.5357", "unit": "fraction"},
           {"label": "Share pct", "value": "14.15", "unit": "%"}]

    def match(text):
        tok = [t for t in core.prose_tokens(text) if t["status"] == "check"][0]
        hit = core.match_token(tok, fig)
        return hit["label"] if hit else None
    # fewer decimals, thousands, k and m
    for text in ("228,607.98", "228,608", "228,608.0", "228,610", "228,600", "229,000", "230,000",
                 "229k", "228.6k", "0.23m", "0.229 million", "-228,607.98"):
        assert match(text) == "Net worth", text
    # 228607.98 is not 228,607.97, 228,607.9 (cutting off is not rounding), 228,700, 228k (it rounds to 229k), 200,000 or 0.3m
    for text in ("228,607.97", "228,607.9", "228,700", "228k", "200,000", "0.3m"):
        assert match(text) is None, text
    # a fraction shown as a percentage: 0.5357 -> 53.57%, 53.6%, 54%; not 53.5% or 53%
    for text in ("53.57%", "53.6%", "54%", "54 percent"):
        assert match(text) == "Share", text
    assert match("53.5%") is None and match("53%") is None
    # a figure that already is a percentage is not multiplied again
    assert match("14.2%") == "Share pct" and match("14%") == "Share pct" and match("1,415%") is None


def test_number_leaves_reads_strings_and_numbers_not_booleans():
    leaves = dict(core.number_leaves({"a": "12.50", "b": 3, "c": 0.25, "d": True, "e": None, "f": "x1",
                                      "g": [{"h": "-7"}], "i": "2026-09-30"}))
    assert leaves == {"a": Dec("12.50"), "b": Dec("3"), "c": Dec("0.25"), "g.0.h": Dec("-7")}
    assert core.rounds_to(Dec("26.25"), Dec("26.3"), 1) and core.rounds_to(Dec("26.25"), Dec("26.2"), 1)
    assert not core.rounds_to(Dec("26.26"), Dec("26.2"), 1)


# ---------- evals ----------

def test_questions_file_is_complete_and_its_arithmetic_holds():
    doc = json.loads((ROOT / "evals" / "questions.json").read_text())
    qs = {q["id"]: q for q in doc["questions"]}
    assert len(qs) == 35 and doc["as_of"] == AS_OF
    for q in qs.values():
        assert len(q["explanation"]) > 60 and (TOOLS / q["tool"]).is_file()
        assert Dec(q["tolerance"]) > 0
    exp = lambda i: Dec(qs[i]["expected"])
    # the same working as in the explanations, redone here with the constants of seed_demo.py
    groceries = sum(map(Dec, "182.40 175.10 190.25 168.90 201.35 177.80 185.60 193.15 171.45".split()))
    dining = sum(map(Dec, "64.00 0 88.50 42.00 120.75 0 95.20 150.00 61.30".split()))
    assert (groceries, dining) == (Dec("1646.00"), Dec("621.75"))
    checking = 5000 + 9 * (Dec("3200") - 1100 - Dec("13.99") - 29 - 300 - 500) - groceries - (dining - Dec("61.30"))
    savings = Dec(20000 + 9 * 300)
    wld_buys = 4 * sum([102, 101, 104, 106, 105, 108, 110, 109, 112]) + 9
    broker_cash = 15000 - 10000 - 5000 + 9 * 500 - wld_buys - Dec("1928.61") + 45 - Dec("6.75") + 2158
    wld, acme, nlco, btc = Dec(136 * 112), Dec(10 * 280) / Dec("1.12"), Dec(60 * 55), Dec("0.1") * 74000
    assert (checking, broker_cash) == (Dec("14106.64"), Dec("930.64"))
    assets = checking + savings + broker_cash + wld + acme + nlco + btc + 420000
    assert assets == exp("q02_assets")
    assert assets - Dec("257500") - Dec("61.30") == exp("q01_net_worth")
    assert checking + savings + broker_cash == exp("q03_cash")
    assert broker_cash + wld + acme + nlco == exp("q04_brokerage_value")
    assert acme == exp("q05_usd_exposure") and checking + savings == exp("q07_liquid_cash")
    assert 420000 - Dec("257500") == exp("q06_home_equity")
    fixed = Dec("1142.99")
    six = 6 * fixed + sum(map(Dec, "168.90 201.35 177.80 185.60 193.15 171.45 42.00 120.75 95.20 150.00 61.30".split()))
    assert (six / 6).quantize(Dec("0.01")) == exp("q08_average_spending")
    assert ((checking + savings) / exp("q08_average_spending")).quantize(Dec("0.1")) == exp("q09_runway")
    ytd = 9 * fixed + groceries + dining
    assert ytd == exp("q10_spending_ytd")
    assert ((28800 - ytd) / 28800).quantize(Dec("0.0001")) == exp("q11_savings_rate")
    assert fixed + Dec("171.45") + Dec("61.30") == exp("q12_september_spending") and fixed == exp("q13_recurring_cost")
    portfolio = wld + acme + nlco + btc
    assert (wld / portfolio).quantize(Dec("0.0001")) == exp("q14_etf_share")
    assert Dec("0.60") * portfolio - wld == exp("q15_etf_gap_to_target")
    assert acme + Dec("0.10") * wld == exp("q16_acme_look_through")
    assert Dec(9 * 1 + 2 + 2) == exp("q17_fees")
    assert wld - (10000 + wld_buys) == exp("q18_wld_unrealised_gain")
    assert (40 * 54 - 2) - 40 * 50 == exp("q19_realised_gain") and btc / 2 == exp("q20_crypto_halves")
    # the four questions added with the v3 tools
    august = (Dec("36450.72") + 132 * 109 + 60 * 54 + (Dec(10 * 270) / Dec("1.14")).quantize(Dec("0.01"))
              + Dec("0.1") * 71000 + 420000 - 259000 - 150)
    assert exp("q01_net_worth") - august == exp("q21_change_in_september")
    assert Dec(45) == exp("q22_dividends_this_year") and portfolio == exp("q23_investments_for_the_tax_year")
    assert 1000000 - portfolio == exp("q24_left_to_go_for_the_goal")
    # cash above six months of spending (36806.64 - 6 * 1404.24 = 28381.20); BTC 71000 -> 74000 on 0.1 BTC = 300.00
    assert (checking + savings) - 6 * exp("q08_average_spending") == exp("q25_largest_blind_spot") == exp("q26_what_matters_today")
    assert (btc * (74000 - 71000) / 74000).quantize(Dec("0.01")) == exp("q27_largest_price_move_today")
    # year review 2026 to date: net worth on 2025-12-31 (opening balances, 100 WLD at 100, 100 NLCO at 50, 0.1 BTC at 60000, home 410000, mortgage 262000) = 194000.00; spending = q10
    start = Dec(5000 + 20000) + 100 * 100 + 100 * 50 + Dec("0.1") * 60000 + 410000 - 262000
    assert start == Dec("194000.00") and exp("q01_net_worth") - start == exp("q28_year_change")
    assert ytd == exp("q29_year_spending")
    # the three questions added for the conversation about allocation
    north_america = acme + Dec("0.10") * wld + Dec("0.58") * wld
    assert (north_america / portfolio).quantize(Dec("0.0001")) == exp("q30_region_north_america")
    assert Dec("0.60") * (portfolio + 1000) - wld > 1000                   # the whole deposit goes to the ETF
    assert ((wld + 1000) / (portfolio + 1000)).quantize(Dec("0.0001")) == exp("q31_new_money_etf_share_after")
    financial = portfolio + checking + savings + broker_cash
    parts = [(financial * Dec(w)).quantize(Dec("0.01")) for w in ("0.7", "0.2", "0.1")]
    equity = parts[0] - (sum(parts) - financial)                           # the rounding cent off the largest part
    assert equity == Dec("46318.49")
    assert equity - (equity * Dec("0.70")).quantize(Dec("0.01")) == exp("q32_mix_loss_equities_down_30")
    # exposure and the liquidity ladder
    assert north_america == exp("q33_exposure_us")                       # every US line is in north_america
    mortgage_payment = Dec("1050.00")
    assert checking + savings - Dec("61.30") - 12 * (fixed + mortgage_payment) == exp("q34_ladder_after_known_outflows")
    assert assets - 420000 == exp("q35_statement_assets_not_estimated")


def test_run_evals_tools_mode_passes_every_question_and_keeps_the_session_log_clean(env):
    out = tool(env, "run_evals.py", "tools")
    assert (out["total"], out["passed"], out["failed"], out["all_passed"]) == (35, 35, 0, True)
    assert all(r["actual"] is not None and r["error"] is None for r in out["results"])
    # the demo figures went to a temporary log: the session log only holds run_evals.py's own summary
    logged = [json.loads(line)["result"]["tool"] for line in Path(env["PLUTUS_RUN_LOG"]).read_text().splitlines()]
    assert logged == ["run_evals.py"]


def test_run_evals_tools_mode_fails_on_a_wrong_expectation_or_path(env, tmp_path, demo_template):
    doc = json.loads((ROOT / "evals" / "questions.json").read_text())
    qs = [q for q in doc["questions"] if q["id"] in ("q01_net_worth", "q02_assets", "q09_runway")]
    qs[0]["expected"] = "228607.00"                      # 0.98 off, tolerance 0.005
    qs[1]["path"] = "total_assets"                       # no such key
    qs[2]["expected"] = "26.24"                          # 0.04 off, inside the 0.05 tolerance
    custom = tmp_path / "q.json"
    custom.write_text(json.dumps({"as_of": AS_OF, "questions": qs}))
    out = tool(env, "run_evals.py", "tools", "--questions", str(custom), "--db", str(demo_template), expect=1)
    assert out["ok"] is False and out["failed_ids"] == ["q01_net_worth", "q02_assets"]
    res = {r["id"]: r for r in out["results"]}
    assert res["q01_net_worth"]["actual"] == "228607.98" and res["q01_net_worth"]["difference"] == "0.98"
    assert "no number at path" in res["q02_assets"]["error"]
    assert res["q09_runway"]["passed"] is True
    only = tool(env, "run_evals.py", "tools", "--only", "q20_crypto_halves", "--db", str(demo_template))
    assert only["total"] == 1 and only["passed"] == 1
    assert tool(env, "run_evals.py", "tools", "--only", "q99", expect=1)["ok"] is False


def test_run_evals_answers_mode_grades_figures_blocks(session):
    answers = session["tmp"] / "answers"
    answers.mkdir()
    block = lambda line: f"```figures\n{line}\n```\n"
    # correct and traceable
    (answers / "q01_net_worth.md").write_text(
        "Your net worth is 228,607.98.\n\n" + block("Net worth | 228607.98 | EUR | net_worth.py | 2026-09-30"))
    # correct, given as a percentage for a question whose expected value is a fraction (0.5357)
    (answers / "q14_etf_share.md").write_text(
        "ETFs are 53.6% of it.\n\n" + block("ETF share | 53.57 | % | drift.py | 2026-09-30"))
    # wrong number
    (answers / "q02_assets.md").write_text(
        "Assets are 486,000.00.\n\n" + block("Assets | 486000.00 | EUR | net_worth.py | 2026-09-30"))
    # right number, but the prose adds an invented one: correct, not verified
    (answers / "q09_runway.txt").write_text(
        "Cash covers 26.2 months, and 40.5 months if you cut dining.\n\n"
        + block("Runway | 26.2 | months | cashflow.py runway | 2026-09-30"))
    # no figures block
    (answers / "q07_liquid_cash.md").write_text("About 36,806.64 in cash.\n")
    ids = ["q01_net_worth", "q14_etf_share", "q02_assets", "q09_runway", "q07_liquid_cash", "q03_cash"]

    plain = tool(session["env"], "run_evals.py", "answers", "--dir", str(answers), "--only", *ids, expect=1)
    res = {r["id"]: r for r in plain["results"]}
    assert [res[i]["correct"] for i in ids] == [True, True, False, True, False, False]
    assert plain["failed_ids"] == ["q02_assets", "q03_cash", "q07_liquid_cash"]       # file order of questions
    assert res["q03_cash"]["error"] == "no answer file q03_cash.md"
    assert res["q07_liquid_cash"]["error"] == "the answer has no figures block"
    assert res["q14_etf_share"]["matched_line"]["value"] == "53.57" and res["q01_net_worth"]["verified"] is None

    checked = tool(session["env"], "run_evals.py", "answers", "--dir", str(answers), "--only", *ids,
                   "--log", str(session["log"]), expect=1)
    res = {r["id"]: r for r in checked["results"]}
    assert res["q01_net_worth"]["passed"] is True and res["q14_etf_share"]["passed"] is True
    assert res["q09_runway"]["correct"] is True and res["q09_runway"]["verified"] is False
    assert res["q09_runway"]["passed"] is False and res["q09_runway"]["untraced"]["prose"] == ["40.5"]
    assert (checked["passed"], checked["failed"]) == (2, 4)
