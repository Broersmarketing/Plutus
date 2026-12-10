"""Tests for the tools that explain and plan: net_worth_change, budget, income.

Every expected number is worked out by hand in a comment. Tools are run as scripts on small ledgers built
here, or on the synthetic demo ledger (tests/fixtures/seed_demo.py).
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal as Dec
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tests.test_portfolio import NOW, Ledger, run  # noqa: E402
from tools.lib import db  # noqa: E402


class Story(Ledger):
    """Ledger with a bank, categories and manual assets on top of the portfolio test builder."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        for i, (name, kind) in enumerate([("Salary", "income"), ("Housing", "expense"), ("Food", "expense"),
                                          ("Fun", "expense")], start=1):
            self.conn.execute("INSERT INTO categories(id, name, kind) VALUES (?,?,?)", (i, name, kind))
        self.conn.execute("INSERT INTO categories(id, name, kind, parent_id) VALUES (5, 'Groceries', 'expense', 3)")
        self.cat = {"Salary": 1, "Housing": 2, "Food": 3, "Fun": 4, "Groceries": 5}

    def spend(self, account_id, d, amount, category=None, kind="cash", currency="EUR"):
        self.tx(account_id, d, amount, kind, currency=currency)
        if category:
            self.conn.execute("UPDATE transactions SET category_id = ?, category_source = 'manual' "
                              "WHERE dedupe_key = ?", (self.cat[category], db.dedupe_key("test", self.n)))

    def asset(self, id_, name, kind, liability=0, acquired=None):
        self.conn.execute("INSERT INTO manual_assets(id, name, kind, currency, is_liability, acquired_date, "
                          "created_at) VALUES (?,?,?,'EUR',?,?,?)", (id_, name, kind, liability, acquired, NOW))

    def valuation(self, asset_id, d, value):
        self.conn.execute("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_id) "
                          "VALUES (?,?,?,'user_estimate',?)", (asset_id, d, value, self.src))


def month_story(tmp_path) -> Path:
    """January ends with 101,500.00; February: pay, rent, food, 500 to the broker, a price rise, a
    revalued home, a repaid slice of mortgage, a car that enters the ledger and 10.00 nobody booked."""
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.account(2, "Broker")
    lg.instrument(1, "X")
    lg.balance(1, "2026-01-31", "1000.00")
    lg.balance(2, "2026-01-31", "0.00")
    lg.position(2, 1, "2026-01-31", "10", "400.00")
    lg.price(1, "2026-01-31", "50.00")                        # 10 x 50 = 500.00
    lg.asset(1, "Home", "property")
    lg.asset(2, "Mortgage", "mortgage", liability=1)
    lg.asset(3, "Car", "vehicle", acquired="2026-02-10")
    lg.valuation(1, "2026-01-01", "300000.00")
    lg.valuation(2, "2026-01-01", "200000.00")
    # February
    lg.spend(1, "2026-02-25", "3000.00", "Salary")
    lg.spend(1, "2026-02-01", "-1000.00", "Housing")
    lg.spend(1, "2026-02-10", "-200.00")                      # no category: still spending
    lg.tx(1, "2026-02-27", "-500.00", "transfer", group="g1")
    lg.tx(2, "2026-02-27", "500.00", "deposit", group="g1")
    lg.tx(2, "2026-02-28", "-300.00", "buy", 1, "5")          # 5 x 60
    lg.balance(1, "2026-02-28", "2290.00")                    # the transactions say 2300.00
    lg.balance(2, "2026-02-28", "200.00")
    lg.position(2, 1, "2026-02-28", "15", "700.00")
    lg.price(1, "2026-02-28", "60.00")                        # 15 x 60 = 900.00
    lg.valuation(1, "2026-02-15", "310000.00")
    lg.valuation(2, "2026-02-28", "199600.00")
    lg.valuation(3, "2026-02-10", "8000.00")
    return lg.done()


def test_net_worth_change_parts_add_up_and_each_is_what_it_says(tmp_path):
    out = run("net_worth_change.py", month_story(tmp_path), "--from", "2026-01-31", "--to", "2026-02-28")
    # from: 1000 + 500 + 300000 - 200000 = 101500.00
    # to:   2290 + (200 + 900) + 310000 + 8000 - 199600 = 121790.00
    assert (out["net_worth_from"], out["net_worth_to"], out["change"]) == ("101500.00", "121790.00", "20290.00")
    assert out["parts"] == {
        "income_minus_spending": "1800.00",       # 3000 - 1000 - 200
        "investment_result": "100.00",            # broker 500 -> 1100 = +600, of which 500 was paid in
        "revaluations": "10000.00",               # home 300000 -> 310000
        "debt_repaid": "400.00",                  # mortgage 200000 -> 199600
        "newly_added": "8000.00",                 # the car
        "closed_or_sold": "0.00",
        "moved_to_or_from_outside": "0.00",       # -500 at the bank, +500 at the broker
        "unexplained": "-10.00",                  # balance 2290 where the transactions give 2300
    }
    assert out["check"] == {"sum_of_parts": "20290.00", "difference": "0.00"}
    assert out["income_minus_spending_detail"] == {"income": "3000.00", "spending": "1200.00"}
    assert out["bank_and_card_accounts"] == [{"account": "TestBroker / Checking", "change": "1290.00",
                                              "transactions": "1300.00", "unexplained": "-10.00"}]
    assert out["complete"] is True


