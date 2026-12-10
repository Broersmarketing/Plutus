#!/usr/bin/env python3
"""Debt calculators with explicit inputs: amortisation schedule, payoff with extra payments, and a
"prepay or invest" comparison. Pure arithmetic: no ledger is needed unless --from-asset is given.

Usage:
  python tools/debt.py schedule --principal 250000 --rate 0.0385 --months 360 [--type annuity|linear]
                                [--extra 0] [--lump-sum 0] [--payment AMOUNT] [--start YYYY-MM] [--full]
  python tools/debt.py payoff   --principal ... --rate ... --months ... --extra 200 [--lump-sum 0] [--type ...]
  python tools/debt.py prepay-vs-invest --principal ... --rate ... --months ... --extra 200 --return 0.05
                                [--lump-sum 0] [--type ...]
  python tools/debt.py refinance --principal ... --rate ... --months ... --new-rate 0.031 --costs 2500
                                [--new-months N] [--type ...]
  Any of them: --from-asset "Home mortgage" [--as-of YYYY-MM-DD] [--db PATH] [--use-stored-payment]
               reads principal (latest valuation), rate and end date of a mortgage/loan from manual_assets;
               explicit arguments override what is read.

--rate and --return are annual fractions (0.0385 = 3.85%). The monthly loan rate is rate / 12, as Dutch
lenders calculate it. --type annuity: equal monthly payments; --type linear: equal monthly repayment, so the
payment falls over time. --extra is an additional repayment every month, --lump-sum a one-off repayment
with the first payment; with either, the regular payment stays as it was and the loan ends sooner.
--payment (annuity only) fixes the monthly payment instead of deriving it from --months.
--start is the month of the first payment (default: the month after --as-of).
prepay-vs-invest compares two ways to use the same money over the original term, with identical monthly
outlay: (A) repay early, then invest everything that is freed up; (B) pay as scheduled and invest the extra.
The assumed return is an input, not a forecast; the output lists every assumption and gives no recommendation.
refinance compares keeping the loan with replacing it by one at --new-rate (same balance, same type, same
remaining term unless --new-months). --costs is everything the switch costs once (penalty, adviser, notary,
valuation), paid at the start and not borrowed. It gives interest on both paths, the saving after costs and
the month in which the interest saved so far first covers the costs. Both rates are taken as fixed for the
whole term; the lender's penalty and the new rate are inputs to ask the lender for, not things this tool knows.
Taxes (mortgage interest deduction, box 3) and early-repayment penalties are not modelled.
Output: JSON. Money rounded to cents (half up), as on a lender's statement.
"""
from __future__ import annotations

import argparse
import sys
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db  # noqa: E402

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
MAX_MONTHS = 1200


class DebtError(ValueError):
    pass


def cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def annuity_payment(principal: Decimal, annual_rate: Decimal, months: int) -> Decimal:
    """Level monthly payment: P * r / (1 - (1 + r)^-n) with r = annual_rate / 12."""
    r = annual_rate / 12
    if r == ZERO:
        return cents(principal / months)
    return cents(principal * r / (ONE - (ONE + r) ** -months))


def build_schedule(principal: Decimal, annual_rate: Decimal, months: int | None, kind: str = "annuity",
                   extra: Decimal = ZERO, lump_sum: Decimal = ZERO, payment: Decimal | None = None) -> list[dict]:
    """Month-by-month rows until the balance is zero.

    Interest each month = balance * rate / 12, rounded to cents. Annuity: repayment = payment - interest.
    Linear: repayment = principal / months. The last contractual month clears whatever cents remain.
    """
    if principal <= ZERO:
        raise DebtError("principal must be positive")
    if annual_rate < ZERO or annual_rate >= ONE:
        raise DebtError("rate must be an annual fraction between 0 and 1 (0.0385 for 3.85%)")
    if extra < ZERO or lump_sum < ZERO:
        raise DebtError("extra and lump-sum must not be negative")
    if kind not in ("annuity", "linear"):
        raise DebtError("type must be annuity or linear")
    if payment is not None and kind != "annuity":
        raise DebtError("--payment only applies to an annuity loan")
    if payment is None and (months is None or months < 1):
        raise DebtError("months must be at least 1")
    if months is not None and months > MAX_MONTHS:
        raise DebtError(f"months must be at most {MAX_MONTHS}")

    r = annual_rate / 12
    fixed_term = payment is None
    if kind == "annuity":
        level = payment if payment is not None else annuity_payment(principal, annual_rate, months)
    else:
        repay = cents(principal / months)

    rows, balance, i = [], principal, 0
    while balance > ZERO:
        i += 1
        if i > MAX_MONTHS:
            raise DebtError(f"loan is not repaid within {MAX_MONTHS} months with these inputs")
        interest = cents(balance * r)
        if kind == "annuity":
            part = level - interest
            if part <= ZERO:
                raise DebtError(f"payment {level} does not cover the monthly interest {interest}: "
                                "the loan would never be repaid")
        else:
            part = repay
        if part > balance or (fixed_term and i == months):
            part = balance  # final month: clear the remaining cents
        more = min(extra + (lump_sum if i == 1 else ZERO), balance - part)
        balance -= part + more
        rows.append({"n": i, "interest": interest, "principal": part, "extra": more,
                     "payment": interest + part + more, "balance": balance})
    return rows


