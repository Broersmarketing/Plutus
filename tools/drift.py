#!/usr/bin/env python3
"""Drift: current weights compared with the targets table (asset_class, currency, country, region, sector).

Usage: python tools/drift.py [--as-of YYYY-MM-DD] [--basis portfolio|financial|net_assets]
                             [--look-through] [--db PATH]
       python tools/drift.py --new-money AMOUNT [--dimension asset_class] [--basis ...] [--look-through]

For every target row: target, min, max, actual weight, the difference in percentage points and in base
currency, and whether the bucket is inside its band. --basis sets what the weights are a share of:
portfolio (positions only, default), financial (positions plus cash in asset accounts) or net_assets.
--look-through expands ETFs/funds into their holdings first (useful for country, region and sector targets;
an 'etf' asset-class bucket is then empty because the fund is replaced by what it holds). Region buckets
come from tools/lib/regions.json, as in tools/allocation.py.
The tool states amounts needed to return to target. It never names a trade or says what to buy or sell.

--new-money AMOUNT adds a 'new_money' section: how a deposit of AMOUNT (base currency) would close the gap to
the point targets of one dimension (--dimension, default asset_class) without selling anything. With basis
total T, deposit D, target t and current value v per targeted bucket: value at target after the deposit =
t x (T + D); shortfall = max(0, that - v). When the shortfalls add up to more than D, D is split in proportion
to them; otherwise each bucket gets its shortfall and the rest is 'left_over', not assigned. Amounts are
rounded to cents and add up exactly to D (a rounding cent goes to the largest part, and a note says so).
These are amounts toward targets, not orders.
Output: JSON. Shares are fractions of 1 (0.60 = 60%); difference_points are percentage points.
"""
from __future__ import annotations

import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402

DRIFT_DIMENSIONS = ("asset_class", "currency", "country", "region", "sector")
POINTS_Q = Decimal("0.01")
ZERO = Decimal(0)


def _dec(text: str | None) -> Decimal | None:
    return valuation.D(text) if text is not None else None


def row_for(t, actual_value: Decimal, total: Decimal) -> dict:
    target, lo, hi = _dec(t["target"]), _dec(t["min_value"]), _dec(t["max_value"])
    row = {"dimension": t["dimension"], "bucket": t["bucket"], "target": target, "min": lo, "max": hi,
           "actual": None, "actual_value": valuation.q2(actual_value), "difference_points": None,
           "difference_amount": None, "status": "no_total", "amount_to_target": None,
           "amount_to_band": None}
    if total <= ZERO:
        return row
    actual = actual_value / total
    row["actual"] = actual.quantize(pc.SHARE_Q)
    if target is not None:
        diff = actual_value - target * total              # + = above target, - = below target
        row["difference_points"] = ((actual - target) * 100).quantize(POINTS_Q)
        row["difference_amount"] = valuation.q2(diff)
        # how much the bucket's value would have to change, total unchanged, to sit on target
        row["amount_to_target"] = {"amount": valuation.q2(abs(diff)),
                                   "bucket_is": "above target" if diff > 0 else "below target" if diff < 0
                                   else "on target"}
    if lo is not None and actual < lo:
        row["status"] = "below_min"
        row["amount_to_band"] = {"amount": valuation.q2(lo * total - actual_value), "bucket_is": "below band"}
    elif hi is not None and actual > hi:
        row["status"] = "above_max"
        row["amount_to_band"] = {"amount": valuation.q2(actual_value - hi * total), "bucket_is": "above band"}
    elif lo is None and hi is None:
        row["status"] = "no_band"
    else:
        row["status"] = "within_band"
    return row


def by_lower(exps: list[dict], dim: str, basis: str) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """(actual value per bucket, the same keyed by lower-case bucket): 'Technology' and 'technology' are one."""
    actuals = pc.group(exps, dim, basis)
    lower: dict[str, Decimal] = {}
    for b, v in actuals.items():
        lower[b.lower()] = lower.get(b.lower(), ZERO) + v
    return actuals, lower


# ---------- new money ----------

def parse_amount(text: str) -> Decimal:
    try:
        amount = Decimal(str(text).strip())
    except InvalidOperation:
        db.fail(f"--new-money '{text}' is not a number; give an amount such as 1000 or 1000.50")
    if not amount.is_finite() or amount <= ZERO:
        db.fail("--new-money must be an amount greater than 0 (this tool never plans a withdrawal or a sale)")
    if amount != amount.quantize(valuation.CENT):
        db.fail(f"--new-money '{text}' has more than two decimals; give an amount in cents such as 1000.50")
    return amount.quantize(valuation.CENT)


