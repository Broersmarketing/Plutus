#!/usr/bin/env python3
"""House value estimate from the published CBS price index of existing owner-occupied homes.

Usage:
  python tools/house_index.py fetch [--region NL01]
  python tools/house_index.py import --file index.csv --series cbs_existing_homes:PV26
  python tools/house_index.py list
  python tools/house_index.py estimate --asset Home [--region PV26] [--as-of YYYY-MM-DD] [--confirm]
  (every subcommand also takes --db PATH)

fetch     downloads the CBS StatLine index "Bestaande koopwoningen; verkoopprijzen prijsindex 2020=100"
          through the public OData API (GET only, no key, nothing from the ledger is sent) and stores it as
          series 'cbs_existing_homes:<region>'. Region codes:
            NL01            the Netherlands, MONTHLY (table 85773NED)
            LD01-LD04       parts of the country, QUARTERLY (table 85792NED)
            PV20-PV31       provinces, e.g. PV26 Utrecht, PV27 Noord-Holland, QUARTERLY (85792NED)
            GM0363 GM0518 GM0599 GM0344   Amsterdam, The Hague, Rotterdam, Utrecht city, QUARTERLY (85792NED)
            CR01-CR40       COROP areas, e.g. CR23 Groot-Amsterdam, QUARTERLY (85819NED)
          A month is stored as YYYY-MM. A quarter is stored under its FIRST month (Q2 2026 -> 2026-04) and
          stands for the whole quarter. Periods CBS has not yet marked final ('Voorlopig') are kept and marked
          provisional. A value CBS revises is updated; running fetch twice changes nothing the second time.
import    the offline fallback: a CSV with columns period,value[,status]. period is YYYY-MM, YYYY-Qn or a CBS
          key (2026MM08, 2026KW02); status 'provisional' / 'voorlopig' marks a provisional figure. Name the
          series cbs_existing_homes:<region> to use it with estimate.
list      the stored series: granularity, first and latest period, provisional periods.
estimate  takes the latest REAL valuation of a property (any method except index_adjusted) and moves it by
          index(latest period on or before --as-of) / index(period of that valuation). Without --confirm it
          only shows the result. With --confirm it stores a valuation with method 'index_adjusted' on --as-of,
          replacing an earlier index estimate on that date, and remembers the region for that asset.
          Refused: a real valuation already exists on --as-of; the asset is not a property; the base valuation
          is older than the series; the index has no period after the valuation's period yet.
The result is an estimate from a published price index, not a valuation: it follows the average existing
home in the region, not this house, and it runs only to the latest published period (CBS publishes each
period some weeks after it ends). It never replaces or silences a real valuation: the yearly reminder to
revalue (tools/dates.py, tools/data_quality.py) keeps counting from the real valuation.
CBS open data, licence CC BY 4.0 (source: CBS). Output: JSON.
"""
from __future__ import annotations

import argparse
import calendar
import csv
import json
import re
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, valuation  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "house_index.py"
METHOD = "index_adjusted"
LABEL = "estimate from a published price index, not a valuation"
PREFIX = "cbs_existing_homes"
API = "https://opendata.cbs.nl/ODataApi/odata"
LICENCE = "CBS open data, CC BY 4.0 (source: CBS)"
BASE = "2020=100"
TOPIC = "PrijsindexVerkoopprijzen_1"
# region code prefix -> (table, granularity); NL01 has its own monthly table
NATIONAL = ("85773NED", "month")
REGIONAL = {"LD": ("85792NED", "quarter"), "PV": ("85792NED", "quarter"), "GM": ("85792NED", "quarter"),
            "CR": ("85819NED", "quarter")}
SERIES_RE = re.compile(r"^[a-z0-9_]+:[A-Z0-9]+$")
REGION_RE = re.compile(r"^[A-Z]{2}[0-9]{2,4}$")


# ---------- periods ----------

