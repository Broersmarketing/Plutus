#!/usr/bin/env python3
"""Stress test: apply a hypothetical scenario to today's holdings and show what net worth would be.

Usage: python tools/stress_test.py --list
       python tools/stress_test.py --scenario equities_down_30 [--look-through] [--monthly-spending 2500]
       python tools/stress_test.py --shock asset_class:equity=-0.3 --shock currency:USD=-0.15
       Common options: [--as-of YYYY-MM-DD] [--scenarios-file PATH] [--db PATH]
A shock is dimension:bucket=fraction (-0.3 or -30%). Dimensions: asset_class, currency (move against the
base currency), country, sector, instrument (symbol or ISIN). --shock can be repeated and can be added to
a named scenario (a custom shock replaces the scenario's shock on the same bucket).
How shocks combine on one holding: asset_class, country and sector shocks multiply; an instrument shock
replaces them; a currency shock multiplies on top. --look-through splits ETFs and funds into their
recorded constituents (fund_holdings) so country, sector, asset-class and instrument shocks reach them.
Output: JSON model result. Net worth before and after, loss by asset class and by position, holdings no
shock touched, shocks that matched nothing, and liquid cash in months of spending. Scenarios are
hypothetical what-ifs, not forecasts and not replays of historical events.

Mix: --mix asset_class:equity=0.7,bond=0.2,cash=0.1 [--mix-basis financial|portfolio] builds a hypothetical
portfolio worth today's value of the basis (financial, the default = positions plus cash in asset accounts;
portfolio = positions only; the same definitions as tools/drift.py) split by those weights, and applies the
same --scenario / --shock to it. Only asset_class shocks can reach a mix; the others are listed under
not_applicable_to_mix. For comparison the same shocks are applied to today's actual holdings of that basis.
Weights are fractions that add up to 1 (within 0.001); classes are instrument asset classes or cash.
"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.instrument import ASSET_CLASSES  # noqa: E402
from tools.lib.cashflow_core import LIQUID_KINDS  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402

ZERO = Decimal("0")
ONE = Decimal("1")
DIMENSIONS = ("asset_class", "currency", "country", "sector", "instrument")
FUND_CLASSES = ("etf", "fund")
SCENARIOS_PATH = Path(__file__).resolve().parent / "lib" / "quant_scenarios.json"
COMBINE_RULE = ("asset_class, country and sector shocks multiply on a holding; an instrument shock replaces "
                "them; a currency shock multiplies on top")
MIX_BASES = ("financial", "portfolio")
MIX_CLASSES = (*ASSET_CLASSES, "cash")          # what a position or a cash balance in an asset account can be
MIX_TOLERANCE = Decimal("0.001")


def norm(dimension: str, bucket: str) -> str:
    bucket = bucket.strip()
    return bucket.lower() if dimension in ("asset_class", "sector") else bucket.upper()


def make_shock(dimension: str, bucket: str, value, origin: str) -> dict:
    """Validate one shock. Raises ValueError with a readable message."""
    if dimension not in DIMENSIONS:
        raise ValueError(f"unknown dimension '{dimension}' (use one of: {', '.join(DIMENSIONS)})")
    if not str(bucket).strip():
        raise ValueError(f"empty bucket in {dimension} shock")
    text = str(value).strip()
    try:
        shock = Decimal(text[:-1]) / 100 if text.endswith("%") else Decimal(text)
    except InvalidOperation:
        raise ValueError(f"shock value '{value}' is not a number") from None
    if not shock.is_finite() or shock < -ONE:
        raise ValueError(f"shock {value} on {dimension}:{bucket} is below -1 (a holding cannot lose more than 100%)")
    return {"dimension": dimension, "bucket": str(bucket).strip(), "key": (dimension, norm(dimension, str(bucket))),
            "shock": shock, "origin": origin, "matched_value": ZERO}


def parse_shock(text: str) -> dict:
    """'asset_class:equity=-0.3' -> shock dict."""
    head, sep, value = text.rpartition("=")
    dimension, sep2, bucket = head.partition(":")
    if not sep or not sep2:
        raise ValueError(f"cannot read shock '{text}'; expected dimension:bucket=value, e.g. asset_class:equity=-0.3")
    return make_shock(dimension.strip(), bucket, value, "custom")


def load_scenarios(path: Path | str = SCENARIOS_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)["scenarios"]


def build_shocks(scenario: dict | None, custom: list[dict]) -> dict:
    """One shock per (dimension, bucket); custom shocks replace scenario shocks on the same bucket."""
    shocks: dict[tuple, dict] = {}
    for s in (scenario or {}).get("shocks", []):
        sh = make_shock(s["dimension"], s["bucket"], s["shock"], "scenario")
        shocks[sh["key"]] = sh
    for sh in custom:
        shocks[sh["key"]] = sh
    return shocks


def fund_slices(conn, instrument_id: int, as_of: str) -> tuple[str, list] | None:
    """Latest look-through snapshot of a fund on or before as_of: (date, rows) or None."""
    d = conn.execute(
        "SELECT MAX(as_of) AS d FROM fund_holdings WHERE fund_instrument_id = ? AND as_of <= ?",
        (instrument_id, as_of),
    ).fetchone()["d"]
    if d is None:
        return None
    rows = conn.execute(
        "SELECT * FROM fund_holdings WHERE fund_instrument_id = ? AND as_of = ? ORDER BY constituent_key",
        (instrument_id, d),
    ).fetchall()
    return d, rows


def _ids(*values) -> set[str]:
    return {str(v).strip().upper() for v in values if v}


def line_slices(conn, line: dict, as_of: str, look_through: bool) -> tuple[list[dict], dict | None]:
    """Split a holding into exposure slices (weights sum to 1). Returns (slices, look-through info)."""
    is_fund = line["type"] == "position" and line["asset_class"] in FUND_CLASSES
    whole = {
        "weight": ONE,
        "asset_class": line["asset_class"],
        # a fund's own country is its domicile, not its exposure, so it never matches a country shock
        "country": None if is_fund else line.get("country"),
        "sector": None if is_fund else line.get("sector"),
        "ids": set(),
    }
    if not (is_fund and look_through):
        return [whole], None
    found = fund_slices(conn, line["instrument_id"], as_of)
    if found is None:
        return [whole], {"label": line["label"], "status": "no fund_holdings on or before the valuation date"}
    data_date, rows = found
    slices, total = [], ZERO
    for r in rows:
        w = valuation.D(r["weight"])
        total += w
        slices.append({
            "weight": w,
            "asset_class": r["asset_class"] or line["asset_class"],
            "country": r["country"],
            "sector": r["sector"],
            "ids": _ids(r["constituent_isin"], r["constituent_key"]),
        })
    info = {"label": line["label"], "status": "ok", "data_date": data_date, "constituents": len(rows),
            "weight_covered": total}
    if total < ONE:
        slices.append({**whole, "weight": ONE - total})
    elif total > ONE:
        for sl in slices:                      # never let a fund count for more than its own value
            sl["weight"] = sl["weight"] / total
        if total > Decimal("1.005"):
            info["status"] = "weights add up to more than 1; scaled down to 1"
    return slices, info


def apply_scenario(conn, lines: list[dict], shocks: dict, as_of: str, base: str, look_through: bool) -> dict:
    """Shock every valued line. Returns rows per position plus totals; all money in Decimal."""
    covered, not_covered, look_info = [], [], []
    by_class: dict[str, dict] = {}
    cash_before = cash_after = ZERO
    total_loss = ZERO

    # An instrument shock may be given as symbol or ISIN; let it match under either name, so that
    # "instrument:ACME" also finds ACME inside a fund where only the ISIN is recorded.
    by_ident: dict[str, dict] = {}
    for key, sh in shocks.items():
        if key[0] != "instrument":
            continue
        by_ident.setdefault(key[1], sh)
        for r in conn.execute("SELECT symbol, isin FROM instruments WHERE UPPER(symbol) = ? OR UPPER(isin) = ?",
                              (key[1], key[1])):
            for ident in _ids(r["symbol"], r["isin"]):
                by_ident.setdefault(ident, sh)

    def lookup(dimension: str, bucket) -> dict | None:
        return shocks.get((dimension, norm(dimension, bucket))) if bucket else None

    for ln in lines:
        before = ln["value_base"]
        if before is None:
            continue
        applied: dict[tuple, Decimal] = {}  # shock key -> share of the holding it touched

        def touch(sh: dict, weight: Decimal) -> Decimal:
            applied[sh["key"]] = applied.get(sh["key"], ZERO) + weight
            return ONE + sh["shock"]

        own = None
        for ident in sorted(_ids(ln.get("symbol"), ln.get("isin"))) if ln["type"] == "position" else ():
            own = own or by_ident.get(ident)
        if own is not None:
            price_factor, info = touch(own, ONE), None
        else:
            slices, info = line_slices(conn, ln, as_of, look_through)
            price_factor = ZERO
            for sl in slices:
                inst = next((by_ident[i] for i in sorted(sl["ids"]) if i in by_ident), None)
                if inst is not None:
                    f = touch(inst, sl["weight"])
                else:
                    f = ONE
                    for dim in ("asset_class", "country", "sector"):
                        sh = lookup(dim, sl[dim])
                        if sh is not None:
                            f *= touch(sh, sl["weight"])
                price_factor += sl["weight"] * f
        if info is not None:
            look_info.append(info)
        fx = lookup("currency", ln["currency"])
        factor = price_factor * (touch(fx, ONE) if fx is not None else ONE)

        after = valuation.q2(before * factor)
        loss = before - after
        total_loss += loss
        bucket = by_class.setdefault(ln["asset_class"], {"before": ZERO, "after": ZERO, "loss": ZERO})
        bucket["before"] += before
        bucket["after"] += after
        bucket["loss"] += loss
        if ln["asset_class"] == "cash" and not ln["is_liability"] and ln.get("account_kind") in LIQUID_KINDS:
            cash_before += before
            cash_after += after
        row = {
            "label": ln["label"],
            "account": f"{ln['institution']} / {ln['account']}",
            "type": ln["type"],
            "asset_class": ln["asset_class"],
            "currency": ln["currency"],
            "data_date": ln["data_date"],
            "price_date": ln.get("price_date"),
            "before": before,
        }
        if not applied:
            not_covered.append(row)
            continue
        for key, weight in applied.items():
            shocks[key]["matched_value"] += abs(before) * min(weight, ONE)
        row.update({
            "after": after,
            "loss": loss,
            "change_pct": round(float(factor - ONE) * 100, 2),
            "looked_through": bool(info and info["status"] != "no fund_holdings on or before the valuation date"),
            "shocks_applied": [
                {"dimension": k[0], "bucket": shocks[k]["bucket"], "shock": shocks[k]["shock"],
                 "share_of_holding": w.quantize(Decimal("0.0001"))}
                for k, w in applied.items()
            ],
        })
        covered.append(row)

    covered.sort(key=lambda r: (-r["loss"], r["label"]))
    not_covered.sort(key=lambda r: (-abs(r["before"]), r["label"]))
    return {
        "positions": covered,
        "not_covered": not_covered,
        "by_asset_class": dict(sorted(by_class.items(), key=lambda kv: (-kv[1]["loss"], kv[0]))),
        "total_loss": total_loss,
        "cash_before": cash_before,
        "cash_after": cash_after,
        "look_through": look_info,
    }


def scenario_warnings(lines: list[dict], shocks: dict, res: dict, look_through: bool,
                      has_unvalued: bool, has_stale: bool) -> list[str]:
    """What a reader must know about a run of apply_scenario on these lines."""
    warnings = []
    funds_held = [ln["label"] for ln in lines if ln["type"] == "position" and ln["asset_class"] in FUND_CLASSES]
    needs_look = any(k[0] in ("country", "sector") for k in shocks)
    if needs_look and funds_held and not look_through:
        warnings.append("country/sector shocks do not reach ETFs and funds without --look-through: "
                        + ", ".join(sorted(set(funds_held))))
    for info in res["look_through"]:
        if info["status"] != "ok":
            warnings.append(f"look-through {info['label']}: {info['status']}")
        elif info["weight_covered"] < Decimal("0.995"):
            warnings.append(f"look-through {info['label']}: constituents cover only "
                            f"{float(info['weight_covered']) * 100:.1f}% of the fund; the rest is treated as the fund itself")
    if has_unvalued:
        warnings.append("some holdings have no value (missing price or FX rate) and are left out of the test")
    if has_stale:
        warnings.append("some holdings are valued on stale data; see 'stale'")
    if not lines:
        warnings.append("the ledger has no holdings on this date")
    return warnings


# ---------- a hypothetical mix ----------

def parse_mix(text: str) -> dict[str, Decimal]:
    """'asset_class:equity=0.7,bond=0.2,cash=0.1' -> {class: weight}. Raises ValueError with a readable message."""
    head, sep, body = text.partition(":")
    if not sep or head.strip().lower() != "asset_class":
        raise ValueError("--mix must look like asset_class:equity=0.7,bond=0.2,cash=0.1 "
                         "(a mix is given by asset class only)")
    weights: dict[str, Decimal] = {}
    for part in body.split(","):
        name, eq, value = part.partition("=")
        name = name.strip().lower()
        if not eq or not name or not value.strip():
            raise ValueError(f"cannot read '{part.strip()}' in --mix; expected class=fraction, e.g. equity=0.7")
        if name not in MIX_CLASSES:
            raise ValueError(f"asset class '{name}' cannot be part of a mix; use one of: {', '.join(MIX_CLASSES)} "
                             "(the financial and portfolio bases hold positions and cash only)")
        if name in weights:
            raise ValueError(f"asset class '{name}' appears twice in --mix")
        try:
            w = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError(f"weight '{value.strip()}' for {name} is not a fraction; write 0.7 for 70%") from None
        if not w.is_finite() or w < ZERO or w > ONE:
            raise ValueError(f"weight {value.strip()} for {name} must be a fraction between 0 and 1")
        weights[name] = w
    total = sum(weights.values(), ZERO)
    if abs(total - ONE) > MIX_TOLERANCE:
        raise ValueError(f"--mix weights add up to {total}, not 1 (allowed difference {MIX_TOLERANCE})")
    return weights


def mix_result(weights: dict[str, Decimal], value: Decimal, shocks: dict) -> dict:
    """Split `value` by the weights (scaled to add up to exactly 1), rounded to cents that add up to `value`,
    and apply each class's asset_class shock. Other dimensions cannot reach a mix."""
    wsum = sum(weights.values(), ZERO)
    before = {c: valuation.q2(value * w / wsum) for c, w in weights.items()}
    notes = []
    if wsum != ONE:
        notes.append(f"The weights add up to {wsum}; every part is scaled by the same factor so the parts add up "
                     "to the value of the basis.")
    diff = valuation.q2(value) - sum(before.values(), ZERO)
    if diff != ZERO:
        touched = pc.settle_rounding(before, diff)
        notes.append(f"Rounding the mix to cents left a difference of {diff}; it was put on the largest part "
                     f"({', '.join(touched)}) so the parts add up exactly.")
    by_class, total_loss = {}, ZERO
    for c, w in weights.items():
        sh = shocks.get(("asset_class", c))
        after = valuation.q2(before[c] * (ONE + sh["shock"])) if sh else before[c]
        loss = before[c] - after
        total_loss += loss
        by_class[c] = {"weight": w, "before": before[c], "shock": sh["shock"] if sh else None,
                       "after": after, "loss": loss}
    return {"by_asset_class": dict(sorted(by_class.items(), key=lambda kv: (-kv[1]["loss"], kv[0]))),
            "loss": total_loss, "notes": notes}