def summarise(rows: list[dict], start: str) -> dict:
    return {
        "months": len(rows),
        "first_payment_month": start,
        "payoff_month": core.add_months(start, len(rows) - 1),
        "first_payment": rows[0]["payment"],
        "last_payment": rows[-1]["payment"],
        "total_interest": sum((r["interest"] for r in rows), ZERO),
        "total_repaid": sum((r["principal"] + r["extra"] for r in rows), ZERO),
        "total_paid": sum((r["payment"] for r in rows), ZERO),
    }


def yearly(rows: list[dict], start: str) -> list[dict]:
    out: dict[str, dict] = {}
    for r in rows:
        year = core.add_months(start, r["n"] - 1)[:4]
        y = out.setdefault(year, {"year": year, "payments": 0, "interest": ZERO, "principal": ZERO,
                                  "extra": ZERO, "paid": ZERO, "end_balance": ZERO})
        y["payments"] += 1
        for k in ("interest", "principal", "extra"):
            y[k] += r[k]
        y["paid"] += r["payment"]
        y["end_balance"] = r["balance"]
    return list(out.values())


def monthly_return(annual: Decimal) -> Decimal:
    """Monthly rate that compounds to the annual return: (1 + R)^(1/12) - 1."""
    return (ONE + annual) ** (ONE / 12) - ONE


def prepay_vs_invest(base: list[dict], prepaid: list[dict], extra: Decimal, lump: Decimal,
                     annual_return: Decimal) -> dict:
    """Both scenarios pay out the same amount every month of the original term.

    A (prepay): pays its own, shorter schedule; whatever is left of the monthly outlay is invested.
    B (invest): pays the original schedule; the extra (and lump sum) is invested from month 1.
    Contributions are made at the end of the month and grow from the next month on.
    """
    i = monthly_return(annual_return)
    inv_a = inv_b = contrib_a = contrib_b = ZERO
    at_payoff = None
    for t, row in enumerate(base, start=1):
        inv_a *= ONE + i
        inv_b *= ONE + i
        freed = extra + (lump if t == 1 else ZERO)
        outlay = row["payment"] + freed
        paid_a = prepaid[t - 1]["payment"] if t <= len(prepaid) else ZERO
        inv_a += outlay - paid_a
        contrib_a += outlay - paid_a
        inv_b += freed
        contrib_b += freed
        if t == len(prepaid):
            at_payoff = {"month_number": t, "prepay_invested": cents(inv_a), "invest_portfolio": cents(inv_b),
                         "invest_remaining_debt": row["balance"],
                         "invest_portfolio_minus_debt": cents(inv_b - row["balance"])}
    return {"prepay_end_value": inv_a, "invest_end_value": inv_b, "prepay_contributions": contrib_a,
            "invest_contributions": contrib_b, "at_prepay_payoff": at_payoff}


def breakeven_return(base, prepaid, extra, lump) -> Decimal | None:
    """Annual return at which both scenarios end equal (bisection; the gap grows with the return)."""
    def gap(r: Decimal) -> Decimal:
        res = prepay_vs_invest(base, prepaid, extra, lump, r)
        return res["invest_end_value"] - res["prepay_end_value"]

    lo, hi = Decimal("-0.5"), Decimal("1")
    if gap(lo) > ZERO or gap(hi) < ZERO:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if gap(mid) < ZERO:
            lo = mid
        else:
            hi = mid
    return ((lo + hi) / 2).quantize(Decimal("0.000001"))


# ---------- CLI ----------

def dec(text, name: str) -> Decimal | None:
    if text is None:
        return None
    try:
        value = Decimal(str(text))
    except InvalidOperation:
        db.fail(f"{name} must be a number, got {text!r}")
    if not value.is_finite():
        db.fail(f"{name} must be a finite number")
    return value


