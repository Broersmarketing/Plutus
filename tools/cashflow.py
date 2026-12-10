#!/usr/bin/env python3
"""Cash flow from the ledger: monthly income and spending, recurring charges, runway, period comparison,
and a reconciliation check of transactions against stored balances.

Usage:
  python tools/cashflow.py summary   [--as-of YYYY-MM-DD] [--months 12 | --from YYYY-MM --to YYYY-MM] [--rollup]
  python tools/cashflow.py recurring [--as-of YYYY-MM-DD] [--min-occurrences 3] [--amount-tolerance 0.01]
                                     [--include-income]
  python tools/cashflow.py runway    [--as-of YYYY-MM-DD] [--months 6] [--liquid-kinds checking,savings]
  python tools/cashflow.py ladder    [--as-of YYYY-MM-DD] [--horizon 12] [--months 6] [--liquid-kinds checking,savings]
  python tools/cashflow.py compare   [--as-of YYYY-MM-DD] [--end YYYY-MM] [--months 1] [--rollup]
  python tools/cashflow.py check     [--as-of YYYY-MM-DD] [--account ID]
  (every subcommand also takes --db PATH)

summary    per month: income, spending, net, savings rate ((income - spending) / income), spending and
           income by category. Internal transfers, money moved to investment accounts and trades inside
           investment accounts are excluded from income and spending and shown separately. Transactions
           without a category are counted by sign and shown on their own "(uncategorised)" line.
recurring  same counterparty, a regular interval (weekly ... yearly) and a stable amount. Reports the monthly
           cost, last date, price changes and charges that stopped. Bills whose amount varies every time
           are only found with a wider --amount-tolerance.
runway     liquid cash (valuation.holdings) divided by average monthly spending over the last N complete
           months. Lists which accounts counted as liquid and which cash did not.
ladder     everything owned, by how fast it can become spendable money: available_now (cash in --liquid-kinds
           accounts), within_days (listed investments and cash at brokers and exchanges: market value on the
           date, a sale takes days and the value can move), not_quickly (pensions, property, vehicles, private
           holdings, collectibles, manual entries). Debts are listed apart. Next to it the known outflows of
           the next --horizon months, per month: active recurring charges projected on their own cadence and
           the monthly payment of each manual loan or mortgage from its start to its end date. The closest
           monthly charge within 1% of a loan's payment is taken to be that payment and counted once; one within
           10% is counted as well and named under possible_duplicates. Months covered uses the same average
           spending as runway; known outflows are a calendar, not something to add to that average. Here complete
           is false only for what changes these figures: not spending outside the window or old trades.
compare   N months ending at --end (default: last complete month) against the N months before.
check      per account and month: the sum of all transactions must equal the change in the stored balance.
Investment accounts are brokerage, crypto and pension accounts. Amounts are in the base currency, converted
at the rate of the booking date; transactions that cannot be converted are listed and "complete" is false.
Output: JSON.
"""
from __future__ import annotations

import argparse
import statistics
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402

PCT = Decimal("0.0001")
# name, shortest and longest gap in days, charges per month, nominal gap in days, months to the next one
CADENCES = [
    ("weekly", 6, 8, Decimal(52) / 12, 7, 0),
    ("every 2 weeks", 12, 16, Decimal(26) / 12, 14, 0),
    ("monthly", 25, 35, Decimal(1), 30, 1),
    ("quarterly", 80, 100, Decimal(1) / 3, 91, 3),
    ("half-yearly", 170, 195, Decimal(1) / 6, 182, 6),
    ("yearly", 350, 380, Decimal(1) / 12, 365, 12),
]
MAX_PRICE_STEP = Decimal("0.5")  # a jump of more than 50% is not "the same charge with a new price"


# ---------- summary ----------

def _period(args, as_of: str, first_month: str | None) -> list[str]:
    last = core.parse_month(args.to, "--to") if args.to else core.month_of(as_of)
    if args.from_:
        first = core.parse_month(args.from_, "--from")
    else:
        if args.months < 1:
            db.fail("--months must be at least 1")
        first = core.add_months(last, -(args.months - 1))
        if first_month is None:
            return []
        first = max(first, first_month)  # do not pad the report with months before the data starts
    if first > last:
        return []
    return core.month_range(first, last)