def period_from_key(key: str) -> tuple[str, str] | None:
    """CBS period key or CSV period -> (YYYY-MM, granularity). Years and anything else -> None."""
    k = key.strip().upper()
    m = re.fullmatch(r"(\d{4})MM(0[1-9]|1[0-2])", k) or re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", k)
    if m:
        return f"{m.group(1)}-{m.group(2)}", "month"
    m = re.fullmatch(r"(\d{4})KW0?([1-4])", k) or re.fullmatch(r"(\d{4})-?Q([1-4])", k)
    if m:
        return f"{m.group(1)}-{3 * int(m.group(2)) - 2:02d}", "quarter"
    return None


def period_ends(period: str, granularity: str) -> str:
    """Last day covered by a stored period (a quarter is stored under its first month)."""
    y, m = int(period[:4]), int(period[5:7])
    if granularity == "quarter":
        m += 2
    return date(y, m, calendar.monthrange(y, m)[1]).isoformat()


def region_table(region: str) -> tuple[str, str]:
    if region == "NL01":
        return NATIONAL
    if not REGION_RE.match(region) or region[:2] not in REGIONAL:
        db.fail(f"unknown region code {region!r}: use NL01 (national, monthly), LDnn, PVnn, GMnnnn or CRnn "
                "(see --help)")
    return REGIONAL[region[:2]]


def norm_region(text: str) -> str:
    return text.strip().upper()


# ---------- series storage ----------

def meta_key(series: str) -> str:
    return f"house_index_meta:{series}"


def get_meta(conn, series: str) -> dict | None:
    raw = db.get_setting(conn, meta_key(series))
    return json.loads(raw) if raw else None


def put_meta(conn, series: str, meta: dict) -> None:
    conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (meta_key(series), json.dumps(meta, ensure_ascii=False, sort_keys=True)))


def store_points(conn, series: str, points: dict[str, Decimal], source_id: int) -> dict:
    """Upsert period -> value. Returns counts; an unchanged point keeps its original source_id."""
    added = revised = unchanged = 0
    revisions = []
    for period in sorted(points):
        value = points[period]
        old = conn.execute("SELECT value FROM price_index WHERE series = ? AND period = ?", (series, period)).fetchone()
        if old is None:
            conn.execute("INSERT INTO price_index(series, period, value, source_id) VALUES (?,?,?,?)",
                         (series, period, ru.dec_str(value), source_id))
            added += 1
        elif Decimal(old["value"]) != value:
            conn.execute("UPDATE price_index SET value = ?, source_id = ? WHERE series = ? AND period = ?",
                         (ru.dec_str(value), source_id, series, period))
            revised += 1
            revisions.append({"period": period, "from": old["value"], "to": ru.dec_str(value)})
        else:
            unchanged += 1
    return {"added": added, "revised": revised, "unchanged": unchanged, "revisions": revisions[:24]}


def series_range(conn, series: str) -> dict:
    r = conn.execute("SELECT COUNT(*) AS n, MIN(period) AS first, MAX(period) AS last FROM price_index "
                     "WHERE series = ?", (series,)).fetchone()
    return {"points": r["n"], "first_period": r["first"], "latest_period": r["last"]}


# ---------- fetch ----------

def http_get(url: str, params: dict | None = None) -> dict:
    """One GET to the CBS OData API. Public statistics; nothing from the ledger is in the request."""
    import requests
    try:
        r = requests.get(url, params=params, timeout=60, headers={"User-Agent": "Plutus/1.0 (personal use)"})
    except requests.RequestException as e:
        db.fail(f"could not reach CBS: {type(e).__name__}", url=url)
    if r.status_code != 200:
        db.fail(f"CBS answered HTTP {r.status_code}", url=url)
    try:
        return json.loads(r.text, parse_float=Decimal)
    except ValueError:
        db.fail("CBS did not return JSON", url=url)


def get_all(url: str, params: dict | None = None) -> list[dict]:
    rows, nxt = [], None
    page = http_get(url, params)
    while True:
        rows += page.get("value", [])
        nxt = page.get("odata.nextLink")
        if not nxt:
            return rows
        page = http_get(nxt)