def months_between(as_of: str, end_date: str) -> int:
    """Whole months from the as-of month to the month of the end date."""
    return (int(end_date[:4]) - int(as_of[:4])) * 12 + int(end_date[5:7]) - int(as_of[5:7])


def resolve_loan(args) -> dict:
    """Combine --from-asset (if any) with explicit arguments; explicit wins."""
    as_of = core.parse_date(args.as_of, "--as-of")
    loan = {"principal": dec(args.principal, "--principal"), "rate": dec(args.rate, "--rate"),
            "months": args.months, "payment": dec(args.payment, "--payment"), "source": "arguments",
            "principal_date": None, "asset": None}
    if args.from_asset:
        conn = db.connect(args.db)
        a = conn.execute("SELECT * FROM manual_assets WHERE name = ? COLLATE NOCASE", (args.from_asset,)).fetchone()
        if a is None:
            names = [r["name"] for r in conn.execute("SELECT name FROM manual_assets WHERE is_liability = 1")]
            db.fail(f"no manual asset named {args.from_asset!r}", liabilities=names)
        if not a["is_liability"]:
            db.fail(f"{a['name']!r} is not a liability (kind {a['kind']})")
        val = conn.execute("SELECT * FROM valuations WHERE manual_asset_id = ? AND as_of <= ? "
                           "ORDER BY as_of DESC LIMIT 1", (a["id"], as_of)).fetchone()
        stored = {"name": a["name"], "kind": a["kind"], "currency": a["currency"],
                  "balance": Decimal(val["value"]) if val else None, "balance_date": val["as_of"] if val else None,
                  "balance_source_id": val["source_id"] if val else None,
                  "interest_rate": a["interest_rate"], "monthly_payment": a["monthly_payment"],
                  "end_date": a["end_date"]}
        loan["asset"], loan["source"] = stored, f"manual_assets: {a['name']}"
        if loan["principal"] is None:
            if val is None:
                db.fail(f"{a['name']!r} has no valuation on or before {as_of}; pass --principal")
            loan["principal"], loan["principal_date"] = Decimal(val["value"]), val["as_of"]
        if loan["rate"] is None:
            if a["interest_rate"] is None:
                db.fail(f"{a['name']!r} has no interest_rate stored; pass --rate")
            loan["rate"] = Decimal(a["interest_rate"])
        if loan["payment"] is None and args.use_stored_payment:
            if a["monthly_payment"] is None:
                db.fail(f"{a['name']!r} has no monthly_payment stored")
            loan["payment"] = Decimal(a["monthly_payment"])
        if loan["months"] is None and loan["payment"] is None:
            if a["end_date"] is None:
                db.fail(f"{a['name']!r} has no end_date stored; pass --months")
            loan["months"] = months_between(as_of, a["end_date"])
            if loan["months"] < 1:
                db.fail(f"{a['name']!r} ended on {a['end_date']}, before the as-of date; pass --months")
    if loan["principal"] is None or loan["rate"] is None:
        db.fail("give --principal and --rate, or --from-asset NAME")
    if loan["months"] is None and loan["payment"] is None:
        db.fail("give --months (remaining term) or, for an annuity, --payment")
    if loan["payment"] is not None:
        loan["months"] = None  # a fixed payment decides the term
    loan["as_of"] = as_of
    loan["start"] = core.parse_month(args.start, "--start") if args.start else core.add_months(as_of[:7], 1)
    return loan


def assumptions(args, loan: dict, extra: Decimal, lump: Decimal) -> list[dict]:
    rows = [
        {"assumption": "loan balance", "value": cents(loan["principal"]),
         "source": loan["source"] + (f" (valuation of {loan['principal_date']})" if loan["principal_date"] else "")},
        {"assumption": "annual interest rate", "value": loan["rate"],
         "source": "fixed for the whole term; monthly rate = annual / 12"},
        {"assumption": "repayment type", "value": args.type,
         "source": "argument --type (the ledger does not store the mortgage type)"},
        {"assumption": "remaining term in months", "value": loan["months"],
         "source": "argument or end date" if loan["months"] else "follows from the fixed payment"},
        {"assumption": "first payment month", "value": loan["start"], "source": "--start, or the month after --as-of"},
        {"assumption": "extra repayment per month", "value": cents(extra), "source": "argument --extra"},
        {"assumption": "one-off repayment with the first payment", "value": cents(lump), "source": "argument --lump-sum"},
        {"assumption": "regular payment after extra repayments", "value": "unchanged",
         "source": "the term shortens; the payment is not recalculated"},
        {"assumption": "taxes, penalties, fees", "value": "not modelled",
         "source": "no interest deduction, no box 3, no early-repayment penalty"},
    ]
    if loan["payment"] is not None:
        rows.append({"assumption": "fixed monthly payment", "value": cents(loan["payment"]),
                     "source": "--payment or stored monthly_payment; decides the term"})
    return rows


