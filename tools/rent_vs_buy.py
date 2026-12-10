#!/usr/bin/env python3
"""Rent or buy: what each path leaves you with after N years, under assumptions you give. Pure arithmetic.

Usage: python tools/rent_vs_buy.py --price 400000 --down 40000 --rate 0.038 --months 360 --rent 1500
           --years 10 --home-growth 0.02 --rent-growth 0.03 --return 0.05
           [--type annuity|linear] [--buy-costs 12000] [--owner-costs 350] [--sell-costs 0.02]

Both households spend the same amount every month, so only what they own at the end differs.
  Buyer   pays --down plus --buy-costs at the start, then each month the mortgage payment plus --owner-costs
          (maintenance, insurance, local taxes, service charges; held constant).
  Renter  pays the rent, which rises once a year by --rent-growth, and invests what the buyer paid at the
          start. Every month the one with the lower outlay invests the difference.
End of year Y:
  buyer  = home value x (1 - --sell-costs) - mortgage still owed + buyer's investments
  renter = renter's investments
--home-growth, --rent-growth and --return are annual fractions and are YOUR assumptions: nobody knows them
in advance, the result can turn around with small changes in them, and the tool repeats them in its output.
Growth and return are applied monthly at (1 + annual)^(1/12) - 1. Not modelled: taxes (interest deduction,
box 3, transfer tax beyond what you put in --buy-costs), a changing mortgage rate, moving costs, and the
fact that a home is one asset in one place. Output: JSON, labelled a model result, not a forecast.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import debt  # noqa: E402
from tools.lib import db  # noqa: E402

ZERO, ONE = Decimal(0), Decimal(1)
cents = debt.cents


def monthly_rate(annual: Decimal) -> Decimal:
    return (ONE + annual) ** (ONE / 12) - ONE


def model(price, down, rate, months, kind, rent, years, home_g, rent_g, ret, buy_costs, owner_costs, sell_costs):
    loan = price - down
    schedule = debt.build_schedule(loan, rate, months, kind) if loan > ZERO else []
    g_home, g_inv = monthly_rate(home_g), monthly_rate(ret)
    home, buyer_pot, renter_pot = price, ZERO, down + buy_costs
    paid_buyer = paid_rent = ZERO
    rows = []
    for m in range(1, years * 12 + 1):
        row = schedule[m - 1] if m <= len(schedule) else None
        mortgage = row["payment"] if row else ZERO
        owed = row["balance"] if row else ZERO
        rent_now = rent * (ONE + rent_g) ** ((m - 1) // 12)
        buyer_out = mortgage + owner_costs
        home *= ONE + g_home
        buyer_pot *= ONE + g_inv
        renter_pot *= ONE + g_inv
        if buyer_out > rent_now:
            renter_pot += buyer_out - rent_now
        else:
            buyer_pot += rent_now - buyer_out
        paid_buyer += buyer_out
        paid_rent += rent_now
        if m % 12 == 0:
            buyer = home * (ONE - sell_costs) - owed + buyer_pot
            rows.append({"year": m // 12, "home_value": cents(home), "mortgage_owed": cents(owed),
                         "rent_per_month": cents(rent_now), "buyer_outlay_per_month": cents(buyer_out),
                         "buyer_investments": cents(buyer_pot), "buyer_net": cents(buyer),
                         "renter_net": cents(renter_pot), "buyer_minus_renter": cents(buyer - renter_pot)})
    return rows, {"mortgage_and_owner_costs_paid": cents(paid_buyer), "rent_paid": cents(paid_rent),
                  "loan": cents(loan), "first_mortgage_payment": schedule[0]["payment"] if schedule else cents(ZERO)}


def main() -> None:
    p = db.base_parser(__doc__)
    for name, req, help_ in (("--price", True, "purchase price"), ("--down", True, "own money put into the purchase"),
                             ("--rate", True, "mortgage rate, annual fraction"), ("--rent", True, "rent per month now"),
                             ("--home-growth", True, "assumed annual change in home value"),
                             ("--rent-growth", True, "assumed annual rent increase"),
                             ("--return", True, "assumed annual return on invested money"),
                             ("--buy-costs", False, "one-off purchase costs (default 0)"),
                             ("--owner-costs", False, "owner's costs per month (default 0)"),
                             ("--sell-costs", False, "selling costs as a fraction of the home value (default 0)")):
        p.add_argument(name, required=req, default=None if req else "0", help=help_,
                       dest=name.strip("-").replace("-", "_") if name != "--return" else "annual_return")
    p.add_argument("--months", type=int, required=True, help="mortgage term in months")
    p.add_argument("--years", type=int, required=True, help="how many years to compare")
    p.add_argument("--type", choices=("annuity", "linear"), default="annuity")
    args = p.parse_args()
    v = {k: debt.dec(getattr(args, k), "--" + k.replace("_", "-")) for k in (
        "price", "down", "rate", "rent", "home_growth", "rent_growth", "annual_return", "buy_costs", "owner_costs",
        "sell_costs")}
    if v["price"] <= ZERO or v["rent"] <= ZERO:
        db.fail("--price and --rent must be greater than 0")
    if not ZERO <= v["down"] <= v["price"]:
        db.fail("--down must be between 0 and the price")
    if min(v["buy_costs"], v["owner_costs"]) < ZERO or not ZERO <= v["sell_costs"] < ONE:
        db.fail("--buy-costs and --owner-costs must not be negative; --sell-costs is a fraction between 0 and 1")
    for k in ("home_growth", "rent_growth", "annual_return"):
        if not Decimal("-0.5") < v[k] < Decimal("0.5"):
            db.fail(f"--{k.replace('_', '-').replace('annual-', '')} must be an annual fraction (0.03 = 3%)")
    if not 1 <= args.years <= 60:
        db.fail("--years must be between 1 and 60")
    try:
        rows, totals = model(v["price"], v["down"], v["rate"], args.months, args.type, v["rent"], args.years,
                             v["home_growth"], v["rent_growth"], v["annual_return"], v["buy_costs"],
                             v["owner_costs"], v["sell_costs"])
    except debt.DebtError as e:
        db.fail(str(e))
    last = rows[-1]
    turn = next((r["year"] for r in rows if r["buyer_minus_renter"] > ZERO), None)
    db.emit({
        "label": "model result, not a forecast",
        "assumptions": [
            {"assumption": "purchase price", "value": cents(v["price"]), "source": "--price"},
            {"assumption": "own money in the purchase", "value": cents(v["down"]), "source": "--down"},
            {"assumption": "one-off purchase costs", "value": cents(v["buy_costs"]), "source": "--buy-costs"},
            {"assumption": "mortgage", "value": f"{totals['loan']} at {v['rate']} a year, {args.type}, {args.months} months",
             "source": "--rate, --months, --type; the rate is fixed for the whole comparison"},
            {"assumption": "owner's costs per month", "value": cents(v["owner_costs"]), "source": "--owner-costs; constant"},
            {"assumption": "rent per month now", "value": cents(v["rent"]), "source": "--rent"},
            {"assumption": "annual rent increase", "value": v["rent_growth"], "source": "--rent-growth: your assumption"},
            {"assumption": "annual change in home value", "value": v["home_growth"], "source": "--home-growth: your assumption"},
            {"assumption": "annual return on invested money", "value": v["annual_return"],
             "source": "--return: your assumption; constant, after costs"},
            {"assumption": "selling costs", "value": v["sell_costs"], "source": "--sell-costs, share of the home value"},
            {"assumption": "taxes", "value": "not modelled", "source": "no interest deduction, no box 3"},
        ],
        "years": args.years, **totals,
        "after_horizon": {"year": last["year"], "buyer_net": last["buyer_net"], "renter_net": last["renter_net"],
                          "buyer_minus_renter": last["buyer_minus_renter"]},
        "first_year_buyer_is_ahead": turn,
        "by_year": rows,
        "note": "No recommendation. Both paths cost the same per month by construction; the difference is what "
                "is owned at the end. Run it again with other growth and return assumptions: if the answer "
                "flips inside the range you find believable, the model does not decide it.",
    })


if __name__ == "__main__":
    main()
