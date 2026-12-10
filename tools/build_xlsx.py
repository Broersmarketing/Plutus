#!/usr/bin/env python3
"""Turn a JSON spec into an Excel workbook (several sheets, typed cells, totals, a final Sources sheet).

Usage: python tools/build_xlsx.py --spec SPEC.json [--out PATH]
       python tools/build_xlsx.py --spec - [--out PATH]        (spec on stdin)
Output: JSON with the path written, and per sheet the header row, row count and totals.

Spec: {"title": ..., "filename": "report.xlsx", "sources": [{"item", "as_of", "origin"}],
       "sheets": [{"name", "title", "notes": [...], "totals": true, "sources": [...],
                   "columns": [{"header", "type": text|money|number|integer|percent|date, "currency", "width"}],
                   "rows": [[...], ...]}]}
Numbers are written as numbers, dates as dates, text always as text (never as a formula). Totals are
summed here in Decimal and written as values. Without --out the file goes to outputs/<filename>.
The full spec format is described in tools/lib/output_xlsx.py.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, output_xlsx  # noqa: E402


def read_spec(arg: str) -> dict:
    try:
        text = sys.stdin.read() if arg == "-" else Path(arg).read_text(encoding="utf-8")
    except OSError as e:
        db.fail(f"cannot read spec: {e}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        db.fail(f"spec is not valid JSON: {e}")


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter   # keep the usage lines as written
    p.add_argument("--spec", required=True, help="path to the JSON spec, or - for stdin")
    p.add_argument("--out", help="output path (default: outputs/<filename from the spec>)")
    args = p.parse_args(argv)
    spec = read_spec(args.spec)
    if not isinstance(spec, dict):
        db.fail("the spec must be a JSON object")
    out = output_xlsx.resolve_out(args.out, spec.get("filename"), spec.get("title"), ".xlsx")
    try:
        meta = output_xlsx.write_workbook(spec, out)
    except output_xlsx.SpecError as e:
        db.fail(f"invalid spec: {e}")
    except OSError as e:
        db.fail(f"cannot write {out}: {e}")
    db.emit({"tool": "build_xlsx.py", "path": str(out), **meta})


if __name__ == "__main__":
    main()