def money(d: dict) -> dict:
    return {k: (cents(v) if isinstance(v, Decimal) else v) for k, v in d.items()}


def run(args) -> dict:
    loan = resolve_loan(args)
    extra = dec(args.extra, "--extra") or ZERO
    lump = dec(args.lump_sum, "--lump-sum") or ZERO

    def sched(e: Decimal, l: Decimal) -> list[dict]:
        return build_schedule(loan["principal"], loan["rate"], loan["months"], args.type, e, l, loan["payment"])

    base = sched(ZERO, ZERO)
    out = {"as_of": loan["as_of"], "assumptions": assumptions(args, loan, extra, lump)}
    if loan["asset"]:
        out["stored_loan"] = loan["asset"]
        if loan["payment"] is None and loan["asset"]["monthly_payment"]:
            calc, stored = base[0]["payment"], Decimal(loan["asset"]["monthly_payment"])
            if calc != stored:
                out["payment_check"] = {
                    "calculated_first_payment": calc, "stored_monthly_payment": cents(stored),
                    "note": "The stored payment differs from the calculated one: check the type, rate and end "
                            "date, or use --use-stored-payment to let the stored payment decide the term."}

    if args.cmd == "schedule":
        rows = sched(extra, lump)
        out["summary"] = money(summarise(rows, loan["start"]))
        out["yearly"] = [money(y) for y in yearly(rows, loan["start"])]
        if args.full:
            out["schedule"] = [{"month": core.add_months(loan["start"], r["n"] - 1), **money(r)} for r in rows]
        return out

    if args.cmd == "refinance":
        new_rate, costs = dec(args.new_rate, "--new-rate"), dec(args.costs, "--costs") or ZERO
        if costs < ZERO:
            db.fail("--costs must not be negative")
        if loan["months"] is None:
            db.fail("refinance needs a remaining term: give --months (a fixed --payment is not supported here)")
        if args.new_months is not None and args.new_months < 1:
            db.fail("--new-months must be at least 1")
        new_months = args.new_months if args.new_months is not None else loan["months"]
        new = build_schedule(loan["principal"], new_rate, new_months, args.type)
        s_old, s_new = summarise(base, loan["start"]), summarise(new, loan["start"])
        saved, breakeven = ZERO, None
        for n in range(1, max(len(base), len(new)) + 1):
            saved += (base[n - 1]["interest"] if n <= len(base) else ZERO) - \
                     (new[n - 1]["interest"] if n <= len(new) else ZERO)
            if saved < costs:
                breakeven = None          # fell (back) below the costs: not covered from here on
            elif breakeven is None:
                breakeven = n
        out["assumptions"] = [a for a in out["assumptions"] if a["assumption"] not in (
            "extra repayment per month", "one-off repayment with the first payment",
            "regular payment after extra repayments")]
        out["assumptions"] += [
            {"assumption": "new annual interest rate", "value": new_rate,
             "source": "argument --new-rate: a quote to ask the lender for; fixed for the whole new term"},
            {"assumption": "new term in months", "value": new_months,
             "source": "argument --new-months" if args.new_months else "the same as the remaining term"},
            {"assumption": "one-off cost of switching", "value": cents(costs),
             "source": "argument --costs: paid at the start, not added to the loan"}]
        interest_saved = s_old["total_interest"] - s_new["total_interest"]
        out["keep"] = money(s_old)
        out["refinance"] = money(s_new)
        out["difference"] = {
            "first_payment_lower_by": cents(s_old["first_payment"] - s_new["first_payment"]),
            "interest_saved": cents(interest_saved), "costs": cents(costs),
            "saving_after_costs": cents(interest_saved - costs),
            "breakeven_month_number": breakeven,
            "breakeven_month": core.add_months(loan["start"], breakeven - 1) if breakeven else None}
        out["note"] = ("No recommendation. breakeven_month is the month from which the interest saved so far "
                       "covers the costs and keeps covering them; null means it does not by the end of both "
                       "loans. A longer new term lowers "
                       "the payment and can raise the total interest: compare interest_saved, not the payment.")
        return out

    if extra == ZERO and lump == ZERO:
        db.fail("give --extra and/or --lump-sum: there is nothing to compare otherwise")
    fast = sched(extra, lump)
    s_base, s_fast = summarise(base, loan["start"]), summarise(fast, loan["start"])
    out["without_extra"] = money(s_base)
    out["with_extra"] = money(s_fast)
    out["difference"] = {"months_sooner": s_base["months"] - s_fast["months"],
                         "interest_saved": cents(s_base["total_interest"] - s_fast["total_interest"])}
    if args.cmd == "payoff":
        return out

    annual_return = dec(args.annual_return, "--return")
    if annual_return <= Decimal("-1") or annual_return > ONE:
        db.fail("--return must be an annual fraction between -1 and 1 (0.05 for 5%)")
    res = prepay_vs_invest(base, fast, extra, lump, annual_return)
    out["assumptions"] += [
        {"assumption": "assumed annual investment return", "value": annual_return,
         "source": "argument --return: an assumption, not a forecast; constant every year, after costs"},
        {"assumption": "horizon", "value": f"{len(base)} months, to {s_base['payoff_month']}",
         "source": "the original term: both scenarios are debt-free at the end"},
        {"assumption": "monthly outlay", "value": "identical in both scenarios",
         "source": "scheduled payment + extra; money not needed for the loan is invested at month end"},
    ]
    out["horizon_months"] = len(base)
    out["prepay"] = {"debt_free_month": s_fast["payoff_month"], "interest_paid": cents(s_fast["total_interest"]),
                     "invested_after_payoff": cents(res["prepay_contributions"]),
                     "end_value": cents(res["prepay_end_value"])}
    out["invest"] = {"debt_free_month": s_base["payoff_month"], "interest_paid": cents(s_base["total_interest"]),
                     "invested": cents(res["invest_contributions"]),
                     "end_value": cents(res["invest_end_value"])}
    out["end_value_invest_minus_prepay"] = cents(res["invest_end_value"] - res["prepay_end_value"])
    out["at_prepay_payoff"] = res["at_prepay_payoff"]
    out["breakeven_annual_return"] = breakeven_return(base, fast, extra, lump)
    out["note"] = ("No recommendation. The repayment saving is certain; the investment result depends on a return "
                   "nobody knows in advance and can be negative. breakeven_annual_return is the return at which "
                   "both end equal under these assumptions.")
    return out


