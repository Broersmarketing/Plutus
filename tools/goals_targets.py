#!/usr/bin/env python3
"""Goals, allocation targets and profile values: the structured "what I want" that other tools read.

Usage:
  python tools/goals_targets.py goal set --name "Financial independence" --amount 1000000
         [--currency EUR] [--date YYYY-MM-DD] [--notes "..."]
  python tools/goals_targets.py goal list
  python tools/goals_targets.py goal delete --name "Financial independence"
  python tools/goals_targets.py goal progress [--basis invested|net_worth] [--months 6] [--as-of YYYY-MM-DD]
  python tools/goals_targets.py target set --dimension asset_class --bucket etf
         [--target 0.60] [--min 0.50] [--max 0.70]
  python tools/goals_targets.py target list [--dimension asset_class]
  python tools/goals_targets.py target delete --dimension asset_class --bucket etf
  python tools/goals_targets.py profile set --key tax_country --value NL
  python tools/goals_targets.py profile get [--key tax_country]
  python tools/goals_targets.py profile delete --key tax_country

Targets: dimension is one of asset_class, currency, country, region, sector, position, cash_months.
target/min/max are fractions of the portfolio (0.60 = 60%), except for cash_months where they are months of
spending. Bucket '*' means "every bucket", e.g. position '*' with --max 0.10 = no single position above 10%.
region buckets are the ones in tools/lib/regions.json (north_america, europe, japan, pacific_ex_japan,
emerging, other). A ledger made before region existed gets its targets table rebuilt (same rows, same ids)
the first time a region target is set.
`set` creates or replaces (same goal name, or same dimension+bucket); a field left out of `target set`
is cleared. Profile keys are stored in settings as "profile.<key>" (lower-case letters, digits, _ and .),
for facts such as tax_country, birth_year, risk_tolerance. Do not put account numbers or balances there.
goal progress: for every goal, how far the chosen basis (invested assets, default, or net worth) is from
the target, the amount per month that closes the gap by the target date WITHOUT any growth, and your actual
average monthly saving (income minus spending) over the last N complete months. No return is assumed: with
growth less is needed, and tools/monte_carlo.py shows that as a range. Goals are not tied to accounts, so
every goal is measured against the same total.
Output: JSON with the stored rows.
"""
from __future__ import annotations

import re
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, valuation  # noqa: E402
from tools.lib import portfolio_common as pc  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "goals_targets.py"
DIMENSIONS = ("asset_class", "currency", "country", "region", "sector", "position", "cash_months")
TARGET_COLUMNS = "id, dimension, bucket, target, min_value, max_value"
PREFIX = "profile."
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.]{0,62}$")


# ---------- goals ----------

def goal_dict(row) -> dict:
    return {"id": row["id"], "name": row["name"], "target_amount": valuation.q2(Decimal(row["target_amount"])),
            "currency": row["currency"], "target_date": row["target_date"], "notes": row["notes"],
            "created_at": row["created_at"]}


def goal_set(conn, args) -> dict:
    name = args.name.strip()
    if not name:
        db.fail("--name cannot be empty")
    amount = ru.cli_decimal(args.amount, "--amount")
    if amount <= 0:
        db.fail("--amount must be greater than 0")
    currency = ru.parse_currency(args.currency) if args.currency else db.base_currency(conn)
    day = ru.parse_date(args.date, "--date") if args.date else None
    old = conn.execute("SELECT * FROM goals WHERE lower(name) = lower(?)", (name,)).fetchone()
    if old is None:
        conn.execute("INSERT INTO goals(name, target_amount, currency, target_date, notes, created_at) "
                     "VALUES (?,?,?,?,?,?)", (name, ru.dec_str(amount), currency, day, args.notes, db.now_utc()))
        status = "created"
    else:
        notes = old["notes"] if args.notes is None else (args.notes or None)
        same = (Decimal(old["target_amount"]) == amount and old["currency"] == currency
                and old["target_date"] == day and old["notes"] == notes)
        status = "unchanged" if same else "updated"
        if not same:
            conn.execute("UPDATE goals SET target_amount = ?, currency = ?, target_date = ?, notes = ? WHERE id = ?",
                         (ru.dec_str(amount), currency, day, notes, old["id"]))
    if status != "unchanged":
        ru.audit(conn, TOOL, f"goal {status}: {name}")
        conn.commit()
    row = conn.execute("SELECT * FROM goals WHERE lower(name) = lower(?)", (name,)).fetchone()
    return {"action": "goal set", "status": status, "goal": goal_dict(row)}


