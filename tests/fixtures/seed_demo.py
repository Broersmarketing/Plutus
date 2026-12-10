#!/usr/bin/env python3
"""Build a small, fully synthetic demo ledger with deterministic numbers.

Usage: python tests/fixtures/seed_demo.py --db .tmp/demo.db
Covers 2026-01-01 to 2026-09-30: a current account, savings, a credit card, a brokerage account with an
ETF (with look-through holdings), two stocks (one in USD), a crypto account, a house and its mortgage.
Nothing here is real data. Tests and agent evals use this ledger with as-of 2026-09-30.
"""
from __future__ import annotations

import argparse
import sys
from decimal import Decimal as Dec
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.lib import db  # noqa: E402

MONTH_ENDS = ["2025-12-31", "2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30", "2026-05-31",
              "2026-06-30", "2026-07-31", "2026-08-31", "2026-09-30"]
PRICES = {  # close on each month end
    "WLD":  ["100.00", "102.00", "101.00", "104.00", "106.00", "105.00", "108.00", "110.00", "109.00", "112.00"],
    "ACME": ["200.00", "210.00", "220.00", "215.00", "230.00", "250.00", "260.00", "255.00", "270.00", "280.00"],
    "NLCO": ["50.00", "51.00", "49.00", "48.00", "50.00", "52.00", "51.00", "53.00", "54.00", "55.00"],
    "BTC":  ["60000.00", "62000.00", "58000.00", "65000.00", "70000.00", "68000.00", "72000.00",
             "75000.00", "71000.00", "74000.00"],
}
USD = ["1.1000", "1.0900", "1.0800", "1.1000", "1.1200", "1.1100", "1.1300", "1.1200", "1.1400", "1.1200"]


