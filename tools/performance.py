#!/usr/bin/env python3
"""Investment performance between two dates, for all investment accounts or for chosen accounts.

Usage: python tools/performance.py [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--account ID_OR_NAME ...]
                                   [--benchmark SYMBOL] [--risk-free RATE] [--db PATH]

Without --account the scope is every non-liability account that is a brokerage, pension or crypto account
or has ever held a position. --from defaults to the first balance or position snapshot in scope, --to to
today. Values are end-of-day; a flow booked on the start date is part of the start value, so flows are
counted after --from up to and including --to.
Output: start value, end value, net external flows (deposits, withdrawals, opening balances, transfers
from outside the scope; transfers between two accounts in scope are not external), gain, money-weighted
return (XIRR, with the cash-flow list), time-weighted return chained over the valuation dates that exist
in the ledger (dates listed; flows assumed at sub-period boundaries), maximum drawdown and volatility of
that series (estimates from N observations), income received, fees and taxes paid, and unrealised gain
per position ("unknown" where the cost basis is not recorded). --benchmark compares with the price return
of one instrument over the same dates. --risk-free is the annual rate you want returns compared with
(an input, for example what a savings account pays: 0.02); with it, and a period of a year or more, the
output adds return_per_unit_of_risk = (annualised time-weighted return - risk-free rate) / annualised
volatility, the Sharpe ratio. Returns are fractions of 1 (0.05 = 5%).
"""
from __future__ import annotations

import sys
from bisect import bisect_right
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402
from tools.lib import portfolio_returns as pr  # noqa: E402

ZERO = Decimal(0)
INVEST_KINDS = ("brokerage", "pension", "crypto")
FLOW_KINDS = ("deposit", "withdrawal", "opening_balance", "transfer", "cash")   # money crossing the account edge
RESULT_KINDS = ("buy", "sell", "dividend", "interest", "fee", "tax", "other")   # activity inside the account
POSITION_KINDS = ("buy", "sell", "split")
q2 = valuation.q2


def rnd(x: float | None) -> float | None:
    return None if x is None else round(x, 6)


def pick_accounts(conn, refs: list[str] | None) -> list:
    if refs:
        rows = []
        for ref in refs:
            hit = pc.resolve_account(conn, ref)
            if isinstance(hit, str):
                db.fail(hit)
            if hit["is_liability"]:
                db.fail(f"account '{hit['name']}' is a liability; a return is not defined for a debt")
            if hit["id"] not in [r["id"] for r in rows]:
                rows.append(hit)
        return rows
    held = {r["account_id"] for r in conn.execute("SELECT DISTINCT account_id FROM positions")}
    return [a for a in conn.execute(
        "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
        "ORDER BY a.id") if not a["is_liability"] and (a["kind"] in INVEST_KINDS or a["id"] in held)]