def goal_list(conn, args) -> dict:
    rows = conn.execute("SELECT * FROM goals ORDER BY COALESCE(target_date, '9999'), name").fetchall()
    return {"action": "goal list", "count": len(rows), "goals": [goal_dict(r) for r in rows]}


def goal_delete(conn, args) -> dict:
    row = conn.execute("SELECT * FROM goals WHERE lower(name) = lower(?)", (args.name.strip(),)).fetchone()
    if row is None:
        return {"action": "goal delete", "deleted": False, "note": f"no goal called {args.name!r}"}
    conn.execute("DELETE FROM goals WHERE id = ?", (row["id"],))
    ru.audit(conn, TOOL, f"goal deleted: {row['name']}")
    conn.commit()
    return {"action": "goal delete", "deleted": True, "goal": goal_dict(row)}


def goal_progress(conn, args) -> dict:
    from tools.lib import cashflow_core as core
    from tools.lib import quant_ledger
    as_of = ru.parse_date(args.as_of, "--as-of") if args.as_of else db.today()
    if args.months < 1:
        db.fail("--months must be at least 1")
    base = db.base_currency(conn)
    start = quant_ledger.start_value(conn, as_of, args.basis)
    flows = core.monthly_flows(conn, as_of)
    window = core.spending_window(conn, as_of, args.months, flows)
    saved = [flows["months"][m]["income"] - flows["months"][m]["spending"] if m in flows["months"]
             else Decimal(0) for m in window["months"]]
    avg_saving = sum(saved, Decimal(0)) / len(saved) if saved else None
    rows = []
    for g in conn.execute("SELECT * FROM goals ORDER BY COALESCE(target_date, '9999'), name"):
        row = {**goal_dict(g), "current": start["value"], "reached": None, "remaining": None,
               "months_left": None, "needed_per_month_without_growth": None, "status": None}
        row.pop("created_at")
        target = Decimal(g["target_amount"])
        if g["currency"] != base:
            row["status"] = f"goal is in {g['currency']}, the ledger reports in {base}: not compared"
            rows.append(row)
            continue
        remaining = target - start["value"]
        row.update(reached=(start["value"] / target).quantize(Decimal("0.0001")),
                   remaining=valuation.q2(max(remaining, Decimal(0))))
        if remaining <= 0:
            row["status"] = "reached"
        elif not g["target_date"]:
            row["status"] = "no target date"
        else:
            months = (int(g["target_date"][:4]) - int(as_of[:4])) * 12 + int(g["target_date"][5:7]) - int(as_of[5:7])
            if g["target_date"] > as_of:
                months = max(months, 1)          # a date later this month still leaves this month
            row["months_left"] = max(months, 0)
            if g["target_date"] <= as_of:
                row["status"] = "target date has passed"
            else:
                need = remaining / months
                row["needed_per_month_without_growth"] = valuation.q2(need)
                if avg_saving is None:
                    row["status"] = "saving unknown"
                else:
                    row["status"] = ("on track without growth" if avg_saving >= need
                                     else "saving below the no-growth amount")
        rows.append(row)
    notes = ["needed_per_month_without_growth assumes no return at all. It is an upper bound on what the goal "
             "needs, not a prediction: tools/monte_carlo.py gives a range under return assumptions you choose.",
             "Goals are not tied to accounts: every goal is compared with the same total."] + window["notes"]
    if not start["complete"]:
        notes.append("Something could not be valued, so 'current' is understated.")
    return {"action": "goal progress", "as_of": as_of, "base_currency": base, "basis": args.basis,
            "basis_definition": start["definition"], "current": start["value"],
            "average_monthly_saving": valuation.q2(avg_saving) if avg_saving is not None else None,
            "saving_months_used": window["months"], "data_through": window["data_through"],
            "goals": rows, "complete": start["complete"], "notes": notes}


