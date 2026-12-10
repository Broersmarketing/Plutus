#!/usr/bin/env python3
"""Allocation on a date: weights by asset class, currency, country, region, sector, account and tax wrapper.

Usage: python tools/allocation.py [--as-of YYYY-MM-DD] [--look-through] [--top N] [--db PATH]
       python tools/allocation.py concentration [--as-of YYYY-MM-DD] [--threshold 0.10] [--db PATH]
       python tools/allocation.py overlap [--as-of YYYY-MM-DD] [--top N] [--db PATH]
       python tools/allocation.py exposure [--country US,NL] [--region north_america] [--sector Technology]
                                  [--currency USD] [--asset-class equity] [--holding ISIN|SYMBOL|NAME]
                                  [--as-of YYYY-MM-DD] [--top N] [--db PATH]

Every bucket is given as a share of (a) total net assets and (b) the invested portfolio (positions only).
Shares are fractions of 1 (0.1234 = 12.34%). --look-through expands ETFs and funds through fund_holdings
(latest as_of on or before the date), so a stock held directly and inside funds is added up across all
accounts. Funds without holdings data stay one line, flagged "not looked through".
Region (by.region) groups countries with tools/lib/regions.json (north_america, europe, japan,
pacific_ex_japan, emerging, other). A country the file does not list is region 'unmapped' and is named under
region_map.unmapped_countries; a fund kept as one line is 'fund_not_looked_through' (its country is a domicile).
'concentration' always looks through and lists holdings above a threshold (--threshold, else targets
dimension 'position' max_value, else 0.10), plus issuer, currency and country shares.
'overlap' always looks through and shows what is held by more than one route: a share held directly and
inside a fund, or inside several funds, with the value per route. For every pair of funds it gives the
overlap by weight: the sum, over the holdings both funds have, of the smaller of the two weights (0 = nothing
in common, 1 = identical). It describes the portfolio; it does not say a fund is redundant.
'exposure' always looks through and adds up everything that matches the filters: "how much of what I hold is
US", "... is Technology in the US", "... is in USD", "... is Acme, directly or inside funds". Values inside
one filter are alternatives (--country US,CA = US or Canada), so give a name holding a comma by ISIN or symbol;
different filters must all hold. Matching ignores case. What sits inside a fund also matches --holding and
--asset-class through the fund itself (--holding WLD, --asset-class etf), and one security is found under
every name it has by its ISIN. A sector is found under its common names (Technology, Information Technology).
Cash, property, cars and debts match on currency and asset class only, manual assets also on their own name;
crypto has no country or sector. An exposure whose attribute is not known may or may not match: a fund without
holdings data, a fund inside a fund (its country is a domicile), a line inside a fund without an ISIN for
--holding, a constituent without a sector, a fund's unlisted remainder, a manual pension or private stake, a
group where a country or sector should be ('EU', 'Europe', 'Diversified') unless that exact group was asked
for. It is never counted in value: it is reported as could_also_match, or
could_also_lower when negative, and the true exposure lies between lower_bound and upper_bound. A filter value
no line has is listed with the values that do exist, so a typo is not mistaken for "no exposure"; a holding
that matches but could not be valued is named under held_but_not_valued. It sizes an exposure; what an event
would do to it is a scenario for tools/stress_test.py.
Output: JSON. Lines that cannot be valued are left out of all totals and listed under "unvalued".
"""
from __future__ import annotations

import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402

DEFAULT_THRESHOLD = Decimal("0.10")