class Scope:
    """The accounts being measured, their transactions and what the snapshots do and do not cover."""

    def __init__(self, conn, accounts: list, end: str):
        self.conn, self.accounts = conn, accounts
        self.ids = [a["id"] for a in accounts]
        self.names = {a["id"]: f"{a['institution']} / {a['name']}" for a in accounts}
        marks = ",".join("?" * len(self.ids)) or "NULL"
        self.bal_dates = {i: [] for i in self.ids}
        self.pos_dates = {i: [] for i in self.ids}
        for r in conn.execute(f"SELECT account_id, as_of FROM balances WHERE account_id IN ({marks}) "
                              "ORDER BY as_of", self.ids):
            self.bal_dates[r["account_id"]].append(r["as_of"])
        for r in conn.execute(f"SELECT DISTINCT account_id, as_of FROM positions WHERE account_id IN ({marks}) "
                              "ORDER BY as_of", self.ids):
            self.pos_dates[r["account_id"]].append(r["as_of"])
        # an account without any balance row has positions only: its cash sits outside the scope
        self.cash_tracked = {i: bool(self.bal_dates[i]) for i in self.ids}
        self.tx = [dict(r) for r in conn.execute(
            f"SELECT * FROM transactions WHERE account_id IN ({marks}) AND booked_date <= ? "
            "ORDER BY booked_date, id", (*self.ids, end))]
        self.missing_fx: list[str] = []
        self.cash_tx_dates = {i: [] for i in self.ids}
        self.pos_tx_dates = {i: [] for i in self.ids}
        self.all_tx_dates = {i: [] for i in self.ids}
        for t in self.tx:
            t["amount_d"] = valuation.D(t["amount"])
            t["base"] = pc.to_base(conn, t["amount_d"], t["currency"], t["booked_date"])
            self.all_tx_dates[t["account_id"]].append(t["booked_date"])
            if t["amount_d"] != ZERO:
                self.cash_tx_dates[t["account_id"]].append(t["booked_date"])
            if t["kind"] in POSITION_KINDS and t["instrument_id"] is not None:
                self.pos_tx_dates[t["account_id"]].append(t["booked_date"])
        inside = set(self.ids)
        legs: dict[str, list[int]] = {}
        for r in conn.execute("SELECT transfer_group_id AS g, account_id FROM transactions "
                              "WHERE transfer_group_id IS NOT NULL"):
            legs.setdefault(r["g"], []).append(r["account_id"])
        self.internal = {g for g, accs in legs.items() if len(accs) >= 2 and all(a in inside for a in accs)}
        self._cache: dict[str, list[dict]] = {}

    def snapshots(self) -> list[str]:
        return sorted({d for i in self.ids for d in self.bal_dates[i] + self.pos_dates[i]})

    def lines(self, d: str) -> list[dict]:
        if d not in self._cache:
            self._cache[d] = [ln for ln in valuation.holdings(self.conn, d)
                              if ln["type"] in ("cash", "position") and ln["account_id"] in self.ids]
        return self._cache[d]

    def value(self, d: str, account_id: int | None = None) -> tuple[Decimal, list[dict]]:
        lines = [ln for ln in self.lines(d) if account_id is None or ln["account_id"] == account_id]
        return (sum((ln["value_base"] for ln in lines if ln["value_base"] is not None), ZERO),
                pc.unvalued(lines))

    def out_of_date(self, d: str) -> list[str]:
        """Why the snapshots on or before d do not describe the accounts on d (transactions booked since)."""
        why = []
        for i in self.ids:
            for what, snaps, moves in (("cash balance", self.bal_dates[i], self.cash_tx_dates[i]),
                                       ("positions", self.pos_dates[i], self.pos_tx_dates[i])):
                if what == "cash balance" and not self.cash_tracked[i]:
                    continue
                k = bisect_right(snaps, d)
                last = snaps[k - 1] if k else ""
                later = bisect_right(moves, d) - bisect_right(moves, last)
                if later:
                    why.append(f"{self.names[i]}: {later} transaction(s) after the latest {what} snapshot "
                               f"({last or 'none'}) and on or before {d}")
        return why

    def external_flow(self, t: dict) -> Decimal | None:
        """Signed external flow of one transaction in base currency (+ = money put in), or None."""
        if t["transfer_group_id"] in self.internal:
            return None
        if self.cash_tracked[t["account_id"]]:
            return t["base"] if t["kind"] in FLOW_KINDS and t["amount_d"] != ZERO else None
        # positions-only account: cash paid for a purchase comes from outside, proceeds and income leave
        return -t["base"] if t["kind"] in RESULT_KINDS and t["amount_d"] != ZERO else None


def collect_flows(sc: Scope, start: str, end: str, warnings: list[str]) -> tuple[list[dict], bool]:
    flows, complete = [], True
    for t in sc.tx:
        if not (start < t["booked_date"] <= end):
            continue
        if t["base"] is None:
            sc.missing_fx.append(f"{t['currency']} on {t['booked_date']}")
            if t["kind"] in FLOW_KINDS + RESULT_KINDS:
                complete = False
            continue
        amount = sc.external_flow(t)
        if amount is not None:
            flows.append({"date": t["booked_date"], "account": sc.names[t["account_id"]], "kind": t["kind"],
                          "amount": amount})
    # an account that first shows up inside the period with holdings but no transaction to explain them
    for i in sc.ids:
        firsts = [s[0] for s in (sc.bal_dates[i], sc.pos_dates[i]) if s]
        if not firsts:
            continue
        first = min(firsts)
        if start < first <= end and bisect_right(sc.all_tx_dates[i], first) == 0:
            value, missing = sc.value(first, i)
            if missing:
                complete = False
                warnings.append(f"{sc.names[i]} first appears on {first} without transactions and cannot be "
                                "fully valued there, so its opening amount is unknown.")
            if value != ZERO:
                flows.append({"date": first, "account": sc.names[i], "kind": "implied_opening", "amount": value})
                warnings.append(f"{sc.names[i]} first appears on {first} worth {q2(value)} with no transaction "
                                "before it; that amount is counted as money put in on that date, not as gain.")
    flows.sort(key=lambda f: (f["date"], f["account"], f["kind"]))
    return flows, complete


