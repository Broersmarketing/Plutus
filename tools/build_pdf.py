#!/usr/bin/env python3
"""Turn a JSON report spec into a clean A4 PDF (page numbers, "data as of / generated on" footer).

Usage: python tools/build_pdf.py --spec SPEC.json [--out PATH] [--generated-on YYYY-MM-DD]
       python tools/build_pdf.py --spec - [--out PATH]        (spec on stdin)
Output: JSON with the path written, the page count and any warnings.

Spec: {"title": ..., "subtitle": ..., "as_of": "YYYY-MM-DD", "filename": "report.pdf",
       "sections": [{"heading": ..., "blocks": [
           {"type": "paragraph", "text": ...},
           {"type": "bullets", "items": [...]},
           {"type": "key_figures", "items": [{"label", "value", "note"}]},
           {"type": "table", "caption": ..., "columns": [{"header", "type": text|money|number|percent, "align"}],
            "rows": [[...], ...]}]}],
       "footnotes": [...]}
A section may also use the short keys "paragraphs", "bullets", "key_figures" and "tables" (rendered in
that order). All text is inserted as data: markup characters are escaped, so a bank description can
never change the layout. Long tables continue on the next page with the header row repeated.
Without --out the file goes to outputs/<filename>. The same spec and dates give the same file.
"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, output_xlsx  # noqa: E402

MARGIN_X = 18 * mm
MARGIN_TOP = 18 * mm
MARGIN_BOTTOM = 22 * mm          # leaves room for the footer line
WIDTH = A4[0] - 2 * MARGIN_X - 12  # usable width inside the frame (6pt padding each side)
INK = colors.HexColor("#1A1A1A")
MUTED = colors.HexColor("#5F6B7A")
ACCENT = colors.HexColor("#1F3A5F")
RULE = colors.HexColor("#D5DAE1")
BAND = colors.HexColor("#F4F6F9")

BASE = ParagraphStyle("base", fontName="Helvetica", fontSize=10, leading=14, textColor=INK)
STYLES = {
    "title": ParagraphStyle("title", parent=BASE, fontName="Helvetica-Bold", fontSize=20, leading=24,
                            textColor=ACCENT, spaceAfter=2),
    "subtitle": ParagraphStyle("subtitle", parent=BASE, fontSize=11.5, leading=15, textColor=MUTED),
    "asof": ParagraphStyle("asof", parent=BASE, fontSize=9, leading=12, textColor=MUTED),
    "h": ParagraphStyle("h", parent=BASE, fontName="Helvetica-Bold", fontSize=13, leading=16,
                        textColor=ACCENT, spaceBefore=12, spaceAfter=5, keepWithNext=True),
    "p": ParagraphStyle("p", parent=BASE, spaceAfter=6),
    "bullet": ParagraphStyle("bullet", parent=BASE, leftIndent=14, bulletIndent=3, spaceAfter=3),
    "caption": ParagraphStyle("caption", parent=BASE, fontName="Helvetica-Bold", fontSize=9, leading=12,
                              textColor=MUTED, spaceBefore=4, spaceAfter=3, keepWithNext=True),
    "cell": ParagraphStyle("cell", parent=BASE, fontSize=8.5, leading=11),
    "cell_r": ParagraphStyle("cell_r", parent=BASE, fontSize=8.5, leading=11, alignment=TA_RIGHT),
    "th": ParagraphStyle("th", parent=BASE, fontName="Helvetica-Bold", fontSize=8.5, leading=11,
                         textColor=colors.white),
    "th_r": ParagraphStyle("th_r", parent=BASE, fontName="Helvetica-Bold", fontSize=8.5, leading=11,
                           textColor=colors.white, alignment=TA_RIGHT),
    "kf_label": ParagraphStyle("kf_label", parent=BASE, fontSize=9.5, leading=13, textColor=MUTED),
    "kf_value": ParagraphStyle("kf_value", parent=BASE, fontName="Helvetica-Bold", fontSize=11, leading=13,
                               alignment=TA_RIGHT),
    "kf_note": ParagraphStyle("kf_note", parent=BASE, fontSize=8.5, leading=11, textColor=MUTED),
    "foot": ParagraphStyle("foot", parent=BASE, fontSize=8, leading=10.5, textColor=MUTED, spaceAfter=2),
}


class SpecError(ValueError):
    pass


class Text:
    """Turns spec values into safe paragraph text and counts what could not be shown."""

    def __init__(self) -> None:
        self.replaced = 0

    def __call__(self, value) -> str:
        if value is None:
            return ""
        s = "".join(ch for ch in str(value) if ch in "\n\t" or ord(ch) >= 32)
        # The built-in PDF fonts cover Windows-1252 only; anything else is shown as "?" and counted.
        out = []
        for ch in s:
            try:
                ch.encode("cp1252")
                out.append(ch)
            except UnicodeEncodeError:
                out.append("?")
                self.replaced += 1
        return escape("".join(out)).replace("\n", "<br/>")


def fmt(value, ctype: str) -> str:
    """Deterministic number formatting; non-numeric values are shown unchanged."""
    if value is None:
        return ""
    if ctype in ("money", "number", "percent"):
        d = output_xlsx.to_decimal(value)
        if d is None:
            return str(value)
        if ctype == "money":
            return f"{d.quantize(Decimal('0.01')):,.2f}"
        if ctype == "percent":
            return f"{(d * 100).quantize(Decimal('0.01')):,.2f}%"
        return f"{d:,f}"
    return str(value)


def section_blocks(section: dict) -> list[dict]:
    blocks = list(section.get("blocks") or [])
    for text in section.get("paragraphs") or []:
        blocks.append({"type": "paragraph", "text": text})
    if section.get("bullets"):
        blocks.append({"type": "bullets", "items": section["bullets"]})
    if section.get("key_figures"):
        blocks.append({"type": "key_figures", "items": section["key_figures"]})
    for t in section.get("tables") or ([section["table"]] if section.get("table") else []):
        blocks.append({"type": "table", **t})
    return blocks


def key_figures(items: list, tx: Text) -> LongTable:
    rows = []
    for it in items:
        if not isinstance(it, dict):
            raise SpecError("key_figures items must be objects with 'label' and 'value'")
        rows.append([Paragraph(tx(it.get("label")), STYLES["kf_label"]),
                     Paragraph(tx(it.get("value")), STYLES["kf_value"]),
                     Paragraph(tx(it.get("note")), STYLES["kf_note"])])
    t = LongTable(rows, colWidths=[WIDTH * 0.34, WIDTH * 0.26, WIDTH * 0.40])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, RULE),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return t


def data_table(block: dict, tx: Text) -> LongTable:
    cols = block.get("columns")
    if not isinstance(cols, list) or not cols:
        raise SpecError("a table needs a non-empty 'columns' list")
    cols = [{"header": c} if isinstance(c, str) else dict(c) for c in cols]
    for c in cols:
        c.setdefault("type", "text")
        c.setdefault("align", "right" if c["type"] in ("money", "number", "percent") else "left")
    head = [Paragraph(tx(c.get("header")), STYLES["th_r" if c["align"] == "right" else "th"]) for c in cols]
    data, lengths = [head], [len(str(c.get("header") or "")) for c in cols]
    for ri, row in enumerate(block.get("rows") or []):
        if isinstance(row, dict):
            row = [row.get(c.get("key", c.get("header"))) for c in cols]
        if not isinstance(row, list) or len(row) > len(cols):
            raise SpecError(f"table row {ri + 1}: expected a list of at most {len(cols)} cells")
        row = list(row) + [None] * (len(cols) - len(row))
        cells = []
        for i, (v, c) in enumerate(zip(row, cols)):
            s = fmt(v, c["type"])
            lengths[i] = max(lengths[i], min(len(s), 40))
            cells.append(Paragraph(tx(s), STYLES["cell_r" if c["align"] == "right" else "cell"]))
        data.append(cells)
    # Column widths follow the longest cell (capped), scaled to the page width.
    weights = [max(n, 4) + 2 for n in lengths]
    widths = [WIDTH * w / sum(weights) for w in weights]
    t = LongTable(data, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), ACCENT),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, BAND]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, RULE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return t


def story(spec: dict, tx: Text) -> list:
    if not isinstance(spec, dict):
        raise SpecError("the spec must be a JSON object")
    if not spec.get("title"):
        raise SpecError("the spec needs a 'title'")
    sections = spec.get("sections") or []
    if not isinstance(sections, list):
        raise SpecError("'sections' must be a list")
    flow = [Paragraph(tx(spec["title"]), STYLES["title"])]
    if spec.get("subtitle"):
        flow.append(Paragraph(tx(spec["subtitle"]), STYLES["subtitle"]))
    if spec.get("as_of"):
        flow.append(Paragraph("Data as of " + tx(spec["as_of"]), STYLES["asof"]))
    flow.append(Spacer(1, 8))
    for si, sec in enumerate(sections):
        if not isinstance(sec, dict):
            raise SpecError(f"section {si + 1}: must be an object")
        if sec.get("heading"):
            flow.append(Paragraph(tx(sec["heading"]), STYLES["h"]))
        for bi, b in enumerate(section_blocks(sec)):
            where = f"section {si + 1}, block {bi + 1}"
            if not isinstance(b, dict):
                raise SpecError(f"{where}: must be an object")
            kind = b.get("type")
            try:
                if kind == "paragraph":
                    flow.append(Paragraph(tx(b.get("text")), STYLES["p"]))
                elif kind == "bullets":
                    for item in b.get("items") or []:
                        flow.append(Paragraph(tx(item), STYLES["bullet"], bulletText="•"))
                    flow.append(Spacer(1, 3))
                elif kind == "key_figures":
                    if b.get("items"):
                        flow += [key_figures(b["items"], tx), Spacer(1, 8)]
                elif kind == "table":
                    if b.get("caption"):
                        flow.append(Paragraph(tx(b["caption"]), STYLES["caption"]))
                    flow += [data_table(b, tx), Spacer(1, 8)]
                else:
                    raise SpecError(f"unknown block type '{kind}' "
                                    "(use paragraph, bullets, key_figures or table)")
            except SpecError as e:
                raise SpecError(f"{where}: {e}") from None
    notes = spec.get("footnotes") or []
    if notes:
        flow.append(Spacer(1, 10))
        flow.append(Paragraph("Notes", STYLES["caption"]))
        for i, n in enumerate(notes, start=1):
            flow.append(Paragraph(f"{i}. " + tx(n), STYLES["foot"]))
    return flow


def footer_canvas(left_text: str):
    """Canvas that draws the footer on every page once the total page count is known."""

    class FooterCanvas(rl_canvas.Canvas):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                self.setStrokeColor(RULE)
                self.setLineWidth(0.5)
                left, right = MARGIN_X + 6, A4[0] - MARGIN_X - 6     # in line with the text above
                self.line(left, 15 * mm, right, 15 * mm)
                self.setFont("Helvetica", 8)
                self.setFillColor(MUTED)
                self.drawString(left, 10.5 * mm, left_text)
                self.drawRightString(right, 10.5 * mm, f"Page {self._pageNumber} of {total}")
                super().showPage()
            super().save()

    return FooterCanvas


def plain(value) -> str:
    """Footer text is drawn directly (no markup), so it only needs to fit the font."""
    return "".join(ch for ch in str(value) if ord(ch) >= 32).encode("cp1252", "replace").decode("cp1252")


def build(spec: dict, out: Path, generated_on: str) -> dict:
    tx = Text()
    flow = story(spec, tx)
    as_of = spec.get("as_of")
    left = (f"Data as of {plain(as_of)}" if as_of else "Data date not stated") + f"  |  Generated on {plain(generated_on)}"

    def save(tmp: str) -> None:
        doc = SimpleDocTemplate(tmp, pagesize=A4, leftMargin=MARGIN_X, rightMargin=MARGIN_X,
                                topMargin=MARGIN_TOP, bottomMargin=MARGIN_BOTTOM,
                                title=plain(spec["title"]), author="Plutus", invariant=1)
        doc.build(flow, canvasmaker=footer_canvas(left))
        save.pages = doc.page

    output_xlsx.atomic_save(out, save)
    warnings = []
    if tx.replaced:
        warnings.append(f"{tx.replaced} character(s) outside the PDF font were replaced by '?'")
    if not as_of:
        warnings.append("the spec has no 'as_of': the footer says the data date is not stated")
    return {"pages": save.pages, "warnings": warnings}


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter   # keep the usage lines as written
    p.add_argument("--spec", required=True, help="path to the JSON spec, or - for stdin")
    p.add_argument("--out", help="output path (default: outputs/<filename from the spec>)")
    p.add_argument("--generated-on", default=db.today(), help="date printed in the footer (default: today)")
    args = p.parse_args(argv)
    try:
        text = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
        spec = json.loads(text)
    except OSError as e:
        db.fail(f"cannot read spec: {e}")
    except json.JSONDecodeError as e:
        db.fail(f"spec is not valid JSON: {e}")
    title = spec.get("title") if isinstance(spec, dict) else None
    out = output_xlsx.resolve_out(args.out, spec.get("filename") if isinstance(spec, dict) else None, title, ".pdf")
    try:
        meta = build(spec, out, args.generated_on)
    except SpecError as e:
        db.fail(f"invalid spec: {e}")
    except OSError as e:
        db.fail(f"cannot write {out}: {e}")
    db.emit({"tool": "build_pdf.py", "path": str(out), "as_of": spec.get("as_of"),
             "generated_on": args.generated_on, **meta})


if __name__ == "__main__":
    main()