def _public(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def _notes(funds: list[dict], look_through: bool, net_total: Decimal) -> list[str]:
    notes = ["Shares are fractions of 1. 'portfolio' means positions only; 'net assets' means everything "
             "that could be valued, with debts as negative amounts."]
    if net_total <= 0:
        notes.append("Net assets are zero or negative, so shares of net assets are not given.")
    if look_through:
        notes.append("Look-through goes one level deep. Currency of a fund constituent is known only when the "
                     "constituent is itself an instrument in the ledger; otherwise it is 'unknown'.")
        skipped = [f["fund"] for f in funds if not f["looked_through"]]
        if skipped:
            notes.append(f"Not looked through (kept as one line): {sorted(set(skipped))}.")
    elif funds:
        notes.append("Funds are shown as single lines with their listing currency and domicile country; "
                     "use --look-through for the underlying exposure.")
    return notes


def position_thresholds(conn, override: str | None) -> tuple[Decimal, str, dict[str, Decimal]]:
    """Threshold for a single holding: --threshold, else targets('position','*').max_value, else 10%."""
    per_bucket: dict[str, Decimal] = {}
    star = None
    for r in conn.execute("SELECT bucket, max_value FROM targets WHERE dimension = 'position' "
                          "AND max_value IS NOT NULL"):
        if r["bucket"] == "*":
            star = valuation.D(r["max_value"])
        else:
            per_bucket[r["bucket"].upper()] = valuation.D(r["max_value"])
    if override is not None:
        try:
            t = Decimal(override)
        except InvalidOperation:
            db.fail(f"--threshold must be a fraction such as 0.10, got '{override}'")
        if not (Decimal(0) < t < Decimal(1)):
            db.fail("--threshold must be a fraction between 0 and 1 (0.10 = 10%)")
        return t, "argument", {}
    if star is not None:
        return star, "targets (position, *) max_value", per_bucket
    return DEFAULT_THRESHOLD, "default 10%", per_bucket


def concentration(conn, exps: list[dict], threshold_arg: str | None) -> dict:
    threshold, source, per_bucket = position_thresholds(conn, threshold_arg)

    def limit(h: dict) -> Decimal:
        for k in (h["symbol"], h["key"]):
            if k and k.upper() in per_bucket:
                return per_bucket[k.upper()]
        return threshold

    holdings = pc.combined_holdings(exps)
    above = []
    for h in holdings:
        if h["fund_remainder"] or h["share_of_portfolio"] is None:
            continue
        if h["_raw"] / pc.total(exps, "portfolio") > limit(h):
            above.append({**h, "threshold": limit(h)})
    issuers = pc.combined_holdings(exps, by="name")
    issuers = [i for i in issuers if not i["fund_remainder"]]
    issuers_above = [i for i in issuers
                     if i["share_of_portfolio"] is not None and i["_raw"] / pc.total(exps, "portfolio") > threshold]

    def top(dim: str) -> dict:
        rows = pc.weights(exps, dim)
        in_port = sorted((r for r in rows if r["portfolio_value"] != 0),
                         key=lambda r: (-r["portfolio_value"], r["bucket"]))
        return {"largest_in_portfolio": in_port[0]["bucket"] if in_port else None,
                "largest_share_of_portfolio": in_port[0]["share_of_portfolio"] if in_port else None,
                "largest_in_net_assets": rows[0]["bucket"] if rows else None,
                "largest_share_of_net_assets": rows[0]["share_of_net_assets"] if rows else None,
                "buckets": rows}

    return {
        "threshold": threshold, "threshold_source": source,
        "positions_above_threshold": _public(above),
        "largest_positions": _public(holdings[:5]),
        "issuers": {"basis": "holdings with the same name are treated as one issuer; the ledger has no "
                             "issuer identifier, so different securities of one issuer under different "
                             "names are not combined",
                    "above_threshold": _public(issuers_above), "largest": _public(issuers[:5])},
        "currency": top("currency"),
        "country": top("country"),
    }


def overlap(exps: list[dict], funds: list[dict], top: int) -> dict:
    port_total = pc.total(exps, "portfolio")
    routes: dict[str, dict] = {}
    inside: dict[str, dict[str, Decimal]] = {}          # fund -> {holding key: value}
    for e in exps:
        if e["kind"] != "position" or e["origin"] == "fund_remainder" or (e["origin"] == "direct" and e["is_fund"]):
            continue
        route = "held directly" if e["origin"] == "direct" else e["via"]
        h = routes.setdefault(e["key"], {"key": e["key"], "name": e["name"], "symbol": e["symbol"], "by": {}})
        h["by"][route] = h["by"].get(route, Decimal(0)) + e["value"]
        if e["origin"] == "direct":
            h["name"], h["symbol"] = e["name"], e["symbol"] or h["symbol"]
        else:
            inside.setdefault(e["via"], {})
            inside[e["via"]][e["key"]] = inside[e["via"]].get(e["key"], Decimal(0)) + e["value"]
    rows = []
    for h in routes.values():
        if len(h["by"]) < 2:
            continue
        tot = sum(h["by"].values(), Decimal(0))
        rows.append({"key": h["key"], "name": h["name"], "symbol": h["symbol"], "total_value": valuation.q2(tot),
                     "share_of_portfolio": pc.share(tot, port_total), "routes": len(h["by"]),
                     "by_route": [{"via": k, "value": valuation.q2(v)}
                                  for k, v in sorted(h["by"].items(), key=lambda kv: (-kv[1], kv[0]))], "_raw": tot})
    rows.sort(key=lambda r: (-r["_raw"], r["key"]))
    fund_value: dict[str, Decimal] = {}
    for f in funds:
        if f["looked_through"]:
            fund_value[f["fund"]] = fund_value.get(f["fund"], Decimal(0)) + f["value"]
    names = sorted(n for n in fund_value if fund_value[n] > 0 and n in inside)
    pairs = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            common = set(inside[a]) & set(inside[b])
            weight = sum((min(inside[a][k] / fund_value[a], inside[b][k] / fund_value[b]) for k in common),
                         Decimal(0))
            pairs.append({"fund_a": a, "fund_b": b, "overlap_by_weight": weight.quantize(pc.SHARE_Q),
                          "holdings_in_common": len(common)})
    pairs.sort(key=lambda r: (-r["overlap_by_weight"], r["fund_a"], r["fund_b"]))
    return {"held_by_more_than_one_route": _public(rows if top <= 0 else rows[:top]),
            "held_by_more_than_one_route_count": len(rows),
            "value_held_by_more_than_one_route": valuation.q2(sum((r["_raw"] for r in rows), Decimal(0))),
            "fund_pairs": pairs,
            "overlap_definition": "sum over the holdings two funds share of the smaller of the two weights; "
                                  "weights are shares of each fund's own value"}


EXPOSURE_FILTERS = ("country", "region", "sector", "currency", "asset_class", "holding")
# attribute values that say "not known": such an exposure could match a filter, or not
NOT_KNOWN = {pc.UNKNOWN, pc.FUND_NOT_LOOKED_THROUGH, pc.UNMAPPED}
# what issuer files write where a line has no one sector: a basket that may hold the sector asked for
PLACEHOLDER_SECTORS = {"DIVERSIFIED", "OTHER", "OTHERS", "MISC", "MISCELLANEOUS", "MULTI-SECTOR", "MULTI SECTOR",
                       "CASH", "DERIVATIVES", "CASH AND/OR DERIVATIVES", "N/A", "NA", "N.A.", "NONE", "UNKNOWN",
                       "UNCLASSIFIED", "NOT CLASSIFIED", "UNASSIGNED", "-", "--"}
# one sector under the names data sources give it (GICS and the common alternatives)
SECTOR_ALIASES = [{"TECHNOLOGY", "INFORMATION TECHNOLOGY", "IT"}, {"FINANCIALS", "FINANCIAL", "FINANCIAL SERVICES"},
                  {"HEALTH CARE", "HEALTHCARE"}, {"COMMUNICATION SERVICES", "COMMUNICATION", "COMMUNICATIONS",
                                                  "TELECOMMUNICATIONS", "TELECOMMUNICATION SERVICES"},
                  {"CONSUMER DISCRETIONARY", "CONSUMER CYCLICAL"}, {"CONSUMER STAPLES", "CONSUMER DEFENSIVE"},
                  {"MATERIALS", "BASIC MATERIALS"}]
# manual assets that hold something unknown, unlike a house or a car
OPEN_MANUAL_CLASSES = {"pension", "private_investment", "other"}


def _sector_names(wanted: set[str]) -> set[str]:
    return set(wanted).union(*(group for group in SECTOR_ALIASES if group & wanted))


def _clean(value) -> str:
    return " ".join(str(value or "").upper().split())


def _holding_names(names: tuple) -> set[str]:
    """What --holding is compared with: the ISIN (or name key), the symbol and the name, upper-cased."""
    return {_clean(n) for n in names} - {""}


def fund_identities(lines: list[dict]) -> dict[int, dict]:
    """The funds valued on the date, by instrument: their names and asset class. What is inside an ETF is in
    that ETF, so --holding WLD and --asset-class etf still find it after look-through."""
    return {ln["instrument_id"]: {"names": _holding_names((ln.get("isin"), ln.get("symbol"), ln.get("instrument"))),
                                  "asset_class": _clean(ln["asset_class"])}
            for ln in lines if ln["type"] == "position" and ln["asset_class"] in pc.FUND_CLASSES
            and ln["value_base"] is not None}


def _unvalued_exposure(ln: dict) -> dict:
    """A line that could not be valued, shaped like an exposure, so filters can say it matches."""
    is_pos = ln["type"] == "position"
    return {"kind": ln["type"], "origin": "direct", "via": None, "value": None, "label": ln["label"],
            "is_liability": ln["is_liability"],
            "missing": ln["missing"], "key": ln.get("isin") or ln.get("instrument") or ln["label"],
            "name": ln.get("instrument") or ln["label"], "symbol": ln.get("symbol"),
            "asset_class": ln["asset_class"], "currency": ln["currency"], "country": ln.get("country"),
            "sector": ln.get("sector"), "is_fund": is_pos and ln["asset_class"] in pc.FUND_CLASSES}


def _is_basket(e: dict) -> bool:
    """A line whose contents are not known here: a fund kept as one line, a fund inside a fund (look-through
    goes one level deep, and its country is a domicile) or the unlisted rest of a fund."""
    if e.get("is_fund") or e["origin"] == "fund_remainder":
        return True
    held_class = _clean(e["asset_class"])
    return e["origin"] == "indirect" and any(word in held_class for word in ("FUND", "ETF", "TRUST", "FONDS"))


def _dim_verdict(e: dict, dim: str, wanted: set[str], fund: dict | None) -> str:
    """'yes', 'no' or 'unknown' for one exposure against one filter."""
    if fund is not None and ((dim == "holding" and fund["names"] & wanted)
                             or (dim == "asset_class" and fund["asset_class"] in wanted)):
        return "yes"                     # it sits in the fund the filter names
    names = _holding_names((e["key"], e["symbol"], e["name"]))
    if e["kind"] != "position":          # cash, property, debts: a currency and a class, no country or sector
        if dim in ("currency", "asset_class"):
            return "yes" if _clean(e[dim]) in wanted else "no"
        if e["kind"] != "manual":
            return "no"
        if dim == "holding" and names & wanted:
            return "yes"                 # a manual asset by its own name
        if e["is_liability"] or e["asset_class"] not in OPEN_MANUAL_CLASSES:
            return "no"
        if dim == "holding" and e["asset_class"] == "private_investment":
            return "no"                  # it is itself one holding, and not this one
        return "unknown"                 # a pension or private stake: where its money is, is not recorded
    if _is_basket(e):
        if e["origin"] != "fund_remainder" and ((dim == "holding" and names & wanted)
                                                or (dim == "asset_class" and _clean(e["asset_class"]) in wanted)):
            return "yes"                 # the fund itself
        return "unknown"
    if dim == "holding":
        if names & wanted:
            return "yes"
        # a line inside a fund with no ISIN cannot be told from the holding asked for: it may be that one
        return "unknown" if e["origin"] == "indirect" and not e.get("has_isin") else "no"
    if dim in ("country", "region", "sector") and e["asset_class"] == "crypto":
        return "no"                      # a coin has no issuer country or sector: not unknown, it has none
    value = pc.bucket(e, dim)
    if _clean(value) in {k.upper() for k in NOT_KNOWN}:
        return "unknown"
    if _clean(value) in wanted:
        return "yes"
    if ((dim == "country" and (_clean(value) not in pc.ISO_COUNTRIES or _clean(value) == "NA"))
            or (dim == "sector" and _clean(value) in PLACEHOLDER_SECTORS)):
        return "unknown"                 # 'EU', 'Europe', 'Diversified': a group that may hold what was asked
    return "no"


def _shown(e: dict, dim: str) -> str | None:
    """The value of one dimension as the ledger spells it, when this line really has one."""
    if e["kind"] != "position":
        return e[dim] if dim in ("currency", "asset_class") else None
    if e["origin"] == "fund_remainder":
        return None
    if _is_basket(e):
        return e["asset_class"] if dim == "asset_class" else None
    if dim in ("country", "region", "sector") and e["asset_class"] == "crypto":
        return None
    value = pc.bucket(e, dim)
    return None if _clean(value) in {k.upper() for k in NOT_KNOWN} or value == pc.NOT_APPLICABLE else value


def exposure(exps: list[dict], filters: dict[str, set[str]], top: int, lines: list[dict]) -> dict:
    port_total, net_total = pc.total(exps, "portfolio"), pc.total(exps, "net_assets")
    funds = fund_identities(lines)
    unvalued = [_unvalued_exposure(ln) for ln in lines if ln["value_base"] is None]
    known_values: dict[str, dict[str, str]] = {}          # dim -> {upper-cased: as spelled in the ledger}
    for dim in filters:
        if dim != "holding":
            known_values[dim] = {_clean(v): v for e in (*exps, *unvalued) if (v := _shown(e, dim))}
    if "asset_class" in known_values:
        known_values["asset_class"].update({f["asset_class"]: f["asset_class"].lower() for f in funds.values()})
    not_found = {dim: sorted(v for v in wanted if not ((_sector_names({v}) if dim == "sector" else {v})
                                                       & set(known_values[dim])))
                 for dim, wanted in filters.items() if dim != "holding"}
    effective = dict(filters)            # what is compared: one sector under each of its names, one security by ISIN
    if "sector" in filters:
        effective["sector"] = _sector_names(filters["sector"])
    if "holding" in filters:
        held = [e for e in (*exps, *unvalued)
                if e["kind"] in ("position", "manual") and e["origin"] != "fund_remainder"]
        seen = set().union(*(_holding_names((e["key"], e["symbol"], e["name"])) for e in held),
                           *(f["names"] for f in funds.values()))
        not_found["holding"] = sorted(v for v in filters["holding"] if v not in seen)
        effective["holding"] = filters["holding"] | {
            _clean(e["key"]) for e in held if e["kind"] == "position" and not _is_basket(e)
            and (e["origin"] == "direct" or e.get("has_isin"))
            and _holding_names((e["key"], e["symbol"], e["name"])) & filters["holding"]}
    not_found = {k: v for k, v in not_found.items() if v}

    def verdicts(e: dict) -> dict[str, str]:
        fund = funds.get(e.get("via_id")) if e["origin"] != "direct" else None
        return {dim: _dim_verdict(e, dim, wanted, fund) for dim, wanted in effective.items()}

    matched: dict[str, list[dict]] = {"yes": [], "unknown": []}
    not_known: dict[int, list[str]] = {}
    for e in exps:
        found = verdicts(e)
        if "no" in found.values():
            continue
        unknown = [d for d, v in found.items() if v == "unknown"]
        matched["unknown" if unknown else "yes"].append(e)
        not_known[id(e)] = unknown
    held_not_valued = [{"label": u["label"], "missing": u["missing"]} for u in unvalued
                       if "no" not in verdicts(u).values()]

    def block(basis: str, total: Decimal) -> dict:
        yes = sum((e["value"] for e in matched["yes"] if pc.in_basis(e, basis)), Decimal(0))
        maybe = [e["value"] for e in matched["unknown"] if pc.in_basis(e, basis)]
        more = sum((v for v in maybe if v > 0), Decimal(0))     # a negative unknown (a fund's margin line) can only
        less = sum((v for v in maybe if v < 0), Decimal(0))     # lower the figure, so it moves the other bound
        return {"value": valuation.q2(yes), "share": pc.share(yes, total),
                "could_also_match": valuation.q2(more), "could_also_lower": valuation.q2(less),
                "lower_bound": valuation.q2(yes + less), "upper_bound": valuation.q2(yes + more),
                "upper_bound_share": pc.share(yes + more, total)}

    routes: dict[str, dict[str, Decimal]] = {"portfolio": {}, "net_assets": {}}
    rows: dict[str, dict] = {}
    for e in matched["yes"]:
        route = "held directly" if e["origin"] == "direct" else e["via"]
        for basis, acc in routes.items():
            if pc.in_basis(e, basis):
                acc[route] = acc.get(route, Decimal(0)) + e["value"]
        if e["kind"] != "position":
            continue
        h = rows.setdefault(e["key"], {"key": e["key"], "name": e["name"], "symbol": e["symbol"],
                                       "direct": Decimal(0), "indirect": Decimal(0), "via_funds": set()})
        if e["origin"] == "direct":
            h["direct"] += e["value"]
            h["name"], h["symbol"] = e["name"], e["symbol"] or h["symbol"]
        else:
            h["indirect"] += e["value"]
            h["via_funds"].add(e["via"])
    holdings = sorted(({"key": h["key"], "name": h["name"], "symbol": h["symbol"],
                        "direct_value": valuation.q2(h["direct"]), "indirect_value": valuation.q2(h["indirect"]),
                        "total_value": valuation.q2(h["direct"] + h["indirect"]),
                        "share_of_portfolio": pc.share(h["direct"] + h["indirect"], port_total),
                        "via_funds": sorted(h["via_funds"]), "_raw": h["direct"] + h["indirect"]}
                       for h in rows.values()), key=lambda r: (-r["_raw"], r["key"]))
    maybe = sorted(({"name": e["name"], "via": e["via"] or "held directly", "value": valuation.q2(e["value"]),
                     "not_known": not_known[id(e)], "_raw": e["value"]}
                    for e in matched["unknown"]), key=lambda r: (-r["_raw"], r["name"]))
    cut = (lambda xs: xs) if top <= 0 else (lambda xs: xs[:top])
    return {
        "filters": {d: sorted(v) for d, v in filters.items()},
        "filter_values_not_found": not_found,
        "held_but_not_valued": held_not_valued,
        "values_in_ledger": {d: sorted(known_values[d].values()) for d in {*not_found, "sector"} if d in known_values},
        "exposure": {"portfolio": block("portfolio", port_total), "net_assets": block("net_assets", net_total)},
        "by_route": {basis: [{"via": k, "value": valuation.q2(v)}
                             for k, v in sorted(acc.items(), key=lambda kv: (-kv[1], kv[0]))]
                     for basis, acc in routes.items()},
        "holdings": _public(cut(holdings)), "holdings_count": len(holdings),
        "could_also_match": _public(cut(maybe)), "could_also_match_count": len(maybe),
        "definitions": {
            "value": "sum of everything known to match every filter, after looking inside funds",
            "could_also_match": "exposures whose attribute for a filter is not known (see not_known): they may "
                                "or may not match",
            "could_also_lower": "the negative ones among those (a fund's margin or cash line, for example)",
            "lower_bound / upper_bound": "the least and the most the exposure can be with the data held: value + "
                                         "could_also_lower, value + could_also_match",
            "by_route": "the matched value per route (held directly, or the fund it sits in), on each basis",
            "holding / asset_class": "an exposure inside a fund also matches when the fund itself is the holding "
                                     "or has the asset class asked for",
            "share": "fraction of the basis total (portfolio = positions only; net_assets = everything, debts "
                     "negative)"},
    }


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("command", nargs="?", default="weights",
                   choices=["weights", "concentration", "overlap", "exposure"])
    p.add_argument("--as-of", default=db.today(), help="valuation date (default: today)")
    p.add_argument("--look-through", action="store_true", help="expand ETFs/funds into their holdings")
    p.add_argument("--top", type=int, default=10, help="number of top holdings to list (0 = all)")
    p.add_argument("--threshold", help="concentration: flag holdings above this fraction of the portfolio")
    for dim in EXPOSURE_FILTERS:
        p.add_argument(f"--{dim.replace('_', '-')}", dest=dim, metavar="A,B",
                       help=f"exposure: {dim.replace('_', ' ')} to add up (comma-separated alternatives)")
    args = p.parse_args()
    filters = {dim: {" ".join(v.upper().split()) for v in getattr(args, dim).split(",") if v.strip()}
               for dim in EXPOSURE_FILTERS if getattr(args, dim)}
    try:
        date.fromisoformat(args.as_of)
    except ValueError:
        db.fail(f"--as-of must be YYYY-MM-DD, got {args.as_of!r}")
    if args.command == "exposure":
        if not all(filters.values()):
            db.fail("a filter needs at least one value")
        if not filters:
            db.fail("exposure needs at least one filter: --country, --region, --sector, --currency, "
                    "--asset-class or --holding")
        if "region" in filters:
            try:
                buckets = {b.upper() for b in pc.regions()["buckets"]}
            except ValueError as e:
                db.fail(str(e))
            wrong = sorted(filters["region"] - buckets)
            if wrong:
                db.fail(f"unknown region {wrong}; regions are {pc.regions()['buckets']}")
    elif filters:
        db.fail("--country, --region, --sector, --currency, --asset-class and --holding belong to 'exposure'")
    conn = db.connect(args.db)
    lines = valuation.holdings(conn, args.as_of)
    look = args.look_through or args.command in ("concentration", "overlap", "exposure")
    exps, funds = pc.exposures(conn, lines, args.as_of, look_through=look)
    net_total, port_total = pc.total(exps, "net_assets"), pc.total(exps, "portfolio")
    out = {
        "as_of": args.as_of,
        "base_currency": db.base_currency(conn),
        "look_through": look,
        "net_assets": valuation.q2(net_total),
        "portfolio_value": valuation.q2(port_total),
    }
    if args.command == "concentration":
        out.update(concentration(conn, exps, args.threshold))
    elif args.command == "overlap":
        out.update(overlap(exps, funds, args.top))
    elif args.command == "exposure":
        out.update(exposure(exps, filters, args.top, lines))
    else:
        holdings = pc.combined_holdings(exps)
        try:
            pc.regions()
            region_error = None
        except ValueError as e:              # a broken regions.json must not take the other dimensions down
            region_error = str(e)
        out["by"] = {dim: pc.weights(exps, dim) for dim in pc.DIMENSIONS
                     if not (dim == "region" and region_error)}
        region_map = {"file": f"tools/lib/{pc.REGIONS_PATH.name}"}
        if region_error:
            region_map["error"] = region_error
        else:
            region_map.update(source=pc.regions()["source"], buckets=pc.regions()["buckets"],
                              unmapped_countries=pc.unmapped_countries(exps))
        out["region_map"] = region_map
        out["holdings_count"] = len(holdings)
        out["top_holdings"] = _public(holdings if args.top <= 0 else holdings[:args.top])
    out["funds"] = funds
    out["unvalued"] = pc.unvalued(lines)
    out["stale"] = pc.stale(lines)
    out["complete"] = not out["unvalued"]
    out["notes"] = _notes(funds, look, net_total)
    if args.command == "weights":
        out["notes"] += ([f"Region weights are not given: {region_error}"] if region_error
                         else pc.region_notes(exps))
    if args.command == "exposure":
        if out["could_also_match_count"]:
            out["notes"].append("Part of the holdings could match or not (could_also_match): the exposure lies "
                                "between exposure.*.lower_bound and exposure.*.upper_bound.")
        if out["held_but_not_valued"]:
            out["notes"].append("Holdings that match could not be valued and are in no figure: see "
                                "held_but_not_valued.")
        if out["filter_values_not_found"]:
            out["notes"].append("No holding has some of the filter values (filter_values_not_found); the values "
                                "the ledger does have are in values_in_ledger. Check the spelling before reading "
                                "a zero as 'no exposure'.")
        out["notes"].append("This sizes what is held. What an event would do to it is a scenario: "
                            "tools/stress_test.py with --shock.")
    if out["unvalued"]:
        out["notes"].append("Some holdings could not be valued and are missing from every total and share.")
    db.emit(out)


if __name__ == "__main__":
    main()
