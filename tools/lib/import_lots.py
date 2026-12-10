"""Replay buy / sell / split transactions into positions (average cost) and tax lots (FIFO).

Used by tools/rebuild_positions.py, tools/build_tax_lots.py and tools/reconcile.py so the three can
never disagree about how a trade changes a holding.

Conventions (see schema.sql): a buy has a positive quantity and a negative amount (cash out, fees
included); a sell has a negative quantity and a positive amount (cash in, net of fees); a split has
the ratio in quantity (2 = two-for-one) and amount 0. Everything is in the account currency.
"""
from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

ZERO = Decimal("0")
CENT = Decimal("0.01")
RANK = {"split": 0, "buy": 1, "sell": 2}     # order within one day: split, then buys, then sells


def trades(conn: sqlite3.Connection, account_id: int, upto: str | None = None) -> list[dict]:
    rows = conn.execute(
        "SELECT t.id, t.account_id, t.booked_date, t.kind, t.amount, t.currency, t.quantity, t.price, t.fee, "
        "t.fx_rate, "
        "t.instrument_id, n.symbol, n.isin, n.name AS instrument "
        "FROM transactions t LEFT JOIN instruments n ON n.id = t.instrument_id "
        "WHERE t.account_id = ? AND t.kind IN ('buy','sell','split') AND (? IS NULL OR t.booked_date <= ?)",
        (account_id, upto, upto)).fetchall()
    return _order_within_days([dict(r) for r in rows])


def _order_within_days(rows: list[dict]) -> list[dict]:
    """Oldest first. Within one day: splits, then the trades in the order they were loaded (source order),
    unless that order would sell more of an instrument than is held, in which case its buys go first."""
    rows.sort(key=lambda r: (r["booked_date"], 0 if r["kind"] == "split" else 1, r["id"]))
    held: dict[int, Decimal] = {}
    out: list[dict] = []
    i = 0
    while i < len(rows):
        j = i
        while j < len(rows) and rows[j]["booked_date"] == rows[i]["booked_date"]:
            j += 1
        day = rows[i:j]
        running = dict(held)
        short = set()
        for t in day:
            q = _dec(t["quantity"])
            if q is None or t["instrument_id"] is None:
                continue
            k = t["instrument_id"]
            if t["kind"] == "split":
                running[k] = running.get(k, ZERO) * q
            elif t["kind"] == "buy":
                running[k] = running.get(k, ZERO) + abs(q)
            else:
                running[k] = running.get(k, ZERO) - abs(q)
                if running[k] < ZERO:
                    short.add(k)
        if short:
            day.sort(key=lambda r: (0 if r["kind"] == "split" else 1,
                                    RANK[r["kind"]] if r["instrument_id"] in short else 1, r["id"]))
        out.extend(day)
        for t in day:
            q = _dec(t["quantity"])
            if q is None or t["instrument_id"] is None:
                continue
            k = t["instrument_id"]
            held[k] = (held.get(k, ZERO) * q if t["kind"] == "split"
                       else held.get(k, ZERO) + (abs(q) if t["kind"] == "buy" else -abs(q)))
        i = j
    return out


def _dec(text) -> Decimal | None:
    return Decimal(text) if text not in (None, "") else None


def _label(t: dict) -> dict:
    return {"transaction_id": t["id"], "date": t["booked_date"], "kind": t["kind"],
            "instrument_id": t["instrument_id"], "symbol": t["symbol"], "isin": t["isin"]}


def buy_cost(t: dict) -> Decimal | None:
    """Total cost of a buy in account currency, fees included. None when it cannot be known."""
    amount = _dec(t["amount"]) or ZERO
    if amount != ZERO:
        return -amount
    qty, price = _dec(t["quantity"]), _dec(t["price"])
    if qty is None or price is None:
        return None
    fx = _dec(t["fx_rate"]) or Decimal("1")
    return abs(qty) * price / fx + abs(_dec(t["fee"]) or ZERO)


def _usable(t: dict, problems: list[dict]) -> Decimal | None:
    """Quantity of a trade row, or None (and a recorded problem) when the row cannot be replayed."""
    qty = _dec(t["quantity"])
    if t["instrument_id"] is None or qty is None or qty == ZERO:
        problems.append({**_label(t), "problem": "trade_without_instrument_or_quantity"})
        return None
    if t["kind"] == "split" and qty < ZERO:
        problems.append({**_label(t), "problem": "split_ratio_not_positive"})
        return None
    return qty