def valuation_dates(sc: Scope, start: str, end: str) -> tuple[list[str], dict]:
    """Dates for the time-weighted chain: both ends plus every date in between that can be valued exactly."""
    marks = ",".join("?" * len(sc.ids)) or "NULL"
    cands = {r["date"] for r in sc.conn.execute(
        f"SELECT DISTINCT date FROM prices WHERE date > ? AND date < ? AND instrument_id IN "
        f"(SELECT instrument_id FROM positions WHERE account_id IN ({marks}))", (start, end, *sc.ids))}
    cands |= {d for d in sc.snapshots() if start < d < end}
    used, skipped = [start], {"snapshots_out_of_date": 0, "instrument_without_price_that_day": 0,
                              "cannot_be_valued": 0}
    for d in sorted(cands):
        if sc.out_of_date(d):
            skipped["snapshots_out_of_date"] += 1
            continue
        lines = sc.lines(d)
        if any(ln["value_base"] is None for ln in lines):
            skipped["cannot_be_valued"] += 1
        elif any(ln["type"] == "position" and ln["price_date"] != d for ln in lines):
            skipped["instrument_without_price_that_day"] += 1
        else:
            used.append(d)
    used.append(end)
    return used, skipped


def income_and_costs(sc: Scope, start: str, end: str) -> dict:
    tot = {k: ZERO for k in ("dividends", "interest", "fees", "taxes")}
    for t in sc.tx:
        if not (start < t["booked_date"] <= end):
            continue
        kind = t["kind"]
        if kind == "fee":
            fee_local = -t["amount_d"]
        else:
            fee_local = valuation.D(t["fee"]) if t["fee"] not in (None, "") else ZERO
        if fee_local != ZERO:
            fee_base = pc.to_base(sc.conn, fee_local, t["currency"], t["booked_date"])
            tot["fees"] += fee_base if fee_base is not None else ZERO
        if t["base"] is None:
            continue
        if kind == "dividend":
            tot["dividends"] += t["base"]
        elif kind == "interest":
            tot["interest"] += t["base"]
        elif kind == "tax":
            tot["taxes"] += -t["base"]
    return {"income": {"dividends": q2(tot["dividends"]), "interest": q2(tot["interest"]),
                       "total": q2(tot["dividends"] + tot["interest"])},
            "costs": {"fees": q2(tot["fees"]), "taxes": q2(tot["taxes"]),
                      "total": q2(tot["fees"] + tot["taxes"]),
                      "note": "fees = fee column of trades plus fee transactions; taxes = tax transactions "
                              "(refunds reduce the amount). Costs charged inside a fund are not in the ledger."}}


def position_gains(conn, lines: list[dict]) -> tuple[list[dict], list[str]]:
    """Unrealised gain per position, and the explanation of each basis that occurs."""
    rows, used = [], set()
    parts = pc.gain_parts(conn, lines)
    for ln in lines:
        if ln["type"] != "position":
            continue
        value, cost = ln["value_base"], ln.get("cost_basis_base")
        part = parts.get((ln["account_id"], ln["instrument_id"]))
        row = {
            "account": pc.account_label(ln), "label": ln["label"], "instrument": ln["instrument"],
            "quantity": ln["quantity"], "price_date": ln["price_date"],
            "value": value if value is not None else "unknown",
            "cost_basis": cost if cost is not None else "unknown",
            "unrealised_gain": "unknown", "unrealised_return": "unknown",
        }
        if part:
            used.add(part["basis"])
            paid = part["cost_at_purchase"] if part["cost_at_purchase"] is not None else cost
            row.update(unrealised_gain=part["total"], gain_basis=part["basis"],
                       unrealised_return=rnd(float(part["total"] / paid)) if paid > ZERO else "unknown")
            if part["price_gain"] is not None:
                row.update(price_gain=part["price_gain"],
                           currency_gain=part["currency_gain"] if part["currency_gain"] is not None else "unknown")
            if part["cost_at_purchase"] is not None:
                row["cost_at_purchase_rates"] = part["cost_at_purchase"]
        rows.append(row)
    return (sorted(rows, key=lambda r: (r["account"], r["label"])),
            [f"gain_basis {k}: {pc.GAIN_BASIS[k]}" for k in sorted(used) if k != "base_account"])


