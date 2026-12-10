"""Write a workbook from a plain JSON-like spec. Shared by build_xlsx.py and export_dashboard.py.

Spec (everything except `sheets` is optional):

    {"title": "Portfolio report", "filename": "report.xlsx",
     "sources": [{"item": "Net worth", "as_of": "2026-09-30", "origin": "tools/net_worth.py"}],
     "sheets": [
       {"name": "Holdings", "title": "Holdings on 2026-09-30", "notes": ["All values in EUR."],
        "columns": [{"header": "Name", "type": "text", "width": 28},
                    {"header": "Bought", "type": "date"},
                    {"header": "Value", "type": "money", "currency": "EUR"},
                    {"header": "Weight", "type": "percent"}],
        "rows": [["Demo World ETF", "2025-12-31", "15232.00", "0.2302"]],
        "totals": true,
        "sources": [{"item": "Prices", "as_of": "2026-09-30", "origin": "prices table"}]}]}

Column types: text, money, number, integer, percent (a fraction: 0.25 shows as 25.00%), date (ISO string).
A row is a list in column order, or an object keyed by the column's `key` (or header). One cell may override
its column type with {"v": value, "type": "money"}. A sheet may hold several stacked tables through
"tables": [{"title", "columns", "rows", "totals"}] instead of "columns"/"rows".

Totals: "totals": true adds a row summing every money column plus any column marked "total": true.
The sums are computed here in Decimal and written as plain values (no spreadsheet formulas).

Text is always stored as text: a description starting with "=" never becomes a formula.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .db import ROOT

TYPES = ("text", "money", "number", "integer", "percent", "date")
NUMERIC = ("money", "number", "integer", "percent")
FORMATS = {
    "money": "#,##0.00",
    "number": "#,##0.####",
    "integer": "#,##0",
    "percent": "0.00%",
    "date": "yyyy-mm-dd",
}
SOURCES_SHEET = "Sources"
MAX_WIDTH = 60
MIN_WIDTH = 8

TITLE_FONT = Font(bold=True, size=14)
SUBTITLE_FONT = Font(bold=True, size=11)
NOTE_FONT = Font(italic=True, color="555555")
HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
TOTAL_FONT = Font(bold=True)
TOTAL_BORDER = Border(top=Side(style="thin"), bottom=Side(style="double"))


class SpecError(ValueError):
    """The spec is not usable; the message says where."""


def output_dir() -> Path:
    """Where generated files go by default: outputs/ in the project (or $PLUTUS_OUTPUT_DIR)."""
    return Path(os.environ.get("PLUTUS_OUTPUT_DIR") or ROOT / "outputs")


def slug(text: str, default: str = "output") -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", str(text or "")).strip("-").lower()
    return s[:60] or default


def resolve_out(explicit: str | None, filename: str | None, title: str | None, suffix: str) -> Path:
    """--out wins; otherwise outputs/<filename or slug of the title><suffix>. Only the base name of
    `filename` is used, so a spec can never write outside outputs/."""
    if explicit:
        return Path(explicit).expanduser()
    name = Path(str(filename)).name if filename else slug(title) + suffix
    if not name.lower().endswith(suffix):
        name += suffix
    return output_dir() / name


def atomic_save(path: Path, save) -> None:
    """Write through a temp file in the same directory, then rename: a failure half-way never
    leaves a damaged file where a good one was."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=path.suffix, dir=path.parent)
    os.close(fd)
    try:
        save(tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def clean_text(value) -> str:
    return ILLEGAL_CHARACTERS_RE.sub("", str(value))


def to_decimal(value) -> Decimal | None:
    """Decimal from a number or numeric string; None when it is not a finite number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip().replace(",", "")) if isinstance(value, str) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def to_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def sheet_name(raw: str, used: set[str]) -> str:
    """Excel limits: 31 characters, none of []:*?/\\ , unique regardless of case."""
    base = re.sub(r"[\[\]:*?/\\]", " ", clean_text(raw or "Sheet")).strip().strip("'")[:31] or "Sheet"
    name, n = base, 2
    while name.lower() in used:
        tail = f" ({n})"
        name = base[: 31 - len(tail)] + tail
        n += 1
    used.add(name.lower())
    return name


def normalise_columns(columns, where: str) -> list[dict]:
    if not isinstance(columns, list) or not columns:
        raise SpecError(f"{where}: 'columns' must be a non-empty list")
    out = []
    for i, c in enumerate(columns):
        c = {"header": c} if isinstance(c, str) else dict(c or {})
        header = clean_text(c.get("header", c.get("key", f"Column {i + 1}")))
        ctype = c.get("type", "text")
        if ctype not in TYPES:
            raise SpecError(f"{where}: column '{header}' has unknown type '{ctype}' (use one of {', '.join(TYPES)})")
        currency = re.sub(r"[^A-Za-z]", "", str(c.get("currency") or ""))[:5].upper()
        out.append({"header": header, "key": c.get("key", header), "type": ctype, "width": c.get("width"),
                    "currency": currency, "total": bool(c.get("total"))})
    return out


def normalise_tables(sheet: dict, where: str) -> list[dict]:
    """A sheet is either one table (columns/rows at sheet level) or a list under 'tables'."""
    raw = sheet.get("tables")
    if raw is None:
        raw = [{k: sheet.get(k) for k in ("columns", "rows", "totals")}] if sheet.get("columns") else []
    if not isinstance(raw, list):
        raise SpecError(f"{where}: 'tables' must be a list")
    tables = []
    for ti, t in enumerate(raw):
        tw = f"{where}, table {ti + 1}"
        if not isinstance(t, dict):
            raise SpecError(f"{tw}: must be an object")
        cols = normalise_columns(t.get("columns"), tw)
        rows = []
        for ri, r in enumerate(t.get("rows") or []):
            if isinstance(r, dict):
                r = [r.get(c["key"]) for c in cols]
            elif not isinstance(r, list):
                raise SpecError(f"{tw}, row {ri + 1}: must be a list or an object")
            if len(r) > len(cols):
                raise SpecError(f"{tw}, row {ri + 1}: {len(r)} cells but only {len(cols)} columns")
            rows.append(list(r) + [None] * (len(cols) - len(r)))
        tables.append({"title": t.get("title"), "columns": cols, "rows": rows, "totals": t.get("totals")})
    return tables


def cell_value(raw, ctype: str):
    """(value to store, type actually used, warning or None). A value that does not fit its column
    type is kept as text and reported, never silently turned into 0."""
    if isinstance(raw, dict) and "v" in raw:
        ctype = raw.get("type", ctype)
        if ctype not in TYPES:
            ctype = "text"
        raw = raw["v"]
    if raw is None or raw == "":
        return None, ctype, None
    if ctype in NUMERIC:
        d = to_decimal(raw)
        if d is None:
            return clean_text(raw), "text", f"'{clean_text(raw)[:30]}' is not a number"
        return (int(d) if ctype == "integer" and d == d.to_integral_value() else d), ctype, None
    if ctype == "date":
        d = to_date(raw)
        if d is None:
            return clean_text(raw), "text", f"'{clean_text(raw)[:30]}' is not a date"
        return d, ctype, None
    if isinstance(raw, bool):
        return ("yes" if raw else "no"), "text", None
    if isinstance(raw, (list, dict)):
        raw = ", ".join(map(str, raw)) if isinstance(raw, list) else str(raw)
    return clean_text(raw), "text", None


def number_format(ctype: str, currency: str = "") -> str:
    if ctype == "money" and currency:
        return f'"{currency}" #,##0.00'
    return FORMATS[ctype]


def table_totals(table: dict) -> tuple[list, dict]:
    """Totals row for a table, summed in Decimal. Returns (row cells, {header: total}).
    Cells that are empty or not numeric are skipped (they are already reported as warnings)."""
    opts = table["totals"] if isinstance(table["totals"], dict) else {}
    label = opts.get("label", "Total")
    wanted = opts.get("columns")
    row, sums = [], {}
    for ci, col in enumerate(table["columns"]):
        if wanted is not None:
            do = col["header"] in wanted or col["key"] in wanted
        else:
            do = col["type"] == "money" or col["total"]
        if do and col["type"] in NUMERIC:
            total = Decimal("0")
            for r in table["rows"]:
                value, used, _ = cell_value(r[ci], col["type"])
                if used in NUMERIC and value is not None:
                    total += Decimal(value)
            sums[col["header"]] = total
            row.append({"v": total, "type": col["type"]})
        else:
            row.append(None)
    if row and row[0] is None:
        row[0] = {"v": label, "type": "text"}
    return row, sums


def _shown_len(value, ctype: str) -> int:
    if value is None:
        return 0
    if ctype == "money":
        return len(f"{Decimal(value):,.2f}") + 5
    if ctype == "percent":
        return 8
    if ctype == "date":
        return 10
    return len(str(value))


def collect_sources(spec: dict, names: list[str]) -> list[list]:
    rows = []
    def add(items, sheet):
        for s in items or []:
            if isinstance(s, str):
                s = {"item": s}
            rows.append([sheet or s.get("sheet") or "", s.get("item") or s.get("label") or "",
                         s.get("as_of") or "", s.get("origin") or s.get("source") or "",
                         s.get("note") or ""])
    add(spec.get("sources"), None)
    for sh, name in zip(spec.get("sheets") or [], names):
        add(sh.get("sources"), name)
    return rows


def layout(spec: dict) -> tuple[list[dict], dict]:
    """Lay the spec out as grids of cells, independent of the file format.

    Returns (sheets, meta). Each sheet is {"name", "rows", "freeze_row", "widths"}; a row is a list of
    cells (value, type, style, currency) with style one of title, note, subtitle, header, total or None.
    The xlsx writer and the Google Sheets export both render this, so they always show the same tabs.
    """
    if not isinstance(spec, dict):
        raise SpecError("the spec must be a JSON object")
    sheets = spec.get("sheets")
    if not isinstance(sheets, list) or not sheets:
        raise SpecError("the spec needs a non-empty 'sheets' list")
    used = {SOURCES_SHEET.lower()}
    names, out, meta_sheets, warnings = [], [], [], []

    for si, sh in enumerate(sheets):
        if not isinstance(sh, dict):
            raise SpecError(f"sheet {si + 1}: must be an object")
        name = sheet_name(sh.get("name") or sh.get("title") or f"Sheet {si + 1}", used)
        names.append(name)
        where = f"sheet '{name}'"
        tables = normalise_tables(sh, where)
        rows: list[list] = []
        if sh.get("title"):
            rows.append([(clean_text(sh["title"]), "text", "title", "")])
        for note in sh.get("notes") or []:
            rows.append([(clean_text(note), "text", "note", "")])
        if rows:
            rows.append([])  # blank line between the heading block and the first table
        widths: dict[int, int] = {}
        freeze_row = None
        tmeta = []
        for t in tables:
            cols = t["columns"]
            if t["title"]:
                rows.append([(clean_text(t["title"]), "text", "subtitle", "")])
            rows.append([(c["header"], "text", "header_num" if c["type"] in NUMERIC else "header", "")
                         for c in cols])
            header_row = len(rows)
            if freeze_row is None:
                freeze_row = header_row
            for ci, c in enumerate(cols, start=1):
                widths[ci] = max(widths.get(ci, 0), c["width"] or 0, len(c["header"]) + 2)
            for ri, row in enumerate(t["rows"]):
                cells = []
                for ci, (raw, c) in enumerate(zip(row, cols), start=1):
                    value, used_type, warn = cell_value(raw, c["type"])
                    if warn:
                        warnings.append(f"{where}, row {ri + 1}, column '{c['header']}': {warn}; kept as text")
                    cells.append((value, used_type, None, c["currency"]))
                    if not c["width"]:
                        widths[ci] = max(widths.get(ci, 0), _shown_len(value, used_type) + 2)
                rows.append(cells)
            n = len(t["rows"])
            info = {"title": t["title"], "header_row": header_row,
                    "first_data_row": header_row + 1 if n else None,
                    "last_data_row": header_row + n if n else None, "rows": n,
                    "totals_row": None, "totals": {}}
            if t["totals"]:
                trow, sums = table_totals(t)
                cells = []
                for ci, (raw, c) in enumerate(zip(trow, cols), start=1):
                    value, used_type, _ = cell_value(raw, c["type"])
                    cells.append((value, used_type, "total", c["currency"]))
                    widths[ci] = max(widths.get(ci, 0), _shown_len(value, used_type) + 2)
                rows.append(cells)
                info["totals_row"], info["totals"] = len(rows), sums
            tmeta.append(info)
            rows.append([])  # blank line between tables
        while rows and not rows[-1]:
            rows.pop()
        widths = {ci: max(MIN_WIDTH, min(w, MAX_WIDTH)) for ci, w in widths.items()} or {1: 40}
        first = tmeta[0] if tmeta else {}
        out.append({"name": name, "rows": rows, "freeze_row": freeze_row, "widths": widths})
        meta_sheets.append({"name": name, "header_row": first.get("header_row"),
                            "rows": sum(t["rows"] for t in tmeta),
                            "totals_row": first.get("totals_row"), "totals": first.get("totals", {}),
                            "tables": tmeta})

    # Final sheet: where each number came from and how old it is.
    src_rows = collect_sources(spec, names)
    note = ("Where each number comes from and the date of the data behind it." if src_rows
            else "The spec did not provide any sources, so the origin of these numbers is not documented here.")
    rows = [[("Sources", "text", "title", "")], [(note, "text", "note", "")], [],
            [(h, "text", "header", "") for h in ("Sheet", "Item", "As of", "Origin", "Note")]]
    for row in src_rows:
        cells = []
        for ci, v in enumerate(row):
            d = to_date(v) if ci == 2 else None
            cells.append((d, "date", None, "") if d else (clean_text(v) if v != "" else None, "text", None, ""))
        rows.append(cells)
    out.append({"name": SOURCES_SHEET, "rows": rows, "freeze_row": 4,
                "widths": {1: 18, 2: 32, 3: 12, 4: 44, 5: 40}})
    if not src_rows:
        warnings.append("no sources in the spec: the Sources sheet is empty")
    return out, {"sheets": meta_sheets, "sources": len(src_rows), "warnings": warnings}


def build_workbook(spec: dict) -> tuple[Workbook, dict]:
    """Build the workbook in memory. Returns (workbook, meta) where meta describes each sheet:
    header row, first/last data row, totals row and the totals themselves."""
    sheets, meta = layout(spec)
    wb = Workbook()
    wb.remove(wb.active)
    for sh in sheets:
        ws = wb.create_sheet(sh["name"])
        for r, row in enumerate(sh["rows"], start=1):
            for c, (value, ctype, style, currency) in enumerate(row, start=1):
                if value is None and style != "total":
                    continue
                cell = ws.cell(row=r, column=c)
                if value is not None:
                    cell.value = value
                    if ctype == "text":
                        cell.data_type = "s"      # never a formula, whatever the text starts with
                        cell.alignment = Alignment(vertical="top", wrap_text=len(str(value)) > MAX_WIDTH)
                    else:
                        cell.number_format = number_format(ctype, currency)
                if style == "title":
                    cell.font, cell.alignment = TITLE_FONT, Alignment(wrap_text=False)
                elif style == "note":
                    cell.font, cell.alignment = NOTE_FONT, Alignment(wrap_text=False)
                elif style == "subtitle":
                    cell.font, cell.alignment = SUBTITLE_FONT, Alignment(wrap_text=False)
                elif style in ("header", "header_num"):
                    cell.font, cell.fill = HEADER_FONT, HEADER_FILL
                    cell.alignment = Alignment(horizontal="right" if style == "header_num" else "left",
                                               vertical="center", wrap_text=True)
                elif style == "total":
                    cell.font, cell.border = TOTAL_FONT, TOTAL_BORDER
        if sh["freeze_row"]:
            ws.freeze_panes = ws.cell(row=sh["freeze_row"] + 1, column=1)
        for ci, w in sh["widths"].items():
            ws.column_dimensions[get_column_letter(ci)].width = w
    wb.properties.title = clean_text(spec.get("title") or "")[:200] or None
    wb.properties.creator = "Plutus"
    return wb, meta


def write_workbook(spec: dict, path: Path) -> dict:
    wb, meta = build_workbook(spec)
    atomic_save(Path(path), wb.save)
    return meta