def average_cost(rows: list[dict], seed: dict[int, dict] | None = None,
                 sales: list[dict] | None = None) -> tuple[dict[str, dict[int, dict]], list[dict]]:
    """State after each trade date: {date: {instrument_id: {quantity, cost_basis}}} and problems.

    Every instrument ever held stays in later snapshots with quantity 0, so a snapshot is complete.
    cost_basis is None from the moment a buy without a knowable cost enters, until the holding is zero.
    When `sales` is a list, one entry per sale is appended to it: the cost that sale took out of the
    holding (average cost times the quantity sold), None when the cost is unknown or the sale is larger
    than the holding.
    """
    qty: dict[int, Decimal] = {i: v["quantity"] for i, v in (seed or {}).items()}
    cost: dict[int, Decimal | None] = {i: v["cost_basis"] for i, v in (seed or {}).items()}
    snaps: dict[str, dict[int, dict]] = {}
    problems: list[dict] = []
    for t in rows:
        q = _usable(t, problems)
        if q is None:
            continue
        i = t["instrument_id"]
        held = qty.get(i, ZERO)
        if t["kind"] == "split":
            qty[i] = held * q
            cost.setdefault(i, ZERO)
        elif t["kind"] == "buy":
            c = buy_cost(t)
            if c is None:
                problems.append({**_label(t), "problem": "buy_without_cost"})
            prev = cost.get(i, ZERO) if held != ZERO else ZERO
            cost[i] = None if (c is None or prev is None) else prev + c
            qty[i] = held + abs(q)
        else:
            sold = abs(q)
            if sold > held:
                problems.append({**_label(t), "problem": "sale_exceeds_holding", "sold": sold,
                                 "held": held, "missing_quantity": sold - held})
            left = held - sold
            prev = cost.get(i, ZERO)
            if sales is not None:
                covered = sold <= held and prev is not None
                sales.append({**_label(t), "quantity": sold, "held": held,
                              "cost": (prev if left == ZERO else prev / held * sold) if covered else None})
            if left <= ZERO:
                cost[i] = ZERO
            elif prev is not None:
                cost[i] = prev - prev / held * sold
            qty[i] = left
        snaps[t["booked_date"]] = {k: {"quantity": qty[k], "cost_basis": cost.get(k, ZERO)} for k in qty}
    return snaps, problems


def fifo(rows: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """FIFO lots, realised sales and problems for the trades of ONE account.

    Lots: {instrument_id, acquired_date, quantity, remaining, cost_per_unit, cost_known, ...}.
    Sales: proceeds, cost of the lots consumed and gain; gain is None when part of the sale is not
    covered by known lots (missing history) or a consumed lot has no known cost.
    """
    lots: dict[int, list[dict]] = {}
    sales: list[dict] = []
    problems: list[dict] = []
    for t in rows:
        q = _usable(t, problems)
        if q is None:
            continue
        book = lots.setdefault(t["instrument_id"], [])
        if t["kind"] == "split":
            for lot in book:
                lot["quantity"] *= q
                lot["remaining"] *= q
                lot["cost_per_unit"] /= q
        elif t["kind"] == "buy":
            c = buy_cost(t)
            if c is None:
                problems.append({**_label(t), "problem": "buy_without_cost"})
            book.append({**_label(t), "account_id": t["account_id"], "instrument": t["instrument"],
                         "acquired_date": t["booked_date"], "quantity": abs(q), "remaining": abs(q),
                         "cost_per_unit": (c or ZERO) / abs(q), "cost_known": c is not None})
        else:
            sold = left = abs(q)
            proceeds = _dec(t["amount"]) or ZERO
            cost, known, matched = ZERO, True, []
            for lot in book:
                if left == ZERO:
                    break
                take = min(lot["remaining"], left)
                if take == ZERO:
                    continue
                lot["remaining"] -= take
                left -= take
                cost += take * lot["cost_per_unit"]
                known = known and lot["cost_known"]
                days = (date.fromisoformat(t["booked_date"]) - date.fromisoformat(lot["acquired_date"])).days
                matched.append({"acquired_date": lot["acquired_date"], "quantity": take,
                                "cost_per_unit": lot["cost_per_unit"], "cost": take * lot["cost_per_unit"],
                                "days_held": days})
            if left > ZERO:
                problems.append({**_label(t), "problem": "sale_exceeds_known_lots", "sold": sold,
                                 "covered": sold - left, "missing_quantity": left})
            complete = left == ZERO and known
            sales.append({**_label(t), "account_id": t["account_id"], "instrument": t["instrument"],
                          "quantity": sold, "proceeds": proceeds, "cost": cost if complete else None,
                          "gain": proceeds - cost if complete else None, "uncovered_quantity": left,
                          "cost_known": complete, "matched_lots": matched})
    flat = [lot for book in lots.values() for lot in book]
    flat.sort(key=lambda lot: (lot["acquired_date"], lot["transaction_id"]))
    return flat, sales, problems
