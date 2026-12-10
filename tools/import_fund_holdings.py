#!/usr/bin/env python3
"""Load the constituents of an ETF or fund (look-through data) into fund_holdings for one date.

Usage:
  python tools/import_fund_holdings.py --fund WLD --file holdings.csv --as-of YYYY-MM-DD
         [--weight-unit percent|fraction] [--decimal-comma] [--tolerance 1.0] [--allow-gap]
         [--sheet NAME] [--delimiter ';'] [--name-col ..] [--isin-col ..] [--weight-col ..]
         [--country-col ..] [--sector-col ..] [--asset-class-col ..] [--currency CCY] [--dry-run]

The file is the holdings download from the issuer's site (CSV or XLSX). Preamble lines above the header
are skipped automatically; column headers are detected from common English, Dutch and German names or
given explicitly. --as-of is the holdings date printed in the file (it is not read from the file).
Weights are stored as fractions (7.12% -> 0.0712). The tool checks that the weights add up to about 100%:
a gap larger than --tolerance (percentage points, default 1.0) stops the import unless --allow-gap, because
an incomplete file gives a wrong look-through allocation. Rows that share an ISIN (or a name when there is
no ISIN) are merged. The rows for this fund and date are replaced as one set, so re-running is safe.
Output: JSON with the row count, weight sum, gap, top holdings and anything skipped.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "import_fund_holdings.py"
COLUMNS = {
    "name": ["name", "issuer name", "holding name", "holding", "security name", "security", "constituent",
             "naam", "emittent", "bezeichnung", "description"],
    "isin": ["isin", "isin code"],
    "weight": ["weight (%)", "weight %", "weight", "% of net assets", "% of market value", "% of fund",
               "percent of fund", "% weight", "weighting", "weging (%)", "gewicht (%)", "gewichtung (%)",
               "weging", "gewicht", "% of assets", "% net assets"],
    "country": ["location", "country", "country of risk", "land", "standort", "location of risk",
                "trade country name"],
    "sector": ["sector", "gics sector", "sector classification", "industry", "sektor"],
    "asset_class": ["asset class", "asset type", "type", "beleggingscategorie", "anlageklasse"],
}
ASSET_CLASS = {
    "equity": "equity", "equities": "equity", "stock": "equity", "common stock": "equity", "aandelen": "equity",
    "aktien": "equity", "fixed income": "bond", "bond": "bond", "bonds": "bond", "obligaties": "bond",
    "anleihen": "bond", "cash": "cash", "cash and/or derivatives": "cash", "money market": "cash",
    "cash collateral and margins": "cash", "fx": "cash", "futures": "derivative", "future": "derivative",
    "swap": "derivative", "derivative": "derivative", "derivatives": "derivative",
    "commodity": "commodity", "real estate": "real_estate",
}
HUNDRED = Decimal("100")
REQUIRED = [["name", "isin"], ["weight"]]


class HoldingsError(Exception):
    """A holdings set that is not stored. `extra` goes into the JSON next to the message."""

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.extra = extra


def parse_rows(rows: list[list], head: int, cols: dict[str, int], *, unit: str, decimal_comma: bool):
    """Merge file rows into {constituent_key: record}. Returns (records, skipped rows, merged row count)."""
    records: dict[str, dict] = {}
    skipped: list[dict] = []
    merged = 0
    for n, row in enumerate(rows[head + 1:], start=head + 2):
        name = str(ru.cell(row, cols.get("name")))
        isin = str(ru.cell(row, cols.get("isin"))).upper()
        raw_w = ru.cell(row, cols["weight"])
        if not name and not isin and raw_w == "":
            continue  # blank line
        if isin in ("-", "--", "N/A", "NA", "NONE"):
            isin = ""
        try:
            w = ru.to_decimal(raw_w, decimal_comma=decimal_comma)
        except ValueError as e:
            if name or isin:  # footers and disclaimers land here
                skipped.append({"line": n, "text": (name or isin)[:80], "reason": f"no usable weight: {e}"})
            continue
        if not name and not isin:
            skipped.append({"line": n, "text": "", "reason": "weight without a name or ISIN"})
            continue
        if isin and not ru.ISIN_RE.match(isin):
            isin = ""  # some issuers put a ticker or SEDOL in this column for cash lines
        weight = w / HUNDRED if unit == "percent" else w
        key = isin or name.upper()
        country, _ = ru.country_code(str(ru.cell(row, cols.get("country"))))
        sector = str(ru.cell(row, cols.get("sector"))) or None
        raw_class = str(ru.cell(row, cols.get("asset_class")))
        asset_class = ASSET_CLASS.get(raw_class.lower(), raw_class.lower() or None)
        if key in records:
            records[key]["weight"] += weight
            merged += 1
            continue
        records[key] = {"key": key, "name": name or isin, "isin": isin or None, "weight": weight,
                        "country": country, "sector": sector if sector not in ("-", "--") else None,
                        "asset_class": asset_class}
    return records, skipped, merged


def store_holdings(conn, fund, rows: list[list], head: int, cols: dict[str, int], *, path: Path, as_of: str,
                   unit: str = "percent", decimal_comma: bool = False, tolerance: Decimal = Decimal("1.0"),
                   allow_gap: bool = False, dry_run: bool = False, tool: str = TOOL,
                   note: str | None = None) -> dict:
    """Check one fund's holdings table and store it as the set for (fund, as_of). Raises HoldingsError when
    there is nothing to load or the weights do not add up; nothing is written then."""
    records, skipped, merged = parse_rows(rows, head, cols, unit=unit, decimal_comma=decimal_comma)
    if not records:
        raise HoldingsError("no constituent rows with a weight were found below the header",
                            header_line=head + 1, skipped=skipped[:20])

    total = sum((r["weight"] for r in records.values()), Decimal("0"))
    total_pct = total * HUNDRED
    gap_pp = HUNDRED - total_pct
    within = abs(gap_pp) <= tolerance
    check = {"weight_sum_pct": str(total_pct.quantize(Decimal("0.0001"))),
             "gap_pct_points": str(gap_pp.quantize(Decimal("0.0001"))),
             "tolerance_pct_points": str(tolerance), "within_tolerance": within}
    if not within and not allow_gap:
        hint = "the file may be truncated or filtered"
        if unit == "percent" and Decimal("0.5") <= total_pct <= Decimal("1.5"):
            hint = "the weights look like fractions; try --weight-unit fraction"
        elif unit == "fraction" and Decimal("5000") <= total_pct:
            hint = "the weights look like percentages; drop --weight-unit fraction"
        raise HoldingsError(f"weights add up to {check['weight_sum_pct']}%, not 100% ({hint}); "
                            "pass --allow-gap to load it anyway", **check, constituents=len(records))

    new = {k: (r["name"], r["isin"], ru.dec_str(r["weight"]), r["country"], r["sector"], r["asset_class"])
           for k, r in records.items()}
    old_rows = conn.execute("SELECT * FROM fund_holdings WHERE fund_instrument_id = ? AND as_of = ?",
                            (fund["id"], as_of)).fetchall()
    old = {r["constituent_key"]: (r["constituent_name"], r["constituent_isin"], r["weight"], r["country"],
                                  r["sector"], r["asset_class"]) for r in old_rows}
    same = set(old) == set(new) and all(
        old[k][:2] == new[k][:2] and Decimal(old[k][2]) == Decimal(new[k][2]) and old[k][3:] == new[k][3:]
        for k in new)

    source_id = None
    if not same and not dry_run:
        label = f"holdings of {fund['symbol'] or fund['isin']} as of {as_of}"
        source_id = ru.file_source(conn, tool, path, note=f"{label}; {note}" if note else label)
        conn.execute("DELETE FROM fund_holdings WHERE fund_instrument_id = ? AND as_of = ?", (fund["id"], as_of))
        conn.executemany(
            "INSERT INTO fund_holdings(fund_instrument_id, as_of, constituent_key, constituent_name, "
            "constituent_isin, weight, country, sector, asset_class, source_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(fund["id"], as_of, k, *v, source_id) for k, v in new.items()])
        db.finish_source(conn, source_id, len(new), status="ok" if within else "partial")
        conn.commit()

    ranked = sorted(records.values(), key=lambda r: -r["weight"])
    unmapped = sorted({r["country"] for r in records.values()
                       if r["country"] and not ru.country_code(r["country"])[1]})
    warnings = []
    if not within:
        warnings.append(f"weights add up to {check['weight_sum_pct']}%; look-through shares for this fund "
                        "are off by the gap")
    if unmapped:
        warnings.append("some countries were stored as written because they are not in the ISO lookup")
    if as_of > db.today():
        warnings.append("the holdings date is in the future")
    return {
        "fund": fund["symbol"] or fund["isin"], "fund_instrument_id": fund["id"], "as_of": as_of,
        "file": path.name, "dry_run": dry_run, "source_id": source_id,
        "status": "unchanged" if same else ("checked" if dry_run else ("replaced" if old else "loaded")),
        "constituents": len(records), "previous_constituents": len(old),
        **check,
        "merged_duplicate_rows": merged,
        "negative_weights": sum(1 for r in records.values() if r["weight"] < 0),
        "without_isin": sum(1 for r in records.values() if not r["isin"]),
        "columns_used": {k: str(rows[head][i]).strip() for k, i in cols.items()},
        "columns_missing": sorted(set(COLUMNS) - set(cols)),
        "top_holdings": [{"name": r["name"], "isin": r["isin"],
                          "weight_pct": str((r["weight"] * HUNDRED).quantize(Decimal("0.0001")))}
                         for r in ranked[:10]],
        "unmapped_countries": unmapped,
        "skipped_rows": skipped[:30], "skipped_count": len(skipped),
        "warnings": warnings,
    }


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--fund", required=True, help="the ETF/fund: symbol, ISIN or instrument id")
    p.add_argument("--currency", help="pick the listing when the fund exists in several currencies")
    p.add_argument("--file", required=True, help="CSV or XLSX downloaded from the issuer")
    p.add_argument("--as-of", required=True, help="holdings date stated in the file")
    p.add_argument("--weight-unit", choices=("percent", "fraction"), default="percent",
                   help="percent: 7.12 means 7.12%% (default); fraction: 0.0712 means 7.12%%")
    p.add_argument("--decimal-comma", action="store_true", help="numbers look like 7,12")
    p.add_argument("--tolerance", default="1.0", help="accepted gap to 100%% in percentage points (default 1.0)")
    p.add_argument("--allow-gap", action="store_true", help="load even when the weights do not add up to 100%%")
    p.add_argument("--sheet", help="worksheet name for XLSX (default: first sheet)")
    p.add_argument("--delimiter", help="CSV column separator (default: detected)")
    for c in COLUMNS:
        p.add_argument(f"--{c.replace('_', '-')}-col", help=f"header of the {c.replace('_', ' ')} column")
    p.add_argument("--dry-run", action="store_true", help="read and check, write nothing")
    args = p.parse_args()
    conn = db.connect(args.db)

    as_of = ru.parse_date(args.as_of, "--as-of")
    tolerance = ru.cli_decimal(args.tolerance, "--tolerance")
    fund = ru.resolve_instrument(conn, args.fund, ru.parse_currency(args.currency) if args.currency else None)
    if fund["asset_class"] not in ("etf", "fund"):
        db.fail(f"{fund['symbol'] or fund['isin']} is a {fund['asset_class']}, not an etf or fund; "
                "fix its asset class with tools/instrument.py update if that is wrong")
    path = Path(args.file)
    if not path.is_file():
        db.fail(f"file not found: {path}")

    rows = ru.read_table(path, sheet=args.sheet, delimiter=args.delimiter)
    wanted = {k: list(v) for k, v in COLUMNS.items()}
    for key in wanted:
        given = getattr(args, f"{key}_col")
        if given:
            wanted[key] = [given]
    head, cols = ru.find_header(rows, wanted, REQUIRED)
    try:
        out = store_holdings(conn, fund, rows, head, cols, path=path, as_of=as_of, unit=args.weight_unit,
                             decimal_comma=args.decimal_comma, tolerance=tolerance, allow_gap=args.allow_gap,
                             dry_run=args.dry_run)
    except HoldingsError as e:
        db.fail(str(e), **e.extra)
    db.emit(out)


if __name__ == "__main__":
    main()