def new_money(conn, exps: list[dict], basis: str, dim: str, deposit: Decimal) -> dict:
    """Split a deposit toward the point targets of one dimension. Never a negative amount: nothing is sold."""
    stored = conn.execute("SELECT * FROM targets WHERE dimension = ? ORDER BY bucket", (dim,)).fetchall()
    if not stored:
        dims = [r["dimension"] for r in conn.execute(
            "SELECT DISTINCT dimension FROM targets WHERE target IS NOT NULL AND bucket != '*' ORDER BY dimension")]
        db.fail(f"no targets are stored for dimension '{dim}', so there is nothing to split the new money toward",
                dimensions_with_targets=[d for d in dims if d in DRIFT_DIMENSIONS],
                hint="set targets with tools/goals_targets.py target set (that needs the owner's yes)")
    point = [t for t in stored if t["target"] is not None and t["bucket"] != "*"]
    if not point:
        db.fail(f"the targets for '{dim}' have only a min/max band or bucket '*', no --target value; "
                "new money is split toward point targets")

    total = pc.total(exps, basis)
    after_total = total + deposit
    actuals, lower = by_lower(exps, dim, basis)
    parts = []
    for t in point:
        target = valuation.D(t["target"])
        value = lower.get(t["bucket"].lower(), ZERO)
        desired = target * after_total
        parts.append({"bucket": t["bucket"], "target": target, "value": value, "desired": desired,
                      "short": max(ZERO, desired - value)})
    short_total = sum((p["short"] for p in parts), ZERO)

    notes = ["These are amounts toward targets, not orders: the tool names no instrument and no trade, and "
             "nothing is sold. A bucket at or above its target gets nothing; its share falls only because the "
             "total grows."]
    if short_total > deposit:
        method = "split_in_proportion_to_shortfall"
        for p in parts:
            p["amount"] = valuation.q2(deposit * p["short"] / short_total)
        goal = deposit
        notes.append(f"The shortfalls add up to {valuation.q2(short_total)}, more than the deposit of {deposit}, "
                     "so the deposit is split in proportion to each bucket's shortfall.")
    else:
        method = "each_shortfall_filled"
        for p in parts:
            p["amount"] = valuation.q2(p["short"])
        goal = min(deposit, sum((p["amount"] for p in parts), ZERO))
    diff = goal - sum((p["amount"] for p in parts), ZERO)
    if diff != ZERO:
        amounts = {p["bucket"]: p["amount"] for p in parts}
        touched = pc.settle_rounding(amounts, diff)
        for p in parts:
            p["amount"] = amounts[p["bucket"]]
        where = f"part ({touched[0]})" if len(touched) == 1 else f"parts ({', '.join(touched)})"
        notes.append(f"Rounding to cents left a difference of {diff}; it was put on the largest {where} so the "
                     "parts add up exactly.")
    assigned = sum((p["amount"] for p in parts), ZERO)
    left_over = deposit - assigned
    if left_over > ZERO:
        notes.append(f"Every targeted bucket reaches its target with {assigned}; the other {left_over} of the "
                     "deposit is left over and not assigned to any bucket.")

    named = {p["bucket"].lower() for p in parts}
    others = [{"bucket": b, "current_value": valuation.q2(v), "current_share": pc.share(v, total),
               "share_after": pc.share(v, after_total)}
              for b, v in sorted(actuals.items(), key=lambda kv: (-abs(kv[1]), kv[0]))
              if b.lower() not in named and v != ZERO]
    rows = [{"bucket": p["bucket"], "current_value": valuation.q2(p["value"]),
             "current_share": pc.share(p["value"], total), "target": p["target"],
             "value_at_target_after_deposit": valuation.q2(p["desired"]), "shortfall": valuation.q2(p["short"]),
             "amount_from_new_money": p["amount"], "share_after": pc.share(p["value"] + p["amount"], after_total)}
            for p in sorted(parts, key=lambda p: (-p["amount"], p["bucket"]))]
    point_ids = {t["id"] for t in point}
    skipped = [t["bucket"] for t in stored if t["id"] not in point_ids]
    if skipped:
        notes.append(f"Targets of '{dim}' without a point target (band or '*' only) are left out: {skipped}.")
    return {
        "what_this_is": "amounts of a deposit toward targets, not orders; nothing is sold",
        "nothing_sold": True,
        "dimension": dim,
        "basis": basis,
        "deposit": deposit,
        "basis_total_before": valuation.q2(total),
        "basis_total_after": valuation.q2(after_total),
        "method": method,
        "shortfall_total": valuation.q2(short_total),
        "buckets": rows,
        "assigned_total": assigned,
        "left_over": left_over,
        "buckets_without_target": others,
        "notes": notes,
    }


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today(), help="valuation date (default: today)")
    p.add_argument("--basis", choices=pc.BASES, default="portfolio", help="what the weights are a share of")
    p.add_argument("--look-through", action="store_true", help="expand ETFs/funds into their holdings")
    p.add_argument("--new-money", metavar="AMOUNT", help="a deposit in base currency to split toward targets")
    p.add_argument("--dimension", choices=DRIFT_DIMENSIONS,
                   help="with --new-money: the targets to split toward (default asset_class)")
    args = p.parse_args()
    if args.dimension and args.new_money is None:
        db.fail("--dimension is used with --new-money")
    deposit = parse_amount(args.new_money) if args.new_money is not None else None
    conn = db.connect(args.db)
    lines = valuation.holdings(conn, args.as_of)
    exps, funds = pc.exposures(conn, lines, args.as_of, look_through=args.look_through)
    total = pc.total(exps, args.basis)
    marks = ",".join("?" * len(DRIFT_DIMENSIONS))
    targets = conn.execute(f"SELECT * FROM targets WHERE dimension IN ({marks}) ORDER BY dimension, bucket",
                           DRIFT_DIMENSIONS).fetchall()
    if any(t["dimension"] == "region" for t in targets) or args.dimension == "region":
        try:
            pc.regions()
        except ValueError as e:
            db.fail(f"region targets need tools/lib/regions.json: {e}")

    rows, untargeted, notes = [], [], []
    for dim in DRIFT_DIMENSIONS:
        dim_targets = [t for t in targets if t["dimension"] == dim]
        if not dim_targets:
            continue
        actuals, lower = by_lower(exps, dim, args.basis)
        named = set()
        for t in dim_targets:
            named.add(t["bucket"].lower())
            rows.append(row_for(t, lower.get(t["bucket"].lower(), ZERO), total))
        for b, v in sorted(actuals.items(), key=lambda kv: (-abs(kv[1]), kv[0])):
            if b.lower() not in named and v != ZERO:
                untargeted.append({"dimension": dim, "bucket": b, "actual": pc.share(v, total),
                                   "actual_value": valuation.q2(v)})
        tsum = sum((_dec(t["target"]) for t in dim_targets if t["target"] is not None), ZERO)
        if tsum > 1:
            notes.append(f"Targets for {dim} add up to {tsum}, which is more than 1.")
        if dim == "region":
            notes += pc.region_notes([e for e in exps if pc.in_basis(e, args.basis)])

    outside = [r for r in rows if r["status"] in ("below_min", "above_max")]
    unvalued = pc.unvalued(lines)
    notes.append("Amounts show how far each bucket is from its target or band with the total unchanged. "
                 "They are distances, not instructions: this tool does not say what to buy or sell.")
    if not targets:
        notes.append("No targets for asset_class, currency, country, region or sector are stored, so there is "
                     "nothing to compare with.")
    if total <= ZERO:
        notes.append(f"The total for basis '{args.basis}' is zero or negative; weights cannot be computed.")
    if any(r["actual_value"] == 0 for r in rows) and total > ZERO:
        notes.append("A targeted bucket has no holdings on this basis. Check the bucket name, the --basis "
                     "(cash is outside 'portfolio') and whether --look-through replaced a fund by its holdings.")
    not_looked = sorted({f["fund"] for f in funds if not f["looked_through"]})
    if args.look_through and not_looked:
        notes.append(f"Not looked through (kept as one line): {not_looked}.")
    if unvalued:
        notes.append("Some holdings could not be valued and are missing from the weights.")
    out = {
        "as_of": args.as_of,
        "base_currency": db.base_currency(conn),
        "basis": args.basis,
        "look_through": args.look_through,
        "basis_total": valuation.q2(total),
        "rows": rows,
        "outside_band": outside,
        "all_within_bands": not outside,
        "untargeted_buckets": untargeted,
        "unvalued": unvalued,
        "stale": pc.stale(lines),
        "complete": not unvalued,
        "notes": notes,
    }
    if deposit is not None:
        out["new_money"] = new_money(conn, exps, args.basis, args.dimension or "asset_class", deposit)
    db.emit(out)


if __name__ == "__main__":
    main()