def add_loan_args(s: argparse.ArgumentParser) -> None:
    core.add_common(s)
    s.add_argument("--principal", help="outstanding balance")
    s.add_argument("--rate", help="annual interest rate as a fraction (0.0385)")
    s.add_argument("--months", type=int, help="remaining term in months")
    s.add_argument("--type", choices=("annuity", "linear"), default="annuity")
    s.add_argument("--payment", help="fixed monthly payment (annuity only); decides the term")
    s.add_argument("--extra", default="0", help="extra repayment every month")
    s.add_argument("--lump-sum", default="0", help="one-off extra repayment with the first payment")
    s.add_argument("--start", metavar="YYYY-MM", help="month of the first payment")
    s.add_argument("--from-asset", metavar="NAME", help="read the loan from manual_assets")
    s.add_argument("--use-stored-payment", action="store_true",
                   help="with --from-asset: use the stored monthly_payment instead of the end date")


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("schedule", help="amortisation schedule")
    add_loan_args(s)
    s.add_argument("--full", action="store_true", help="include every monthly row (default: yearly totals)")
    s = sub.add_parser("payoff", help="payoff date and interest with extra repayments")
    add_loan_args(s)
    s = sub.add_parser("prepay-vs-invest", help="compare repaying early with investing the same money")
    add_loan_args(s)
    s.add_argument("--return", dest="annual_return", required=True,
                   help="assumed annual investment return as a fraction (0.05)")
    s = sub.add_parser("refinance", help="compare keeping the loan with a new rate, after switching costs")
    add_loan_args(s)
    s.add_argument("--new-rate", required=True, help="annual rate of the new loan as a fraction (0.031)")
    s.add_argument("--costs", default="0", help="one-off cost of switching (penalty, fees)")
    s.add_argument("--new-months", type=int, help="term of the new loan (default: the remaining term)")
    args = p.parse_args()
    try:
        out = run(args)
    except DebtError as e:
        db.fail(str(e))
    db.emit(out)


if __name__ == "__main__":
    main()
