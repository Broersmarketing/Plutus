"""Shared helpers for the portfolio analytics tools (allocation, drift, performance, fees, stress_test).

Nothing here decides what is held or what it is worth: that always comes from valuation.holdings().
This module only reshapes those lines: look-through of funds, grouping into buckets, shares.
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

from . import import_lots, valuation
from .valuation import D, ZERO, q2

SHARE_Q = Decimal("0.0001")          # shares are fractions of 1, four decimals (0.1234 = 12.34%)
FUND_CLASSES = ("etf", "fund")
UNKNOWN = "unknown"                  # a position whose attribute is not in the ledger
NOT_APPLICABLE = "not_applicable"    # cash, property, debt: no country or sector
UNMAPPED = "unmapped"                # region: a country that regions.json does not list
FUND_NOT_LOOKED_THROUGH = "fund_not_looked_through"   # region: a fund kept as one line
DIMENSIONS = ("asset_class", "currency", "country", "region", "sector", "account", "tax_wrapper")
BASES = ("portfolio", "financial", "net_assets")
BASIS_DEFINITION = {
    "portfolio": "positions only",
    "financial": "positions plus cash in asset accounts (no property, no debts)",
    "net_assets": "everything that could be valued, debts as negative amounts",
}
REGIONS_PATH = Path(__file__).with_name("regions.json")
ISO_COUNTRIES = frozenset("""
    AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
    CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO
    FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE
    JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO
    MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW
    PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM
    TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW""".split())   # ISO 3166-1 alpha-2
_regions: dict | None = None


def share(value: Decimal | None, total: Decimal | None) -> Decimal | None:
    """value / total as a fraction; None when the total is zero or negative (a share has no meaning then)."""
    if value is None or total is None or total <= ZERO:
        return None
    return (value / total).quantize(SHARE_Q)


def account_label(line: dict) -> str:
    return f"{line['institution']} / {line['account']}"


def unvalued(lines: list[dict]) -> list[dict]:
    return [{"label": ln["label"], "account": account_label(ln), "type": ln["type"], "missing": ln["missing"]}
            for ln in lines if ln["value_base"] is None]


def stale(lines: list[dict]) -> list[dict]:
    return [{"label": ln["label"], "account": account_label(ln), "data_date": ln["data_date"],
             "price_date": ln.get("price_date")} for ln in lines if ln["value_base"] is not None and ln["stale"]]


def _fund_weights(conn: sqlite3.Connection, fund_id: int, as_of: str) -> tuple[str, list[sqlite3.Row]] | None:
    d = conn.execute("SELECT MAX(as_of) AS d FROM fund_holdings WHERE fund_instrument_id = ? AND as_of <= ?",
                     (fund_id, as_of)).fetchone()["d"]
    if d is None:
        return None
    rows = conn.execute("SELECT * FROM fund_holdings WHERE fund_instrument_id = ? AND as_of = ? "
                        "ORDER BY constituent_key", (fund_id, d)).fetchall()
    return d, rows


def exposures(conn: sqlite3.Connection, lines: list[dict], as_of: str,
              look_through: bool = False) -> tuple[list[dict], list[dict]]:
    """Turn valued holding lines into exposure records; with look_through, funds become their constituents.

    Returns (exposures, funds). Every exposure has: key (ISIN when known, else upper-cased name), name,
    value (base currency, signed), kind (position/cash/manual), origin (direct, indirect, fund_remainder),
    via (the fund it sits in), and the six dimension attributes. The values of the exposures made from one
    fund always add up to that fund's value, so totals are the same with and without look-through.
    `funds` reports, per fund position, whether it was looked through and with which data.
    """
    by_isin: dict[str, sqlite3.Row] = {}
    for r in conn.execute("SELECT * FROM instruments WHERE isin IS NOT NULL ORDER BY id"):
        by_isin.setdefault(r["isin"].upper(), r)

    out: list[dict] = []
    funds: list[dict] = []
    for ln in lines:
        v = ln["value_base"]
        if v is None:
            continue
        is_pos = ln["type"] == "position"
        common = {"kind": ln["type"], "account": account_label(ln), "account_id": ln.get("account_id"),
                  "tax_wrapper": ln.get("tax_wrapper"), "is_liability": ln["is_liability"]}
        direct = {
            **common, "origin": "direct", "via": None, "value": v,
            "key": ((ln.get("isin") or ln.get("instrument") or ln["label"]).upper() if is_pos
                    else f"{ln['type']}:{account_label(ln)}"),
            "name": ln.get("instrument") or ln["label"], "symbol": ln.get("symbol"),
            "asset_class": ln["asset_class"], "currency": ln["currency"],
            "country": ln.get("country"), "sector": ln.get("sector"),
            "is_fund": is_pos and ln["asset_class"] in FUND_CLASSES, "looked_through": False,
        }
        if not direct["is_fund"]:
            out.append(direct)
            continue

        report = {"fund": ln["label"], "name": ln["instrument"], "account": account_label(ln), "value": v,
                  "looked_through": False, "holdings_as_of": None, "weight_covered": None, "reason": None}
        funds.append(report)
        if not look_through:
            report["reason"] = "look-through not requested"
            out.append(direct)
            continue
        found = _fund_weights(conn, ln["instrument_id"], as_of)
        if found is None:
            report["reason"] = f"no fund_holdings on or before {as_of}"
            out.append(direct)
            continue
        held_as_of, rows = found
        total_w = sum((D(r["weight"]) for r in rows), ZERO)
        if total_w <= ZERO:
            report["reason"] = "fund_holdings weights add up to zero"
            out.append(direct)
            continue
        scale = Decimal(1) / total_w if total_w > 1 else Decimal(1)   # never allocate more than the fund is worth
        report.update(looked_through=True, holdings_as_of=held_as_of, constituents=len(rows),
                      weight_covered=min(total_w, Decimal(1)).quantize(SHARE_Q))
        if total_w > 1:
            report["reason"] = f"weights add up to {total_w}; scaled down to 1"
        allocated = ZERO
        for r in rows:
            part = v * D(r["weight"]) * scale
            allocated += part
            known = by_isin.get((r["constituent_isin"] or "").upper())
            out.append({
                **common, "origin": "indirect", "via": ln["label"], "via_id": ln["instrument_id"], "value": part,
                "has_isin": bool(r["constituent_isin"]),
                "key": (r["constituent_isin"] or r["constituent_key"]).upper(),
                "name": r["constituent_name"], "symbol": known["symbol"] if known else None,
                "asset_class": r["asset_class"] or (known["asset_class"] if known else None) or UNKNOWN,
                # fund_holdings has no currency column: only a constituent that is a known instrument has one
                "currency": known["currency"] if known else UNKNOWN,
                "country": r["country"] or (known["country"] if known else None),
                "sector": r["sector"] or (known["sector"] if known else None),
                "is_fund": False, "looked_through": True,
            })
        rest = v - allocated
        if abs(rest) >= valuation.CENT:
            out.append({**direct, "origin": "fund_remainder", "via": ln["label"], "via_id": ln["instrument_id"],
                        "value": rest,
                        "key": f"REMAINDER:{direct['key']}", "name": f"{ln['instrument']} (holdings not listed)",
                        "symbol": None, "currency": UNKNOWN, "country": None, "sector": None,
                        "is_fund": False, "looked_through": True})
    return out, funds


def in_basis(e: dict, basis: str) -> bool:
    """portfolio = positions only; financial = positions + cash in asset accounts; net_assets = everything."""
    if basis == "portfolio":
        return e["kind"] == "position"
    if basis == "financial":
        return e["kind"] == "position" or (e["kind"] == "cash" and not e["is_liability"])
    return True


def settle_rounding(amounts: dict[str, Decimal], diff: Decimal) -> list[str]:
    """Add a rounding difference to the largest amount (ties: first key), in place, so rounded parts add up
    exactly. A negative difference larger than that amount (only possible with a few cents in total) goes on
    to the next largest, so no amount goes below zero. Returns the keys that were changed."""
    touched = []
    for k in sorted(amounts, key=lambda k: (-amounts[k], k)):
        if diff == ZERO:
            break
        step = diff if diff > ZERO else max(diff, -amounts[k])
        if step != ZERO:
            amounts[k] += step
            diff -= step
            touched.append(k)
    return touched


def line_in_basis(line: dict, basis: str) -> bool:
    """The same basis rule for a valuation.holdings() line (its 'type' is an exposure's 'kind')."""
    return in_basis({"kind": line["type"], "is_liability": line["is_liability"]}, basis)


# ---------- regions ----------

def regions() -> dict:
    """tools/lib/regions.json: {"buckets": [...], "countries": {ISO code: bucket}, "source", "note"}.
    Raises ValueError when the file cannot be read or puts a country in a bucket it does not list."""
    global _regions
    if _regions is None:
        try:
            data = json.loads(REGIONS_PATH.read_text(encoding="utf-8"))
            buckets = [str(b) for b in data["buckets"]]
            if not isinstance(data["buckets"], list):
                raise ValueError("'buckets' must be a list")
            countries = {str(c).strip().upper(): str(b) for c, b in data["countries"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
            raise ValueError(f"cannot read {REGIONS_PATH.name}: {e}") from None
        wrong = sorted(c for c, b in countries.items() if b not in buckets)
        if wrong:
            raise ValueError(f"{REGIONS_PATH.name} puts {wrong} in a bucket that is not in its 'buckets' list")
        _regions = {"buckets": buckets, "countries": countries,
                    "source": data.get("source"), "note": data.get("note")}
    return _regions


def region_of(e: dict) -> str:
    """Region bucket of one exposure. A fund kept as one line has only a domicile, which says nothing about
    where it invests: 'fund_not_looked_through'. No country: as for the country dimension. A country that
    regions.json does not list: 'unmapped' (never guessed)."""
    if e.get("is_fund"):
        return FUND_NOT_LOOKED_THROUGH
    country = (e.get("country") or "").strip().upper()
    if not country:
        return UNKNOWN if e["kind"] == "position" else NOT_APPLICABLE
    return regions()["countries"].get(country, UNMAPPED)


def unmapped_countries(exps: list[dict]) -> list[dict]:
    """The countries that make up the 'unmapped' region, with value and shares on both bases."""
    net, port = {}, {}
    for e in exps:
        if region_of(e) != UNMAPPED:
            continue
        c = e["country"].strip().upper()
        net[c] = net.get(c, ZERO) + e["value"]
        if in_basis(e, "portfolio"):
            port[c] = port.get(c, ZERO) + e["value"]
    net_total, port_total = total(exps, "net_assets"), total(exps, "portfolio")
    rows = [{"country": c, "value": q2(v), "share_of_net_assets": share(v, net_total),
             "portfolio_value": q2(port.get(c, ZERO)), "share_of_portfolio": share(port.get(c, ZERO), port_total)}
            for c, v in net.items()]
    return sorted(rows, key=lambda r: (-abs(r["value"]), r["country"]))


def region_notes(exps: list[dict]) -> list[str]:
    """What a reader must know about the region figures of these exposures."""
    regions()                         # a broken file raises here, before any note is written
    notes = [f"Regions follow tools/lib/{REGIONS_PATH.name}, an editable map based on the MSCI developed/"
             "emerging classification as known in 2025 (frontier and standalone markets are 'other')."]
    if any(region_of(e) == FUND_NOT_LOOKED_THROUGH for e in exps):
        notes.append("Region 'fund_not_looked_through' holds ETFs and funds kept as one line: a fund's country is "
                     "its domicile, not where it invests. Use --look-through for their regions.")
    missing = sorted({e["country"].strip().upper() for e in exps if region_of(e) == UNMAPPED})
    if missing:
        notes.append(f"Countries not in {REGIONS_PATH.name} are in region 'unmapped', not guessed: {missing}.")
    return notes


def bucket(e: dict, dim: str) -> str:
    if dim == "region":
        return region_of(e)
    v = e.get(dim)
    if v:
        return v
    if dim in ("country", "sector"):
        return UNKNOWN if e["kind"] == "position" else NOT_APPLICABLE
    if dim == "tax_wrapper":
        return "unspecified"
    return UNKNOWN


def total(exps: list[dict], basis: str) -> Decimal:
    return sum((e["value"] for e in exps if in_basis(e, basis)), ZERO)


def group(exps: list[dict], dim: str, basis: str) -> dict[str, Decimal]:
    acc: dict[str, Decimal] = {}
    for e in exps:
        if in_basis(e, basis):
            b = bucket(e, dim)
            acc[b] = acc.get(b, ZERO) + e["value"]
    return acc


def weights(exps: list[dict], dim: str) -> list[dict]:
    """Buckets of one dimension with value and share on both bases (net assets and positions only)."""
    net, port = group(exps, dim, "net_assets"), group(exps, dim, "portfolio")
    net_total, port_total = total(exps, "net_assets"), total(exps, "portfolio")
    rows = [{"bucket": b, "value": q2(v), "share_of_net_assets": share(v, net_total),
             "portfolio_value": q2(port.get(b, ZERO)), "share_of_portfolio": share(port.get(b, ZERO), port_total)}
            for b, v in net.items()]
    return sorted(rows, key=lambda r: (-abs(r["value"]), r["bucket"]))


def combined_holdings(exps: list[dict], by: str = "key") -> list[dict]:
    """Positions added up across accounts and funds: direct, indirect (inside funds) and total per holding."""
    port_total, net_total = total(exps, "portfolio"), total(exps, "net_assets")
    acc: dict[str, dict] = {}
    for e in exps:
        if e["kind"] != "position":
            continue
        k = e["key"] if by == "key" else " ".join(e["name"].upper().split())
        h = acc.setdefault(k, {"key": k, "name": None, "symbol": None, "asset_class": e["asset_class"],
                               "direct": ZERO, "indirect": ZERO, "accounts": set(), "via_funds": set(),
                               "not_looked_through": False, "remainder": False})
        if e["origin"] == "direct":
            h["direct"] += e["value"]
            h["accounts"].add(e["account"])
            h["name"], h["symbol"] = e["name"], e["symbol"] or h["symbol"]   # the ledger's own name wins
            h["asset_class"] = e["asset_class"]
            h["not_looked_through"] = h["not_looked_through"] or e["is_fund"]
        else:
            h["indirect"] += e["value"]
            h["via_funds"].add(e["via"])
            h["name"] = h["name"] or e["name"]
            h["symbol"] = h["symbol"] or e["symbol"]
            h["remainder"] = h["remainder"] or e["origin"] == "fund_remainder"
    rows = []
    for h in acc.values():
        tot = h["direct"] + h["indirect"]
        rows.append({
            "key": h["key"], "name": h["name"], "symbol": h["symbol"], "asset_class": h["asset_class"],
            "direct_value": q2(h["direct"]), "indirect_value": q2(h["indirect"]), "total_value": q2(tot),
            "share_of_portfolio": share(tot, port_total), "share_of_net_assets": share(tot, net_total),
            "accounts": sorted(h["accounts"]), "via_funds": sorted(h["via_funds"]),
            "not_looked_through": h["not_looked_through"], "fund_remainder": h["remainder"], "_raw": tot,
        })
    return sorted(rows, key=lambda r: (-r["_raw"], r["key"]))


def to_base(conn: sqlite3.Connection, amount: Decimal, currency: str, on: str) -> Decimal | None:
    """Amount in the base currency with the FX rate of `on` (latest rate on or before it); None if no rate."""
    conv = valuation.convert(conn, amount, currency, valuation.base_currency(conn), on)
    return conv[0] if conv else None


def resolve_account(conn: sqlite3.Connection, ref: str) -> sqlite3.Row | str:
    """Find one account by id, name or 'Institution / Name'. Returns the row, or an error text."""
    rows = conn.execute("SELECT a.*, i.name AS institution FROM accounts a "
                        "JOIN institutions i ON i.id = a.institution_id ORDER BY a.id").fetchall()
    want = ref.strip().lower()
    hits = [r for r in rows if str(r["id"]) == want or r["name"].lower() == want
            or f"{r['institution']} / {r['name']}".lower() == want]
    if len(hits) == 1:
        return hits[0]
    known = [f"{r['id']}: {r['institution']} / {r['name']}" for r in rows]
    return (f"account '{ref}' matches {len(hits)} accounts; use the id" if hits
            else f"account '{ref}' not found") + f" (known: {known})"


# ---------- unrealised gain: price effect and currency effect ----------

GAIN_BASIS = {
    "base_account": "The account is kept in the base currency, so its cost already holds the exchange rate "
                    "paid. Any currency effect is inside the gain and is not shown separately.",
    "split": "Cost converted at the exchange rate of each purchase date (average cost). price_gain is the "
             "gain in the account currency at today's rate; currency_gain is the rest.",
    "price_only": "Price gain only, converted at today's rate. The currency effect is NOT included: the "
                  "cost at purchase-date rates cannot be rebuilt: the trade history does not reproduce the "
                  "position, or an exchange rate for a purchase date is missing (tools/fetch_fx.py --full).",
}


FX_MAX_AGE_DAYS = 7      # a purchase-date rate older than this is not the rate of that purchase


def _rate_on(conn: sqlite3.Connection, amount: Decimal, currency: str, target: str, day: str) -> Decimal | None:
    """`amount` in `target` at the rate of `day`; None when no rate within FX_MAX_AGE_DAYS before it."""
    conv = valuation.convert(conn, amount, currency, target, day)
    if conv is None or valuation._days_between(conv[1], day) > FX_MAX_AGE_DAYS:
        return None
    return conv[0]


def trades_converted(conn: sqlite3.Connection, rows: list[dict], currency: str, target: str,
                     sells: bool = False) -> list[dict]:
    """The trade rows of one account (`import_lots.trades`) with every buy's cost converted to `target` at
    the rate of its booking date, and with `sells=True` every sale's proceeds at the rate of the sale date.
    A buy whose cost or rate is unknown keeps an unknown cost; a free share keeps cost zero. A sale whose
    rate is missing gets amount None and `no_rate: True`."""
    converted = []
    for t in rows:
        t2 = dict(t)
        if t["kind"] == "buy":
            cost = import_lots.buy_cost(t)
            conv = _rate_on(conn, cost, currency, target, t["booked_date"]) \
                if cost is not None and t["currency"] == currency else None
            t2.update(fee=None, fx_rate=None, amount="0", price=None)
            if conv is not None:
                t2.update(amount=str(-conv)) if conv != ZERO else t2.update(price="0")
        elif t["kind"] == "sell" and sells:
            amount = import_lots._dec(t["amount"])
            conv = _rate_on(conn, amount, currency, target, t["booked_date"]) \
                if amount is not None and t["currency"] == currency else None
            t2.update(fee=None, fx_rate=None, amount=None if conv is None else str(conv), no_rate=conv is None)
        converted.append(t2)
    return converted


def _purchase_cost_base(conn: sqlite3.Connection, account_id: int, currency: str, upto: str) -> dict[int, dict]:
    """Replay one account's trades twice with the same average-cost method: once in the account currency
    and once with every buy converted to the base currency at the rate of its booking date.
    Returns {instrument_id: {quantity, cost_local, cost_base}} after the last trade on or before `upto`.
    cost_base is None when it cannot be trusted: a buy without a cost, booked in another currency than the
    account, or without an exchange rate close to its date, or a history the replay cannot follow."""
    rows = import_lots.trades(conn, account_id, upto)
    converted = trades_converted(conn, rows, currency, valuation.base_currency(conn))
    local, problems = import_lots.average_cost(rows)
    in_base, _ = import_lots.average_cost(converted)
    if not local:
        return {}
    broken = {x["instrument_id"] for x in problems if x["problem"] != "buy_without_cost"}
    last = max(local)
    return {i: {"quantity": v["quantity"], "cost_local": v["cost_basis"],
                "cost_base": None if i in broken else in_base[last].get(i, {}).get("cost_basis")}
            for i, v in local[last].items()}


def gain_parts(conn: sqlite3.Connection, lines: list[dict]) -> dict[tuple, dict]:
    """Unrealised gain per position line, keyed by (account_id, instrument_id), in the base currency.

    {"total", "price_gain", "currency_gain", "cost_at_purchase", "basis"}; price_gain + currency_gain
    equals total to the cent. For an account kept in another currency the split is given only when the
    replay of its trades reproduces the stored position (same quantity, same cost to the cent): a position
    that started from an imported snapshot has no purchase dates, so only the price gain is known.
    """
    base = valuation.base_currency(conn)
    out: dict[tuple, dict] = {}
    replays: dict[int, dict] = {}
    for ln in lines:
        if ln["type"] != "position":
            continue
        value, cost_now = ln["value_base"], ln.get("cost_basis_base")
        if value is None or cost_now is None:
            continue
        price_gain = q2(value - cost_now)
        part = {"total": price_gain, "price_gain": None, "currency_gain": None, "cost_at_purchase": None,
                "basis": "base_account"}
        if ln["account_currency"] != base:
            part.update(price_gain=price_gain, basis="price_only")
            acc = ln["account_id"]
            if acc not in replays:
                replays[acc] = _purchase_cost_base(conn, acc, ln["account_currency"], ln["data_date"])
            r = replays[acc].get(ln["instrument_id"])
            if (r and r["cost_base"] is not None and r["cost_local"] is not None
                    and r["quantity"] == ln["quantity"]
                    and abs(r["cost_local"] - ln["cost_basis_local"]) <= valuation.CENT):
                total = q2(value - r["cost_base"])
                part.update(total=total, currency_gain=total - price_gain, basis="split",
                            cost_at_purchase=q2(r["cost_base"]))
        out[(ln["account_id"], ln["instrument_id"])] = part
    return out