def cmd_summary(conn, args) -> None:
    as_of = core.parse_date(args.as_of, "--as-of")
    flows = core.monthly_flows(conn, as_of, rollup=args.rollup)
    months = _period(args, as_of, flows["first_month"])
    records = [flows["months"].get(m) or core.blank(m) for m in months]
    total = core.render(core.combine(records, "total"))
    n = len(records)
    total["months"] = n
    # Averages use only the complete months with bank data, the same months spending_window() counts:
    # an unfinished month, or one after the data ends, is unknown, not a month of zero.
    complete = set(core.spending_window(conn, as_of, 1200, flows)["months"]) if n else set()
    used = [r for r, m in zip(records, months) if m in complete]
    k = len(used)
    total["average_months"] = k
    total["average_months_left_out"] = [m for m in months if m not in complete]
    total["average_monthly_income"] = q2(sum((r["income"] for r in used), ZERO) / k) if k else None
    total["average_monthly_spending"] = q2(sum((r["spending"] for r in used), ZERO) / k) if k else None
    notes = []
    if not n:
        notes.append("No income or spending transactions in the requested period.")
    if any(as_of < core.month_end(m) for m in months):
        notes.append("The last month is partial (as-of is before its month end); totals include it.")
    if n and total["average_months_left_out"]:
        notes.append(f"Averages use the {k} complete month(s) with bank data; left out: "
                     f"{', '.join(total['average_months_left_out'])}.")
    if total["transfers"]["unmatched_count"]:
        notes.append("Some transfers have no partner: run tools/match_transfers.py or categorise them.")
    if total["uncategorised"]["count"]:
        notes.append("Uncategorised transactions are counted as income/spending by sign: see categorize.py uncategorised.")
    db.emit({
        "as_of": as_of, "base_currency": flows["base_currency"],
        "period": {"from": months[0] if months else None, "to": months[-1] if months else None},
        "data_through": flows["data_through"],
        "months": [core.render_month(r, as_of) for r in records],
        "total": total,
        "unconverted": flows["unconverted"], "complete": not flows["unconverted"],
        "definitions": {
            "savings_rate": "(income - spending) / income, as a fraction",
            "transfers.internal_moved": "matched transfers between own non-investment accounts",
            "transfers.to_investments": "net money moved into brokerage/crypto/pension accounts (not spending)",
            "investment_accounts": "signed cash effect of activity inside investment accounts, by kind (not income/spending)",
        },
        "notes": notes,
    })


# ---------- recurring ----------

def _cadence(gaps: list[int]):
    med = statistics.median(gaps)
    for cad in CADENCES:
        if cad[1] <= med <= cad[2]:
            inside = sum(1 for g in gaps if cad[1] <= g <= cad[2])
            return cad if inside * 4 >= len(gaps) * 3 else None  # at least 75% of the gaps fit
    return None


def _next_expected(last: str, cad) -> str:
    d = date.fromisoformat(last)
    if cad[5] == 0:
        return (d + timedelta(days=cad[4])).isoformat()
    ym = core.add_months(last[:7], cad[5])
    return min(f"{ym}-{d.day:02d}", core.month_end(ym))