def _pct(loss: Decimal, before: Decimal) -> float | None:
    return round(float(loss / before) * 100, 2) if before > ZERO else None


def run_mix(conn, args, scenario: dict | None, shocks: dict, weights: dict[str, Decimal],
            lines: list[dict], base: str) -> dict:
    basis = args.mix_basis or "financial"
    basis_lines = [ln for ln in lines if pc.line_in_basis(ln, basis)]
    value = sum((ln["value_base"] for ln in basis_lines if ln["value_base"] is not None), ZERO)
    if value < ZERO:
        db.fail(f"the {basis} basis is worth {valuation.q2(value)} on {args.as_of}; a mix needs a value of 0 or more")
    hyp = mix_result(weights, value, shocks)
    res = apply_scenario(conn, basis_lines, shocks, args.as_of, base, args.look_through)   # the normal path
    unvalued, stale = pc.unvalued(basis_lines), pc.stale(basis_lines)

    not_applicable = [f"{s['dimension']}:{s['bucket']}" for s in shocks.values() if s["dimension"] != "asset_class"]
    in_mix = {c for c, w in weights.items() if w > ZERO}
    warnings = scenario_warnings(basis_lines, shocks, res, args.look_through, bool(unvalued), bool(stale))
    if len(not_applicable) == len(shocks):
        warnings.append("no shock in this scenario is an asset_class shock, so nothing in the mix moves; "
                        "see not_applicable_to_mix")
    if value <= ZERO:
        warnings.append(f"the {basis} basis has no value on this date, so the mix is empty")
    hyp_after = value - hyp["loss"]
    act_after = value - res["total_loss"]
    return {
        "kind": "model_result",
        "model": "instant shock applied to a hypothetical asset-class mix, and to current holdings for comparison",
        "as_of": args.as_of,
        "base_currency": base,
        "scenario": {
            "key": args.scenario,
            "name": scenario.get("name") if scenario else "custom shocks",
            "description": scenario.get("description") if scenario else "shocks given on the command line",
            "hypothetical": True,
            "shocks": [{"dimension": s["dimension"], "bucket": s["bucket"], "shock": s["shock"], "origin": s["origin"],
                        "applies_to_mix": k[0] == "asset_class" and k[1] in in_mix} for k, s in shocks.items()],
        },
        "mix": {
            "what_this_is": "a hypothetical portfolio, not what you hold: today's value of the basis split by the "
                            "weights given",
            "dimension": "asset_class",
            "weights": weights,
            "basis": basis,
            "basis_definition": pc.BASIS_DEFINITION[basis],
            "value": valuation.q2(value),
        },
        "hypothetical": {
            "before": valuation.q2(value),
            "after": valuation.q2(hyp_after),
            "loss": valuation.q2(hyp["loss"]),
            "loss_pct_of_basis": _pct(hyp["loss"], value),
            "by_asset_class": hyp["by_asset_class"],
            "classes_without_shock": sorted(c for c in weights if ("asset_class", c) not in shocks),
            "shocks_without_match": [f"asset_class:{s['bucket']}" for k, s in shocks.items()
                                     if k[0] == "asset_class" and k[1] not in in_mix],
            "notes": hyp["notes"],
        },
        "actual_holdings": {
            "what_this_is": f"the same shocks applied to what is held today on the {basis} basis",
            "basis": basis,
            "before": valuation.q2(value),
            "after": valuation.q2(act_after),
            "loss": valuation.q2(res["total_loss"]),
            "loss_pct_of_basis": _pct(res["total_loss"], value),
            "loss_by_asset_class": res["by_asset_class"],
            "positions": res["positions"],
            "not_covered_value": valuation.q2(sum((r["before"] for r in res["not_covered"] if r["before"] > ZERO),
                                                  ZERO)),
            "shocks_without_match": [f"{s['dimension']}:{s['bucket']}" for s in shocks.values()
                                     if s["matched_value"] == ZERO],
            "look_through": {"requested": args.look_through, "funds": res["look_through"]},
        },
        "comparison": {
            "loss_mix": valuation.q2(hyp["loss"]),
            "loss_actual": valuation.q2(res["total_loss"]),
            "loss_mix_minus_actual": valuation.q2(hyp["loss"] - res["total_loss"]),
            "after_mix_minus_actual": valuation.q2(hyp_after - act_after),
            "reading": "a positive loss_mix_minus_actual means the mix loses more than current holdings in this "
                       "scenario; a negative one means it loses less",
        },
        "not_applicable_to_mix": not_applicable,
        "unvalued": unvalued,
        "stale": stale,
        "complete": not unvalued,
        "warnings": warnings,
        "assumptions": {
            "what_this_is": "a hypothetical instant repricing of a hypothetical mix and of what is held on the "
                            "valuation date; a model result, not a forecast",
            "mix": "only asset_class shocks reach the mix: it has no currency, country, sector or instrument. "
                   "A class the scenario does not shock keeps its value",
            "combination_rule": COMBINE_RULE,
            "not_modelled": "no rebalancing, no taxes, no costs of moving to the mix, no income change, no "
                            "correlation between shocks, no recovery path",
        },
    }


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--list", action="store_true", help="list the named scenarios and exit")
    p.add_argument("--scenario", help="key of a scenario in the scenarios file")
    p.add_argument("--shock", action="append", default=[], metavar="DIM:BUCKET=FRACTION",
                   help="custom shock, repeatable, e.g. asset_class:equity=-0.3")
    p.add_argument("--look-through", action="store_true", help="split ETFs/funds into fund_holdings constituents")
    p.add_argument("--monthly-spending", help="monthly spending in base currency, for cash runway in months")
    p.add_argument("--as-of", default=db.today(), help="valuation date (default: today)")
    p.add_argument("--scenarios-file", default=str(SCENARIOS_PATH), help="JSON file with named scenarios")
    p.add_argument("--mix", metavar="asset_class:CLASS=W,...",
                   help="apply the scenario to a hypothetical mix, e.g. asset_class:equity=0.7,bond=0.2,cash=0.1")
    p.add_argument("--mix-basis", choices=MIX_BASES,
                   help="with --mix: the value the mix is worth (default financial: positions plus cash)")
    args = p.parse_args()

    try:
        scenarios = load_scenarios(args.scenarios_file)
    except (OSError, ValueError, KeyError) as e:
        db.fail(f"cannot read scenarios file {args.scenarios_file}: {e}")
    if args.list:
        db.emit({"kind": "scenario_list", "note": "all scenarios are hypothetical what-ifs, not forecasts",
                 "scenarios": [{"key": k, "name": s.get("name", k), "description": s.get("description", ""),
                                "hypothetical": s.get("hypothetical", True), "shocks": s.get("shocks", [])}
                               for k, s in scenarios.items()]})
        return
    if not args.scenario and not args.shock:
        db.fail("give --scenario KEY and/or at least one --shock (or --list to see the scenarios)")
    scenario = None
    if args.scenario:
        scenario = scenarios.get(args.scenario)
        if scenario is None:
            db.fail(f"unknown scenario '{args.scenario}'", available=sorted(scenarios))
    try:
        shocks = build_shocks(scenario, [parse_shock(s) for s in args.shock])
    except (ValueError, KeyError) as e:
        db.fail(str(e))
    spending = None
    if args.monthly_spending is not None:
        try:
            spending = Decimal(args.monthly_spending)
        except InvalidOperation:
            db.fail(f"--monthly-spending '{args.monthly_spending}' is not a number")
        if not spending.is_finite() or spending <= ZERO:
            db.fail("--monthly-spending must be greater than zero")
    if args.mix_basis and not args.mix:
        db.fail("--mix-basis is used with --mix")
    weights = None
    if args.mix:
        try:
            weights = parse_mix(args.mix)
        except ValueError as e:
            db.fail(str(e))
        if spending is not None:
            db.fail("--monthly-spending is not used with --mix; run the stress test without --mix for the cash runway")

    conn = db.connect(args.db)
    base = db.base_currency(conn)
    if ("currency", base) in shocks:
        db.fail(f"{base} is the base currency; a currency shock is a move against {base}, so shock another currency")
    lines = valuation.holdings(conn, args.as_of)
    if weights is not None:
        db.emit(run_mix(conn, args, scenario, shocks, weights, lines, base))
        return
    summary = valuation.summarize(lines, base, args.as_of)
    res = apply_scenario(conn, lines, shocks, args.as_of, base, args.look_through)

    before = summary["net_worth"]
    after = before - res["total_loss"]
    warnings = scenario_warnings(lines, shocks, res, args.look_through, bool(summary["unvalued"]),
                                 bool(summary["stale"]))

    out = {
        "kind": "model_result",
        "model": "instant shock applied to current holdings",
        "as_of": args.as_of,
        "base_currency": base,
        "scenario": {
            "key": args.scenario,
            "name": scenario.get("name") if scenario else "custom shocks",
            "description": scenario.get("description") if scenario else "shocks given on the command line",
            "hypothetical": True,
            "shocks": [{"dimension": s["dimension"], "bucket": s["bucket"], "shock": s["shock"], "origin": s["origin"],
                        "value_touched": valuation.q2(s["matched_value"])} for s in shocks.values()],
        },
        "net_worth_before": before,
        "net_worth_after": valuation.q2(after),
        "loss": valuation.q2(res["total_loss"]),
        "loss_pct_of_net_worth": round(float(res["total_loss"] / before) * 100, 2) if before > ZERO else None,
        "assets_before": summary["assets"],
        "liabilities_before": summary["liabilities"],
        "loss_by_asset_class": res["by_asset_class"],
        "positions": res["positions"],
        "not_covered": res["not_covered"],
        "not_covered_value": valuation.q2(sum((r["before"] for r in res["not_covered"] if r["before"] > ZERO), ZERO)),
        "shocks_without_match": [f"{s['dimension']}:{s['bucket']}" for s in shocks.values() if s["matched_value"] == ZERO],
        "look_through": {"requested": args.look_through, "funds": res["look_through"]},
        "unvalued": summary["unvalued"],
        "stale": summary["stale"],
        "complete": summary["complete"],
        "warnings": warnings,
        "assumptions": {
            "what_this_is": "a hypothetical instant repricing of what is held on the valuation date; not a forecast",
            "combination_rule": COMBINE_RULE,
            "currency_shocks": f"apply to holdings quoted in that currency, as a move against {base}; "
                               "funds quoted in another currency than their assets are not looked through for currency",
            "liabilities": "debts keep their value unless a shock names their bucket or currency",
            "not_modelled": "no rebalancing, no taxes, no income change, no correlation between shocks, no recovery path",
        },
    }
    if spending is not None:
        out["liquid_cash"] = {
            "definition": "cash in checking and savings accounts, in base currency (the same accounts "
                          "tools/cashflow.py runway counts)",
            "monthly_spending": valuation.q2(spending),
            "before": valuation.q2(res["cash_before"]),
            "after": valuation.q2(res["cash_after"]),
            "months_before": round(float(res["cash_before"] / spending), 1),
            "months_after": round(float(res["cash_after"] / spending), 1),
        }
    db.emit(out)


if __name__ == "__main__":
    main()
