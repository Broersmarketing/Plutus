"""The one place that turns ledger rows into valued holdings.

Every tool that needs "what do I own and what is it worth on date D" calls holdings() so that
net worth, allocation, snapshots and Radars can never disagree with each other.
"""
from __future__ import annotations

import sqlite3
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .db import base_currency, mask_ref

ZERO = Decimal("0")
CENT = Decimal("0.01")

MANUAL_CLASS = {
    "property": "real_estate",
    "vehicle": "vehicle",
    "private_investment": "private_investment",
    "collectible": "collectible",
    "pension": "pension",
    "cash": "cash",
    "other": "other",
    "mortgage": "mortgage",
    "loan": "loan",
}
LIABILITY_ACCOUNT_CLASS = {"credit_card": "credit_card", "loan": "loan", "mortgage": "mortgage"}


def D(value) -> Decimal:
    return Decimal(str(value))


PRICE_STALE_DAYS = 7
VALUATION_STALE_DAYS = 365
INDEX_ESTIMATE = "index_adjusted"   # tools/house_index.py: keeps the value current, never counts as a revaluation


def q2(value: Decimal) -> Decimal:
    """Round money to cents, halves away from zero (0.005 -> 0.01), the way statements do."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def fx_rate(conn: sqlite3.Connection, currency: str, on: str) -> tuple[Decimal, str] | None:
    """Units of `currency` per 1 EUR on the latest date <= `on`. EUR is always 1."""
    if currency == "EUR":
        return Decimal("1"), on
    row = conn.execute(
        "SELECT rate, date FROM fx_rates WHERE quote = ? AND date <= ? ORDER BY date DESC LIMIT 1",
        (currency, on),
    ).fetchone()
    return (D(row["rate"]), row["date"]) if row else None


def convert(conn: sqlite3.Connection, amount: Decimal, from_ccy: str, to_ccy: str,
            on: str) -> tuple[Decimal, str] | None:
    """Convert via EUR. Returns (amount in to_ccy, date of the oldest rate used) or None if a rate is missing."""
    if from_ccy == to_ccy:
        return amount, on
    src = fx_rate(conn, from_ccy, on)
    dst = fx_rate(conn, to_ccy, on)
    if src is None or dst is None:
        return None
    return amount / src[0] * dst[0], min(src[1], dst[1])


def _days_between(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def holdings(conn: sqlite3.Connection, as_of: str) -> list[dict]:
    """Every cash balance, position and manual asset/liability valued on `as_of`.

    Each line carries: where the number came from (source_id), the date of the underlying data
    (data_date), whether it is stale, and what is missing (e.g. no price). value_base is signed:
    liabilities are negative. Lines that cannot be valued have value_base = None and a `missing` list.
    """
    base = base_currency(conn)
    lines: list[dict] = []

    accounts = conn.execute(
        "SELECT a.*, i.name AS institution FROM accounts a JOIN institutions i ON i.id = a.institution_id "
        "WHERE a.closed_at IS NULL OR a.closed_at > ?", (as_of,)
    ).fetchall()

    for acc in accounts:
        sign = Decimal("-1") if acc["is_liability"] else Decimal("1")
        common = {
            "account_id": acc["id"],
            "account": acc["name"],
            "institution": acc["institution"],
            "account_kind": acc["kind"],
            "account_ref": mask_ref(acc["ext_ref"]),
            "tax_wrapper": acc["tax_wrapper"],
            "is_liability": bool(acc["is_liability"]),
            "sync_method": acc["sync_method"],
        }

        bal = conn.execute(
            "SELECT * FROM balances WHERE account_id = ? AND as_of <= ? ORDER BY as_of DESC LIMIT 1",
            (acc["id"], as_of),
        ).fetchone()
        if bal is not None:
            amount = D(bal["amount"])
            conv = convert(conn, amount, acc["currency"], base, as_of)
            line = {
                **common,
                "type": "cash",
                "label": f"{acc['name']} cash",
                "asset_class": LIABILITY_ACCOUNT_CLASS.get(acc["kind"], "cash"),
                "currency": acc["currency"],
                "quantity": None, "price": None, "price_date": None,
                "value_local": q2(amount * sign),
                "value_base": q2(conv[0] * sign) if conv else None,
                "data_date": bal["as_of"],
                "source_id": bal["source_id"],
                "stale": _days_between(bal["as_of"], as_of) > acc["stale_after_days"],
                "missing": [] if conv else [f"fx rate {acc['currency']}"],
            }
            lines.append(line)

        snap = conn.execute(
            "SELECT MAX(as_of) AS d FROM positions WHERE account_id = ? AND as_of <= ?",
            (acc["id"], as_of),
        ).fetchone()["d"]
        if snap is None:
            continue
        rows = conn.execute(
            "SELECT p.*, n.symbol, n.isin, n.name AS instrument, n.asset_class, n.currency AS icur, "
            "n.quote_factor, n.multiplier, n.country, n.sector "
            "FROM positions p JOIN instruments n ON n.id = p.instrument_id "
            "WHERE p.account_id = ? AND p.as_of = ?", (acc["id"], snap),
        ).fetchall()
        for pos in rows:
            qty = D(pos["quantity"])
            if qty == ZERO:
                continue
            negative = qty < ZERO  # only possible when history is incomplete; never value it as a short
            price = conn.execute(
                "SELECT close, date, source_id FROM prices WHERE instrument_id = ? AND date <= ? "
                "ORDER BY date DESC LIMIT 1", (pos["instrument_id"], as_of),
            ).fetchone()
            missing: list[str] = []
            value_local = value_base = None
            if negative:
                missing.append("negative quantity (incomplete history)")
            elif price is None:
                missing.append("price")
            else:
                value_local = qty * D(price["close"]) * D(pos["quote_factor"]) * D(pos["multiplier"])
                conv = convert(conn, value_local, pos["icur"], base, as_of)
                if conv is None:
                    missing.append(f"fx rate {pos['icur']}")
                else:
                    value_base = q2(conv[0] * sign)
                value_local = q2(value_local * sign)
            cost_base = None
            if pos["cost_basis"] is not None:
                c = convert(conn, D(pos["cost_basis"]), acc["currency"], base, as_of)
                cost_base = q2(c[0]) if c else None
            else:
                missing.append("cost basis")
            price_age = _days_between(price["date"], as_of) if price else None
            lines.append({
                **common,
                "type": "position",
                "label": pos["symbol"] or pos["instrument"],
                "instrument_id": pos["instrument_id"],
                "instrument": pos["instrument"],
                "symbol": pos["symbol"],
                "isin": pos["isin"],
                "asset_class": pos["asset_class"],
                "country": pos["country"],
                "sector": pos["sector"],
                "currency": pos["icur"],
                "quantity": qty,
                "price": D(price["close"]) if price else None,
                "price_date": price["date"] if price else None,
                "value_local": value_local,
                "value_base": value_base,
                "cost_basis_base": cost_base,
                "cost_basis_local": D(pos["cost_basis"]) if pos["cost_basis"] is not None else None,
                "account_currency": acc["currency"],
                "data_date": snap,
                "source_id": pos["source_id"],
                "stale": _days_between(snap, as_of) > acc["stale_after_days"]
                         or (price_age is not None and price_age > PRICE_STALE_DAYS),
                "missing": missing,
            })

    assets = conn.execute(
        "SELECT * FROM manual_assets WHERE closed_at IS NULL OR closed_at > ?", (as_of,)
    ).fetchall()
    for a in assets:
        if a["acquired_date"] and a["acquired_date"] > as_of:
            continue  # not owned yet on this date
        val = conn.execute(
            "SELECT * FROM valuations WHERE manual_asset_id = ? AND as_of <= ? ORDER BY as_of DESC LIMIT 1",
            (a["id"], as_of),
        ).fetchone()
        # Age is measured from the latest REAL valuation: an index estimate may be the value, but it does
        # not make an old valuation fresh. With only estimates there is no real valuation: stale.
        real = val
        if val is not None and val["method"] == INDEX_ESTIMATE:
            real = conn.execute(
                "SELECT as_of, method FROM valuations WHERE manual_asset_id = ? AND as_of <= ? AND method != ? "
                "ORDER BY as_of DESC LIMIT 1", (a["id"], as_of, INDEX_ESTIMATE)).fetchone()
        sign = Decimal("-1") if a["is_liability"] else Decimal("1")
        missing = []
        value_local = value_base = None
        if val is None:
            missing.append("valuation")
        else:
            value_local = q2(D(val["value"]) * sign)
            conv = convert(conn, D(val["value"]), a["currency"], base, as_of)
            if conv is None:
                missing.append(f"fx rate {a['currency']}")
            else:
                value_base = q2(conv[0] * sign)
        lines.append({
            "type": "manual",
            "manual_asset_id": a["id"],
            "account_id": None, "account": a["name"], "institution": "Manual",
            "account_kind": "manual", "account_ref": None, "tax_wrapper": None,
            "is_liability": bool(a["is_liability"]), "sync_method": "manual",
            "label": a["name"],
            "asset_class": MANUAL_CLASS[a["kind"]],
            "currency": a["currency"],
            "quantity": None, "price": None, "price_date": None,
            "value_local": value_local, "value_base": value_base,
            "data_date": val["as_of"] if val else None,
            "valuation_method": val["method"] if val else None,
            "source_id": val["source_id"] if val else None,
            # a manual valuation older than a year is treated as stale (index estimates do not count)
            "stale": bool(val) and (real is None or _days_between(real["as_of"], as_of) > VALUATION_STALE_DAYS),
            "real_valuation_date": real["as_of"] if real else None,
            "missing": missing,
        })
    return lines


def summarize(lines: list[dict], base: str, as_of: str) -> dict:
    """Totals and breakdowns from holdings(). Unvalued lines are excluded from totals and listed."""
    assets = liabilities = ZERO
    by_class: dict[str, Decimal] = {}
    by_account: dict[str, Decimal] = {}
    by_currency: dict[str, Decimal] = {}
    unvalued, stale = [], []
    for ln in lines:
        key_acc = f"{ln['institution']} / {ln['account']}"
        if ln["value_base"] is None:
            unvalued.append({"label": ln["label"], "account": key_acc, "missing": ln["missing"]})
            continue
        v = ln["value_base"]
        if v < ZERO:
            liabilities += -v
        else:
            assets += v
        by_class[ln["asset_class"]] = by_class.get(ln["asset_class"], ZERO) + v
        by_account[key_acc] = by_account.get(key_acc, ZERO) + v
        by_currency[ln["currency"]] = by_currency.get(ln["currency"], ZERO) + v
        if ln["stale"]:
            entry = {"label": ln["label"], "account": key_acc, "data_date": ln["data_date"],
                     "price_date": ln.get("price_date")}
            if ln.get("valuation_method") == INDEX_ESTIMATE:     # the value is an estimate; say what it rests on
                entry["value_is_index_estimate"] = True
                entry["real_valuation_date"] = ln.get("real_valuation_date")
            stale.append(entry)
    order = lambda d: dict(sorted(d.items(), key=lambda kv: -abs(kv[1])))
    return {
        "as_of": as_of,
        "base_currency": base,
        "assets": q2(assets),
        "liabilities": q2(liabilities),
        "net_worth": q2(assets - liabilities),
        "by_asset_class": order(by_class),
        "by_account": order(by_account),
        "by_currency": order(by_currency),
        "unvalued": unvalued,
        "stale": stale,
        "complete": not unvalued,
    }