def build(path: str) -> dict:
    p = Path(path)
    if p.exists():
        p.unlink()
    conn = db.connect(path, must_exist=False)
    db.init_schema(conn)
    now = "2026-10-01T00:00:00Z"
    src = db.start_source(conn, "seed", "seed_demo.py", "synthetic demo data")
    ex = conn.execute

    for name, kind in [("DemoBank", "bank"), ("DemoBroker", "broker"), ("DemoExchange", "exchange")]:
        ex("INSERT INTO institutions(name, kind, country, created_at) VALUES (?,?, 'NL', ?)", (name, kind, now))
    accts = [  # id, inst, name, kind, ref, liability, wrapper
        (1, 1, "Checking", "checking", "NL00DEMO0000000001", 0, None),
        (2, 1, "Savings", "savings", "NL00DEMO0000000002", 0, None),
        (3, 2, "Brokerage", "brokerage", "DEMO-BRK-1", 0, "taxable"),
        (4, 3, "Spot", "crypto", "DEMO-EXC-1", 0, "taxable"),
        (5, 1, "Credit Card", "credit_card", "DEMO-CC-1", 1, None),
    ]
    for a in accts:
        ex("INSERT INTO accounts(id, institution_id, name, kind, currency, ext_ref, is_liability, sync_method, "
           "tax_wrapper, created_at) VALUES (?,?,?,?, 'EUR', ?,?, 'file', ?, ?)", (*a, now))

    instr = [  # id, symbol, isin, name, class, ccy, country, sector
        (1, "WLD", "IE00DEMO0001", "Demo World ETF", "etf", "EUR", "IE", None),
        (2, "ACME", "US0000DEMO01", "Acme Corp", "equity", "USD", "US", "Technology"),
        (3, "NLCO", "NL0000DEMO01", "NL Company NV", "equity", "EUR", "NL", "Financials"),
        (4, "BTC", None, "Bitcoin", "crypto", "EUR", None, None),
    ]
    for i in instr:
        ex("INSERT INTO instruments(id, symbol, isin, name, asset_class, currency, country, sector) "
           "VALUES (?,?,?,?,?,?,?,?)", i)
    ids = {i[1]: i[0] for i in instr}
    for sym, series in PRICES.items():
        ccy = "USD" if sym == "ACME" else "EUR"
        for d, c in zip(MONTH_ENDS, series):
            ex("INSERT INTO prices(instrument_id, date, close, currency, source_id) VALUES (?,?,?,?,?)",
               (ids[sym], d, c, ccy, src))
    for d, r in zip(MONTH_ENDS, USD):
        ex("INSERT INTO fx_rates(date, quote, rate, source_id) VALUES (?, 'USD', ?, ?)", (d, r, src))

    look = [  # key, name, isin, weight, country, sector, class
        ("US0000DEMO01", "Acme Corp", "US0000DEMO01", "0.10", "US", "Technology", "equity"),
        ("NL0000DEMO01", "NL Company NV", "NL0000DEMO01", "0.02", "NL", "Financials", "equity"),
        ("REST OF US", "Rest of US", None, "0.58", "US", "Diversified", "equity"),
        ("REST OF EUROPE", "Rest of Europe", None, "0.20", "EU", "Diversified", "equity"),
        ("REST OF ASIA", "Rest of Asia", None, "0.10", "ASIA", "Diversified", "equity"),
    ]
    for k in look:
        ex("INSERT INTO fund_holdings(fund_instrument_id, as_of, constituent_key, constituent_name, "
           "constituent_isin, weight, country, sector, asset_class, source_id) VALUES (1, '2026-09-30', ?,?,?,?,?,?,?,?)",
           (*k, src))

    cats = ["Salary:income", "Housing:expense", "Groceries:expense", "Subscriptions:expense",
            "Dining:expense", "Transfer:transfer", "Investing:investment", "Investment income:income"]
    for c in cats:
        n, k = c.split(":")
        ex("INSERT INTO categories(name, kind) VALUES (?,?)", (n, k))

    cash = {1: Dec("0"), 2: Dec("0"), 3: Dec("0"), 4: Dec("0"), 5: Dec("0")}
    pos: dict[tuple[int, str], Dec] = {}
    cost: dict[tuple[int, str], Dec] = {}
    n = [0]

    def tx(acc, d, amount, kind="cash", desc="", cp=None, sym=None, qty=None, price=None, fee=None, fx=None):
        n[0] += 1
        amount = Dec(amount)
        cash[acc] += -amount if acc == 5 else amount  # card balance = amount owed
        ex("INSERT INTO transactions(account_id, booked_date, amount, currency, kind, description, counterparty, "
           "instrument_id, quantity, price, fee, fx_rate, source_id, dedupe_key, ext_id) "
           "VALUES (?,?,?, 'EUR', ?,?,?,?,?,?,?,?,?,?,?)",
           (acc, d, str(amount), kind, desc, cp, ids.get(sym), qty, price, fee, fx, src,
            db.dedupe_key("seed", n[0]), f"SEED{n[0]:05d}"))
        if sym and qty:
            key = (acc, sym)
            q = Dec(qty)
            if kind == "buy":
                pos[key] = pos.get(key, Dec(0)) + q
                cost[key] = cost.get(key, Dec(0)) + -amount
            elif kind == "sell":
                avg = cost[key] / pos[key]
                pos[key] += q  # q is negative
                cost[key] += avg * q

    def snapshot(d):
        for acc in cash:
            ex("INSERT INTO balances(account_id, as_of, amount, source_id) VALUES (?,?,?,?)",
               (acc, d, str(cash[acc].quantize(Dec("0.01"))), src))
        for (acc, sym), q in pos.items():
            ex("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
               "VALUES (?,?,?,?,?,?)", (acc, ids[sym], d, str(q), str(cost[(acc, sym)].quantize(Dec("0.01"))), src))

    # opening state on 2025-12-31
    tx(1, "2025-12-31", "5000.00", "opening_balance", "Opening balance")
    tx(2, "2025-12-31", "20000.00", "opening_balance", "Opening balance")
    tx(3, "2025-12-31", "15000.00", "opening_balance", "Opening balance")
    tx(3, "2025-12-31", "-10000.00", "buy", "Buy 100 WLD", sym="WLD", qty="100", price="100.00")
    tx(3, "2025-12-31", "-5000.00", "buy", "Buy 100 NLCO", sym="NLCO", qty="100", price="50.00")
    tx(4, "2025-12-31", "6000.00", "opening_balance", "Opening balance")
    tx(4, "2025-12-31", "-6000.00", "buy", "Buy 0.1 BTC", sym="BTC", qty="0.1", price="60000.00")
    snapshot("2025-12-31")

    groceries = ["182.40", "175.10", "190.25", "168.90", "201.35", "177.80", "185.60", "193.15", "171.45"]
    dining = ["64.00", "0", "88.50", "42.00", "120.75", "0", "95.20", "150.00", "61.30"]
    for m in range(1, 10):
        mm = f"2026-{m:02d}"
        end = MONTH_ENDS[m]
        tx(1, f"{mm}-01", "-1100.00", desc="Rent", cp="Demo Landlord BV")
        tx(1, f"{mm}-03", "-13.99", desc="STREAMCO subscription", cp="StreamCo")
        tx(1, f"{mm}-05", "-29.00", desc="GYMFIT membership", cp="GymFit")
        tx(1, f"{mm}-10", "-" + groceries[m - 1], desc="SUPERMARKT DEMO", cp="Supermarkt Demo")
        if dining[m - 1] != "0":
            tx(5, f"{mm}-12", "-" + dining[m - 1], desc="Restaurant De Proef", cp="Restaurant De Proef")
        tx(1, f"{mm}-25", "3200.00", desc="Salaris", cp="Werkgever Demo BV")
        tx(1, f"{mm}-26", "-300.00", "transfer", "Naar spaarrekening", cp="Savings")
        tx(2, f"{mm}-26", "300.00", "transfer", "Van betaalrekening", cp="Checking")
        tx(1, f"{mm}-27", "-500.00", "transfer", "Storting DemoBroker", cp="DemoBroker")
        tx(3, f"{mm}-27", "500.00", "deposit", "Deposit from bank")
        if m >= 2 and dining[m - 2] != "0":  # pay last month's card bill
            tx(1, f"{mm}-15", "-" + dining[m - 2], "transfer", "Credit card payment", cp="Credit Card")
            tx(5, f"{mm}-15", dining[m - 2], "transfer", "Payment received")
        price = PRICES["WLD"][m]
        tx(3, end, str(-(Dec(4) * Dec(price) + Dec("1.00"))), "buy", "Buy 4 WLD", sym="WLD", qty="4",
           price=price, fee="1.00")
        if m == 1:   # 10 ACME at 210 USD, fx 1.09 USD/EUR -> 1926.61 EUR + 2.00 fee
            tx(3, end, "-1928.61", "buy", "Buy 10 ACME", sym="ACME", qty="10", price="210.00", fee="2.00", fx="1.0900")
        if m == 6:
            tx(3, "2026-06-15", "45.00", "dividend", "Dividend NLCO", sym="NLCO")
            tx(3, "2026-06-15", "-6.75", "tax", "Dividend withholding tax NLCO", sym="NLCO")
        if m == 8:   # sell 40 NLCO at 54
            tx(3, end, "2158.00", "sell", "Sell 40 NLCO", sym="NLCO", qty="-40", price="54.00", fee="2.00")
        snapshot(end)

    ex("INSERT INTO manual_assets(id, name, kind, currency, is_liability, acquired_date, acquired_cost, created_at) "
       "VALUES (1, 'Home', 'property', 'EUR', 0, '2021-06-01', '350000.00', ?)", (now,))
    ex("INSERT INTO manual_assets(id, name, kind, currency, is_liability, interest_rate, monthly_payment, "
       "end_date, linked_asset_id, created_at) VALUES (2, 'Home mortgage', 'mortgage', 'EUR', 1, '0.0250', "
       "'1050.00', '2051-06-01', 1, ?)", (now,))
    for d, v in [("2025-12-31", "410000.00"), ("2026-06-30", "420000.00")]:
        ex("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_note, source_id) "
           "VALUES (1, ?, ?, 'user_estimate', 'demo', ?)", (d, v, src))
    for d, v in [("2025-12-31", "262000.00"), ("2026-06-30", "259000.00"), ("2026-09-30", "257500.00")]:
        ex("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_note, source_id) "
           "VALUES (2, ?, ?, 'statement', 'demo', ?)", (d, v, src))

    ex("INSERT INTO goals(name, target_amount, currency, target_date, created_at) "
       "VALUES ('Financial independence', '1000000.00', 'EUR', '2045-01-01', ?)", (now,))
    for dim, bucket, tgt, lo, hi in [("asset_class", "etf", "0.60", "0.50", "0.70"),
                                     ("position", "*", None, None, "0.10"),
                                     ("cash_months", "*", "6", "3", None)]:
        ex("INSERT INTO targets(dimension, bucket, target, min_value, max_value) VALUES (?,?,?,?,?)",
           (dim, bucket, tgt, lo, hi))
    db.finish_source(conn, src, n[0])
    conn.commit()
    return {"db": str(p), "transactions": n[0], "as_of": "2026-09-30",
            "cash": {k: str(v) for k, v in cash.items()},
            "positions": {f"{a}:{s}": str(q) for (a, s), q in pos.items()}}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True)
    print(build(ap.parse_args().db))