def cmd_fetch(conn, args) -> dict:
    region = norm_region(args.region)
    table, granularity = region_table(region)
    series = f"{PREFIX}:{region}"
    params = {"$format": "json", "$select": f"Perioden,{TOPIC}"}
    title = "Nederland"
    if table != NATIONAL[0]:
        regions = {r["Key"].strip(): (r.get("Title") or "").strip()
                   for r in get_all(f"{API}/{table}/RegioS", {"$format": "json"})}
        if region not in regions:
            db.fail(f"CBS table {table} has no region {region}", known=sorted(regions))
        title = regions[region]
        params["$filter"] = f"RegioS eq '{region.ljust(6)}'"
        params["$select"] = f"RegioS,Perioden,{TOPIC}"
    status = {p["Key"].strip(): (p.get("Status") or "").strip()
              for p in get_all(f"{API}/{table}/Perioden", {"$format": "json"})}
    points, provisional, skipped = {}, [], 0
    for row in get_all(f"{API}/{table}/TypedDataSet", params):
        key = str(row.get("Perioden", "")).strip()
        parsed = period_from_key(key)
        if parsed is None or parsed[1] != granularity:
            continue                                   # years, and quarters in the monthly table
        value = row.get(TOPIC)
        if value is None:
            skipped += 1                               # CBS has no figure for this period ('.')
            continue
        value = ru.to_decimal(value)
        if value <= 0:
            skipped += 1
            continue
        points[parsed[0]] = value
        if status.get(key, "Definitief").lower() != "definitief":
            provisional.append(parsed[0])
    if not points:
        db.fail(f"CBS returned no index figures for {region} in {table}")
    old = get_meta(conn, series)
    rebased = bool(old and old.get("table") not in (table, None) and old.get("source") == "cbs_odata")
    url = f"{API}/{table}/TypedDataSet"
    sid = db.start_source(conn, "api", TOOL, url, note=f"CBS {table} region {region} ({title}), {BASE}; {LICENCE}")
    if rebased:                                        # a new CBS table (new base year): the old points do not mix
        conn.execute("DELETE FROM price_index WHERE series = ?", (series,))
    counts = store_points(conn, series, points, sid)
    put_meta(conn, series, {"source": "cbs_odata", "table": table, "base": BASE, "granularity": granularity,
                            "region": region, "region_title": title, "provisional": sorted(provisional),
                            "updated_at": db.now_utc(), "licence": LICENCE})
    db.finish_source(conn, sid, counts["added"] + counts["revised"])
    conn.commit()
    return {"action": "fetch", "series": series, "region": region, "region_title": title, "table": table,
            "base": BASE, "granularity": granularity, **series_range(conn, series), **counts,
            "rebased_series_replaced": rebased, "provisional_periods": sorted(provisional),
            "periods_without_figure": skipped, "source_id": sid, "licence": LICENCE,
            "notes": ["A quarter is stored under its first month (Q2 -> YYYY-04) and stands for the whole quarter."
                      if granularity == "quarter" else "One point per calendar month.",
                      "Sent to CBS: the table id and region code only. Nothing from the ledger."]}


# ---------- import (offline fallback) ----------

