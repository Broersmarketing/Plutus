"""Rules behind tools/verify_answer.py: read the figures block, read the run log, trace every number.

Pure functions (no printing, no exit) so tools/run_evals.py can grade saved answers with the same rules.
The rules are described for the reader in the docstring of tools/verify_answer.py.
"""
from __future__ import annotations

import fnmatch
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP
from pathlib import Path

FIELDS = ["label", "value", "unit", "tool", "as_of"]
PERCENT_UNITS = {"%", "pct", "percent", "procent"}
# Tools whose output repeats numbers they were GIVEN (or other tools' numbers): they cannot vouch for a figure.
NOT_A_SOURCE = {"verify_answer.py", "run_evals.py", "build_xlsx.py", "build_pdf.py", "send_email.py",
                "send_telegram.py", "schedule.py"}
SMALL_COUNT = 13                                          # plain whole numbers below this are not checked
BLOCK_RE = re.compile(r"^```[ \t]*figures[ \t]*\r?\n(.*?)^```[ \t]*$", re.S | re.M)
PLAIN_NUMBER_RE = re.compile(r"^[-+]?\d+(\.\d+)?$")
DATE_RE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")

_EN = "January|February|March|April|May|June|July|August|September|October|November|December"
_EN_SHORT = "Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
_NL = "januari|februari|maart|april|mei|juni|juli|augustus|september|oktober|november|december"
_MONTH = rf"(?:{_EN}|{_NL}|(?:{_EN_SHORT})\.?)"
# Text that holds digits but is not a figure. Replaced by spaces before numbers are looked for.
IGNORE_PATTERNS = [
    ("url", re.compile(r"https?://\S+")),
    ("date", re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?")),
    ("date", re.compile(r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])\b")),
    ("date", re.compile(r"\b\d{1,2}[-/]\d{1,2}[-/](?:19|20)\d{2}\b")),
    ("masked reference", re.compile(r"\*+\d+")),
    ("index name", re.compile(r"(?:S&P|Stoxx|AEX|Nasdaq|Russell|FTSE|DAX|Nikkei|MSCI)[ -]?\d+", re.I)),
    ("period in days", re.compile(r"\b\d+[- ]?(?:days?|day|dagen|hours?|uur)\b", re.I)),
    ("date", re.compile(rf"(?<![\d.,])(?:[1-9]|[12]\d|3[01])\s+{_MONTH}(?:\s+(?:19|20)\d{{2}})?(?![A-Za-z])")),
    # "September 9" is a date, "September 9,999.99" is an amount: the day may not run on into a number
    ("date", re.compile(rf"(?<![A-Za-z]){_MONTH}\s+(?:[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?(?![\d])(?![.,]\d)"
                        rf"(?:,?\s+(?:19|20)\d{{2}}(?![\d])(?![.,]\d))?")),
    ("date", re.compile(rf"(?<![A-Za-z]){_MONTH}\s+(?:19|20)\d{{2}}\b")),
    ("time", re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?\b")),
    ("ordinal", re.compile(r"\b\d{1,2}(?:st|nd|rd|th|e|ste|de)\b")),
    ("list marker", re.compile(r"^[ \t>]*(?:#+[ \t]*)?\d{1,2}[.)](?=\s)", re.M)),
]
SCALES = {"k": 3, "thousand": 3, "duizend": 3, "m": 6, "mln": 6, "million": 6, "miljoen": 6,
          "bn": 9, "billion": 9, "miljard": 9}
_SUFFIX = "|".join(sorted(list(SCALES) + list(PERCENT_UNITS - {"%"}), key=len, reverse=True))
TOKEN_RE = re.compile(
    r"(?<![\w.,])(?P<sign>[-+−])?(?P<cur>[€$£]\s?|(?:EUR|USD|GBP)\s)?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    rf"(?P<suffix>\s?%|\s?(?:{_SUFFIX})(?![A-Za-z]))?(?P<ccy>\s?(?:eur|usd|gbp|euros?|dollars?)(?![A-Za-z]))?(?![\w])", re.I)
_UNIT_AFTER = re.compile(r"\s*(?:%|eur\b|usd\b|gbp\b|euros?\b|dollars?\b|a year\b|per (?:year|month)\b)", re.I)
_CURRENCY_UNIT = re.compile(r"^[A-Za-z]{3}$")


# ---------- the answer ----------

def split_answer(text: str) -> dict:
    """Separate the prose from the closing figures block.
    Returns {prose, block (text or None), block_line (1-based line of the opening fence), problems}."""
    matches = list(BLOCK_RE.finditer(text))
    if not matches:
        return {"prose": text, "block": None, "block_line": None, "problems": []}
    m = matches[-1]
    problems = []
    if text[m.end():].strip():
        problems.append("there is text after the figures block; the block must be the last thing in the answer")
    if len(matches) > 1:
        problems.append(f"{len(matches)} figures blocks found; only the last one is used and the others "
                        "are checked as prose")
    return {"prose": text[:m.start()] + "\n" + text[m.end():], "block": m.group(1),
            "block_line": text[:m.start()].count("\n") + 1, "problems": problems}


def parse_figures(block: str, first_line: int) -> tuple[list[dict], list[dict]]:
    """Lines of the block as figures. Returns (figures, bad lines). A header line and a dashed
    separator line are skipped."""
    figures, bad = [], []
    for offset, raw in enumerate(block.splitlines(), start=1):
        line_no = first_line + offset
        line = raw.strip().strip("|").strip() if raw.strip().startswith("|") else raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if all(re.fullmatch(r":?-{2,}:?", p) for p in parts):
            continue
        if len(parts) == 5 and [p.lower() for p in parts] == FIELDS:
            continue
        if len(parts) != 5:
            bad.append({"line": line_no, "text": raw.strip(),
                        "reason": f"expected 5 fields (label | value | unit | tool | as_of), found {len(parts)}"})
            continue
        fig = dict(zip(FIELDS, parts))
        fig["line"] = line_no
        if not PLAIN_NUMBER_RE.match(fig["value"]):
            bad.append({"line": line_no, "text": raw.strip(),
                        "reason": "value must be a plain number such as 1234.56 (no thousands separators, "
                                  "symbols or words)"})
            continue
        if not fig["label"] or not fig["tool"]:
            bad.append({"line": line_no, "text": raw.strip(), "reason": "label and tool are required"})
            continue
        if not DATE_RE.match(fig["as_of"]):
            bad.append({"line": line_no, "text": raw.strip(),
                        "reason": "as_of must be the data date as YYYY-MM-DD (or YYYY-MM)"})
            continue
        figures.append(fig)
    return figures, bad


# ---------- the run log ----------

def load_log(path: Path, since: str | None = None) -> tuple[list[dict], int]:
    """Usable entries of the run log: {at, argv, tool, result}. Lines that are not JSON, entries of
    failed tool runs (ok: false) and entries before `since` are left out. Returns (entries, skipped)."""
    entries, skipped = [], 0
    if not path.is_file():
        return entries, skipped
    with open(path, encoding="utf-8") as f:
        for raw in f:
            if not raw.strip():
                continue
            try:
                e = json.loads(raw)
                result = e["result"]
                at = str(e["at"])
            except (ValueError, KeyError, TypeError):
                skipped += 1
                continue
            if not isinstance(result, dict) or result.get("ok") is False:
                skipped += 1
                continue
            if since and at < since:
                continue
            tool = Path(str(result.get("tool") or "")).name
            if not tool or tool in NOT_A_SOURCE:
                continue
            entries.append({"at": at, "argv": [str(a) for a in e.get("argv") or []], "tool": tool,
                            "result": result})
    return entries, skipped


def number_leaf_keys(obj, keys: tuple = ()) -> list[tuple[tuple[str, ...], Decimal]]:
    """Every number in a logged result with its path as a tuple of keys (list positions as '0', '1', ...).
    A tuple, not a dotted string, so a key that holds a dot (an account name) stays one key."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += number_leaf_keys(v, keys + (str(k),))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += number_leaf_keys(v, keys + (str(i),))
    elif isinstance(obj, bool) or obj is None:
        pass
    elif isinstance(obj, (int, float)):
        out.append((keys, Decimal(str(obj))))
    elif isinstance(obj, str) and re.fullmatch(r"\s*[-+]?\d+(\.\d+)?\s*", obj):
        out.append((keys, Decimal(obj.strip())))
    return out


def number_leaves(obj, path: str = "") -> list[tuple[str, Decimal]]:
    """Every number in a logged result with its dotted path (numeric strings count, booleans do not)."""
    prefix = (path,) if path else ()
    return [(".".join(prefix + keys), value) for keys, value in number_leaf_keys(obj)]


# ---------- the label ----------
#
# A figure's label is free text (English or Dutch, often written by a model). When its words name a concept
# below, the number must come from a field of that concept in the tool it cites: "Net worth" may be backed by
# net_worth.py net_worth, not by cashflow.py runway_months. Field patterns are matched against the END of a
# result path, key by key, with * standing for one key (a list position, an account name):
# "spending.current" matches spending.current, "share_of_*" matches by.asset_class.0.share_of_portfolio.
# A pattern may end in "|key=v1,v2": it then counts only when the nearest `key` around the number (in the same
# row, else further up the result) has one of those values: "basis_total|basis=net_assets" is net worth only
# when drift.py measured against net assets. Tools in LABEL_MIRRORS repeat other tools' fields under the same
# names (year_review.py, health_check.py figures): there every concept's patterns of every tool apply too.
#
# Conservative by design (a false failure on a correct answer is worse than a missed check):
# - every concept named in the label counts ("Net worth change" accepts net worth AND change fields), and a
#   phrase inside a longer phrase does not count on its own ("savings" in "savings rate");
# - words that only say WHICH item (ETF, crypto, USD, savings account ...) never make a label recognised,
#   but next to a concept they also accept that tool's per-item values ("Crypto assets" -> by_asset_class.*);
# - "share", "aandeel", "weight" mean a proportion only when the unit is a percentage or fraction;
# - a tool missing from LABEL_COVERED_TOOLS is never failed on its label, only marked unchecked.

PERCENTISH_UNITS = PERCENT_UNITS | {"fraction", "ratio", "share"}

LABEL_CONCEPTS: dict[str, dict] = {
    "net_worth": {
        "name": "net worth",
        "words": ["net worth", "networth", "net wealth", "net assets", "vermogen", "nettovermogen",
                  "netto vermogen", "eigen vermogen", "totaal vermogen", "vermogenspositie"],
        "fields": {
            "net_worth.py": ["net_worth"],
            "net_worth_change.py": ["net_worth_from", "net_worth_to"],
            "allocation.py": ["net_assets"],
            "drift.py": ["basis_total|basis=net_assets"],
            "goals_targets.py": ["current|basis=net_worth"],
            "data_quality.py": ["last_net_worth_snapshot", "last_net_worth_snapshot.*"],
            "stress_test.py": ["net_worth_before", "net_worth_after"],
            "tax_year_pack.py": ["net_worth"],
        }},
    "assets": {
        "name": "assets",
        "words": ["assets?", "total assets", "gross assets", "bezittingen", "bezit", "activa", "totale bezittingen"],
        "fields": {
            "net_worth.py": ["assets"],
            "stress_test.py": ["assets_before"],
            "tax_year_pack.py": ["assets"],
            "manual_asset.py": ["total_assets"],
        }},
    "liabilities": {
        "name": "debts",
        "words": ["liabilit(?:y|ies)", "debts?", "total debts?", "schulden", "schuld", "passiva", "verplichtingen",
                  "repaid", "afgelost", "aflossing(?:en)?", "repayments?"],
        "fields": {
            "net_worth.py": ["liabilities", "by_asset_class.mortgage", "by_asset_class.loan",
                             "by_asset_class.credit_card", "lines.*.value_local|is_liability=True",
                             "lines.*.value_base|is_liability=True"],
            "cashflow.py": ["card_debt"],
            "net_worth_change.py": ["parts.debt_repaid", "manual_assets.*.*|kind=debt_repaid"],
            "stress_test.py": ["liabilities_before"],
            "tax_year_pack.py": ["liabilities", "debts.*", "debts.by_kind.*"],
            "manual_asset.py": ["total_liabilities"],
        }},
    "cash": {
        "name": "cash",
        "words": ["cash", "liquid cash", "liquid", "liquidity", "liquid assets", "liquide middelen", "liquiditeit",
                  "spaargeld", "contant(?:en)?", "balances?", "saldo", "banksaldo", "savings",
                  "buffer", "emergency fund", "noodfonds", "noodbuffer"],
        "fields": {
            "net_worth.py": ["by_asset_class.cash", "lines.*.value_local|asset_class=cash",
                             "lines.*.value_base|asset_class=cash"],
            "cashflow.py": ["liquid_cash", "accounts_counted.*.value", "cash_not_counted.*.value",
                            "opening.*.balance", "tier_values.available_now", "available_now_after_card_debt"],
            "allocation.py": ["asset_class.*.value|bucket=cash", "asset_class.*.portfolio_value|bucket=cash"],
            "drift.py": ["actual_value|bucket=cash"],
            "net_worth_change.py": ["bank_and_card_accounts.*.*"],
            "health_check.py": ["euro|what=idle_cash,cash_below_minimum"],
            "today.py": ["euro|what=idle_cash,cash_below_minimum"],
            "stress_test.py": ["loss_by_asset_class.cash.*"],
            "tax_year_pack.py": ["bank_and_savings.*", "bank_and_savings.by_kind.*",
                                 "cash_at_brokers_and_exchanges.*", "cash_at_brokers_and_exchanges.by_kind.*"],
        }},
    "spending": {
        "name": "spending",
        "words": ["spending", "spent", "spend", "expenses?", "expenditure", "outgoings", "uitgaven", "uitgegeven",
                  "besteed", "bestedingen", "maanduitgaven", "kosten", "costs?", "cost of living", "lasten",
                  "income minus spending", "cash ?flows?", "kasstroom"],
        "fields": {
            "cashflow.py": ["spending", "spending.*", "spending_by_category.*", "spending_changes.*.*",
                            "average_monthly_spending", "spending_months.*.*"],
            "net_worth_change.py": ["income_minus_spending_detail.spending", "parts.income_minus_spending"],
            "budget.py": ["spent", "spent_*", "spent_so_far", "even_pace_by_now"],
            "year_review.py": ["top_spending_categories.total", "top_spending_categories.items.*.amount",
                               "uncategorised_spending"],
            "health_check.py": ["euro|what=uncategorised"],
            "today.py": ["euro|what=uncategorised"],
        }},
    "income": {
        "name": "income",
        "words": ["income", "inkomen", "inkomsten", "earned", "earnings", "salary", "salaris", "loon", "verdiend",
                  "income minus spending", "cash ?flows?", "kasstroom"],
        "fields": {
            "cashflow.py": ["income", "income.*", "income_by_category.*", "income_changes.*.*",
                            "average_monthly_income", "investment_accounts.dividend"],
            "net_worth_change.py": ["income_minus_spending_detail.income", "parts.income_minus_spending"],
            "budget.py": ["average_income"],
            "year_review.py": ["top_income_categories.total", "top_income_categories.items.*.amount"],
            "income.py": ["dividends", "interest", "gross", "net", "dividends_12_months", "trailing_12_months.total",
                          "yield_on_cost"],
            "performance.py": ["income.*"],
            "tax_year_pack.py": ["income.totals.*", "income.by_year.*.*"],
        }},
    "dividends": {
        "name": "investment income",
        "words": ["dividends?", "dividenden", "dividendinkomsten", "investment income", "interest", "rente",
                  "interest received", "ontvangen rente", "yield", "yield on cost", "dividendrendement",
                  "coupons?"],
        "fields": {
            "income.py": ["dividends", "interest", "gross", "net", "dividends_12_months", "trailing_12_months.total",
                          "yield_on_cost"],
            "performance.py": ["income.*"],
            "cashflow.py": ["investment_accounts.dividend", "investment_accounts.interest"],
            "tax_year_pack.py": ["income.totals.*", "income.by_year.*.*", "income.by_holding.*.*",
                                 "income.by_country.*.*"],
            "manual_asset.py": ["interest_rate"],
        }},
    "tax": {
        "name": "tax",
        "words": ["tax(?:es)?", "belasting(?:en)?", "withheld", "withholding", "bronbelasting", "dividendbelasting",
                  "ingehouden"],
        "fields": {
            "income.py": ["tax_withheld"],
            "fees.py": ["taxes", "total", "taxes_share_of_average_value", "total_share_of_average_value"],
            "performance.py": ["costs.taxes", "costs.total"],
            "cashflow.py": ["investment_accounts.tax"],
            "tax_year_pack.py": ["tax_withheld", "costs.by_year.*.*"],
        }},
    "fees": {
        "name": "fees",
        "words": ["fees?", "kosten", "costs?", "commissions?", "transactiekosten", "beleggingskosten",
                  "brokerkosten", "provisie", "ongoing charges", "lopende kosten", "charges?", "running costs?",
                  "fund costs?", "expense ratio"],
        "fields": {
            "fees.py": ["fees", "total", "fees_share_of_average_value", "total_share_of_average_value",
                        "amounts_left_out_for_missing_fx"],
            "performance.py": ["costs.*"],
            "cashflow.py": ["investment_accounts.fee", "investment_accounts.fees", "investment_accounts.tax"],
            "tax_year_pack.py": ["costs.by_year.*.*"],
            "fund_costs.py": ["total_yearly_cost", "funds.*.yearly_cost", "weighted_ter", "funds.*.ter",
                              "cost_share_of_portfolio", "compare.yearly_cost", "compare.yearly_difference",
                              "model.results.*.cost_over_the_period"],
            "health_check.py": ["euro|what=fees,fund_costs"],
            "today.py": ["euro|what=fees,fund_costs"],
        }},
    "recurring": {
        "name": "recurring charges",
        "words": ["recurring", "subscriptions?", "abonnement(?:en)?", "fixed costs?", "fixed charges?",
                  "vaste lasten", "vaste kosten", "terugkerend(?:e)?", "repeating", "standing orders?",
                  "maandelijkse lasten", "costs?", "kosten", "lasten", "charges?"],
        "fields": {
            "cashflow.py": ["active_count", "active_monthly_cost", "active_annual_cost", "recurring.*.*",
                            "stopped.*.*", "price_changes.*.*"],
            "health_check.py": ["euro|what=recurring,recurring_price_change", "monthly_cost_base"],
            "today.py": ["euro|what=recurring,recurring_price_change"],
        }},
    "runway": {
        "name": "runway",
        "words": ["runway", "buffer", "months? of (?:cash|spending|expenses|costs|runway)", "months? covered",
                  "buffer in maanden", "maanden buffer", "maanden (?:aan )?uitgaven", "hoe lang", "cash lasts",
                  "emergency fund", "noodfonds", "noodbuffer"],
        "fields": {
            "cashflow.py": ["runway_months", "runway_months_after_card_debt", "target.*", "months_covered.*"],
            "health_check.py": ["euro|what=idle_cash,cash_below_minimum"],
            "today.py": ["euro|what=idle_cash,cash_below_minimum"],
        }},
    "savings_rate": {
        "name": "savings rate",
        "words": ["savings rate", "saving rate", "spaarquote", "spaarpercentage", "spaarratio"],
        "fields": {
            "cashflow.py": ["savings_rate", "savings_rate.*"],
        }},
    "net_saving": {
        "name": "saving (income minus spending)",
        "words": ["saved", "saving", "savings", "net saving", "net savings", "surplus", "overschot", "gespaard",
                  "sparen", "income minus spending", "left over", "overgehouden", "kept", "cash ?flows?", "kasstroom"],
        "fields": {
            "cashflow.py": ["net", "net.*", "savings_rate", "savings_rate.*", "transfers.to_investments",
                            "to_investments.*"],
            "net_worth_change.py": ["parts.income_minus_spending"],
            "goals_targets.py": ["average_monthly_saving"],
            "budget.py": ["planned_saving"],
            "income.py": ["net"],
            "tax_year_pack.py": ["net"],
            "year_review.py": ["kept"],
        }},
    "flows": {
        "name": "money in or out",
        "words": ["deposits?", "deposited", "inleg", "ingelegd", "stortingen", "storting", "gestort",
                  "contributions?", "invested", "bijgestort", "net flows?", "external flows?", "money in",
                  "inflows?", "outflows?", "withdrawals?", "opnames?", "transfers?", "overboekingen", "moved",
                  "bought", "purchases?", "aankopen", "sold", "sales", "verkopen"],
        "fields": {
            "performance.py": ["net_external_flows", "flows_by_kind.*", "cash_flows.*.amount"],
            "cashflow.py": ["transfers.*", "to_investments.*", "investment_accounts.*"],
            "net_worth_change.py": ["parts.moved_to_or_from_outside", "moved_detail.*", "money_in_or_out",
                                    "parts.closed_or_sold", "parts.newly_added", "newly_added"],
            "build_tax_lots.py": ["proceeds", "sales"],
        }},
    "liquidity_ladder": {
        "name": "liquidity ladder",
        "words": ["known outflows?", "available now", "available right now", "within days", "not quickly",
                  "after card debt", "loan payments?", "hypotheeklasten"],
        "fields": {
            "cashflow.py": ["known_outflows.total", "known_outflows.by_month.*.*",
                            "known_outflows.loan_payments.*.monthly_payment*", "available_now_after_known_outflows",
                            "available_now_after_card_debt", "tier_values.*", "months_covered.*"],
        }},
    "exposure_range": {
        "name": "exposure range",
        "words": ["upper bound", "lower bound", "bovengrens", "ondergrens", "could also match"],
        "fields": {
            "allocation.py": ["exposure.*.upper_bound", "exposure.*.lower_bound", "exposure.*.upper_bound_share",
                              "exposure.*.could_also_match", "exposure.*.could_also_lower"],
        }},
    "change": {
        "name": "change",
        "words": ["change", "changed", "changes", "verandering", "veranderd", "difference", "verschil", "delta",
                  "increase", "decrease", "rose", "fell", "grew", "toename", "afname", "gestegen", "gedaald",
                  "growth", "groei", "up by", "down by", "revaluations?", "herwaardering(?:en)?", "unexplained",
                  "onverklaard"],
        "fields": {
            "net_worth_change.py": ["change", "parts.*", "check.*", "income_minus_spending_detail.*",
                                    "investment_result_detail.*", "investment_result_detail.accounts.*.*",
                                    "bank_and_card_accounts.*.*", "manual_assets.*.*", "moved_detail.*"],
            "cashflow.py": ["change", "change_pct", "spending_changes.*.*", "income_changes.*.*", "unexplained",
                            "mismatch_count"],
            "performance.py": ["gain", "return_over_period", "positions.*.unrealised_gain"],
            "drift.py": ["difference_points", "difference_amount"],
            "stress_test.py": ["loss", "loss_pct_of_net_worth", "change_pct"],
            "today.py": ["euro|kind=move"],
        }},
    "return": {
        "name": "return or gain",
        "words": ["returns?", "rendement", "gains?", "winst", "profit", "loss(?:es)?", "verlies", "results?",
                  "resultaat", "beleggingsresultaat", "performance", "prestatie", "xirr", "irr", "twr", "mwr",
                  "unreali[sz]ed", "reali[sz]ed", "ongerealiseerd(?:e)?", "gerealiseerd(?:e)?", "koerswinst",
                  "waardestijging", "drawdown", "growth", "groei"],
        "fields": {
            "performance.py": ["gain", "money_weighted_return.*", "time_weighted_return.*",
                               "time_weighted_return.periods.*.return", "positions.*.unrealised_gain",
                               "positions.*.unrealised_return", "risk.max_drawdown.*"],
            "net_worth_change.py": ["parts.investment_result", "parts.revaluations", "investment_result_detail.*",
                                    "investment_result_detail.accounts.*.*"],
            "income.py": ["yield_on_cost"],
            "build_tax_lots.py": ["gain"],
            "stress_test.py": ["loss", "loss_pct_of_net_worth", "loss_by_asset_class.*.*", "positions.*.*"],
            "tax_year_pack.py": ["result.*", "gain"],
        }},
    "risk": {
        "name": "risk",
        "words": ["risk", "risico", "volatility", "volatiliteit", "drawdown", "max drawdown", "beweeglijkheid",
                  "standard deviation", "standaarddeviatie"],
        "fields": {
            "performance.py": ["risk.*", "risk.*.*"],
        }},
    "share": {
        "name": "share (a proportion)",
        "words": ["allocation", "allocatie", "verdeling", "percentage", "procent", "% of", "weighting"],
        "percent_words": ["shares?", "aandeel", "aandelen", "weights?", "weging", "gewicht", "portion",
                          "proportion", "deel", "part", "fraction"],
        "fields": {
            "allocation.py": ["share_of_*", "largest_share_of_*", "weight_covered", "threshold",
                              "exposure.*.share", "exposure.*.upper_bound_share"],
            "drift.py": ["actual"],
            "goals_targets.py": ["reached"],
            "fees.py": ["fees_share_of_average_value", "taxes_share_of_average_value",
                        "total_share_of_average_value"],
            "data_quality.py": ["share_pct"],
            "budget.py": ["used", "share_of_month_passed"],
            "cashflow.py": ["savings_rate", "savings_rate.*", "change_pct"],
            "performance.py": ["unrealised_return"],
            "income.py": ["yield_on_cost"],
            "year_review.py": ["share", "share_of_spending"],
            "stress_test.py": ["loss_pct_of_net_worth", "change_pct", "share_of_holding"],
        }},
    "portfolio": {
        "name": "portfolio or invested value",
        "words": ["portfolio", "portefeuille", "investments?", "beleggingen", "belegd vermogen", "belegd",
                  "invested", "invested assets", "investeringen", "start value", "end value", "beginwaarde",
                  "eindwaarde", "average value"],
        "fields": {
            "allocation.py": ["portfolio_value", "value", "direct_value", "indirect_value", "total_value"],
            "fund_costs.py": ["known_value", "funds.*.value", "funds_without_ter.*.value", "model.start_value",
                              "model.results.*.without_cost", "model.results.*.with_cost"],
            "drift.py": ["basis_total|basis=portfolio,financial", "actual_value"],
            "performance.py": ["start_value", "end_value", "positions.*.value", "gain"],
            "goals_targets.py": ["current|basis=invested"],
            "net_worth.py": ["by_asset_class.equity", "by_asset_class.etf", "by_asset_class.fund",
                             "by_asset_class.bond", "by_asset_class.crypto", "by_asset_class.option",
                             "by_asset_class.commodity", "by_asset_class.pension",
                             "by_asset_class.private_investment"],
            "net_worth_change.py": ["parts.investment_result", "investment_result_detail.accounts.*.*"],
            "fees.py": ["average_value", "average_value_of_listed_accounts"],
            "cashflow.py": ["to_investments", "to_investments.*", "investment_accounts.*"],
            "tax_year_pack.py": ["investments.*", "investments.by_kind.*", "start_value", "end_value"],
        }},
    "cost_basis": {
        "name": "cost basis",
        "words": ["cost basis", "cost price", "book cost", "purchase cost", "purchase price", "acquired cost",
                  "average cost", "cost per unit", "aankoopwaarde", "aanschafwaarde", "kostprijs", "inkoopwaarde",
                  "aankoopprijs", "gemiddelde aankoopprijs", "verkrijgingsprijs"],
        "fields": {
            "performance.py": ["positions.*.cost_basis"],
            "net_worth.py": ["cost_basis_base", "cost_basis_local"],
            "income.py": ["cost_basis"],
            "build_tax_lots.py": ["cost", "cost_per_unit", "remaining_cost"],
            "manual_asset.py": ["acquired_cost"],
        }},
    "target": {
        "name": "target or limit",
        "words": ["targets?", "doel", "streef", "streefwaarde", "streefpercentage", "bands?", "bandbreedte",
                  "min", "max", "minimum", "maximum", "limits?", "limiet", "grens", "thresholds?", "drempel",
                  "amount to target", "to target", "naar doel", "off target", "from target", "drift", "afwijking",
                  "deviation", "procentpunten", "percentage points"],
        "fields": {
            "drift.py": ["target", "min", "max", "amount_to_target.amount", "amount_to_band.amount",
                         "difference_points", "difference_amount"],
            "allocation.py": ["threshold"],
            "cashflow.py": ["target.*"],
            "goals_targets.py": ["target_amount", "targets.*.target", "targets.*.min", "targets.*.max",
                                 "target_sums.*", "needed_per_month_without_growth"],
            "budget.py": ["monthly_limit", "totals.limit"],
            "data_quality.py": ["thresholds.*", "stale_after_days"],
            "health_check.py": ["euro|what=drift", "figures.limit"],
            "today.py": ["euro|what=drift"],
        }},
    "goal": {
        "name": "goal",
        "words": ["goals?", "doel", "doelen", "spaardoel", "financial independence", "fire",
                  "financiële onafhankelijkheid", "progress", "voortgang", "reached", "bereikt"],
        "fields": {
            "goals_targets.py": ["goals.*.*", "current", "average_monthly_saving"],
            "dates.py": ["days_until"],
        }},
    "remaining": {
        "name": "amount still to go",
        "words": ["remaining", "left", "left to go", "to go", "still missing", "missing", "still needed", "needed",
                  "nodig", "nog nodig", "resterend(?:e)?", "nog te gaan", "te gaan", "tekort", "shortfall", "gap",
                  "short of", "below target", "safe to spend", "over by", "over budget"],
        "fields": {
            "goals_targets.py": ["goals.*.remaining", "goals.*.needed_per_month_without_growth",
                                 "goals.*.months_left"],
            "budget.py": ["left", "over_by", "safe_to_spend.safe_to_spend"],
            "cashflow.py": ["net", "net.*"],
            "net_worth_change.py": ["parts.income_minus_spending"],
            "drift.py": ["amount_to_target.amount", "amount_to_band.amount", "difference_points",
                         "difference_amount"],
            "dates.py": ["days_until"],
        }},
    "budget": {
        "name": "budget",
        "words": ["budgets?", "begroting", "safe to spend", "veilig te besteden", "vrij te besteden", "spendable",
                  "used", "gebruikt", "over budget", "over by", "pace"],
        "fields": {
            "budget.py": ["budgets.*.*", "monthly_limit", "totals.limit", "totals.spent_in_budgets",
                          "safe_to_spend.safe_to_spend", "safe_to_spend.planned_saving", "share_of_month_passed"],
            "health_check.py": ["euro|what=over_budget"],
            "today.py": ["euro|what=over_budget"],
        }},
    "time": {
        "name": "time (days or months)",
        "words": ["days?", "dagen", "dag", "months left", "months to go", "maanden te gaan", "maanden over",
                  "days until", "days left", "time left", "deadline", "due", "held for"],
        "fields": {
            "dates.py": ["days_until", "within_days", "*.days_until"],
            "data_quality.py": ["days_old", "stale_after_days", "thresholds.*"],
            "goals_targets.py": ["months_left"],
            "performance.py": ["days", "money_weighted_return.days", "average_period_days"],
            "cashflow.py": ["days_since_last"],
            "build_tax_lots.py": ["days_held"],
            "manual_asset.py": ["age_days", "stale_after_days"],
            "today.py": ["days_until"],
        }},
    "data_quality": {
        "name": "data quality",
        "words": ["uncategori[sz]ed", "zonder categorie", "ongecategoriseerd", "issues?", "problems?",
                  "problemen", "stale", "verouderd", "unvalued", "niet gewaardeerd", "missing prices?",
                  "data quality", "datakwaliteit", "warnings?", "waarschuwingen", "unmatched", "mismatch(?:es)?"],
        "fields": {
            "data_quality.py": ["*"],
            "cashflow.py": ["uncategorised.*", "transfers.unmatched_in", "transfers.unmatched_out",
                            "transfers.unmatched_count", "mismatch_count", "ok_count", "checked", "unexplained"],
            "year_review.py": ["gaps.*.count", "uncategorised_spending"],
            "health_check.py": ["euro|what=uncategorised,stale_valuation"],
            "today.py": ["euro|what=uncategorised,stale_valuation", "counts.data_gaps"],
        }},
    "finding": {
        "name": "finding (blind spot or item for today)",
        "words": ["blind spots?", "blinde vlek(?:ken)?", "findings?", "bevinding(?:en)?", "what matters",
                  "top items?", "items?", "belangrijkste", "attention", "aandacht", "idle cash", "price moves?",
                  "moves?", "koersbeweging(?:en)?", "beweging(?:en)?"],
        "fields": {
            "health_check.py": ["findings.*.euro", "largest.euro", "finding_count"],
            "today.py": ["items.*.euro", "counts.*"],
        }},
    "concentration": {
        "name": "concentration",
        "words": ["concentration", "concentratie", "largest", "grootste", "biggest", "top holdings?",
                  "single holding", "above (?:the )?(?:limit|threshold)", "boven de grens", "largest position"],
        "fields": {
            "allocation.py": ["positions_above_threshold.*.*", "largest_positions.*.*", "issuers.*.*.*",
                              "largest_share_of_*", "top_holdings.*.*", "threshold"],
            "health_check.py": ["euro|what=concentration"],
            "today.py": ["euro|what=concentration"],
        }},
    "overlap": {
        "name": "overlap",
        "words": ["overlap", "overlapping", "held twice", "twice", "dubbel", "double", "more than one route",
                  "look through", "lookthrough", "doorkijk", "indirect(?:ly)?", "directly", "direct", "via (?:the )?(?:etf|fund)s?"],
        "fields": {
            "allocation.py": ["held_by_more_than_one_route.*.*", "held_by_more_than_one_route.*.by_route.*.value",
                              "held_by_more_than_one_route_count", "value_held_by_more_than_one_route",
                              "direct_value", "indirect_value", "total_value", "weight_covered", "constituents"],
            "health_check.py": ["euro|what=fund_overlap", "fund_pairs_with_overlap"],
            "today.py": ["euro|what=fund_overlap"],
        }},
}

# Words that only say WHICH item a figure is about. They never make a label recognised, but next to a concept
# they also accept the per-item values of the tool (by_asset_class.crypto for "Crypto assets").
QUALIFIER_WORDS = [
    "etfs?", "funds?", "fondsen", "fonds", "trackers?", "index funds?", "crypto", "bitcoin", "btc", "eth",
    "stocks?", "equity", "equities", "aandelen", "aandeel", "shares?", "bonds?", "obligaties", "real estate",
    "property", "home", "house", "huis", "woning", "mortgage", "hypotheek", "credit card", "creditcard", "card",
    "loans?", "lening(?:en)?", "usd", "eur", "gbp", "dollars?", "euros?", "currency", "currencies", "valuta",
    "accounts?", "rekening(?:en)?", "checking", "betaalrekening", "savings account", "spaarrekening",
    "brokerage", "broker", "exchange", "positions?", "posities", "positie", "holdings?", "exposure",
    "blootstelling", "country", "countries", "land", "landen", "sector", "sectors", "sectoren", "asset class",
    "categor(?:y|ies)", "categorie(?:ën)?",
]
QUALIFIER_FIELDS: dict[str, list[str]] = {
    "net_worth.py": ["by_asset_class.*", "by_account.*", "by_currency.*", "lines.*.*"],
    "allocation.py": ["value", "portfolio_value", "direct_value", "indirect_value", "total_value",
                      "by_route.*.value", "value_held_by_more_than_one_route"],
    "drift.py": ["actual_value", "basis_total"],
    "performance.py": ["positions.*.value", "positions.*.quantity"],
    "cashflow.py": ["accounts_counted.*.value", "cash_not_counted.*.value", "opening.*.balance", "card_debt",
                    "spending_by_category.*", "income_by_category.*", "spending_changes.*.*", "income_changes.*.*"],
    "income.py": ["by_holding.*.*", "by_country.*.*", "trailing_12_months.holdings.*.*"],
    "net_worth_change.py": ["investment_result_detail.accounts.*.*", "bank_and_card_accounts.*.*",
                            "manual_assets.*.*"],
    "fees.py": ["rows.*.*"],
    "stress_test.py": ["loss_by_asset_class.*.*", "positions.*.*", "value_touched"],
    "tax_year_pack.py": ["groups.*.*", "groups.*.by_kind.*", "lines.*.value"],
    "year_review.py": ["items.*.amount", "spending_by_category.*", "by_holding.*.*", "by_country.*.*",
                       "manual_assets.*.*"],
}
# The tools whose output the table above describes in full: a recognised label whose number sits only in a
# field of another concept FAILS here. Any other tool gets label_checked false at worst, never a failure.
LABEL_COVERED_TOOLS = {"net_worth.py", "net_worth_change.py", "cashflow.py", "allocation.py", "drift.py", "fund_costs.py",
                       "performance.py", "income.py", "fees.py", "budget.py", "goals_targets.py", "dates.py",
                       "data_quality.py", "year_review.py", "health_check.py", "today.py"}
# tool -> the key under which it repeats other tools' fields by their own names ("" = the whole result)
LABEL_MIRRORS: dict[str, str] = {"year_review.py": "", "health_check.py": "figures"}
# Fields that hold values the owner typed in (any meaning): a number found there is never failed on its label.
OPEN_FIELDS: dict[str, list[str]] = {"goals_targets.py": ["profile.*"], "today.py": ["settings.*"]}


def _phrase_re(phrase: str) -> re.Pattern:
    body = re.sub(r" +", r"[\\s_/-]+", phrase)
    return re.compile(rf"(?<![\w%]){body}(?![\w])", re.I)


_CONCEPT_RES = {name: ([_phrase_re(w) for w in c["words"]], [_phrase_re(w) for w in c.get("percent_words", [])])
                for name, c in LABEL_CONCEPTS.items()}
_QUALIFIER_RES = [_phrase_re(w) for w in QUALIFIER_WORDS]


def label_concepts(label: str, unit: str = "") -> tuple[list[str], bool]:
    """The concepts a label names, and whether it also names an item (a qualifier word).
    Every phrase found counts, except one that lies inside a longer phrase found in the same label."""
    text = " " + label.lower() + " "
    percent = unit.strip().lower() in PERCENTISH_UNITS
    hits = []                                             # (start, end, concept or None for a qualifier)
    for name, (words, percent_words) in _CONCEPT_RES.items():
        for rx in words + (percent_words if percent else []):
            hits += [(m.start(), m.end(), name) for m in rx.finditer(text)]
    for rx in _QUALIFIER_RES:
        hits += [(m.start(), m.end(), None) for m in rx.finditer(text)]
    kept = [h for h in hits
            if not any(o[0] <= h[0] and h[1] <= o[1] and (o[0], o[1]) != (h[0], h[1]) for o in hits)]
    concepts = sorted({h[2] for h in kept if h[2] is not None})
    return concepts, any(h[2] is None for h in kept)


def _nearest(result, keys: tuple[str, ...], key: str):
    """The value of `key` in the row that holds the number, else in the rows around it, up to the top."""
    nodes, node = [result], result
    for k in keys[:-1]:
        try:
            node = node[int(k)] if isinstance(node, list) else node[k]
        except (KeyError, IndexError, ValueError, TypeError):
            break
        nodes.append(node)
    for node in reversed(nodes):
        if isinstance(node, dict) and key in node:
            return node[key]
    return None


def path_matches(keys: tuple[str, ...], pattern: str, result=None) -> bool:
    """True when the last keys of a result path match the pattern, key by key (* = any one key). A pattern
    with a condition ("basis_total|basis=net_assets") also needs the result, to look the condition up."""
    pattern, _, condition = pattern.partition("|")
    parts = pattern.split(".")
    if len(parts) > len(keys):
        return False
    if not all(fnmatch.fnmatchcase(k, p) for k, p in zip(keys[len(keys) - len(parts):], parts)):
        return False
    if not condition:
        return True
    key, _, values = condition.partition("=")
    found = _nearest(result, keys, key) if result is not None else None
    return found is not None and str(found) in values.split(",")


def _fields_for(tool: str, concepts: list[str]) -> list[str]:
    return [p for c in concepts for p in LABEL_CONCEPTS[c]["fields"].get(tool, [])]


def _mirror_keys(tool: str, keys: tuple[str, ...]) -> tuple[str, ...] | None:
    """The part of the path that repeats another tool's field names, or None."""
    if tool not in LABEL_MIRRORS:
        return None
    anchor = LABEL_MIRRORS[tool]
    if not anchor:
        return keys
    return keys[keys.index(anchor) + 1:] if anchor in keys[:-1] else None


def _match_level(tool: str, cand: dict, concepts: list[str], qualified: bool) -> int:
    """2: the number sits in a named field of a concept; 1: only in a catch-all or per-item field; 0: neither."""
    keys, result = cand["keys"], cand.get("result")
    own = _fields_for(tool, concepts)
    if any(path_matches(keys, p, result) for p in own if p != "*"):
        return 2
    mirrored = _mirror_keys(tool, keys)
    if mirrored:
        other = [p for c in concepts for t, ps in LABEL_CONCEPTS[c]["fields"].items() if t != tool for p in ps
                 if p != "*"]
        if any(path_matches(mirrored, p, result) for p in other):
            return 2
    broad = [p for p in own if p == "*"] + (QUALIFIER_FIELDS.get(tool, []) if qualified else [])
    if mirrored and qualified:
        broad += [p for ps in QUALIFIER_FIELDS.values() for p in ps]
    if any(path_matches(mirrored if mirrored and p not in QUALIFIER_FIELDS.get(tool, []) else keys, p, result)
           for p in broad):
        return 1
    return 0


def _concepts_of_field(tool: str, cand: dict) -> list[str]:
    return [LABEL_CONCEPTS[c]["name"] for c in LABEL_CONCEPTS if _match_level(tool, cand, [c], False) == 2]


def _decimals(text: str) -> int:
    return len(text.split(".", 1)[1]) if "." in text else 0


def rounds_to(logged: Decimal, shown: Decimal, places: int) -> bool:
    """True when `logged`, rounded to `places` decimals (half-up or half-even), equals `shown`."""
    quantum = Decimal(1).scaleb(-places)
    try:
        return shown in (logged.quantize(quantum, ROUND_HALF_UP), logged.quantize(quantum, ROUND_HALF_EVEN))
    except InvalidOperation:
        return False


def _expected_text(tool: str, concepts: list[str], names: list[str]) -> str:
    here = _fields_for(tool, concepts)
    if here:
        return f"expected a field such as {', '.join(dict.fromkeys(here[:6]))}"
    elsewhere = list(dict.fromkeys(f"{t} {p}" for c in concepts for t, ps in LABEL_CONCEPTS[c]["fields"].items()
                                   for p in ps[:2] if t != tool))
    return f"{tool} has no {' or '.join(names)} field: that comes from {', '.join(elsewhere[:5])}"


def check_label(fig: dict, tool: str, candidates: list[dict]) -> dict:
    """Pick the logged number that backs a figure, taking its label into account.

    candidates: the logged numbers equal to the figure's value, newest run first, each with its key path.
    Returns the chosen candidate (or None) with label_checked true/false, or a failure reason."""
    concepts, qualified = label_concepts(fig["label"], fig["unit"])
    names = [LABEL_CONCEPTS[c]["name"] for c in concepts]
    if not concepts:
        return {"pick": candidates[0], "label_checked": False, "label_concepts": [],
                "label_note": "label not recognised: only the number was checked"}
    levels = [_match_level(tool, cand, concepts, qualified) for cand in candidates]
    if max(levels) > 0:                                   # the most specific field wins, newest run first
        return {"pick": candidates[levels.index(max(levels))], "label_checked": True, "label_concepts": names}
    for cand in candidates:
        if any(path_matches(cand["keys"], p) for p in OPEN_FIELDS.get(tool, [])):
            return {"pick": cand, "label_checked": False, "label_concepts": names,
                    "label_note": "the number is a value the owner set, whatever its name"}
    if tool not in LABEL_COVERED_TOOLS:
        return {"pick": candidates[0], "label_checked": False, "label_concepts": names,
                "label_note": f"no label table for {tool}: only the number was checked"}
    seen = []
    for cand in candidates:
        if cand["path"] not in [s["path"] for s in seen]:
            seen.append(cand)
    found = ", ".join(c["path"] + (f" (a {' / '.join(k)} field)" if (k := _concepts_of_field(tool, c)) else "")
                      for c in seen[:3])
    return {"pick": None, "label_checked": False, "label_concepts": names,
            "reason": f"label '{fig['label']}' reads as {' or '.join(names)}, but {fig['value']} matched only "
                      f"{tool} {found}; {_expected_text(tool, concepts, names)}"}


def trace_figure(fig: dict, entries: list[dict]) -> dict:
    """Find the figure's value in the logged output of the tool it names, under a field its label allows.

    The tool field is a tool file name, optionally followed by words that must all be among the logged
    arguments (e.g. 'cashflow.py runway'). The as_of date must occur somewhere in that log entry
    (its arguments or its result). The value matches a logged number when the logged number, rounded to
    the decimals shown, is equal to it; with a percent unit the logged number may also be a fraction
    (0.5357 logged, 53.57 shown). Then the label is checked (check_label): a label that names a concept
    must find the number in a field of that concept.
    """
    words = fig["tool"].split()
    tool, extra = Path(words[0]).name, words[1:]
    same_tool = [e for e in entries if e["tool"] == tool]
    if not same_tool:
        return {"traced": False, "reason": f"no successful run of {tool} in the run log"}
    with_args = [e for e in same_tool if all(w in e["argv"] for w in extra)]
    if not with_args:
        return {"traced": False, "reason": f"{tool} was run, but never with: {' '.join(extra)}"}
    dated = [e for e in with_args
             if fig["as_of"] in json.dumps([e["argv"], e["result"]], ensure_ascii=False)]
    if not dated:
        return {"traced": False, "reason": f"no run of {fig['tool']} mentions the date {fig['as_of']}"}
    shown = Decimal(fig["value"])
    places = _decimals(fig["value"])
    percent = fig["unit"].strip().lower() in PERCENT_UNITS
    candidates = []
    for e in reversed(dated):                              # newest run first
        for keys, logged in number_leaf_keys(e["result"]):
            if shown == 0 and logged != 0:
                continue                               # 0.50 is not "0": a zero must be a logged zero
            source = {"at": e["at"], "argv": e["argv"], "path": ".".join(keys), "logged_value": str(logged)}
            if rounds_to(logged, shown, places):
                candidates.append({"keys": keys, "path": source["path"], "source": source, "result": e["result"]})
            elif percent and rounds_to(logged * 100, shown, places):
                candidates.append({"keys": keys, "path": source["path"], "result": e["result"],
                                   "source": {**source, "shown_as": "percent"}})
    if not candidates:
        return {"traced": False,
                "reason": f"{fig['value']} is not in the output of {fig['tool']} for {fig['as_of']} "
                          f"({len(dated)} run(s) checked)"}
    label = check_label(fig, tool, candidates)
    out = {k: label[k] for k in ("label_checked", "label_concepts", "label_note", "reason") if k in label}
    if label["pick"] is None:
        return {"traced": False, **out}
    return {"traced": True, "source": label["pick"]["source"], **out}


# ---------- the prose ----------

def prose_tokens(prose: str) -> list[dict]:
    """Numeric tokens in the prose with what each one is. status is 'check' or 'ignored' (with why)."""
    cleaned = prose
    for _, pattern in IGNORE_PATTERNS:
        cleaned = pattern.sub(lambda m: " " * len(m.group()), cleaned)
    tokens = []
    for m in TOKEN_RE.finditer(cleaned):
        num = m.group("num")
        suffix = (m.group("suffix") or "").strip().lower()
        percent = suffix in PERCENT_UNITS
        scale = SCALES.get(suffix, 0)
        value = Decimal(num.replace(",", ""))
        money = bool(m.group("cur") or m.group("ccy"))
        # a unit right after the number ("2000 EUR", "9%", "1950 a year") makes it a figure, never a year or count
        unit_follows = bool(_UNIT_AFTER.match(cleaned, m.end()))
        plain = not (money or suffix or "," in num or "." in num or m.group("sign") or unit_follows)
        tok = {"token": m.group().strip(), "line": cleaned[:m.start()].count("\n") + 1,
               "value": value, "decimals": _decimals(num), "percent": percent, "scale": scale,
               "money": money, "digits": len(num.replace(",", "").replace(".", "").lstrip("0")),
               "status": "check", "why": None}
        if plain and value < SMALL_COUNT:
            tok.update(status="ignored", why=f"whole number below {SMALL_COUNT}")
        elif plain and len(num) == 4 and 1900 <= value <= 2100:
            tok.update(status="ignored", why="year")
        tokens.append(tok)
    return tokens


def _resolutions(tok: dict) -> list[int]:
    """Powers of ten the token may have been rounded to. '1,404.2' -> [-1]; '229k' -> [3];
    '230,000' -> [0, 1, 2, 3, 4] minus those that would leave fewer than two significant digits."""
    base = tok["scale"] - tok["decimals"]
    if tok["scale"] and tok.get("digits", 2) < 2:
        return []            # "0.2 million" keeps one digit: too coarse to count as the same number
    out = [base]
    if tok["decimals"] == 0 and tok["scale"] == 0 and not tok["percent"]:
        digits = str(int(tok["value"]))
        zeros = len(digits) - len(digits.rstrip("0"))
        out += [z for z in range(1, zeros + 1) if len(digits) - z >= 2]
    return out


def match_token(tok: dict, figures: list[dict]) -> dict | None:
    """The figures line a prose number corresponds to: the same number, or that number rounded for
    presentation (fewer decimals, to thousands/millions with k or m, to round thousands with at least
    two significant digits kept, or a fraction shown as a percentage). Signs are not compared."""
    shown = abs(tok["value"]).scaleb(tok["scale"])
    for fig in figures:
        value = abs(Decimal(fig["value"]))
        unit = fig["unit"].strip()
        fig_percent = unit.lower() in PERCENT_UNITS
        if tok.get("money") and not _CURRENCY_UNIT.match(unit):
            continue                                   # an amount of money cannot be a months or percent line
        if tok["percent"]:
            candidates = [value] if fig_percent else [value * 100]   # a percentage, or a fraction shown as one
        elif fig_percent:
            continue                                   # a plain number is not a percent line
        else:
            candidates = [value]
        for cand in candidates:
            for power in _resolutions(tok):
                if rounds_to(cand, shown, -power):
                    return fig
    return None


# ---------- everything together ----------

def verify(text: str, entries: list[dict]) -> dict:
    """Check one answer against log entries. Returns the full report with 'verified' true or false."""
    parts = split_answer(text)
    problems = list(parts["problems"])
    figures, bad = ([], [])
    if parts["block"] is not None:
        figures, bad = parse_figures(parts["block"], parts["block_line"])
    for fig in figures:
        fig.update(trace_figure(fig, entries))
    traced = [f for f in figures if f["traced"]]
    tokens = prose_tokens(parts["prose"])
    for tok in tokens:
        if tok["status"] != "check":
            continue
        fig = match_token(tok, figures)
        if fig is None:
            tok.update(status="untraced", why="no figures line has this number or a rounding of it")
        elif not fig["traced"]:
            tok.update(status="untraced", figure=fig["label"],
                       why=f"its figures line '{fig['label']}' could not be traced to a tool result")
        else:
            tok.update(status="matched", figure=fig["label"])
    checked = [t for t in tokens if t["status"] != "ignored"]
    untraced_prose = [t for t in tokens if t["status"] == "untraced"]
    untraced_figures = [f for f in figures if not f["traced"]]
    if parts["block"] is None:
        if checked:
            problems.append("the answer contains figures but does not end with a ```figures block")
    elif not figures and not bad:
        problems.append("the figures block is empty")
    show = lambda t: {**{k: t[k] for k in ("token", "line", "status", "why")}, "value": str(t["value"]),
                      "figure": t.get("figure")}
    return {
        "verified": not (problems or bad or untraced_figures or untraced_prose),
        "has_figures_block": parts["block"] is not None,
        "figures_count": len(figures), "figures_traced": len(traced),
        "figures_label_checked": sum(1 for f in traced if f.get("label_checked")),
        "prose_numbers_checked": len(checked), "prose_numbers_ignored": len(tokens) - len(checked),
        "problems": problems,
        "bad_figures_lines": bad,
        "untraced_figures": [{k: f[k] for k in ("line", "label", "value", "unit", "tool", "as_of", "reason")}
                             for f in untraced_figures],
        "untraced_prose": [show(t) for t in untraced_prose],
        "figures": [{k: f.get(k) for k in ("line", "label", "value", "unit", "tool", "as_of", "traced",
                                           "label_checked", "label_concepts", "label_note", "reason", "source")}
                    for f in figures],
        "prose_numbers": [show(t) for t in tokens],
    }