def detect_recurring(conn, as_of: str, min_occ: int, tol: Decimal, income: bool,
                     buckets: tuple = ("spending", "income", "uncategorised")) -> tuple[list[dict], list[dict]]:
    base = db.base_currency(conn)
    groups = core.transfer_groups(conn)
    series: dict[tuple, list] = {}
    all_tx = core.load_transactions(conn, as_of)
    bank_dates = [t["booked_date"] for t in all_tx if t["account_kind"] not in core.INVESTMENT_ACCOUNT_KINDS]
    # "stopped" is judged against the date the data really reaches, not against a later as-of date
    effective = core.data_effective_date(as_of, max(bank_dates) if bank_dates else None)
    for tx in all_tx:
        bucket = core.classify(tx, groups)
        if bucket not in buckets:
            continue
        amt = D(tx["amount"])
        if amt == ZERO or (amt > ZERO) != income:
            continue
        key = core.normalise(tx["counterparty"]) or core.normalise(tx["description"])
        if key:
            series.setdefault((key, tx["currency"]), []).append(tx)

    def fit(txs: list) -> tuple | None:
        """(cadence, price changes) when these transactions are one recurring charge, else None."""
        gaps = [(date.fromisoformat(b["booked_date"]) - date.fromisoformat(a["booked_date"])).days
                for a, b in zip(txs, txs[1:])]
        cad = _cadence(gaps)
        if cad is None:
            return None
        amounts = [abs(D(t["amount"])) for t in txs]
        changes = []
        for prev, cur, tx in zip(amounts, amounts[1:], txs[1:]):
            step = abs(cur - prev) / prev
            if step > tol:
                changes.append({"date": tx["booked_date"], "from": q2(prev), "to": q2(cur),
                                "change": q2(cur - prev), "change_pct": ((cur - prev) / prev).quantize(PCT),
                                "_step": step})
        if len(changes) > max(1, (len(txs) - 1) // 3) or any(c["_step"] > MAX_PRICE_STEP for c in changes):
            return None  # the amount is not stable enough to call this one recurring charge
        for c in changes:
            c.pop("_step")
        return cad, changes

    found, unconverted = [], []
    for (key, ccy), all_txs in sorted(series.items()):
        if len(all_txs) < min_occ:
            continue
        # A price change lasts; a one-off spike goes back (rent 1100, a 2500 deposit, rent 1100; salary, a bonus,
        # salary). A payment that differs from both neighbours while they agree is set aside as a one-off, so it is
        # neither a "price change" nor part of the series (at most a quarter of the series, never below min_occ).
        # Only an isolated one: two odd payments side by side are no spike with agreeing neighbours.
        amts = [abs(D(t["amount"])) for t in all_txs]
        differs = lambda a, b: abs(a - b) / b > tol if b else a != b  # noqa: E731
        odd_at = {i for i in range(1, len(all_txs) - 1)
                  if differs(amts[i], amts[i - 1]) and differs(amts[i], amts[i + 1])
                  and not differs(amts[i + 1], amts[i - 1])}
        spikes = {all_txs[i]["id"] for i in odd_at if i - 1 not in odd_at and i + 1 not in odd_at}
        txs, one_offs, fitted = all_txs, [], None
        rest = [t for t in all_txs if t["id"] not in spikes]
        if spikes and len(spikes) * 4 <= len(all_txs) and len(rest) >= min_occ:
            fitted = fit(rest)
            if fitted is not None:
                txs, one_offs = rest, [t for t in all_txs if t["id"] in spikes]
        if fitted is None:
            fitted = fit(all_txs)
        if fitted is None:
            # Still no series: payments far from the median amount (more than 50%) are set aside and the rest is
            # tried again, with the same limits. Never when the latest payment is one of them: that may be a price
            # change, and the series would be reported at its old price or as stopped.
            med = statistics.median(abs(D(t["amount"])) for t in all_txs)
            odd = [t for t in all_txs if med > ZERO and abs(abs(D(t["amount"])) - med) / med > MAX_PRICE_STEP]
            odd_ids = {t["id"] for t in odd}
            rest = [t for t in all_txs if t["id"] not in odd_ids]
            if (odd and len(odd) * 4 <= len(all_txs) and len(rest) >= min_occ
                    and all_txs[-1]["id"] not in odd_ids):
                fitted = fit(rest)
                if fitted is not None:
                    txs, one_offs = rest, odd
        if fitted is None:
            continue
        cad, changes = fitted
        amounts = [abs(D(t["amount"])) for t in txs]
        last = txs[-1]
        days_since = (date.fromisoformat(effective) - date.fromisoformat(last["booked_date"])).days
        stopped = days_since * 2 > cad[4] * 3  # more than 1.5 intervals without a charge
        monthly = amounts[-1] * cad[3]
        conv = valuation.convert(conn, monthly, ccy, base, as_of)
        if conv is None:
            unconverted.append({"name": last["counterparty"] or last["description"], "currency": ccy,
                                "missing": f"fx rate {ccy}"})
        found.append({
            "name": last["counterparty"] or last["description"], "key": key,
            "cadence": cad[0], "occurrences": len(txs),
            "first_date": txs[0]["booked_date"], "last_date": last["booked_date"],
            "last_amount": q2(amounts[-1]), "currency": ccy,
            "monthly_cost": q2(monthly), "annual_cost": q2(monthly * 12),
            "monthly_cost_base": q2(conv[0]) if conv else None,
            "status": "stopped" if stopped else "active",
            "next_expected": _next_expected(last["booked_date"], cad),
            "days_since_last": days_since,
            "price_changes": changes,
            "one_offs_left_out": [{"date": t["booked_date"], "amount": q2(abs(D(t["amount"])))} for t in one_offs],
            "category": last["category"],
            "account": f"{last['institution']} / {last['account_name']}",
            "_tx_ids": [t["id"] for t in txs],
        })
    found.sort(key=lambda r: (r["status"] != "active", -(r["monthly_cost_base"] or ZERO), r["key"]))
    return found, unconverted


def _public_rows(rows: list[dict]) -> list[dict]:
    """detect_recurring rows without their private keys (the transaction ids of each series)."""
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def cmd_recurring(conn, args) -> None:
    as_of = core.parse_date(args.as_of, "--as-of")
    try:
        tol = Decimal(args.amount_tolerance)
    except ArithmeticError:
        db.fail("--amount-tolerance must be a fraction such as 0.01")
    if args.min_occurrences < 2:
        db.fail("--min-occurrences must be at least 2")
    charges, unconv = detect_recurring(conn, as_of, args.min_occurrences, tol, income=False)
    charges = _public_rows(charges)
    active = [c for c in charges if c["status"] == "active"]
    out = {
        "as_of": as_of, "base_currency": db.base_currency(conn),
        "active_count": len(active),
        "active_monthly_cost": q2(sum((c["monthly_cost_base"] or ZERO for c in active), ZERO)),
        "active_annual_cost": q2(sum((c["monthly_cost_base"] or ZERO for c in active), ZERO) * 12),
        "recurring": active,
        "stopped": [c for c in charges if c["status"] == "stopped"],
        "with_price_changes": [c["name"] for c in charges if c["price_changes"]],
        "unconverted": unconv, "complete": not unconv,
        "method": {
            "min_occurrences": args.min_occurrences, "amount_tolerance": tol,
            "rule": "same normalised counterparty (else description) and currency; median gap inside a cadence "
                    "window with at least 75% of gaps inside it; amount steady within the tolerance apart from "
                    "a few price changes of at most 50%; a payment that differs from both neighbours while they "
                    "agree (a spike that goes back) is set aside as one_offs_left_out, and when the series still "
                    "fails so are payments more than 50% away from the median amount (never the latest payment, "
                    "never more than a quarter of them); 'stopped' = no charge for more than 1.5 intervals; "
                    "monthly_cost = last amount x charges per month",
        },
    }
    if args.include_income:
        income, unconv_i = detect_recurring(conn, as_of, args.min_occurrences, tol, income=True)
        income = _public_rows(income)
        for r in income:
            r["monthly_amount"], r["annual_amount"] = r.pop("monthly_cost"), r.pop("annual_cost")
            r["monthly_amount_base"] = r.pop("monthly_cost_base")
        out["recurring_income"] = income
        out["unconverted"] += unconv_i
        out["complete"] = not out["unconverted"]
    db.emit(out)


# ---------- runway ----------

def cmd_runway(conn, args) -> None:
    as_of = core.parse_date(args.as_of, "--as-of")
    if args.months < 1:
        db.fail("--months must be at least 1")
    liquid_kinds = {k.strip() for k in args.liquid_kinds.split(",") if k.strip()}
    base = db.base_currency(conn)

    counted, not_counted, unvalued = [], [], []
    liquid = card_debt = ZERO
    for ln in valuation.holdings(conn, as_of):
        is_cash = ln["asset_class"] == "cash"
        is_card = ln["asset_class"] == "credit_card"
        if not (is_cash or is_card):
            continue
        view = {"account": f"{ln['institution']} / {ln['account']}", "account_kind": ln["account_kind"],
                "account_ref": ln["account_ref"], "value": ln["value_base"], "data_date": ln["data_date"],
                "stale": ln["stale"], "source_id": ln["source_id"]}
        if is_card:
            if ln["value_base"] is not None:
                card_debt += -ln["value_base"]
            not_counted.append({**view, "reason": "credit card balance owed (shown as card_debt)"})
        elif ln["account_kind"] in liquid_kinds:
            if ln["value_base"] is None:
                unvalued.append({**view, "missing": ln["missing"]})
            else:
                liquid += ln["value_base"]
                counted.append(view)
        else:
            not_counted.append({**view, "reason": f"account kind '{ln['account_kind']}' is not in --liquid-kinds"})

    flows = core.monthly_flows(conn, as_of)
    sw = core.spending_window(conn, as_of, args.months, flows)
    window, per_month, avg = sw["months"], sw["per_month"], sw["average"]
    runway = (liquid / avg).quantize(Decimal("0.1")) if avg and avg > ZERO else None
    runway_net = ((liquid - card_debt) / avg).quantize(Decimal("0.1")) if avg and avg > ZERO else None

    notes = list(sw["notes"])
    if avg is not None and avg <= ZERO:
        notes.append("Average spending is zero or negative: runway is not defined.")
    if any(c["stale"] for c in counted):
        notes.append("At least one liquid balance is stale: see accounts_counted.")
    unc = sum(flows["months"][m]["uncategorised"]["spending"] for m in window if m in flows["months"])
    if unc:
        notes.append(f"Spending includes {q2(unc)} of uncategorised outflows.")

    target = conn.execute("SELECT target, min_value, max_value FROM targets WHERE dimension = 'cash_months' "
                          "ORDER BY bucket LIMIT 1").fetchone()
    target_out = None
    if target:
        lo = D(target["min_value"]) if target["min_value"] else None
        hi = D(target["max_value"]) if target["max_value"] else None
        status = None
        if runway is not None:
            status = "below_min" if lo is not None and runway < lo else \
                     "above_max" if hi is not None and runway > hi else "within_range"
        target_out = {"target_months": target["target"], "min_months": target["min_value"],
                      "max_months": target["max_value"], "status": status}

    db.emit({
        "as_of": as_of, "base_currency": base,
        "liquid_cash": q2(liquid), "liquid_kinds": sorted(liquid_kinds),
        "accounts_counted": counted, "cash_not_counted": not_counted,
        "card_debt": q2(card_debt),
        "spending_months": per_month,
        "average_monthly_spending": q2(avg) if avg is not None else None,
        "runway_months": runway,
        "runway_months_after_card_debt": runway_net,
        "target": target_out,
        "unvalued": unvalued, "unconverted": flows["unconverted"],
        "complete": not unvalued and not flows["unconverted"],
        "definitions": {"runway_months": "liquid_cash / average_monthly_spending, income assumed to stop entirely",
                        "spending": "same definition as cashflow.py summary (transfers and investing excluded)"},
        "notes": notes,
    })


# ---------- ladder ----------

QUICK_KINDS = {"brokerage", "crypto"}     # sellable on a market within days; pensions are locked


def _occurrences(last: str, cad, months: set[str]) -> list[str]:
    """Dates after `last` on the charge's own cadence that fall in one of `months` (YYYY-MM)."""
    d, out, k, last_month = date.fromisoformat(last), [], 1, max(months)
    while True:
        if cad[5] == 0:
            nxt = (d + timedelta(days=cad[4] * k)).isoformat()
        else:
            ym = core.add_months(last[:7], cad[5] * k)
            nxt = min(f"{ym}-{d.day:02d}", core.month_end(ym))
        if nxt[:7] > last_month:
            return out
        if nxt[:7] in months:
            out.append(nxt)
        k += 1


def cmd_ladder(conn, args) -> None:
    as_of = core.parse_date(args.as_of, "--as-of")
    if args.months < 1 or not 1 <= args.horizon <= 60:
        db.fail("--months must be at least 1 and --horizon between 1 and 60")
    liquid_kinds = {k.strip() for k in args.liquid_kinds.split(",") if k.strip()}
    base = db.base_currency(conn)

    tiers = {t: {"value": ZERO, "lines": []} for t in ("available_now", "within_days", "not_quickly")}
    debts, unvalued, loan_accounts = [], [], []
    card_debt = ZERO
    for ln in valuation.holdings(conn, as_of):
        view = {"label": ln["label"], "account": f"{ln['institution']} / {ln['account']}",
                "asset_class": ln["asset_class"], "value": ln["value_base"], "data_date": ln["data_date"],
                "stale": ln["stale"]}
        if ln["value_base"] is None:
            unvalued.append({**view, "missing": ln["missing"]})
            continue
        if ln["is_liability"]:
            debts.append(view)
            if ln["asset_class"] == "credit_card":
                card_debt += -ln["value_base"]
            elif ln["account_kind"] in ("loan", "mortgage"):
                loan_accounts.append(ln["account"])
            continue
        if "pension" in (ln["account_kind"], ln["asset_class"], ln["tax_wrapper"]):
            tier, why = "not_quickly", "pension: locked until retirement"
        elif ln["asset_class"] == "cash" and ln["account_kind"] in liquid_kinds:
            tier, why = "available_now", None
        elif ln["account_kind"] in QUICK_KINDS:
            tier, why = "within_days", None
        else:
            tier = "not_quickly"
            why = ("entered by hand: how fast it can be sold or reached is not recorded" if ln["type"] == "manual"
                   else f"account kind '{ln['account_kind']}' is not in --liquid-kinds" if ln["type"] == "cash"
                   else f"held in a '{ln['account_kind']}' account: how fast it can be sold is not recorded")
        tiers[tier]["value"] += ln["value_base"]
        tiers[tier]["lines"].append({**view, "reason": why} if why else view)
    for t in tiers.values():
        t["value"] = q2(t["value"])
        t["lines"].sort(key=lambda v: (-v["value"], v["label"]))

    months = [core.add_months(core.month_of(as_of), k) for k in range(1, args.horizon + 1)]
    month_set = set(months)
    per_month = {m: {"recurring": ZERO, "loan_payments": ZERO} for m in months}
    loans, unconverted = [], []
    this_month = core.month_of(as_of)
    for r in conn.execute("SELECT name, currency, monthly_payment, end_date, closed_at, acquired_date "
                          "FROM manual_assets WHERE is_liability = 1 AND monthly_payment IS NOT NULL "
                          "AND (closed_at IS NULL OR closed_at > ?) ORDER BY name", (as_of,)):
        pay = D(r["monthly_payment"])
        conv = valuation.convert(conn, pay, r["currency"], base, as_of)
        if conv is None:
            unconverted.append({"name": r["name"], "currency": r["currency"], "missing": f"fx rate {r['currency']}"})
            continue
        start = (r["acquired_date"] or "")[:7]
        end = min(d[:7] for d in (r["end_date"], r["closed_at"], "9999-12") if d)    # whichever comes first
        end = "" if end == "9999-12" else end
        paid = [m for m in months if m >= start and (not end or m <= end)]   # a loan is paid from its start to its end
        pay_base = q2(conv[0])
        for m in paid:
            per_month[m]["loan_payments"] += pay_base
        loans.append({"name": r["name"], "monthly_payment": q2(pay), "currency": r["currency"],
                      "monthly_payment_base": pay_base, "end_date": r["end_date"], "months_in_horizon": len(paid),
                      "_start": start, "_end": end})

    charges, unconv = detect_recurring(conn, as_of, 3, Decimal("0.01"), income=False)
    active = []
    for c in charges:
        if c["status"] == "active":
            conv = valuation.convert(conn, c["last_amount"], c["currency"], base, as_of)
            active.append((c, q2(conv[0]) if conv else None))
    active_names = {c["name"] for c, _ in active}
    unconverted += [u for u in unconv if u["name"] in active_names]    # a stopped charge is in no figure here

    # One charge pays one loan: the closest monthly charge within 1% in the base currency. A charge can also be the
    # payment of a loan that has ended (no later payment than its end): then it is not projected. A loan that has
    # not started is paid by nothing yet.
    paid_by: dict[int, dict] = {}
    for ln in loans:
        fits = [(abs(b - ln["monthly_payment_base"]), c["key"], i) for i, (c, b) in enumerate(active)
                if i not in paid_by and b is not None and c["cadence"] == "monthly"
                and ln["_start"] <= this_month and (ln["months_in_horizon"] > 0 or c["last_date"][:7] <= ln["_end"])
                and abs(b - ln["monthly_payment_base"]) <= ln["monthly_payment_base"] * Decimal("0.01")]
        if fits:
            paid_by[min(fits)[2]] = ln
    claimed = {id(ln) for ln in paid_by.values()}
    recurring, possible_duplicates = [], []
    for i, (c, amount) in enumerate(active):
        cad = next(x for x in CADENCES if x[0] == c["cadence"])
        dates = _occurrences(c["last_date"], cad, month_set)
        row = {"name": c["name"], "cadence": c["cadence"], "last_amount": c["last_amount"], "currency": c["currency"],
               "dates_in_horizon": dates}
        if i in paid_by:
            recurring.append({**row, "counted_as": f"loan payment of {paid_by[i]['name']}"})
            continue
        if amount is None:
            continue                                   # listed under unconverted
        for d in dates:
            per_month[d[:7]]["recurring"] += amount
        recurring.append({**row, "amount_base": amount})
        if c["cadence"] == "monthly":                  # near a loan's payment but not within 1%: maybe the same money
            possible_duplicates += [
                {"charge": c["name"], "amount_base": amount, "loan": ln["name"],
                 "monthly_payment_base": ln["monthly_payment_base"]} for ln in loans
                if id(ln) not in claimed and ln["months_in_horizon"] > 0
                and abs(amount - ln["monthly_payment_base"]) <= ln["monthly_payment_base"] * Decimal("0.10")]
    # One payment booked as two lines (interest and repayment): counted twice, so it is named.
    plain = [(c, a) for i, (c, a) in enumerate(active)
             if i not in paid_by and a is not None and c["cadence"] == "monthly"]
    for x, (c1, a1) in enumerate(plain):
        for c2, a2 in plain[x + 1:]:
            near = abs((date.fromisoformat(c1["last_date"]) - date.fromisoformat(c2["last_date"])).days) <= 3
            possible_duplicates += [
                {"charge": f"{c1['name']} + {c2['name']}", "amount_base": a1 + a2, "loan": ln["name"],
                 "monthly_payment_base": ln["monthly_payment_base"]} for ln in loans
                if near and id(ln) not in claimed and ln["months_in_horizon"] > 0
                and abs(a1 + a2 - ln["monthly_payment_base"]) <= ln["monthly_payment_base"] * Decimal("0.01")]
    for ln in loans:
        ln.pop("_start"), ln.pop("_end")
    no_payment = [r["name"] for r in conn.execute(
        "SELECT name FROM manual_assets WHERE is_liability = 1 AND monthly_payment IS NULL "
        "AND (closed_at IS NULL OR closed_at > ?) AND (acquired_date IS NULL OR acquired_date <= ?) ORDER BY name",
        (as_of, as_of))] + loan_accounts

    calendar, running = [], ZERO
    for m in months:
        total = per_month[m]["recurring"] + per_month[m]["loan_payments"]
        running += total
        calendar.append({"month": m, "recurring": q2(per_month[m]["recurring"]),
                         "loan_payments": q2(per_month[m]["loan_payments"]), "total": q2(total),
                         "cumulative": q2(running)})

    flows = core.monthly_flows(conn, as_of)
    sw = core.spending_window(conn, as_of, args.months, flows)
    avg = sw["average"]
    now_net = tiers["available_now"]["value"] - card_debt
    covered = lambda amount: (amount / avg).quantize(Decimal("0.1")) if avg and avg > ZERO else None  # noqa: E731
    notes = list(sw["notes"])
    if avg is not None and avg <= ZERO:
        notes.append("Average spending is zero or negative: months covered is not defined.")
    unc = sum(flows["months"][m]["uncategorised"]["spending"] for m in sw["months"] if m in flows["months"])
    if unc:
        notes.append(f"Average spending includes {q2(unc)} of uncategorised outflows.")
    # Only what would count in the average: spending in its months. Old trades in another currency change nothing.
    bank_tx, groups = {t["id"]: t for t in core.load_transactions(conn, as_of)}, core.transfer_groups(conn)
    missing_spending = [u for u in flows["unconverted"] if core.month_of(u["booked_date"]) in sw["months"]
                        and core.classify(bank_tx[u["transaction_id"]], groups) in ("spending", "uncategorised")]
    if missing_spending:
        notes.append("Some spending could not be converted to the base currency and is missing from the average: "
                     "see unconverted_spending.")
    if any(v["stale"] for v in debts) or any(v["stale"] for t in tiers.values() for v in t["lines"]):
        notes.append("At least one line is stale: see the tiers' lines and debts.")
    if tiers["within_days"]["value"]:
        notes.append("within_days is market value on the as-of date; a fall before selling lowers it "
                     "(tools/stress_test.py shows by how much in a scenario).")
    if no_payment:
        notes.append(f"No monthly payment is known for {len(no_payment)} debt(s), so their payments are not in known "
                     "outflows: see known_outflows.loans_without_payment (tools/manual_asset.py update "
                     "--monthly-payment records it for a manual loan).")
    if possible_duplicates:
        notes.append(f"{len(possible_duplicates)} monthly charge(s) are close to a loan's payment but more than 1% "
                     "away, so both are counted and the same money may be in known outflows twice: see "
                     "known_outflows.possible_duplicates.")
    notes.append("Known outflows cover only what the ledger can see: active recurring charges (found after at least "
                 "three occurrences, so a yearly bill needs three years of history) and manual loan payments. "
                 "Groceries, taxes due and one-off bills are not in it; dated items without an amount are in "
                 "tools/dates.py.")
    db.emit({
        "as_of": as_of, "base_currency": base,
        "tier_values": {k: t["value"] for k, t in tiers.items()},
        "tiers": tiers,
        "debts": debts, "card_debt": q2(card_debt),
        "available_now_after_card_debt": q2(now_net),
        "horizon": {"from": months[0], "to": months[-1], "months": args.horizon},
        "known_outflows": {"by_month": calendar, "total": q2(running),
                           "recurring": recurring, "loan_payments": loans,
                           "loans_without_payment": no_payment, "possible_duplicates": possible_duplicates},
        "available_now_after_known_outflows": q2(now_net - running),
        "average_monthly_spending": q2(avg) if avg is not None else None,
        "spending_months": sw["per_month"],
        "months_covered": {"available_now": covered(now_net),
                           "available_now_and_within_days": covered(now_net + tiers["within_days"]["value"])},
        "unvalued": unvalued, "unconverted": unconverted, "unconverted_spending": missing_spending,
        "complete": not unvalued and not unconverted and not missing_spending,
        "definitions": {
            "available_now_after_card_debt": "available_now minus what is owed on credit cards",
            "available_now_after_known_outflows": "available_now_after_card_debt minus known_outflows.total "
                                                  "(income not counted)",
            "months_covered": "amount / average_monthly_spending, income assumed to stop entirely (as runway)",
            "horizon": "whole calendar months after the month of --as-of; the rest of that month is not included"},
        "notes": notes,
    })


# ---------- compare ----------

def cmd_compare(conn, args) -> None:
    as_of = core.parse_date(args.as_of, "--as-of")
    if args.months < 1:
        db.fail("--months must be at least 1")
    flows = core.monthly_flows(conn, as_of, rollup=args.rollup)
    end = core.parse_month(args.end, "--end") if args.end else core.last_complete_month(as_of)
    cur_months = core.month_range(core.add_months(end, -(args.months - 1)), end)
    prev_end = core.add_months(end, -args.months)
    prev_months = core.month_range(core.add_months(prev_end, -(args.months - 1)), prev_end)

    def block(months):
        return core.combine([flows["months"].get(m) or core.blank(m) for m in months], "x")

    cur, prev = block(cur_months), block(prev_months)

    def delta(c: Decimal, p: Decimal) -> dict:
        return {"current": q2(c), "previous": q2(p), "change": q2(c - p),
                "change_pct": ((c - p) / abs(p)).quantize(PCT) if p != ZERO else None}

    def by_category(key: str) -> list[dict]:
        names = set(cur[key]) | set(prev[key])
        rows = [{"category": n, **delta(cur[key].get(n, ZERO), prev[key].get(n, ZERO))} for n in names]
        return sorted(rows, key=lambda r: (-abs(r["change"]), r["category"]))

    notes = []
    if any(as_of < core.month_end(m) for m in cur_months):
        notes.append("The current period is not complete on the as-of date.")
    if flows["first_month"] is None or prev_months[0] < flows["first_month"]:
        notes.append("The previous period starts before the first transaction in the ledger.")
    db.emit({
        "as_of": as_of, "base_currency": flows["base_currency"],
        "current_period": {"from": cur_months[0], "to": cur_months[-1]},
        "previous_period": {"from": prev_months[0], "to": prev_months[-1]},
        "income": delta(cur["income"], prev["income"]),
        "spending": delta(cur["spending"], prev["spending"]),
        "net": delta(cur["income"] - cur["spending"], prev["income"] - prev["spending"]),
        "savings_rate": {"current": core.savings_rate(cur["income"], cur["spending"]),
                         "previous": core.savings_rate(prev["income"], prev["spending"])},
        "spending_changes": by_category("spending_by_category"),
        "income_changes": by_category("income_by_category"),
        "to_investments": delta(cur["transfers"]["to_investments"], prev["transfers"]["to_investments"]),
        "unconverted": flows["unconverted"], "complete": not flows["unconverted"],
        "notes": notes,
    })


# ---------- check ----------

def cmd_check(conn, args) -> None:
    as_of = core.parse_date(args.as_of, "--as-of")
    accounts = conn.execute(
        "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
        + ("WHERE a.id = ? " if args.account else "") + "ORDER BY a.id",
        (args.account,) if args.account else ()).fetchall()
    if args.account and not accounts:
        db.fail(f"no account with id {args.account}")

    rows, mismatches, opening, not_checkable = [], [], [], []
    for acc in accounts:
        label = f"{acc['institution']} / {acc['name']}"
        sign = Decimal(-1) if acc["is_liability"] else Decimal(1)
        anchors: dict[str, tuple[str, Decimal]] = {}  # month -> last stored balance in that month
        for b in conn.execute("SELECT as_of, amount FROM balances WHERE account_id = ? AND as_of <= ? ORDER BY as_of",
                              (acc["id"], as_of)):
            anchors[core.month_of(b["as_of"])] = (b["as_of"], D(b["amount"]))
        points = [anchors[m] for m in sorted(anchors)]
        if not points:
            n = conn.execute("SELECT COUNT(*) AS n FROM transactions WHERE account_id = ? AND booked_date <= ?",
                             (acc["id"], as_of)).fetchone()["n"]
            not_checkable.append({"account": label, "account_id": acc["id"], "reason": "no stored balance",
                                  "transactions": n})
            continue

        def tx_sum(after: str | None, upto: str) -> tuple[Decimal, int]:
            q = "SELECT amount FROM transactions WHERE account_id = ? AND booked_date <= ?"
            params = [acc["id"], upto]
            if after is not None:
                q += " AND booked_date > ?"
                params.append(after)
            amounts = [D(r["amount"]) for r in conn.execute(q, params)]
            return sum(amounts, ZERO), len(amounts)

        first_date, first_amount = points[0]
        total, count = tx_sum(None, first_date)
        opening.append({"account": label, "account_id": acc["id"], "balance_date": first_date,
                        "balance": q2(first_amount), "transactions_sum": q2(total * sign), "transactions": count,
                        "unexplained": q2(first_amount - total * sign)})
        for (d0, b0), (d1, b1) in zip(points, points[1:]):
            total, count = tx_sum(d0, d1)
            expected = total * sign  # a liability balance is the amount owed: spending raises it
            row = {"account": label, "account_id": acc["id"], "month": core.month_of(d1),
                   "from_date": d0, "to_date": d1,
                   "months_spanned": len(core.month_range(core.month_of(d0), core.month_of(d1))) - 1,
                   "balance_start": q2(b0), "balance_end": q2(b1), "balance_change": q2(b1 - b0),
                   "transactions_sum": q2(expected), "transactions": count,
                   "difference": q2((b1 - b0) - expected), "ok": (b1 - b0) == expected}
            rows.append(row)
            if not row["ok"]:
                mismatches.append(row)

    out = {
        "as_of": as_of,
        "checked": len(rows), "ok_count": len(rows) - len(mismatches), "mismatch_count": len(mismatches),
        "all_ok": not mismatches,
        "mismatches": mismatches,
        "opening": opening,
        "not_checkable": not_checkable,
        "definitions": {
            "difference": "change in stored balance minus sum of transactions (account currency); a positive "
                          "difference means money arrived that no transaction explains (missing or duplicate rows)",
            "opening.unexplained": "first stored balance minus all transactions up to it: the balance the "
                                   "account already had before the imported history starts (0 when an "
                                   "opening_balance transaction covers it)",
            "interval": "transactions booked after from_date up to and including to_date; one interval per "
                        "month that has a stored balance (the last balance of the month is used)",
        },
    }
    if args.all:
        out["intervals"] = rows
    db.emit(out)


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("summary", help="income, spending, net and savings rate per month")
    core.add_common(s)
    s.add_argument("--months", type=int, default=12, help="months ending at --to (default 12)")
    s.add_argument("--from", dest="from_", metavar="YYYY-MM", help="first month")
    s.add_argument("--to", metavar="YYYY-MM", help="last month (default: month of --as-of)")
    s.add_argument("--rollup", action="store_true", help="report sub-categories under their top-level parent")

    s = sub.add_parser("recurring", help="recurring charges, price changes, stopped ones")
    core.add_common(s)
    s.add_argument("--min-occurrences", type=int, default=3)
    s.add_argument("--amount-tolerance", default="0.01",
                   help="largest relative change still counted as the same amount (default 0.01)")
    s.add_argument("--include-income", action="store_true", help="also report recurring income")

    s = sub.add_parser("runway", help="months of spending covered by liquid cash")
    core.add_common(s)
    s.add_argument("--months", type=int, default=6, help="complete months of spending to average (default 6)")
    s.add_argument("--liquid-kinds", default="checking,savings",
                   help="account kinds counted as liquid (default checking,savings; add 'manual' for manual cash)")

    s = sub.add_parser("ladder", help="what can become spendable money how fast, and known outflows ahead")
    core.add_common(s)
    s.add_argument("--horizon", type=int, default=12, help="months of known outflows to list (default 12)")
    s.add_argument("--months", type=int, default=6, help="complete months of spending to average (default 6)")
    s.add_argument("--liquid-kinds", default="checking,savings",
                   help="account kinds counted as available now (default checking,savings; add 'manual' for "
                        "manual cash)")

    s = sub.add_parser("compare", help="this period against the previous one")
    core.add_common(s)
    s.add_argument("--end", metavar="YYYY-MM", help="last month of the current period (default: last complete month)")
    s.add_argument("--months", type=int, default=1, help="length of each period in months (default 1)")
    s.add_argument("--rollup", action="store_true", help="report sub-categories under their top-level parent")

    s = sub.add_parser("check", help="transactions against stored balances")
    core.add_common(s)
    s.add_argument("--account", type=int, help="only this account id")
    s.add_argument("--all", action="store_true", help="also list the intervals that are fine")

    args = p.parse_args()
    conn = db.connect(args.db)
    {"summary": cmd_summary, "recurring": cmd_recurring, "runway": cmd_runway, "ladder": cmd_ladder,
     "compare": cmd_compare, "check": cmd_check}[args.cmd](conn, args)


if __name__ == "__main__":
    main()