def benchmark(conn, ref: str, start: str, end: str, twr: float | None) -> dict:
    rows = conn.execute("SELECT * FROM instruments WHERE UPPER(symbol) = ? OR UPPER(isin) = ? OR "
                        "CAST(id AS TEXT) = ? ORDER BY id", (ref.upper(), ref.upper(), ref)).fetchall()
    if not rows:
        return {"instrument": ref, "available": False, "reason": "instrument not found in the ledger"}
    ins = rows[0]
    base = db.base_currency(conn)
    pts = []
    for d in (start, end):
        p = conn.execute("SELECT close, date FROM prices WHERE instrument_id = ? AND date <= ? "
                         "ORDER BY date DESC LIMIT 1", (ins["id"], d)).fetchone()
        if p is None:
            return {"instrument": ins["symbol"] or ins["name"], "available": False,
                    "reason": f"no price on or before {d}"}
        local = valuation.D(p["close"]) * valuation.D(ins["quote_factor"])
        conv = valuation.convert(conn, local, ins["currency"], base, p["date"])
        pts.append({"asked": d, "price_date": p["date"], "price": local, "price_base": conv[0] if conv else None})
    a, b = pts
    if a["price"] <= ZERO:
        return {"instrument": ins["symbol"] or ins["name"], "available": False, "reason": "start price is zero"}
    local_ret = float(b["price"] / a["price"]) - 1.0
    base_ret = (float(b["price_base"] / a["price_base"]) - 1.0
                if a["price_base"] is not None and b["price_base"] is not None else None)
    out = {
        "instrument": ins["symbol"] or ins["name"], "name": ins["name"], "available": True,
        "currency": ins["currency"],
        "start_price": a["price"], "start_price_date": a["price_date"],
        "end_price": b["price"], "end_price_date": b["price_date"],
        "price_return_local": rnd(local_ret),
        "price_return_base": rnd(base_ret),
        "time_weighted_return_minus_benchmark": rnd(twr - base_ret) if twr is not None and base_ret is not None
        else None,
        "note": "Price return only: dividends paid by the benchmark are not included, so it understates the "
                "benchmark's total return. Converted to the base currency with the rate of each price date.",
    }
    late = [x for x in (a, b) if pr.days(x["price_date"], x["asked"]) > 7]
    if late:
        out["warning"] = "benchmark price is more than 7 days older than the date asked for"
    if base_ret is None:
        out["warning"] = f"no FX rate for {ins['currency']}; only the local-currency return is given"
    return out


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--from", dest="start", help="start date (default: first snapshot in scope)")
    p.add_argument("--to", dest="end", default=db.today(), help="end date (default: today)")
    p.add_argument("--account", action="append", help="account id or name; repeat for several")
    p.add_argument("--benchmark", help="symbol, ISIN or id of an instrument to compare with")
    p.add_argument("--risk-free", help="annual risk-free rate as a fraction (0.02), for the Sharpe ratio")
    args = p.parse_args()
    conn = db.connect(args.db)
    for d in (args.start, args.end):
        if d:
            try:
                date.fromisoformat(d)
            except ValueError:
                db.fail(f"'{d}' is not a date in the form YYYY-MM-DD")
    end = args.end
    sc = Scope(conn, pick_accounts(conn, args.account), end)
    base = db.base_currency(conn)
    scope_out = {"accounts": [{"id": a["id"], "account": sc.names[a["id"]], "kind": a["kind"],
                               "cash_tracked": sc.cash_tracked[a["id"]]} for a in sc.accounts],
                 "kind": "chosen accounts" if args.account else "all investment accounts"}
    snaps = [d for d in sc.snapshots() if d <= end]
    start = args.start or (snaps[0] if snaps else None)
    if start is None or not sc.ids:
        db.emit({"scope": scope_out, "from": start, "to": end, "base_currency": base, "complete": False,
                 "start_value": None, "end_value": None, "net_external_flows": None, "gain": None,
                 "money_weighted_return": None, "time_weighted_return": None, "risk": None, "positions": [],
                 "notes": ["No investment accounts in scope." if not sc.ids else
                           f"No balance or position snapshot on or before {end} for the accounts in scope, "
                           "so nothing can be valued."]})
        return
    if start >= end:
        db.fail(f"--from ({start}) must be before --to ({end})")

    warnings: list[str] = []
    v0, miss0 = sc.value(start)
    v1, miss1 = sc.value(end)
    for d in (start, end):
        for why in sc.out_of_date(d):
            warnings.append(f"Value on {d} may be out of date: {why}.")
        old = sorted({f"{ln['label']} ({ln['price_date']})" for ln in sc.lines(d)
                      if ln["type"] == "position" and ln["price_date"] not in (None, d)})
        if old:
            warnings.append(f"Value on {d} uses earlier prices: {old}.")
    flows, flows_complete = collect_flows(sc, start, end, warnings)
    # a value that predates transactions counted as flows would understate or overstate the gain
    stale = bool(sc.out_of_date(start) or sc.out_of_date(end))
    if stale:
        warnings.append("Gain and returns are withheld: money moved after the latest balance or position "
                        "snapshot, so the values and the flows do not describe the same moment. Import a "
                        "newer statement or choose an earlier --to date.")
    untracked = [sc.names[a["id"]] for a in sc.accounts
                 if a["sync_method"] == "api" and not sc.all_tx_dates[a["id"]]]
    if untracked:
        warnings.append(f"Gain and returns are withheld: {untracked} is known only from balance snapshots, "
                        "without deposits, withdrawals or trades, so money put in cannot be told apart from "
                        "gain. Use --account to look at the other accounts.")
    complete = flows_complete and not miss0 and not miss1 and not stale and not untracked
    if sc.missing_fx:
        warnings.append(f"No FX rate for: {sorted(set(sc.missing_fx))}. Those transactions are left out.")
    for a in sc.accounts:
        if not sc.cash_tracked[a["id"]]:
            warnings.append(f"{sc.names[a['id']]} has no cash balance in the ledger. Its cash is treated as "
                            "outside the scope: purchases count as money put in, sales and income as money "
                            "taken out.")
    untagged = sum(1 for t in sc.tx if start < t["booked_date"] <= end and t["kind"] == "transfer"
                   and t["transfer_group_id"] is None and sc.cash_tracked[t["account_id"]])
    if untagged:
        warnings.append(f"{untagged} transfer(s) carry no transfer_group_id and are counted as external flows.")
    other = sum(1 for t in sc.tx if start < t["booked_date"] <= end and t["kind"] == "other"
                and t["amount_d"] != ZERO and sc.cash_tracked[t["account_id"]])
    if other:
        warnings.append(f"{other} transaction(s) of kind 'other' move cash and are counted as investment result.")

    net_flows = sum((f["amount"] for f in flows), ZERO)
    by_kind: dict[str, Decimal] = {}
    for f in flows:
        by_kind[f["kind"]] = by_kind.get(f["kind"], ZERO) + f["amount"]
    gain = v1 - v0 - net_flows
    n_days = pr.days(start, end)

    # money-weighted: the investor's view, so money put in is negative
    cash_flows = ([{"date": start, "amount": q2(-v0), "what": "start value"}] if v0 != ZERO else [])
    cash_flows += [{"date": f["date"], "amount": q2(-f["amount"]), "what": f"{f['kind']} ({f['account']})"}
                   for f in flows]
    cash_flows.append({"date": end, "amount": q2(v1), "what": "end value"})
    rate, why = (pr.xirr([(c["date"], float(c["amount"])) for c in cash_flows]) if complete
                 else (None, "values or flows are incomplete"))
    mwr = {"xirr_annualised": rnd(rate),
           "return_over_period": rnd((1.0 + rate) ** (n_days / 365.0) - 1.0) if rate is not None else None,
           "reason": why, "days": n_days, "cash_flows": cash_flows,
           "note": "XIRR is an annual rate (365-day years). Over a period shorter than a year it extrapolates; "
                   "return_over_period is the same rate applied to the actual number of days. In the "
                   "cash-flow list money put in is negative, money taken out and the end value positive."}

    # time-weighted
    dates, skipped = valuation_dates(sc, start, end)
    points = []
    for i, d in enumerate(dates):
        inside = [x for x in flows if dates[i - 1] < x["date"] <= d] if i else []
        f = sum((x["amount"] for x in inside), ZERO)
        span = pr.days(dates[i - 1], d) if i else 0
        weighted = sum(float(x["amount"]) * pr.days(x["date"], d) / span for x in inside) if span else 0.0
        points.append({"date": d, "value": float(sc.value(d)[0]), "flows": float(f), "weighted": weighted})
    ch = pr.chain(points) if complete else {"periods": [], "twr": None, "index": [],
                                            "reason": "values or flows are incomplete"}
    twr = ch["twr"]
    twr_out = {
        "return_over_period": rnd(twr),
        "annualised": rnd((1.0 + twr) ** (365.0 / n_days) - 1.0) if twr is not None and n_days >= 365
        and twr > -1.0 else None,
        "reason": ch["reason"],
        "valuation_dates": dates, "observations": len(dates), "dates_skipped": skipped,
        "periods": [{k: v for k, v in x.items() if not k.startswith("_")} for x in ch["periods"]],
        "note": "Chained over the dates on which the ledger's snapshots were current and every held "
                "instrument had a price that day. Flows are assumed at sub-period boundaries (at the end of "
                "the sub-period they fall in; at its start when nothing was invested before). With few "
                "valuation dates this is an approximation. Annualised only for periods of a year or more.",
    }
    dd = pr.max_drawdown(ch["index"]) if twr is not None else None
    vol = pr.volatility(ch["periods"]) if twr is not None else None
    label = f"estimate from {len(dates)} observations at uneven intervals"
    risk = {
        "max_drawdown": None if dd is None else {"drawdown": rnd(dd["drawdown"]), "peak_date": dd["peak_date"],
                                                 "trough_date": dd["trough_date"], "label": label},
        "volatility": None if vol is None else {
            "annualised": rnd(vol["annualised"]), "per_period": rnd(vol["per_period"]),
            "returns_used": vol["returns_used"], "average_period_days": vol["average_period_days"],
            "label": label + "; falls between valuation dates are not seen"},
        "note": "Drawdown and volatility come from the time-weighted series above. Volatility needs at least "
                "three valuation dates; fewer gives null.",
    }
    if args.risk_free is not None:
        try:
            rf = float(Decimal(args.risk_free))
        except ArithmeticError:
            db.fail(f"--risk-free must be an annual fraction such as 0.02, got {args.risk_free!r}")
        if not -1.0 < rf < 1.0:
            db.fail("--risk-free must be an annual fraction between -1 and 1 (0.02 = 2%)")
        ann, vol_ann = twr_out["annualised"], (vol or {}).get("annualised")
        risk["return_per_unit_of_risk"] = {
            "sharpe_ratio": rnd((ann - rf) / vol_ann) if ann is not None and vol_ann else None,
            "risk_free_rate": rf, "risk_free_source": "argument --risk-free: your assumption",
            "reason": None if ann is not None and vol_ann else
            "needs a period of a year or more and at least three valuation dates with a non-zero volatility",
            "label": label + "; a ratio built on few observations moves a lot with one more month"}
    positions, gain_notes = position_gains(conn, sc.lines(end))
    out = {
        "scope": scope_out, "from": start, "to": end, "days": n_days, "base_currency": base,
        "start_value": q2(v0), "end_value": q2(v1),
        "net_external_flows": q2(net_flows),
        "flows_by_kind": {k: q2(v) for k, v in sorted(by_kind.items())},
        "gain": q2(gain) if complete else None,
        "money_weighted_return": mwr,
        "time_weighted_return": twr_out,
        "risk": risk,
        **income_and_costs(sc, start, end),
        "positions": positions,
        "unvalued": {"start": miss0, "end": miss1},
        "complete": complete,
        "warnings": warnings,
        "notes": ["Values are end-of-day. Flows are counted after the start date up to and including the end "
                  "date; anything booked on the start date is part of the start value.",
                  "gain = end value - start value - net external flows. It includes price changes, currency "
                  "changes, income received, and fees and taxes paid."],
    }
    out["notes"] += gain_notes
    if not complete:
        out["notes"].append("Something could not be valued or converted, so gain and returns are not given.")
    if args.benchmark:
        out["benchmark"] = benchmark(conn, args.benchmark, start, end, twr)
    db.emit(out)


if __name__ == "__main__":
    main()