def test_net_worth_change_money_sent_to_an_unknown_account_is_not_spending(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.balance(1, "2026-01-31", "1000.00")
    lg.tx(1, "2026-02-05", "-400.00", "transfer")              # to a broker that is not in the ledger
    lg.balance(1, "2026-02-28", "600.00")
    out = run("net_worth_change.py", lg.done(), "--from", "2026-01-31", "--to", "2026-02-28")
    assert out["change"] == "-400.00"
    assert out["parts"]["moved_to_or_from_outside"] == "-400.00" and out["parts"]["income_minus_spending"] == "0.00"
    assert out["parts"]["unexplained"] == "0.00"


def test_net_worth_change_currency_effect_on_opening_holdings(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Dollar", currency="USD")
    lg.instrument(1, "X", currency="USD")
    lg.fx("2026-01-31", "USD", "1.2500")
    lg.fx("2026-02-28", "USD", "1.0000")
    lg.position(1, 1, "2026-01-31", "10", "1000.00")
    lg.price(1, "2026-01-31", "100.00", "USD")                 # 1000 USD = 800.00 EUR
    lg.price(1, "2026-02-28", "110.00", "USD")                 # 1100 USD = 1100.00 EUR
    out = run("net_worth_change.py", lg.done(), "--from", "2026-01-31", "--to", "2026-02-28")
    assert out["parts"]["investment_result"] == "300.00"
    # the 1000 USD held at the start went from 800.00 to 1000.00 EUR by the rate alone; the rest is price
    assert out["investment_result_detail"]["currency_on_opening_holdings"] == "200.00"
    assert out["investment_result_detail"]["prices_income_fees_and_later_currency"] == "100.00"


def test_net_worth_change_on_the_demo_ledger_always_adds_up(tmp_path):
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    for start, end in (("2026-01-31", "2026-09-30"), ("2026-06-30", "2026-07-31"), ("2026-03-15", "2026-04-02")):
        out = run("net_worth_change.py", path, "--from", start, "--to", end)
        assert Dec(out["net_worth_to"]) - Dec(out["net_worth_from"]) == Dec(out["change"])
        assert sum(Dec(v) for v in out["parts"].values()) == Dec(out["change"])
    run("net_worth_change.py", path, "--from", "2026-09-30", "--to", "2026-09-30", expect_ok=False)


# ---------- budget ----------

def budget_ledger(tmp_path) -> Path:
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    for m in ("03", "04", "05"):                               # three complete months of pay and rent
        lg.spend(1, f"2026-{m}-01", "-1000.00", "Housing")
        lg.spend(1, f"2026-{m}-25", "3000.00" if m != "05" else "3300.00", "Salary")
    lg.spend(1, "2026-06-01", "-1000.00", "Housing")
    lg.spend(1, "2026-06-03", "-120.00", "Groceries")          # a sub-category of Food
    lg.spend(1, "2026-06-09", "-90.00", "Food")
    lg.spend(1, "2026-06-10", "15.00", "Food")                 # a refund lowers spending
    lg.spend(1, "2026-06-12", "-260.00", "Fun")
    lg.spend(1, "2026-06-14", "-40.00")                        # no category
    lg.spend(1, "2026-06-20", "-999.00", "Fun")                # after the as-of date used below
    return lg.done()


def test_budget_status_spent_left_pace_and_safe_to_spend(tmp_path):
    path = budget_ledger(tmp_path)
    run("budget.py", path, "set", "--category", "Food", "--monthly", "300")
    run("budget.py", path, "set", "--category", "Fun", "--monthly", "200")
    out = run("budget.py", path, "status", "--as-of", "2026-06-15")
    rows = {r["category"]: r for r in out["budgets"]}
    # Food covers Groceries: 120 + 90 - 15 = 195.00 of 300 -> 105.00 left, 65% used
    assert (rows["Food"]["spent"], rows["Food"]["left"], rows["Food"]["used"]) == ("195.00", "105.00", "0.6500")
    assert rows["Food"]["covers"] == ["Food", "Groceries"] and rows["Food"]["over_budget"] is False
    # 15 of 30 days passed: an even pace would be 150.00 by now, and 195.00 is ahead of it
    assert out["share_of_month_passed"] == "0.5000"
    assert rows["Food"]["even_pace_by_now"] == "150.00" and rows["Food"]["ahead_of_pace"] is True
    # Fun: 260 of 200 -> over by 60.00 (the 999 on the 20th is after the as-of date)
    assert (rows["Fun"]["spent"], rows["Fun"]["over_by"], rows["Fun"]["over_budget"]) == ("260.00", "60.00", True)
    assert [r["category"] for r in out["over_budget"]] == ["Fun"]
    # outside any budget: rent 1000 + uncategorised 40
    assert out["totals"] == {"limit": "500.00", "spent_in_budgets": "455.00", "spent_outside_budgets": "1040.00",
                             "spent_total": "1495.00"}
    safe = out["safe_to_spend"]
    # income March, April, May = 3000, 3000, 3300 -> average 3100.00; no saving target; spent 1495.00
    assert safe["income_months_used"] == ["2026-03", "2026-04", "2026-05"]
    assert (safe["average_income"], safe["planned_saving"], safe["safe_to_spend"]) == ("3100.00", "0.00", "1605.00")

    run("goals_targets.py", path, "profile", "set", "--key", "monthly_saving_target", "--value", "500")
    out = run("budget.py", path, "status", "--as-of", "2026-06-15")
    assert out["safe_to_spend"]["safe_to_spend"] == "1105.00"            # 3100 - 500 - 1495


def test_budget_past_month_is_complete_and_set_delete_work(tmp_path):
    path = budget_ledger(tmp_path)
    assert run("budget.py", path, "set", "--category", "Fun", "--monthly", "200")["previous_limit"] is None
    assert run("budget.py", path, "set", "--category", "Fun", "--monthly", "1500")["previous_limit"] == "200.00"
    out = run("budget.py", path, "status", "--month", "2026-06", "--as-of", "2026-07-10")
    row = out["budgets"][0]
    assert out["month_complete"] is True and "ahead_of_pace" not in row
    assert (row["spent"], row["left"]) == ("1259.00", "241.00")          # 260 + 999
    run("budget.py", path, "set", "--category", "Salary", "--monthly", "10", expect_ok=False)   # not an expense
    run("budget.py", path, "set", "--category", "Nope", "--monthly", "10", expect_ok=False)
    assert run("budget.py", path, "delete", "--category", "Fun")["budgets"] == []
    run("budget.py", path, "delete", "--category", "Fun", expect_ok=False)
    assert run("budget.py", path, "status", "--as-of", "2026-06-15")["budgets"] == []


# ---------- income ----------

def income_ledger(tmp_path) -> Path:
    lg = Story(tmp_path)
    lg.account(1, "Broker")
    lg.account(2, "Savings", kind="savings")
    lg.instrument(1, "DIV", country="NL")
    lg.instrument(2, "USCO", currency="USD", country="US")
    lg.fx("2025-01-01", "USD", "1.2500")
    lg.position(1, 1, "2025-01-01", "100", "2000.00")
    lg.position(1, 2, "2025-01-01", "10", None)                # cost basis unknown
    lg.price(1, "2025-01-01", "20.00")
    lg.price(2, "2025-01-01", "50.00", "USD")
    for d, amount in (("2025-03-10", "30.00"), ("2025-06-10", "30.00"), ("2025-09-10", "30.00"),
                      ("2025-12-10", "40.00"), ("2026-03-10", "40.00")):
        lg.tx(1, d, amount, "dividend", 1)
    lg.tx(1, "2025-12-10", "-6.00", "tax", 1)                  # withheld on the December dividend
    lg.tx(1, "2025-07-01", "25.00", "dividend", 2, currency="USD")     # 25 USD / 1.25 = 20.00 EUR
    lg.tx(1, "2025-07-01", "-3.75", "tax", 2, currency="USD")          # 3.00 EUR
    lg.tx(2, "2025-12-31", "12.50", "interest")
    lg.tx(2, "2025-12-31", "-99.00", "tax")                    # tax on a bank account is not investment tax
    return lg.done()


def test_income_by_year_holding_country_and_yield_on_cost(tmp_path):
    out = run("income.py", income_ledger(tmp_path), "--as-of", "2026-03-31")
    years = {y["year"]: y for y in out["by_year"]}
    # 2025: DIV 30+30+30+40 = 130, USCO 20 -> dividends 150.00; interest 12.50; tax 6 + 3 = 9.00
    assert (years["2025"]["dividends"], years["2025"]["interest"], years["2025"]["tax_withheld"]) == \
        ("150.00", "12.50", "9.00")
    assert years["2025"]["net"] == "153.50" and years["2025"]["partial"] is False
    assert (years["2026"]["dividends"], years["2026"]["partial"]) == ("40.00", True)
    assert out["totals"] == {"dividends": "190.00", "interest": "12.50", "gross": "202.50",
                             "tax_withheld": "9.00", "net": "193.50"}
    by = {h["label"]: h for h in out["by_holding"]}
    assert (by["DIV"]["dividends"], by["DIV"]["tax_withheld"], by["DIV"]["payments"]) == ("170.00", "6.00", 5)
    assert (by["USCO"]["dividends"], by["USCO"]["tax_withheld"]) == ("20.00", "3.00")
    assert out["by_country"] == [{"country": "NL", "dividends": "170.00"}, {"country": "US", "dividends": "20.00"}]
    # 12 months to 2026-03-31: DIV 30 (Jun) + 30 (Sep) + 40 (Dec) + 40 (Mar) = 140 on a cost of 2000 -> 7%
    t = {h["label"]: h for h in out["trailing_12_months"]["holdings"]}
    assert (t["DIV"]["dividends_12_months"], t["DIV"]["yield_on_cost"]) == ("140.00", "0.0700")
    assert t["USCO"]["yield_on_cost"] == "unknown" and out["trailing_12_months"]["total"] == "160.00"
    # DIV paid on the 10th every three months: gaps 92, 92, 91, 90 days -> median 91 after 2026-03-10
    pat = out["payment_pattern"]["holdings"]
    assert [p["label"] for p in pat] == ["DIV"]                # USCO paid once: no pattern
    assert (pat[0]["usual_gap_days"], pat[0]["next_if_pattern_continues"], pat[0]["last_amount"]) == \
        (91, "2026-06-09", "40.00")
    assert "not a forecast" in out["payment_pattern"]["label"]


def test_income_year_filter_and_demo(tmp_path):
    out = run("income.py", income_ledger(tmp_path), "--as-of", "2026-03-31", "--year", "2025")
    assert [y["year"] for y in out["by_year"]] == ["2025"] and out["totals"]["dividends"] == "150.00"
    assert out["trailing_12_months"]["holdings"] == [] and out["payment_pattern"]["holdings"] == []
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    demo = run("income.py", path, "--as-of", "2026-09-30")
    assert demo["totals"]["dividends"] == "45.00"              # the one NLCO dividend in seed_demo.py


# ---------- goal progress ----------

def test_goal_progress_needed_per_month_and_actual_saving(tmp_path):
    path = budget_ledger(tmp_path)                             # saves 2000, 2000, 2300 in March, April, May
    lg = Ledger.__new__(Ledger)                                # add a position to the same file
    lg.path, lg.conn, lg.n = path, db.connect(str(path)), 100
    lg.src = db.start_source(lg.conn, "seed", "test", "more")
    lg.account(2, "Broker")
    lg.instrument(1, "X")
    lg.position(2, 1, "2026-06-01", "100", "9000.00")
    lg.price(1, "2026-06-01", "100.00")                        # invested: 10000.00
    lg.done()
    run("goals_targets.py", path, "goal", "set", "--name", "House", "--amount", "40000", "--date", "2027-06-30")
    run("goals_targets.py", path, "goal", "set", "--name", "Buffer", "--amount", "8000")
    run("goals_targets.py", path, "goal", "set", "--name", "Big", "--amount", "100000", "--date", "2027-06-30")
    out = run("goals_targets.py", path, "goal", "progress", "--months", "3", "--as-of", "2026-06-15")
    assert out["current"] == "10000.00" and out["saving_months_used"] == ["2026-03", "2026-04", "2026-05"]
    assert out["average_monthly_saving"] == "2100.00"          # (2000 + 2000 + 2300) / 3
    g = {x["name"]: x for x in out["goals"]}
    # House: 30000 to go in 12 months (June 2026 -> June 2027) = 2500.00 a month; 2100 saved is less
    assert (g["House"]["remaining"], g["House"]["months_left"], g["House"]["needed_per_month_without_growth"]) == \
        ("30000.00", 12, "2500.00")
    assert g["House"]["reached"] == "0.2500" and g["House"]["status"] == "saving below the no-growth amount"
    assert g["Buffer"]["status"] == "reached" and g["Buffer"]["remaining"] == "0.00"
    assert g["Big"]["needed_per_month_without_growth"] == "7500.00"      # 90000 / 12
    run("goals_targets.py", path, "goal", "set", "--name", "House", "--amount", "34000", "--date", "2027-06-30")
    out = run("goals_targets.py", path, "goal", "progress", "--months", "3", "--as-of", "2026-06-15")
    assert {x["name"]: x for x in out["goals"]}["House"]["status"] == "on track without growth"   # 2000 <= 2100


# ---------- dates, and Radars on the new tools ----------

def test_dates_lists_reminders_and_ledger_dates_soonest_first(tmp_path):
    lg = Story(tmp_path)
    lg.asset(1, "Home", "property")
    lg.asset(2, "Mortgage", "mortgage", liability=1)
    lg.conn.execute("UPDATE manual_assets SET end_date = '2026-07-01' WHERE id = 2")
    lg.valuation(1, "2025-07-10", "300000.00")                # more than 365 days old from 2026-07-11
    lg.valuation(2, "2024-01-01", "200000.00")                # already older than a year
    path = lg.done()
    run("goals_targets.py", path, "goal", "set", "--name", "House", "--amount", "1000", "--date", "2026-12-31")
    run("dates.py", path, "add", "--name", "Tax return", "--date", "2024-05-01", "--repeat", "yearly")
    run("dates.py", path, "add", "--name", "Old thing", "--date", "2026-01-15")
    out = run("dates.py", path, "list", "--as-of", "2026-06-01", "--within", "45")
    # yearly 1 May -> the next one after 1 June 2026 is 2027-05-01 (334 days)
    assert [(i["kind"], i["name"], i["date"], i["days_until"]) for i in out["items"]] == [
        ("loan_end", "Mortgage", "2026-07-01", 30),
        ("valuation_review", "Home", "2026-07-11", 40),
        ("goal", "House", "2026-12-31", 213),
        ("reminder", "Tax return", "2027-05-01", 334)]
    assert [i["name"] for i in out["due"]] == ["Mortgage", "Home"]
    # 2024-01-01 + 366 days (2024 is a leap year) = 2025-01-01
    assert [(i["name"], i["date"]) for i in out["overdue"]] == [("Mortgage", "2025-01-01"), ("Old thing", "2026-01-15")]
    assert run("dates.py", path, "add", "--name", "old thing", "--date", "2026-08-01")["action"] == "updated"
    assert run("dates.py", path, "delete", "--name", "Old thing")["action"] == "deleted"
    run("dates.py", path, "delete", "--name", "Old thing", expect_ok=False)


def test_radars_can_watch_dates_and_budgets_but_never_a_writing_subcommand(tmp_path):
    from tests.test_radar import by_slug, radar, write_radar
    path = budget_ledger(tmp_path)
    run("budget.py", path, "set", "--category", "Fun", "--monthly", "200")
    run("dates.py", path, "add", "--name", "Fixed rate ends", "--date", "2026-07-01")
    folder = tmp_path / "radars"
    write_radar(folder, "budget", "name: Budget\nschedule: daily\ncheck: budget.py\nargs: [status]\n"
                                  "silence_days: 7\nfind:\n  - type: each\n    path: over_budget\n    key: [category]\n"
                                  "    message: \"{category} is over its budget of {monthly_limit:money} by {over_by:money}\"")
    write_radar(folder, "dates", "name: Dates\nschedule: daily\ncheck: dates.py\nargs: [list, --within, 30]\n"
                                 "silence_days: 7\nfind:\n  - type: each\n    path: due\n    key: [kind, name]\n"
                                 "    message: \"{name} is in {days_until} days ({date})\"")
    write_radar(folder, "sneaky", "name: Sneaky\nschedule: daily\ncheck: budget.py\n"
                                  "args: [set, --category, Fun, --monthly, 999999]\nmessage: m\n"
                                  "find:\n  - type: threshold\n    path: a\n    op: \">\"\n    limit: 1")
    write_radar(folder, "sneaky2", "name: Sneaky 2\nschedule: daily\ncheck: goals_targets.py\n"
                                   "args: [goal, delete, --name, X]\nmessage: m\n"
                                   "find:\n  - type: threshold\n    path: a\n    op: \">\"\n    limit: 1")
    out = radar(path, "run-due", "--radars-dir", str(folder), "--as-of", "2026-06-15")
    res = by_slug(out)
    assert res["budget"]["triggered"] is True and "Fun is over its budget of 200.00 by 60.00" in res["budget"]["message"]
    assert res["dates"]["triggered"] is True and "Fixed rate ends is in 16 days (2026-07-01)" in res["dates"]["message"]
    assert "may only run 'budget.py status'" in res["sneaky"]["error"]
    assert "may only run 'goals_targets.py goal progress'" in res["sneaky2"]["error"]
    assert run("budget.py", path, "list")["budgets"][0]["monthly_limit"] == "200.00"      # untouched


# ---------- digest ----------

def test_monthly_digest_text_is_built_from_tool_results(tmp_path):
    path = month_story(tmp_path)
    run("budget.py", path, "set", "--category", "Housing", "--monthly", "900")
    run("dates.py", path, "add", "--name", "Fixed rate ends", "--date", "2026-03-20")
    out = run("digest.py", path, "show", "monthly", "--as-of", "2026-03-05")
    assert (out["from"], out["to"]) == ("2026-02-01", "2026-02-28")
    text = out["text"].splitlines()
    assert text[0] == "Plutus monthly summary: 2026-02-01 to 2026-02-28"
    # the same figures as test_net_worth_change_parts_add_up_and_each_is_what_it_says
    assert "Net worth on 2026-02-28: EUR 121,790.00 (EUR +20,290.00 since 2026-01-31)" in text
    assert "  income minus spending: EUR +1,800.00" in text and "  not explained by transactions: EUR -10.00" in text
    assert not any("moved to or from" in line for line in text)                 # a part of zero is left out
    assert "Income EUR 3,000.00, spending EUR 1,200.00 (2026-02-01 to 2026-02-28, bank and card accounts)" in text
    assert "Savings rate 2026-02: 60.0% (data to 2026-02-28)" in text    # (3000 - 1200) / 3000
    i = text.index("Largest spending categories in 2026-02:")
    assert text[i + 1:i + 3] == ["  Housing: EUR 1,000.00", "  (uncategorised): EUR 200.00"]
    assert "  Housing: EUR 1,000.00 of EUR 900.00, over by EUR 100.00" in text
    assert "  2026-03-20: Fixed rate ends (reminder, in 15 days)" in text
    assert out["complete"] is True


def test_digest_periods_and_run_due_sends_once_per_period(tmp_path):
    import argparse
    from tools import digest
    assert digest.period("weekly", "2026-03-09") == ("2026-03-02", "2026-03-08")     # a Monday: the week before
    assert digest.period("weekly", "2026-03-08") == ("2026-02-23", "2026-03-01")     # a Sunday is not finished
    assert digest.period("monthly", "2026-03-31") == ("2026-02-01", "2026-02-28")
    path = month_story(tmp_path)
    env = tmp_path / "d.env"
    sent = []

    def deliver(subject, text, dry_run):
        sent.append((subject, text))
        return {"delivered": deliver.works, "channels": [{"channel": "telegram", "sent": deliver.works}],
                "error": None if deliver.works else "no route"}

    def due(as_of, send=True):
        conn = db.connect(str(path))
        try:
            return digest.cmd_run_due(conn, argparse.Namespace(as_of=as_of, send=send), str(path), deliver, env)
        finally:
            conn.close()

    env.write_text("")
    assert due("2026-03-05")["enabled"] == [] and sent == []                         # switched off: nothing built
    env.write_text("DIGEST=monthly\n")
    assert due("2026-03-05", send=False)["digests"][0]["status"].startswith("due, not sent") and sent == []
    deliver.works = False
    out = due("2026-03-05")
    assert out["undelivered"] == 1 and len(sent) == 1                                # tried, failed: not recorded
    deliver.works = True
    out = due("2026-03-06")
    assert out["sent"] == 1 and sent[-1][0] == "Plutus monthly summary 2026-02-01 to 2026-02-28"
    assert due("2026-03-07")["digests"][0]["status"] == "already sent" and len(sent) == 2
    assert due("2026-04-02")["sent"] == 1 and len(sent) == 3                         # a new month is due again


# ---------- refinance, rent or buy, overlap, Sharpe ----------

def test_refinance_interest_saved_and_breakeven(tmp_path):
    lg = Story(tmp_path)
    path = lg.done()
    out = run("debt.py", path, "refinance", "--principal", "12000", "--rate", "0.12", "--months", "12",
              "--type", "linear", "--new-rate", "0.06", "--costs", "150", "--as-of", "2026-01-15")
    # linear, 1000 repaid a month. Old: 1% a month on 12000, 11000, ... 1000 = 120 + 110 + ... + 10 = 780.00
    # new: half of that = 390.00. Saved 390.00; after 150 costs 240.00
    assert out["keep"]["total_interest"] == "780.00" and out["refinance"]["total_interest"] == "390.00"
    assert out["difference"]["interest_saved"] == "390.00" and out["difference"]["saving_after_costs"] == "240.00"
    assert out["difference"]["first_payment_lower_by"] == "60.00"            # 1120 - 1060
    # saved after month 1, 2, 3: 60, 115, 165 -> the costs of 150 are covered in month 3 (April 2026)
    assert (out["difference"]["breakeven_month_number"], out["difference"]["breakeven_month"]) == (3, "2026-04")
    never = run("debt.py", path, "refinance", "--principal", "12000", "--rate", "0.12", "--months", "12",
                "--type", "linear", "--new-rate", "0.06", "--costs", "500")
    assert never["difference"]["breakeven_month"] is None and never["difference"]["saving_after_costs"] == "-110.00"


def test_rent_vs_buy_with_no_growth_is_plain_bookkeeping(tmp_path):
    path = Story(tmp_path).done()
    out = run("rent_vs_buy.py", path, "--price", "120000", "--down", "20000", "--rate", "0", "--months", "100",
              "--type", "linear", "--rent", "1000", "--years", "5", "--home-growth", "0", "--rent-growth", "0",
              "--return", "0", "--buy-costs", "5000", "--owner-costs", "200")
    # loan 100000, 1000 repaid a month, no interest: buyer pays 1200 a month, renter 1000 and invests 200
    # after 60 months: home 120000 - owed 40000 = 80000; renter 25000 at the start + 60 x 200 = 37000
    assert out["loan"] == "100000.00" and out["first_mortgage_payment"] == "1000.00"
    assert out["after_horizon"] == {"year": 5, "buyer_net": "80000.00", "renter_net": "37000.00",
                                    "buyer_minus_renter": "43000.00"}
    assert out["mortgage_and_owner_costs_paid"] == "72000.00" and out["rent_paid"] == "60000.00"
    assert out["by_year"][0]["buyer_net"] == "32000.00"                      # 120000 - 88000
    assert out["first_year_buyer_is_ahead"] == 1 and out["label"] == "model result, not a forecast"
    # with 10% selling costs the home nets 108000: 108000 - 40000 = 68000
    sold = run("rent_vs_buy.py", path, "--price", "120000", "--down", "20000", "--rate", "0", "--months", "100",
               "--type", "linear", "--rent", "1000", "--years", "5", "--home-growth", "0", "--rent-growth", "0",
               "--return", "0", "--buy-costs", "5000", "--owner-costs", "200", "--sell-costs", "0.1")
    assert sold["after_horizon"]["buyer_net"] == "68000.00"
    # rent above the buyer's outlay: the buyer invests the difference (1500 - 1200 = 300 a month)
    dear = run("rent_vs_buy.py", path, "--price", "120000", "--down", "20000", "--rate", "0", "--months", "100",
               "--type", "linear", "--rent", "1500", "--years", "1", "--home-growth", "0", "--rent-growth", "0",
               "--return", "0", "--owner-costs", "200")
    assert dear["by_year"][0]["buyer_investments"] == "3600.00" and dear["by_year"][0]["renter_net"] == "20000.00"


def test_overlap_shows_a_share_held_directly_and_through_two_funds(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.instrument(1, "FUNDA", asset_class="etf")
    lg.instrument(2, "FUNDB", asset_class="etf")
    lg.instrument(3, "BIG", isin="XX0000000001")
    for i, (qty, price) in enumerate([("10", "100.00"), ("10", "200.00"), ("5", "100.00")], start=1):
        lg.position(1, i, "2026-01-01", qty, "1.00")
        lg.price(i, "2026-01-01", price)                          # FUNDA 1000, FUNDB 2000, BIG 500
    lg.fund_holding(1, "2026-01-01", "BIG CORP", "0.50", isin="XX0000000001")
    lg.fund_holding(1, "2026-01-01", "ONLY A", "0.50")
    lg.fund_holding(2, "2026-01-01", "BIG CORP", "0.20", isin="XX0000000001")
    lg.fund_holding(2, "2026-01-01", "ONLY B", "0.80")
    out = run("allocation.py", lg.done(), "overlap", "--as-of", "2026-01-01")
    row = out["held_by_more_than_one_route"][0]
    # BIG: 500 direct + 50% of 1000 + 20% of 2000 = 1400.00 of a portfolio of 3500 = 40%
    assert (row["total_value"], row["share_of_portfolio"], row["routes"]) == ("1400.00", "0.4000", 3)
    assert row["by_route"] == [{"via": "FUNDA", "value": "500.00"}, {"via": "held directly", "value": "500.00"},
                               {"via": "FUNDB", "value": "400.00"}]
    assert out["held_by_more_than_one_route_count"] == 1
    # the funds share only BIG: min(50%, 20%) = 0.20
    assert out["fund_pairs"] == [{"fund_a": "FUNDA", "fund_b": "FUNDB", "overlap_by_weight": "0.2000",
                                  "holdings_in_common": 1}]


def test_sharpe_ratio_needs_a_rate_from_the_owner(tmp_path):
    lg = Ledger(tmp_path)
    lg.account(1, "Main")
    lg.instrument(1, "X")
    lg.position(1, 1, "2025-01-01", "1", "100.00")
    for d, px in (("2025-01-01", "100.00"), ("2025-07-02", "120.00"), ("2026-01-01", "132.00")):
        lg.price(1, d, px)
    path = lg.done()
    plain = run("performance.py", path, "--from", "2025-01-01", "--to", "2026-01-01")
    assert "return_per_unit_of_risk" not in plain["risk"]
    out = run("performance.py", path, "--from", "2025-01-01", "--to", "2026-01-01", "--risk-free", "0.02")
    # two half-year returns, +20% and +10%: 1.2 x 1.1 - 1 = 32% over exactly 365 days
    # sample standard deviation of (0.20, 0.10) = 0.0707107; periods of 182 and 183 days -> x sqrt(365 / 182.5)
    assert out["time_weighted_return"]["annualised"] == pytest.approx(0.32)
    assert out["risk"]["volatility"]["annualised"] == pytest.approx(0.0707107 * 2 ** 0.5, abs=1e-6)   # 0.1
    r = out["risk"]["return_per_unit_of_risk"]
    assert r["sharpe_ratio"] == pytest.approx((0.32 - 0.02) / 0.1, abs=1e-4) and r["risk_free_rate"] == 0.02   # 3.0
    short = run("performance.py", path, "--from", "2025-07-02", "--to", "2026-01-01", "--risk-free", "0.02")
    assert short["risk"]["return_per_unit_of_risk"]["sharpe_ratio"] is None       # under a year: not annualised
    run("performance.py", path, "--risk-free", "two", expect_ok=False)


# ---------- tax year pack ----------

def test_tax_year_pack_groups_values_and_carries_the_other_tools_figures(tmp_path):
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    out = run("tax_year_pack.py", path, "--year", "2026", "--as-of", "2026-09-30", "--xlsx", "--pdf",
              "--out-dir", str(tmp_path / "files"))
    assert out["partial"] is True and out["period"] == {"from": "2026-01-01", "to": "2026-09-30"}
    end = out["values"]["end"]
    # the demo ledger on 2026-09-30, by hand (see tests/test_dashboard.py):
    #   checking 14106.64 + savings 22700.00 = 36806.64; broker cash 930.64
    #   WLD 15232.00 (etf); NLCO 3300.00 + ACME 2500.00 = 5800.00 (equity); BTC 7400.00; home 420000.00
    #   mortgage 257500.00, credit card 61.30
    assert end["groups"]["bank_and_savings"]["total"] == "36806.64"
    assert end["groups"]["cash_at_brokers_and_exchanges"]["total"] == "930.64"
    assert end["groups"]["investments"] == {"total": "28432.00", "by_kind": {"etf": "15232.00", "crypto": "7400.00",
                                                                           "equity": "5800.00"}}
    assert end["groups"]["other_assets"]["by_kind"] == {"real_estate": "420000.00"}
    assert end["groups"]["debts"]["by_kind"] == {"mortgage": "257500.00", "credit_card": "61.30"}
    # the groups add up to the totals of tools/net_worth.py: 36806.64 + 930.64 + 28432 + 420000 = 486169.28
    assert (end["assets"], end["liabilities"], end["net_worth"]) == ("486169.28", "257561.30", "228607.98")
    assert out["values"]["start"]["date"] == "2025-12-31"
    assert out["income"]["totals"]["dividends"] == "45.00" and out["income"]["totals"]["tax_withheld"] == "6.75"
    assert out["realised"]["realised_totals"][0]["gain"] == "158.00"       # the same as eval question q19
    assert out["costs"]["by_year"][0]["fees"] == "13.00"
    assert "not a tax calculation" in out["not_a_tax_calculation"]
    assert "box" not in json.dumps(out["values"]) and "tax_due" not in json.dumps(out)
    for kind in ("xlsx", "pdf"):
        assert Path(out["files"][kind]).is_file() and Path(out["files"][kind]).parent == tmp_path / "files"
    run("tax_year_pack.py", path, "--year", "2031", "--as-of", "2026-09-30", expect_ok=False)


# ---------- emergency binder ----------

def test_emergency_binder_is_a_map_without_amounts_or_account_numbers(tmp_path):
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    run("emergency_binder.py", path, "note", "add", "--section", "Where the papers are", "--title", "Mortgage deed",
        "--text", "Blue folder, top drawer")
    refused = run("emergency_binder.py", path, "note", "add", "--section", "Bank", "--title", "Number",
                  "--text", "It is NL91 ABNA 0417 1643 00", expect_ok=False)
    assert "account number" in refused["error"]
    assert len(run("emergency_binder.py", path, "note", "list")["notes"]) == 1
    out = run("emergency_binder.py", path, "build", "--as-of", "2026-09-30", "--out", str(tmp_path / "binder.pdf"))
    assert (out["accounts"], out["assets_and_debts"], out["notes"], out["with_amounts"]) == (5, 2, 1, False)
    from tests.test_output import pdf_text
    text = pdf_text(tmp_path / "binder.pdf")
    assert "DemoBank" in text and "Mortgage deed: Blue folder, top drawer" in text and "0001" in text
    assert "NL00DEMO0000000001" not in text and "14,106.64" not in text and "228,607" not in text
    with_amounts = run("emergency_binder.py", path, "build", "--as-of", "2026-09-30", "--with-amounts",
                       "--out", str(tmp_path / "binder2.pdf"))
    assert with_amounts["with_amounts"] is True
    assert "EUR 14,106.64" in pdf_text(tmp_path / "binder2.pdf")       # the checking balance, only when asked


# ---------- cases found in review ----------

def test_change_does_not_invent_a_loss_when_a_broker_balance_is_older_than_a_deposit(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.account(2, "Broker")
    lg.balance(1, "2026-01-31", "1000.00")
    lg.balance(2, "2026-01-31", "100.00")
    lg.tx(1, "2026-02-05", "-500.00", "transfer", group="g")
    lg.tx(2, "2026-02-05", "500.00", "deposit", group="g")
    lg.balance(1, "2026-02-28", "500.00")                      # the broker has no balance after the deposit
    out = run("net_worth_change.py", lg.done(), "--from", "2026-01-31", "--to", "2026-02-28")
    # the ledger shows 500 less (it cannot see the money at the broker), but that is not an investment loss
    assert out["change"] == "-500.00" and out["parts"]["investment_result"] == "0.00"
    assert out["parts"]["unexplained"] == "-500.00" and out["parts"]["moved_to_or_from_outside"] == "0.00"
    assert out["complete"] is False and any("not a result" in w for w in out["warnings"])


def test_change_first_appearances_are_newly_added_and_closures_are_their_own_part(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.account(2, "Broker")
    lg.account(3, "New savings", kind="savings")
    lg.account(4, "Old broker")
    lg.instrument(1, "X")
    lg.asset(1, "Car", "vehicle")
    lg.valuation(1, "2026-01-01", "8000.00")
    lg.conn.execute("UPDATE manual_assets SET closed_at = '2026-02-10' WHERE id = 1")
    lg.conn.execute("UPDATE accounts SET closed_at = '2026-02-20' WHERE id = 4")
    lg.balance(1, "2026-01-31", "1000.00")
    lg.balance(4, "2026-01-31", "300.00")
    lg.tx(2, "2026-02-03", "700.00", "opening_balance")       # a broker account that starts inside the period
    lg.balance(2, "2026-02-03", "700.00")
    lg.balance(3, "2026-02-10", "5000.00")                    # a bank account known only from a first balance
    lg.spend(1, "2026-02-10", "7500.00", "Salary")            # the car's proceeds, booked as income here
    lg.balance(1, "2026-02-28", "8500.00")
    out = run("net_worth_change.py", lg.done(), "--from", "2026-01-31", "--to", "2026-02-28")
    # from: 1000 + 300 + car 8000 = 9300; to: 8500 + 700 + 5000 = 14200; change 4900
    assert (out["net_worth_from"], out["net_worth_to"], out["change"]) == ("9300.00", "14200.00", "4900.00")
    assert out["parts"]["newly_added"] == "5700.00"            # 700 opening balance + 5000 first balance
    assert out["parts"]["closed_or_sold"] == "-8300.00"        # the car 8000 and the closed account 300
    assert out["parts"]["income_minus_spending"] == "7500.00"
    assert out["parts"]["investment_result"] == "0.00" and out["parts"]["revaluations"] == "0.00"
    assert out["parts"]["unexplained"] == "0.00" and out["parts"]["moved_to_or_from_outside"] == "0.00"


def test_change_is_incomplete_when_a_bank_transaction_has_no_rate(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.balance(1, "2026-01-31", "1000.00")
    lg.spend(1, "2026-02-05", "-50.00", currency="USD")       # no USD rate in the ledger
    lg.balance(1, "2026-02-28", "960.00")
    out = run("net_worth_change.py", lg.done(), "--from", "2026-01-31", "--to", "2026-02-28")
    assert out["complete"] is False and out["parts"]["unexplained"] == "-40.00"


def test_budget_income_window_is_the_months_before_the_budget_month(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    for m, pay in zip(("01", "02", "03", "04", "05", "06"), ("1000", "2000", "3000", "4000", "5000", "6000")):
        lg.spend(1, f"2026-{m}-01", "-10.00", "Fun")
        lg.spend(1, f"2026-{m}-25", f"{pay}.00", "Salary")
    path = lg.done()
    run("budget.py", path, "set", "--category", "Food", "--monthly", "400")
    run("budget.py", path, "set", "--category", "Groceries", "--monthly", "200")     # inside Food
    run("budget.py", path, "set", "--category", "Fun", "--monthly", "100")
    end = run("budget.py", path, "status", "--as-of", "2026-05-31")["safe_to_spend"]
    assert end["income_months_used"] == ["2026-02", "2026-03", "2026-04"] and end["average_income"] == "3000.00"
    past = run("budget.py", path, "status", "--as-of", "2026-06-15", "--month", "2026-03")
    # January starts on the 1st, so it counts: December has no data; (1000 + 2000) / 2
    assert past["safe_to_spend"]["income_months_used"] == ["2026-01", "2026-02"]
    assert past["safe_to_spend"]["average_income"] == "1500.00"
    assert past["totals"]["limit"] == "500.00"                 # Food 400 + Fun 100; Groceries is part of Food
    assert {r["category"]: r["inside_another_budget"] for r in past["budgets"]} == {
        "Food": False, "Groceries": True, "Fun": False}
    late = run("budget.py", path, "status", "--as-of", "2026-09-15")
    assert late["complete"] is False and late["safe_to_spend"]["safe_to_spend"] is None
    assert any("unknown, not zero" in n for n in late["notes"])


def test_goal_due_later_this_month_has_not_passed(tmp_path):
    path = budget_ledger(tmp_path)
    run("goals_targets.py", path, "goal", "set", "--name", "Soon", "--amount", "1000", "--date", "2026-06-30")
    run("goals_targets.py", path, "goal", "set", "--name", "Gone", "--amount", "1000", "--date", "2026-05-31")
    g = {x["name"]: x for x in run("goals_targets.py", path, "goal", "progress", "--as-of", "2026-06-01")["goals"]}
    assert g["Soon"]["months_left"] == 1 and g["Soon"]["needed_per_month_without_growth"] == "1000.00"
    assert g["Gone"]["status"] == "target date has passed" and g["Gone"]["months_left"] == 0


def test_income_same_day_payments_debt_interest_and_year_filter(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Broker A")
    lg.account(2, "Broker B")
    lg.account(3, "Card", kind="credit_card", liability=1)
    lg.instrument(1, "DIV")
    for acc, amount in ((1, "10.00"), (2, "30.00")):
        lg.position(acc, 1, "2025-01-01", "10", "100.00")
        for d in ("2025-03-10", "2025-06-10", "2025-09-10"):
            lg.tx(acc, d, amount, "dividend", 1)
    lg.price(1, "2025-01-01", "10.00")
    lg.tx(3, "2025-09-30", "-25.00", "interest")              # interest charged on the card
    path = lg.done()
    out = run("income.py", path, "--as-of", "2025-12-31")
    assert out["totals"]["interest"] == "0.00" and out["totals"]["dividends"] == "120.00"
    pat = out["payment_pattern"]["holdings"][0]
    assert pat["last_amount"] == "40.00" and pat["payments_seen"] == 3      # 10 + 30 on the same day
    assert run("income.py", path, "--as-of", "2026-06-10", "--year", "2025")["trailing_12_months"]["total"] is None


def test_refinance_breakeven_is_null_when_a_longer_term_eats_the_saving(tmp_path):
    path = Story(tmp_path).done()
    out = run("debt.py", path, "refinance", "--principal", "120000", "--rate", "0.06", "--months", "120",
              "--type", "linear", "--new-rate", "0.03", "--new-months", "240", "--costs", "2500")
    # old: 0.5% a month on 120000, 119000, ... = 5 x (120 + 119 + ... + 1) = 5 x 7260 = 36300.00
    # new: 0.25% a month on 120000, 119500, ... = 1.25 x (240 + ... + 1) = 1.25 x 28920 = 36150.00
    assert out["keep"]["total_interest"] == "36300.00" and out["refinance"]["total_interest"] == "36150.00"
    assert out["difference"]["saving_after_costs"] == "-2350.00" and out["difference"]["breakeven_month"] is None
    run("debt.py", path, "refinance", "--principal", "1000", "--rate", "0.06", "--months", "12", "--new-rate", "0.03",
        "--new-months", "0", expect_ok=False)


def test_a_digest_without_net_worth_figures_is_not_sent(tmp_path, monkeypatch):
    import argparse
    from tools import digest
    path = month_story(tmp_path)
    env = tmp_path / "d.env"
    env.write_text("DIGEST=monthly\n")
    real = digest.run_tool
    monkeypatch.setattr(digest, "run_tool", lambda script, args, db_file: {"ok": False, "error": "boom"}
                        if script == "net_worth_change.py" else real(script, args, db_file))
    sent = []
    conn = db.connect(str(path))
    out = digest.cmd_run_due(conn, argparse.Namespace(as_of="2026-03-05", send=True), str(path),
                             lambda *a: sent.append(a) or {"delivered": True}, env)
    assert sent == [] and out["undelivered"] == 1 and out["sent"] == 0
    assert db.get_setting(conn, "digest.last_monthly") is None          # so it is tried again
    conn.close()


# ---------- plans ----------

def test_plan_with_events_and_no_randomness_is_plain_bookkeeping(tmp_path):
    path = Story(tmp_path).done()
    run("plan.py", path, "set", "--name", "Stay", "--monthly-saving", "100")
    run("plan.py", path, "set", "--name", "Buy", "--monthly-saving", "100")
    run("plan.py", path, "event", "add", "--plan", "Buy", "--name", "Down payment", "--month", "2026-07",
        "--kind", "one_off", "--amount", "-5000")
    run("plan.py", path, "event", "add", "--plan", "Buy", "--name", "Raise", "--month", "2027-02",
        "--kind", "monthly_change", "--amount", "50")
    run("plan.py", path, "event", "add", "--plan", "Buy", "--name", "Old", "--month", "2025-12",
        "--kind", "one_off", "--amount", "999")
    run("plan.py", path, "event", "add", "--plan", "Buy", "--name", "Far", "--month", "2040-01",
        "--kind", "one_off", "--amount", "999")
    common = ("--years", "2", "--real-return", "0", "--volatility", "0", "--start-value", "10000",
              "--trials", "50", "--as-of", "2026-01-15")
    out = run("plan.py", path, "run", "--plan", "Buy", *common)
    # no return, no risk: month 1 is February 2026. 12 x 100 + 12 x 150 - 5000 = -2000 -> 10000 - 2000 = 8000
    assert out["assumptions"]["first_month"] == "2026-02" and out["total_net_flow"] == "-2000.00"
    assert out["end_value"]["p5"] == out["end_value"]["p95"] == "8000.00"
    # end of year 1 (January 2027): 10000 + 12 x 100 - 5000 = 6200
    assert out["path_by_year"][1]["p50"] == "6200.00"
    applied = {e["name"]: e["applied"] for e in out["events"]}
    assert applied["Down payment"] == applied["Raise"] == "yes"
    assert applied["Old"].startswith("no: it lies before") and applied["Far"] == "no: it lies after the horizon"
    assert out["outflows"]["probability_not_depleted"] == 1.0 and out["kind"] == "model_result"
    cmp_ = run("plan.py", path, "compare", "--plan", "Stay", "--plan", "Buy", *common)
    # Stay ends at 10000 + 24 x 100 = 12400; Buy at 8000: the same -4400 in every trial
    assert [p["end_value"]["p50"] for p in cmp_["plans"]] == ["12400.00", "8000.00"]
    assert cmp_["differences"] == [{"plan": "Buy", "minus": "Stay", "share_of_trials_ending_higher": 0.0,
                                    "end_value_difference": {f"p{q}": "-4400.00" for q in (5, 25, 50, 75, 95)}}]
    assert "No recommendation" in cmp_["note"]


def test_plan_matches_the_monte_carlo_tool_and_an_unpayable_outflow_empties_the_pot(tmp_path):
    path = Story(tmp_path).done()
    run("plan.py", path, "set", "--name", "Plain", "--monthly-saving", "800")
    args = ("--years", "10", "--real-return", "0.04", "--volatility", "0.15", "--start-value", "50000",
            "--trials", "2000", "--seed", "7")
    plan = run("plan.py", path, "run", "--plan", "Plain", *args, "--as-of", "2026-01-15")
    plain = run("monte_carlo.py", path, "run", "--monthly-contribution", "800", *args)
    assert plan["end_value"] == plain["end_value"]             # a plan without events IS the existing model
    run("plan.py", path, "set", "--name", "Too much", "--monthly-saving", "0")
    run("plan.py", path, "event", "add", "--plan", "Too much", "--name", "Boat", "--month", "2026-03",
        "--kind", "one_off", "--amount", "-90000")
    broke = run("plan.py", path, "run", "--plan", "Too much", "--years", "1", "--real-return", "0", "--volatility",
                "0", "--start-value", "50000", "--trials", "10", "--as-of", "2026-01-15")
    assert broke["outflows"]["probability_not_depleted"] == 0.0 and broke["end_value"]["p50"] == "0.00"
    run("plan.py", path, "run", "--plan", "Nope", *args, expect_ok=False)
    assert run("plan.py", path, "delete", "--name", "Too much")["action"] == "deleted"
    assert [p["name"] for p in run("plan.py", path, "list")["plans"]] == ["Plain"]


def test_plan_refuses_values_the_model_cannot_carry_and_explains_an_empty_pot(tmp_path):
    path = Story(tmp_path).done()
    run("plan.py", path, "set", "--name", "C", "--monthly-saving", "500")
    base = ("--years", "2", "--real-return", "0", "--volatility", "0", "--trials", "10", "--as-of", "2026-01-15")
    for bad in (("--start-value", "-5000"), ("--start-value", "nan"), ("--start-value", "inf"),
                ("--start-value", "100", "--target", "0"), ("--start-value", "100", "--target", "nan")):
        run("plan.py", path, "run", "--plan", "C", *base, *bad, expect_ok=False)
    run("plan.py", path, "run", "--plan", "C", "--years", "2", "--real-return", "nan", "--volatility", "0",
        "--start-value", "100", expect_ok=False)
    run("plan.py", path, "event", "add", "--plan", "C", "--name", "Child", "--month", "2026-03", "--kind", "one_off",
        "--amount", "-2000")
    run("plan.py", path, "event", "add", "--plan", "C", "--name", "child", "--month", "2026-03", "--kind", "one_off",
        "--amount", "-2000")                                        # the same event, not a second one
    assert len(run("plan.py", path, "list")["plans"][0]["events"]) == 1
    # start 1000: after February 1500, March 1500 + 500 - 2000 = 0 -> paid; then 22 x 500 = 11000
    ok = run("plan.py", path, "run", "--plan", "C", *base, "--start-value", "1000")
    assert ok["end_value"]["p50"] == "11000.00" and ok["outflows"]["probability_not_depleted"] == 1.0
    short = run("plan.py", path, "run", "--plan", "C", *base, "--start-value", "999")
    assert short["end_value"]["p50"] == "0.00" and "later savings are not counted" in short["outflows"]["rule"]
    assert short["warnings"] == []


def test_tax_pack_follows_the_sign_and_says_when_the_ledger_has_nothing(tmp_path):
    lg = Story(tmp_path)
    lg.account(1, "Checking", kind="checking")
    lg.account(2, "Card", kind="credit_card", liability=1)
    lg.balance(1, "2026-06-30", "-500.00")                     # overdrawn
    lg.balance(2, "2026-06-30", "-100.00")                     # the card is in credit
    path = lg.done()
    out = run("tax_year_pack.py", path, "--year", "2026", "--as-of", "2026-06-30")
    end = out["values"]["end"]
    assert end["groups"]["debts"]["by_kind"] == {"checking (overdrawn)": "500.00"}
    assert end["groups"]["other_assets"]["by_kind"] == {"credit_card (in credit)": "100.00"}
    assert (end["assets"], end["liabilities"]) == ("100.00", "500.00")     # the groups add up to both
    assert out["complete"] is False and any("unknown, not zero" in p for p in out["problems"])
    assert "nothing on or before" in run("tax_year_pack.py", path, "--year", "2020", "--as-of", "2026-06-30",
                                         expect_ok=False)["error"]
    late = run("tax_year_pack.py", path, "--year", "2027", "--as-of", "2027-03-01")
    assert any("out of date on 2026-12-31" in p for p in late["problems"])


def test_binder_refuses_card_numbers_in_any_spacing_and_accepts_phone_numbers(tmp_path):
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    note = lambda text, ok=True: run("emergency_binder.py", path, "note", "add", "--section", "Who to call",
                                     "--title", "Entry", "--text", text, expect_ok=ok)
    for phone in ("+44 20 7946 0958", "0031 20 123 4567", "+31 6 12345678"):
        note(phone)
    for number in ("Card 4111  1111  1111  1111", "Card 4111/1111/1111/1111", "Giro 1234.5678.9012.3456",
                   "NL91\u200bABNA\u200b0417164300", "nl91 abna 0417 1643 00"):
        note(number, ok=False)
    conn = db.connect(str(path))
    conn.execute("UPDATE accounts SET name = 'Card 4111  1111  1111  1111', ext_ref = 'X1' WHERE id = 2")
    conn.commit()
    conn.close()
    refused = run("emergency_binder.py", path, "build", "--as-of", "2026-09-30", "--out", str(tmp_path / "b.pdf"),
                  expect_ok=False)
    assert "full account number" in refused["error"] and not (tmp_path / "b.pdf").exists()
