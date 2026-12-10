#!/usr/bin/env python3
"""Why net worth changed between two dates: the change split into parts that add up to it exactly.

Usage: python tools/net_worth_change.py --from YYYY-MM-DD [--to YYYY-MM-DD] [--db PATH]

Both dates are end-of-day; a transaction counts when it is booked after --from and on or before --to.
Parts (base currency, + raises net worth):
  income_minus_spending   income less spending on bank and card accounts, uncategorised rows by their sign
  investment_result       change in investment accounts that is not money put in or taken out: prices,
                          currency, dividends, interest, fees and taxes together. Of which
                          currency_on_opening_holdings: what the exchange-rate change did to the foreign
                          holdings held on --from (holdings bought later are not in that figure)
  revaluations            manual assets (home, car, ...) valued differently
  debt_repaid             manual liabilities (mortgage, loans) owed less (negative: owed more)
  newly_added             accounts and assets that first appear in the period: an opening balance, a first
                          balance or a first valuation. Not a gain. (If you bought the asset with money
                          from an account in the ledger, the payment shows separately as spending.)
  closed_or_sold          accounts and manual assets closed in the period: their value leaves the ledger
                          here. Proceeds booked on another account show up there, as income or a transfer
  moved_to_or_from_outside  transfers on bank accounts plus deposits and withdrawals on investment accounts.
                          Money moved between two accounts in the ledger nets to zero here; what is left
                          went to, or came from, an account the ledger does not hold (or an unmatched leg)
  unexplained             balance changes on bank and card accounts without transactions to explain them
                          (a missing statement, a stale balance, currency on foreign cash), the change of an
                          investment account whose balance or positions are older than its latest
                          transactions (its result cannot be told from money moved), plus rounding
The same definitions as tools/cashflow.py (what is income, spending, a transfer) and tools/performance.py
(what is an investment account, what is an external flow) are used, so the tools cannot disagree.
Output: JSON with the two net worths, the change, the parts, the detail per account and a check line.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import performance as perf  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402
from tools.lib.valuation import ZERO, q2  # noqa: E402

CASHFLOW = ("spending", "income", "uncategorised")
TRANSFER = ("internal", "to_investment_leg", "investment_by_category", "transfer_by_category",
            "unmatched_transfer")


def _by_account(lines: list[dict]) -> dict[int, Decimal]:
    out: dict[int, Decimal] = {}
    for ln in lines:
        if ln["type"] != "manual" and ln["value_base"] is not None:
            out[ln["account_id"]] = out.get(ln["account_id"], ZERO) + ln["value_base"]
    return out


def _manual(lines: list[dict]) -> dict[int, dict]:
    return {ln["manual_asset_id"]: ln for ln in lines if ln["type"] == "manual"}


def currency_on_opening(conn, lines0: list[dict], invest_ids: set[int], start: str, end: str,
                        base: str) -> tuple[Decimal, list[str]]:
    """Value of the foreign holdings held on `start`, at the rate of `end` minus at the rate of `start`."""
    effect, missing = ZERO, []
    for ln in lines0:
        if ln["type"] == "manual" or ln["account_id"] not in invest_ids:
            continue
        if ln["currency"] == base or ln["value_local"] is None or ln["value_base"] is None:
            continue
        later = valuation.convert(conn, ln["value_local"], ln["currency"], base, end)
        if later is None:
            missing.append(ln["currency"])
            continue
        effect += later[0] - ln["value_base"]
    return effect, sorted(set(missing))


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--from", dest="start", required=True, help="start date (end of that day)")
    p.add_argument("--to", dest="end", default=db.today(), help="end date (default: today)")
    args = p.parse_args()
    start, end = core.parse_date(args.start, "--from"), core.parse_date(args.end, "--to")
    if start >= end:
        db.fail(f"--from ({start}) must be before --to ({end})")
    conn = db.connect(args.db)
    base = db.base_currency(conn)
    lines0, lines1 = valuation.holdings(conn, start), valuation.holdings(conn, end)
    s0, s1 = valuation.summarize(lines0, base, start), valuation.summarize(lines1, base, end)
    total = s1["net_worth"] - s0["net_worth"]
    warnings: list[str] = []

    accounts = {a["id"]: a for a in conn.execute(
        "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id")}
    name = lambda i: f"{accounts[i]['institution']} / {accounts[i]['name']}"  # noqa: E731
    invest = perf.pick_accounts(conn, None)
    invest_ids = {a["id"] for a in invest}
    v0, v1 = _by_account(lines0), _by_account(lines1)

    # ----- investment accounts: change = money in/out + newly added + result
    sc = perf.Scope(conn, invest, end)
    flows, flows_complete = perf.collect_flows(sc, start, end, warnings)
    inv_rows, result = [], ZERO
    flow_total = newly = closed = behind = ZERO
    opening_kinds = ("implied_opening", "opening_balance")
    # a snapshot older than the account's latest transactions: value and flows describe different moments
    late = {i for i in invest_ids for d in (start, end)
            if any(why.startswith(sc.names[i] + ": ") for why in sc.out_of_date(d))}
    closed_ids = {i for i, a in accounts.items() if a["closed_at"] and start < a["closed_at"] <= end}
    for i in sorted(invest_ids):
        mine = [f for f in flows if f["account"] == sc.names[i]]
        put_in = sum((f["amount"] for f in mine if f["kind"] not in opening_kinds), ZERO)
        opened = sum((f["amount"] for f in mine if f["kind"] in opening_kinds), ZERO)
        change = v1.get(i, ZERO) - v0.get(i, ZERO)
        res = change - put_in - opened
        flow_total += put_in
        newly += opened
        row = {"account": sc.names[i], "change": q2(change), "money_in_or_out": q2(put_in),
               "newly_added": q2(opened), "result": q2(res), "counted_as": "investment_result"}
        if i in closed_ids:
            closed += res
            row["counted_as"] = "closed_or_sold"
        elif i in late:
            behind += res
            row["counted_as"] = "unexplained"
            warnings.append(f"{sc.names[i]}: money moved after its latest balance or position snapshot, so its "
                            f"change of {q2(res)} after flows is not a result. It is counted as unexplained; "
                            "import a newer statement.")
        else:
            result += res
        if change or put_in or opened:
            inv_rows.append(row)
    fx_effect, fx_missing = currency_on_opening(conn, lines0, invest_ids, start, end, base)
    if fx_missing:
        warnings.append(f"No FX rate on {end} for {fx_missing}: those holdings are left out of "
                        "currency_on_opening_holdings.")

    # ----- bank and card accounts: change = transactions + unexplained
    groups = core.transfer_groups(conn)
    cash_net = transfers = opened_cash = other = ZERO
    income = spending = ZERO
    per_acc: dict[int, Decimal] = {}
    unconverted = 0
    for tx in core.load_transactions(conn, end):
        if tx["account_id"] in invest_ids or not (start < tx["booked_date"] <= end):
            continue
        conv = valuation.convert(conn, valuation.D(tx["amount"]), tx["currency"], base, tx["booked_date"])
        if conv is None:
            unconverted += 1
            continue
        # a card or loan account stores what is owed: money out raises the debt, so the sign holds
        amt = conv[0]
        per_acc[tx["account_id"]] = per_acc.get(tx["account_id"], ZERO) + amt
        bucket = core.classify(tx, groups)
        if bucket in CASHFLOW:
            cash_net += amt
            if bucket == "income" or (bucket == "uncategorised" and amt > ZERO):
                income += amt
            else:
                spending += -amt
        elif bucket in TRANSFER:
            transfers += amt
        elif bucket == "skip":
            opened_cash += amt            # an opening balance booked inside the period
        else:
            other += amt
    if unconverted:
        warnings.append(f"{unconverted} bank transaction(s) have no FX rate and fall under 'unexplained'.")
    had_balance = {r["account_id"] for r in conn.execute(
        "SELECT DISTINCT account_id FROM balances WHERE as_of <= ?", (start,))}
    bank_rows = []
    for i in sorted(set(v0) | set(v1) | set(per_acc)):
        if i in invest_ids:
            continue
        change = v1.get(i, ZERO) - v0.get(i, ZERO)
        booked = per_acc.get(i, ZERO)
        gap = change - booked
        row = {"account": name(i), "change": q2(change), "transactions": q2(booked), "unexplained": q2(gap)}
        if i in closed_ids:
            closed += gap
            row.update(unexplained=q2(ZERO), closed_or_sold=q2(gap))
        elif i not in had_balance and i in v1:
            opened_cash += gap            # no balance before the period: what it started with is not a change
            row.update(unexplained=q2(ZERO), newly_added=q2(gap))
        if change or booked:
            bank_rows.append(row)

    # ----- manual assets and liabilities
    m0, m1 = _manual(lines0), _manual(lines1)
    reval = repaid = newly_manual = ZERO
    manual_rows = []
    for k in sorted(set(m0) | set(m1)):
        a, b = m0.get(k), m1.get(k)
        before = a["value_base"] if a and a["value_base"] is not None else None
        after = b["value_base"] if b and b["value_base"] is not None else None
        change = (after or ZERO) - (before or ZERO)
        ln = b or a
        if change == ZERO:
            continue
        if before is None and after is not None:
            kind = "newly_added"
            newly_manual += change
        elif b is None and a is not None:
            kind = "closed_or_sold"       # closed in the period: it is no longer in the holdings
            closed += change
        elif ln["is_liability"]:
            kind = "debt_repaid"
            repaid += change
        else:
            kind = "revaluation"
            reval += change
        manual_rows.append({"name": ln["label"], "kind": kind, "change": q2(change),
                            "value_from": before, "value_to": after,
                            "data_date_to": b["data_date"] if b else None})

    parts = {
        "income_minus_spending": q2(cash_net),
        "investment_result": q2(result),
        "revaluations": q2(reval),
        "debt_repaid": q2(repaid),
        "newly_added": q2(newly + newly_manual + opened_cash),
        "closed_or_sold": q2(closed),
        "moved_to_or_from_outside": q2(transfers + flow_total),
    }
    # everything else, including the cents lost to rounding each part: the parts always add up
    parts["unexplained"] = q2(total) - sum(parts.values(), ZERO)
    incomplete = bool(s0["unvalued"] or s1["unvalued"] or unconverted or other or behind) or not flows_complete
    if s0["unvalued"] or s1["unvalued"]:
        warnings.append("Something could not be valued on one of the two dates; it is missing from that "
                        "net worth, so its change shows up in the wrong part or not at all.")
    if other:
        warnings.append(f"{q2(other)} of bank transactions are neither income, spending nor a transfer "
                        "(for example a trade booked on a bank account); they are inside 'unexplained'.")
    stale = sorted({f"{x['account']} ({x['data_date']})" for x in s1["stale"]})
    if stale:
        warnings.append(f"Stale on {end}: {stale}. Their change stops at the data date shown.")
    db.emit({
        "from": start, "to": end, "base_currency": base,
        "net_worth_from": s0["net_worth"], "net_worth_to": s1["net_worth"], "change": q2(total),
        "parts": parts,
        "check": {"sum_of_parts": sum(parts.values(), ZERO), "difference": q2(total) - sum(parts.values(), ZERO)},
        "income_minus_spending_detail": {"income": q2(income), "spending": q2(spending)},
        "investment_result_detail": {"currency_on_opening_holdings": q2(fx_effect),
                                     "prices_income_fees_and_later_currency": q2(result - fx_effect),
                                     "accounts": inv_rows},
        "moved_detail": {"bank_side_transfers": q2(transfers), "investment_side_deposits_net": q2(flow_total)},
        "bank_and_card_accounts": bank_rows,
        "manual_assets": manual_rows,
        "unvalued": {"from": s0["unvalued"], "to": s1["unvalued"]},
        "complete": not incomplete,
        "warnings": warnings,
        "notes": ["Each part is rounded to cents; 'unexplained' takes whatever is left, so the parts add up "
                  "to the change exactly. A large 'unexplained' means data is missing, not that money vanished.",
                  "investment_result is not a return: tools/performance.py gives returns."],
    })


if __name__ == "__main__":
    main()