# ---------- targets ----------

def target_dict(row) -> dict:
    return {"id": row["id"], "dimension": row["dimension"], "bucket": row["bucket"], "target": row["target"],
            "min": row["min_value"], "max": row["max_value"],
            "unit": "months of spending" if row["dimension"] == "cash_months" else "fraction of portfolio"}


def _target_value(text: str | None, label: str, dimension: str) -> Decimal | None:
    if text is None:
        return None
    v = ru.cli_decimal(text, label)
    if v < 0:
        db.fail(f"{label} cannot be negative")
    if dimension != "cash_months" and v > 1:
        db.fail(f"{label} is a fraction of the portfolio: write 0.6 for 60%, not {text}")
    return v


def _region_bucket(bucket: str) -> str:
    """A region target must name a bucket of regions.json (or '*'); anything else is refused."""
    bucket = bucket.lower()
    try:
        known = pc.regions()["buckets"]
    except ValueError as e:
        db.fail(f"region targets need tools/lib/regions.json: {e}")
    if bucket != "*" and bucket not in known:
        db.fail(f"unknown region '{bucket}'", regions=known, hint="regions are defined in tools/lib/regions.json")
    return bucket


def _allow_region(conn) -> bool:
    """A ledger made before 'region' was a target dimension has a CHECK on targets.dimension without it.
    Rebuild that one table with the current schema.sql definition, keeping every row and id (nothing refers
    to targets.id). Returns True when the table was rebuilt. One transaction: all or nothing."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'targets'").fetchone()
    if row is None:
        db.fail("this ledger has no targets table; run tools/db_init.py first")
    if "'region'" in row["sql"]:
        return False
    found = re.search(r"CREATE TABLE IF NOT EXISTS targets \((.*?)\n\);", db.SCHEMA_PATH.read_text(encoding="utf-8"),
                      re.S)
    if found is None or "'region'" not in found.group(1):
        db.fail("cannot find a targets definition that allows 'region' in tools/lib/schema.sql")
    conn.commit()
    try:
        conn.executescript(
            "BEGIN;\n"
            f"CREATE TABLE targets_upgrade ({found.group(1)}\n);\n"
            f"INSERT INTO targets_upgrade({TARGET_COLUMNS}) SELECT {TARGET_COLUMNS} FROM targets;\n"
            "DROP TABLE targets;\n"
            "ALTER TABLE targets_upgrade RENAME TO targets;\n"
            "COMMIT;")
    except sqlite3.Error as e:
        if conn.in_transaction:
            conn.rollback()
        db.fail(f"could not upgrade the targets table to allow region targets: {e}")
    ru.audit(conn, TOOL, "targets table rebuilt to allow the region dimension")
    conn.commit()
    return True


def target_set(conn, args) -> dict:
    bucket = args.bucket.strip()
    if not bucket:
        db.fail("--bucket cannot be empty (use '*' for every bucket)")
    if args.dimension in ("currency", "country") and bucket != "*":
        bucket = bucket.upper()
    if args.dimension == "asset_class":
        bucket = bucket.lower()
    if args.dimension == "region":
        bucket = _region_bucket(bucket)
    if args.dimension == "cash_months" and bucket != "*":
        db.fail("cash_months has one bucket: '*'")
    t, lo, hi = (_target_value(getattr(args, a), f"--{a}", args.dimension) for a in ("target", "min", "max"))
    if t is None and lo is None and hi is None:
        db.fail("give at least one of --target, --min, --max")
    if lo is not None and hi is not None and lo > hi:
        db.fail("--min is above --max")
    if t is not None and ((lo is not None and t < lo) or (hi is not None and t > hi)):
        db.fail("--target must lie between --min and --max")
    upgraded = _allow_region(conn) if args.dimension == "region" else False
    vals = tuple(None if v is None else ru.dec_str(v) for v in (t, lo, hi))
    old = conn.execute("SELECT * FROM targets WHERE dimension = ? AND bucket = ?", (args.dimension, bucket)).fetchone()
    if old is None:
        conn.execute("INSERT INTO targets(dimension, bucket, target, min_value, max_value) VALUES (?,?,?,?,?)",
                     (args.dimension, bucket, *vals))
        status = "created"
    else:
        as_dec = lambda xs: tuple(None if x is None else Decimal(x) for x in xs)  # noqa: E731
        same = as_dec((old["target"], old["min_value"], old["max_value"])) == (t, lo, hi)
        status = "unchanged" if same else "updated"
        if not same:
            conn.execute("UPDATE targets SET target = ?, min_value = ?, max_value = ? WHERE id = ?", (*vals, old["id"]))
    if status != "unchanged":
        ru.audit(conn, TOOL, f"target {status}: {args.dimension}/{bucket}")
        conn.commit()
    row = conn.execute("SELECT * FROM targets WHERE dimension = ? AND bucket = ?", (args.dimension, bucket)).fetchone()
    out = {"action": "target set", "status": status, "target": target_dict(row)}
    if upgraded:
        out["schema_upgraded"] = ("the targets table of this ledger was rebuilt to allow the region dimension; "
                                  "every existing target was kept with its id")
    out.update(_dimension_check(conn, args.dimension))
    return out


def _dimension_check(conn, dimension: str | None) -> dict:
    """Per dimension: the sum of the point targets, and a warning when they exceed 100%."""
    sums, warnings = {}, []
    for dim in DIMENSIONS:
        if dim in ("position", "cash_months") or (dimension and dim != dimension):
            continue
        rows = conn.execute("SELECT target FROM targets WHERE dimension = ? AND bucket != '*' "
                            "AND target IS NOT NULL", (dim,)).fetchall()
        if not rows:
            continue
        total = sum((Decimal(r["target"]) for r in rows), Decimal("0"))
        sums[dim] = ru.dec_str(total)
        if total > 1:
            warnings.append(f"{dim} targets add up to {total * 100}%, which is more than 100%")
    return {"target_sums": sums, "warnings": warnings}


def target_list(conn, args) -> dict:
    rows = conn.execute("SELECT * FROM targets ORDER BY dimension, bucket").fetchall()
    rows = [r for r in rows if not args.dimension or r["dimension"] == args.dimension]
    return {"action": "target list", "count": len(rows), "targets": [target_dict(r) for r in rows],
            **_dimension_check(conn, args.dimension)}


def target_delete(conn, args) -> dict:
    bucket = args.bucket.strip()
    row = conn.execute("SELECT * FROM targets WHERE dimension = ? AND lower(bucket) = lower(?)",
                       (args.dimension, bucket)).fetchone()
    if row is None:
        return {"action": "target delete", "deleted": False,
                "note": f"no target for {args.dimension}/{bucket}"}
    conn.execute("DELETE FROM targets WHERE id = ?", (row["id"],))
    ru.audit(conn, TOOL, f"target deleted: {row['dimension']}/{row['bucket']}")
    conn.commit()
    return {"action": "target delete", "deleted": True, "target": target_dict(row)}


# ---------- profile ----------

def _key(text: str) -> str:
    k = text.strip().lower()
    if k.startswith(PREFIX):
        k = k[len(PREFIX):]
    if not KEY_RE.match(k):
        db.fail("profile key may hold lower-case letters, digits, '_' and '.', e.g. tax_country")
    return k


def profile_set(conn, args) -> dict:
    key, value = _key(args.key), args.value.strip()
    if not value:
        db.fail("--value cannot be empty (use profile delete to remove a key)")
    old = db.get_setting(conn, PREFIX + key)
    if old != value:
        conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (PREFIX + key, value))
        ru.audit(conn, TOOL, f"profile set: {key}")
        conn.commit()
    return {"action": "profile set", "status": "created" if old is None else ("unchanged" if old == value else "updated"),
            "key": key, "value": value, "previous": old}


def profile_get(conn, args) -> dict:
    if args.key:
        key = _key(args.key)
        value = db.get_setting(conn, PREFIX + key)
        return {"action": "profile get", "key": key, "value": value, "found": value is not None}
    rows = conn.execute("SELECT key, value FROM settings WHERE key LIKE 'profile.%' ORDER BY key").fetchall()
    return {"action": "profile get", "count": len(rows),
            "profile": {r["key"][len(PREFIX):]: r["value"] for r in rows},
            "base_currency": db.base_currency(conn)}


def profile_delete(conn, args) -> dict:
    key = _key(args.key)
    old = db.get_setting(conn, PREFIX + key)
    if old is not None:
        conn.execute("DELETE FROM settings WHERE key = ?", (PREFIX + key,))
        ru.audit(conn, TOOL, f"profile deleted: {key}")
        conn.commit()
    return {"action": "profile delete", "deleted": old is not None, "key": key, "previous": old}


def main() -> None:
    p = db.base_parser(__doc__)
    groups = p.add_subparsers(dest="group", required=True)
    leaves = []

    g = groups.add_parser("goal", help="money goals").add_subparsers(dest="command", required=True)
    sp = g.add_parser("set")
    sp.add_argument("--name", required=True)
    sp.add_argument("--amount", required=True, help="target amount")
    sp.add_argument("--currency", help="default: the reporting currency")
    sp.add_argument("--date", help="target date")
    sp.add_argument("--notes")
    sp.set_defaults(func=goal_set)
    leaves.append(sp)
    sp = g.add_parser("list")
    sp.set_defaults(func=goal_list)
    leaves.append(sp)
    sp = g.add_parser("delete")
    sp.add_argument("--name", required=True)
    sp.set_defaults(func=goal_delete)
    leaves.append(sp)

    sp = g.add_parser("progress")
    sp.add_argument("--basis", choices=("invested", "net_worth"), default="invested")
    sp.add_argument("--months", type=int, default=6, help="complete months of saving to average (default 6)")
    sp.add_argument("--as-of", help="date (default: today)")
    sp.set_defaults(func=goal_progress)
    leaves.append(sp)

    g = groups.add_parser("target", help="allocation targets and limits").add_subparsers(dest="command", required=True)
    sp = g.add_parser("set")
    sp.add_argument("--dimension", required=True, choices=DIMENSIONS)
    sp.add_argument("--bucket", required=True, help="e.g. equity, USD, NL, emerging, Technology, or '*'")
    sp.add_argument("--target")
    sp.add_argument("--min")
    sp.add_argument("--max")
    sp.set_defaults(func=target_set)
    leaves.append(sp)
    sp = g.add_parser("list")
    sp.add_argument("--dimension", choices=DIMENSIONS)
    sp.set_defaults(func=target_list)
    leaves.append(sp)
    sp = g.add_parser("delete")
    sp.add_argument("--dimension", required=True, choices=DIMENSIONS)
    sp.add_argument("--bucket", required=True)
    sp.set_defaults(func=target_delete)
    leaves.append(sp)

    g = groups.add_parser("profile", help="facts about you, stored in settings").add_subparsers(dest="command", required=True)
    sp = g.add_parser("set")
    sp.add_argument("--key", required=True)
    sp.add_argument("--value", required=True)
    sp.set_defaults(func=profile_set)
    leaves.append(sp)
    sp = g.add_parser("get")
    sp.add_argument("--key", help="one key (default: all)")
    sp.set_defaults(func=profile_get)
    leaves.append(sp)
    sp = g.add_parser("delete")
    sp.add_argument("--key", required=True)
    sp.set_defaults(func=profile_delete)
    leaves.append(sp)

    for leaf in leaves:
        ru.add_db_arg(leaf)
    args = p.parse_args()
    conn = db.connect(args.db)
    db.emit(args.func(conn, args))


if __name__ == "__main__":
    main()