def cmd_import(conn, args) -> dict:
    series = args.series.strip()
    if not SERIES_RE.match(series):
        db.fail("--series must look like source:REGION, e.g. cbs_existing_homes:PV26")
    path = Path(args.file)
    if not path.is_file():
        db.fail(f"file not found: {path}")
    text = path.read_text(encoding="utf-8-sig")
    dialect = ";" if text.count(";") > text.count(",") else ","
    reader = csv.DictReader(text.splitlines(), delimiter=dialect)
    cols = {(c or "").strip().lower(): c for c in (reader.fieldnames or [])}
    if "period" not in cols or "value" not in cols:
        db.fail("the CSV needs a header with columns period,value (and optionally status)",
                columns=reader.fieldnames)
    points, provisional, final, grans, bad = {}, set(), set(), set(), []
    for n, row in enumerate(reader, start=2):
        raw_p, raw_v = (row.get(cols["period"]) or "").strip(), (row.get(cols["value"]) or "").strip()
        parsed = period_from_key(raw_p)
        try:
            value = ru.to_decimal(raw_v)
        except ValueError:
            value = None
        if parsed is None or value is None or value <= 0:
            bad.append({"line": n, "period": raw_p, "value": raw_v})
            continue
        if parsed[0] in points and points[parsed[0]] != value:
            db.fail(f"period {raw_p} appears twice with different values (line {n})")
        points[parsed[0]] = value
        grans.add(parsed[1])
        st = (row.get(cols["status"]) if "status" in cols else "") or ""
        (provisional if st.strip().lower() in ("provisional", "voorlopig", "nader voorlopig") else final).add(parsed[0])
    if bad:
        db.fail(f"{len(bad)} line(s) are not a period and a positive number; nothing was imported", lines=bad[:20])
    if not points:
        db.fail("the CSV has no rows")
    if len(grans) > 1:
        db.fail("the CSV mixes months and quarters; one series has one granularity")
    granularity = grans.pop()
    old = get_meta(conn, series)
    if old and old.get("granularity") != granularity:
        db.fail(f"{series} is stored per {old.get('granularity')}; this file is per {granularity}")
    sid = ru.file_source(conn, TOOL, path, note=f"price index series {series}")
    counts = store_points(conn, series, points, sid)
    prov = (set((old or {}).get("provisional", [])) - final) | provisional
    put_meta(conn, series, {**(old or {}), "source": (old or {}).get("source", "csv"),
                            "base": (old or {}).get("base", "as in the file"), "granularity": granularity,
                            "region": series.split(":", 1)[1], "provisional": sorted(prov),
                            "updated_at": db.now_utc(), "last_csv": path.name})
    db.finish_source(conn, sid, counts["added"] + counts["revised"])
    conn.commit()
    return {"action": "import", "series": series, "granularity": granularity, "file": path.name,
            **series_range(conn, series), **counts, "provisional_periods": sorted(prov), "source_id": sid}


def cmd_list(conn, args) -> dict:
    out = []
    for r in conn.execute("SELECT DISTINCT series FROM price_index ORDER BY series"):
        meta = get_meta(conn, r["series"]) or {}
        rng = series_range(conn, r["series"])
        out.append({"series": r["series"], "region_title": meta.get("region_title"), "table": meta.get("table"),
                    "base": meta.get("base"), "granularity": meta.get("granularity"), **rng,
                    "latest_period_ends": period_ends(rng["latest_period"], meta.get("granularity", "month")),
                    "provisional_periods": meta.get("provisional", []), "updated_at": meta.get("updated_at")})
    remembered = [{"asset_id": int(r["key"].split(":")[1]), "region": r["value"]} for r in
                  conn.execute("SELECT key, value FROM settings WHERE key LIKE 'house_index_region:%' ORDER BY key")]
    return {"series": out, "remembered_regions": remembered}


# ---------- estimate ----------

def resolve_asset(conn, key: str):
    key = key.strip()
    row = conn.execute("SELECT * FROM manual_assets WHERE lower(name) = lower(?)", (key,)).fetchone()
    if row is None and key.isdigit():
        row = conn.execute("SELECT * FROM manual_assets WHERE id = ?", (int(key),)).fetchone()
    if row is None:
        db.fail(f"no manual asset called {key!r}",
                known=[r["name"] for r in conn.execute("SELECT name FROM manual_assets ORDER BY name")])
    return row


def index_at(conn, series: str, month: str):
    """Latest stored point on or before `month` (YYYY-MM)."""
    return conn.execute("SELECT period, value, source_id FROM price_index WHERE series = ? AND period <= ? "
                        "ORDER BY period DESC LIMIT 1", (series, month)).fetchone()


def cmd_estimate(conn, args) -> dict:
    asset = resolve_asset(conn, args.asset)
    as_of = core.parse_date(args.as_of, "--as-of")
    if as_of > db.today():
        db.fail("--as-of is in the future; an index estimate can only use periods already published")
    if asset["kind"] != "property":
        db.fail(f"{asset['name']} is a {asset['kind']}; the house price index applies to a property only")
    if asset["closed_at"] and as_of >= asset["closed_at"]:
        db.fail(f"{asset['name']} was closed on {asset['closed_at']}")
    if asset["acquired_date"] and as_of < asset["acquired_date"]:
        db.fail(f"{asset['name']} was acquired on {asset['acquired_date']}, after --as-of")
    setting = f"house_index_region:{asset['id']}"
    remembered = db.get_setting(conn, setting)
    if args.region:
        region, region_from = norm_region(args.region), "argument"
    elif remembered:
        region, region_from = remembered, "remembered for this asset"
    else:
        db.fail(f"no region chosen for {asset['name']} yet: pass --region (NL01 national, PVnn province, "
                "CRnn COROP area, GMnnnn for the four big cities; see --help)")
    if not REGION_RE.match(region):
        db.fail(f"unknown region code {region!r}")
    series = f"{PREFIX}:{region}"
    meta = get_meta(conn, series) or {}
    rng = series_range(conn, series)
    if not rng["points"]:
        db.fail(f"no index stored for {region}: run tools/house_index.py fetch --region {region} first")
    granularity = meta.get("granularity", "month")

    same_day = conn.execute("SELECT * FROM valuations WHERE manual_asset_id = ? AND as_of = ?",
                            (asset["id"], as_of)).fetchone()
    if same_day is not None and same_day["method"] != METHOD:
        db.fail(f"{asset['name']} already has a {same_day['method']} valuation on {as_of}; an index estimate "
                "never replaces a real valuation")
    base = conn.execute("SELECT * FROM valuations WHERE manual_asset_id = ? AND as_of <= ? AND method != ? "
                        "ORDER BY as_of DESC LIMIT 1", (asset["id"], as_of, METHOD)).fetchone()
    if base is None:
        db.fail(f"{asset['name']} has no real valuation on or before {as_of} to start from; record one with "
                "tools/manual_asset.py revalue (WOZ letter, appraisal or your own estimate)")
    b = index_at(conn, series, base["as_of"][:7])
    if b is None:
        db.fail(f"the base valuation of {base['as_of']} is older than the index series {series}, which starts "
                f"in {rng['first_period']}")
    t = index_at(conn, series, as_of[:7])
    if t["period"] <= b["period"]:
        db.fail(f"nothing to move yet: the latest published period on or before {as_of} is {t['period']}, the "
                f"same period as the base valuation of {base['as_of']}",
                latest_period=t["period"], latest_period_ends=period_ends(t["period"], granularity))
    bv, tv, base_value = Decimal(b["value"]), Decimal(t["value"]), Decimal(base["value"])
    if bv <= 0:
        db.fail(f"index value for {b['period']} is not positive")
    estimate = valuation.q2(base_value * tv / bv)
    t_ends = period_ends(t["period"], granularity)
    provisional = [p for p in (b["period"], t["period"]) if p in set(meta.get("provisional", []))]
    note = (f"estimate from published price index {series}"
            + (f" (CBS {meta['table']}, {meta.get('base')})" if meta.get("table") else "")
            + f": {t['period']} index {t['value']} / {b['period']} index {b['value']}, applied to the "
              f"{base['method']} valuation of {ru.dec_str(base_value)} {asset['currency']} on {base['as_of']}"
            + (f"; provisional figure(s): {', '.join(provisional)}" if provisional else ""))
    warnings = []
    if asset["currency"] != "EUR":
        warnings.append(f"{asset['name']} is valued in {asset['currency']}; the CBS index follows Dutch homes in EUR")
    if provisional:
        warnings.append(f"CBS marks {', '.join(provisional)} as provisional; the figure may still be revised")
    if args.region and remembered and remembered != region:
        warnings.append(f"region changed from {remembered} to {region}")
    later = conn.execute("SELECT MIN(as_of) AS d FROM valuations WHERE manual_asset_id = ? AND as_of > ? AND method != ?",
                         (asset["id"], as_of, METHOD)).fetchone()["d"]
    if later:
        warnings.append(f"a real valuation dated {later} exists after --as-of; from that date it is the value")

    status, sid, previous = "preview", None, None
    if same_day is not None:
        previous = {"value": valuation.q2(Decimal(same_day["value"])), "source_note": same_day["source_note"]}
    if args.confirm:
        if same_day is not None and Decimal(same_day["value"]) == estimate and same_day["source_note"] == note:
            status, sid = "unchanged", same_day["source_id"]
        else:
            sid = db.start_source(conn, "derived", TOOL, f"estimate {asset['name']} {as_of}", note=note)
            if same_day is not None:
                conn.execute("UPDATE valuations SET value = ?, source_note = ?, source_id = ? WHERE id = ?",
                             (ru.dec_str(estimate), note, sid, same_day["id"]))
                status = "replaced"
            else:
                conn.execute("INSERT INTO valuations(manual_asset_id, as_of, value, method, source_note, source_id) "
                             "VALUES (?,?,?,?,?,?)", (asset["id"], as_of, ru.dec_str(estimate), METHOD, note, sid))
                status = "added"
            db.finish_source(conn, sid, 1)
        conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (setting, region))
        conn.commit()
    notes = [f"This is an {LABEL}.",
             f"Index periods lag: the index runs to {t['period']} (covers up to {t_ends}); price moves after that "
             "are not in this figure.",
             "The index follows the average existing home in the region, not this house: its condition, "
             "improvements and street are not in it.",
             f"The yearly reminder to revalue keeps counting from the real valuation of {base['as_of']}."]
    if status == "preview":
        notes.append("Preview only: nothing was written. Add --confirm to store it as an index_adjusted valuation.")
    return {"action": status, "written": status in ("added", "replaced"), "label": LABEL,
            "asset": asset["name"], "asset_id": asset["id"], "currency": asset["currency"], "as_of": as_of,
            "estimate": estimate, "method": METHOD,
            "change": valuation.q2(estimate - base_value),
            "change_pct": str(((tv / bv - 1) * 100).quantize(Decimal("0.01"))),
            "base_valuation": {"as_of": base["as_of"], "value": valuation.q2(base_value), "method": base["method"]},
            "index": {"series": series, "region": region, "region_from": region_from,
                      "region_title": meta.get("region_title"), "table": meta.get("table"), "base": meta.get("base"),
                      "granularity": granularity, "base_period": b["period"], "base_index": b["value"],
                      "index_period": t["period"], "index_value": t["value"], "index_period_ends": t_ends,
                      "latest_stored_period": rng["latest_period"], "provisional_periods_used": provisional},
            "source_note": note, "source_id": sid, "previous_estimate_on_this_date": previous,
            "warnings": warnings, "notes": notes}


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("fetch", help="download the CBS index for one region")
    core.add_common(s, as_of=False)
    s.add_argument("--region", default="NL01", help="NL01 (default), LDnn, PVnn, GMnnnn or CRnn")
    s = sub.add_parser("import", help="load an index series from a CSV (offline fallback)")
    core.add_common(s, as_of=False)
    s.add_argument("--file", required=True)
    s.add_argument("--series", required=True, help="e.g. cbs_existing_homes:PV26")
    s = sub.add_parser("list", help="stored series")
    core.add_common(s, as_of=False)
    s = sub.add_parser("estimate", help="move the latest real valuation of a property by the index")
    core.add_common(s)
    s.add_argument("--asset", required=True)
    s.add_argument("--region", help="region code; remembered per asset after a --confirm")
    s.add_argument("--confirm", action="store_true", help="store the estimate (without it: preview only)")
    args = p.parse_args()
    conn = db.connect(args.db)
    db.init_schema(conn)          # creates the price_index table in a ledger made before this tool existed
    db.emit({"fetch": cmd_fetch, "import": cmd_import, "list": cmd_list, "estimate": cmd_estimate}[args.cmd](conn, args))


if __name__ == "__main__":
    main()
