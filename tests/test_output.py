"""Tests for the output tools: build_xlsx, build_pdf, export_dashboard, send_email, send_telegram.

Everything runs in temp directories on the synthetic demo ledger (as-of 2026-09-30). Nothing is sent:
the senders run with --dry-run or with a fake SMTP class / fake HTTP post, and the Google export runs
against a fake service object. Expected numbers are worked out by hand in the comments.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import shutil
import smtplib
import sqlite3
import sys
import zlib
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools import build_pdf, build_xlsx, export_dashboard, send_email, send_telegram  # noqa: E402
from tools.lib import db, output_dashboard as dash, output_delivery as delivery  # noqa: E402

AS_OF = "2026-09-30"

# Demo ledger on 2026-09-30, derived by hand from tests/fixtures/seed_demo.py:
#   Checking  = 5000 + 9 x (3200 - 1100 - 13.99 - 29 - 300 - 500) - groceries 1646.00 - card payments 560.45
#             = 5000 + 9 x 1257.01 - 2206.45 = 14106.64
#               (groceries: 182.40+175.10+190.25+168.90+201.35+177.80+185.60+193.15+171.45 = 1646.00;
#                card payments are the dining bills of Jan..Aug: 64+88.50+42+120.75+95.20+150 = 560.45)
#   Savings   = 20000 + 9 x 300 = 22700.00
#   Card owed = dining Jan..Sep 621.75 - payments 560.45 = 61.30
#   Broker cash = 15000 - 10000 - 5000 + 9 x 500 - WLD buys (4 x 957 + 9 x 1.00 = 3837.00) - ACME 1928.61
#                 + dividend 45.00 - tax 6.75 + NLCO sale 2158.00 = 930.64
#               (957 = 102+101+104+106+105+108+110+109+112, the nine month-end WLD prices)
#   WLD  136 x 112.00 = 15232.00   (100 + 9 x 4 units)
#   ACME 10 x 280.00 USD / 1.12 = 2500.00
#   NLCO 60 x 55.00 = 3300.00      (100 - 40 sold)
#   BTC  0.1 x 74000 = 7400.00
#   Brokerage account = 930.64 + 15232 + 2500 + 3300 = 21962.64
#   Home 420000.00 (valuation of 2026-06-30), mortgage 257500.00
#   Assets      = 14106.64 + 22700 + 21962.64 + 7400 + 420000 = 486169.28
#   Liabilities = 61.30 + 257500 = 257561.30
#   Net worth   = 486169.28 - 257561.30 = 228607.98
NET_WORTH, ASSETS, LIABILITIES = 228607.98, 486169.28, 257561.30
DEMO_NAMES = ["Checking", "Savings", "Brokerage", "Spot", "Credit Card", "DemoBank", "DemoBroker",
              "DemoExchange", "Home"]


# ---------- helpers ----------

@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Keep the shared run log and outputs/ clean: both point into the test's temp directory."""
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.setenv("PLUTUS_OUTPUT_DIR", str(tmp_path / "outputs"))


@pytest.fixture(scope="module")
def demo_master(tmp_path_factory):
    path = tmp_path_factory.mktemp("ledger") / "demo.db"
    seed_demo.build(str(path))
    return path


@pytest.fixture
def demo(demo_master, tmp_path):
    """A private copy of the demo ledger, so a test may change it."""
    path = tmp_path / "demo.db"
    shutil.copy(demo_master, path)
    return path


@pytest.fixture
def no_tools(tmp_path):
    """A tools directory without allocation/cashflow/data_quality: the dashboard must cope."""
    d = tmp_path / "no_tools"
    d.mkdir()
    return d


def run(main, argv, capsys, **kw):
    """Call a tool's main() in-process. Returns (exit code, parsed JSON from stdout)."""
    capsys.readouterr()
    code = 0
    try:
        main(argv, **kw)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip() else None)


def write_json(path: Path, obj) -> Path:
    path.write_text(json.dumps(obj), encoding="utf-8")
    return path


def all_text(path: Path) -> str:
    """Every cell of a workbook as one string (for 'this must not appear anywhere' checks)."""
    wb = openpyxl.load_workbook(path)
    return "\n".join(str(c) for ws in wb for row in ws.iter_rows(values_only=True) for c in row if c is not None)


def find_row(ws, label, col=1):
    for row in ws.iter_rows():
        if row[col - 1].value == label:
            return row
    raise AssertionError(f"no row labelled {label!r} on {ws.title}")


def header_index(ws, header_row, name):
    for cell in ws[header_row]:
        if cell.value == name:
            return cell.column
    raise AssertionError(f"no column {name!r}")


def header_row_of(ws, first_header):
    for row in ws.iter_rows():
        if row[0].value == first_header:
            return row[0].row
    raise AssertionError(f"no header {first_header!r} on {ws.title}")


def pdf_text(path: Path) -> str:
    """The text drawn on every page, one line per text block (reportlab writes ASCII85 + Flate streams).
    The pieces of one line of text are joined, so a line reads the way it appears on the page."""
    raw = path.read_bytes()
    lines = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", raw, re.S):
        data = m.group(1).strip()
        try:
            data = zlib.decompress(base64.a85decode(data, adobe=True) if data.endswith(b"~>") else data)
        except Exception:
            continue
        for block in re.findall(r"BT\s(.*?)\sET(?=\s|$)", data.decode("latin-1"), re.S):
            pieces = re.findall(r"\(((?:\\.|[^\\()])*)\)\s*Tj", block)
            if pieces:
                lines.append(re.sub(r"\\(.)", r"\1", "".join(pieces)))
    return "\n".join(lines)


def pdf_pages(path: Path) -> int:
    return len(re.findall(rb"/Type\s*/Page\b(?!s)", path.read_bytes()))


XLSX_SPEC = {
    "title": "Test report",
    "sources": [{"item": "Everything", "as_of": "2026-09-30", "origin": "unit test"}],
    "sheets": [{
        "name": "Holdings", "title": "Holdings on 2026-09-30", "notes": ["All values in EUR."],
        "columns": [{"header": "Name", "type": "text"},
                    {"header": "Bought", "type": "date"},
                    {"header": "Value", "type": "money", "currency": "EUR"},
                    {"header": "Weight", "type": "percent"},
                    {"header": "Units", "type": "integer", "total": True},
                    {"header": "Price", "type": "number"}],
        "rows": [["Alpha", "2025-12-31", "100.10", "0.25", 3, "33.3667"],
                 ["=SUM(A1:A9)", "2026-01-31", "200.20", "0.50", 4, 50.05],
                 ["Gamma", "2026-02-28", 0.05, "0.25", 5, "0.01"]],
        "totals": True,
        "sources": [{"item": "Prices", "as_of": "2026-09-30", "origin": "prices table"}],
    }],
}


# ---------- build_xlsx ----------

def test_xlsx_cell_values_types_and_totals(tmp_path, capsys):
    out = tmp_path / "t.xlsx"
    code, res = run(build_xlsx.main, ["--spec", str(write_json(tmp_path / "s.json", XLSX_SPEC)), "--out", str(out)], capsys)
    assert code == 0 and res["ok"] is True and res["path"] == str(out)
    wb = openpyxl.load_workbook(out)
    assert wb.sheetnames == ["Holdings", "Sources"]          # Sources is always the final sheet
    ws = wb["Holdings"]
    # Layout: row 1 title, row 2 note, row 3 blank, row 4 header, rows 5-7 data, row 8 totals.
    assert ws["A1"].value == "Holdings on 2026-09-30" and ws["A2"].value == "All values in EUR."
    assert [c.value for c in ws[4]] == ["Name", "Bought", "Value", "Weight", "Units", "Price"]
    assert ws["A4"].font.bold
    assert ws.freeze_panes == "A5"                           # header stays visible while scrolling
    assert res["sheets"][0]["header_row"] == 4 and res["sheets"][0]["totals_row"] == 8

    assert ws["A5"].value == "Alpha" and ws["A5"].data_type == "s"
    assert ws["B5"].value == dt.datetime(2025, 12, 31) and ws["B5"].is_date
    assert ws["B5"].number_format == "yyyy-mm-dd"
    assert ws["C5"].value == 100.10 and ws["C5"].data_type == "n"      # a number, not the string "100.10"
    assert ws["C5"].number_format == '"EUR" #,##0.00'
    assert ws["D5"].value == 0.25 and ws["D5"].number_format == "0.00%"
    assert ws["E5"].value == 3 and isinstance(ws["E5"].value, int)
    assert ws["F5"].value == 33.3667 and ws["F6"].value == 50.05
    # Text that looks like a formula is stored as text, never evaluated.
    assert ws["A6"].value == "=SUM(A1:A9)" and ws["A6"].data_type == "s"

    # Totals by hand: Value 100.10 + 200.20 + 0.05 = 300.35 exactly (float addition would give 300.34999...).
    assert ws["A8"].value == "Total"
    assert ws["C8"].value == 300.35 and ws["C8"].data_type == "n" and ws["C8"].font.bold
    assert res["sheets"][0]["totals"] == {"Value": "300.35", "Units": "12"}
    assert ws["E8"].value == 12                              # Units 3 + 4 + 5, marked "total": true
    assert ws["D8"].value is None and ws["F8"].value is None  # percent and plain number columns are not summed
    assert ws.column_dimensions["A"].width >= len("=SUM(A1:A9)")

    src = wb["Sources"]
    rows = [[c for c in r] for r in src.iter_rows(min_row=5, values_only=True)]
    assert rows == [[None, "Everything", dt.datetime(2026, 9, 30), "unit test", None],
                    ["Holdings", "Prices", dt.datetime(2026, 9, 30), "prices table", None]]
    assert res["sources"] == 2 and res["warnings"] == []


def test_xlsx_bad_values_are_kept_as_text_and_reported(tmp_path, capsys):
    spec = {"sheets": [{"name": "S", "columns": [{"header": "D", "type": "date"}, {"header": "V", "type": "money"}],
                        "rows": [["not a date", "12.50"], ["2026-01-01", "n/a"], [None, ""]], "totals": True}]}
    out = tmp_path / "t.xlsx"
    code, res = run(build_xlsx.main, ["--spec", str(write_json(tmp_path / "s.json", spec)), "--out", str(out)], capsys)
    assert code == 0
    ws = openpyxl.load_workbook(out)["S"]
    # No title and no notes: header is row 1, data rows 2-4, totals row 5.
    assert ws["A2"].value == "not a date" and ws["A2"].data_type == "s"
    assert ws["B3"].value == "n/a" and ws["B3"].data_type == "s"
    assert ws["A4"].value is None and ws["B4"].value is None
    assert ws["B5"].value == 12.5                            # only the one real number is summed
    assert len([w for w in res["warnings"] if "kept as text" in w]) == 2
    assert any("no sources" in w for w in res["warnings"])
    assert openpyxl.load_workbook(out)["Sources"]["A2"].value.startswith("The spec did not provide any sources")


def test_xlsx_empty_table_several_tables_and_sheet_names(tmp_path, capsys):
    spec = {"sheets": [
        {"name": "A/B: [x]" + "y" * 40, "columns": ["Only"], "rows": [], "totals": True},
        {"name": "Twin", "tables": [
            {"title": "First", "columns": [{"header": "K"}, {"header": "V", "type": "money"}],
             "rows": [["a", "1.10"], {"K": "b", "V": "2.20"}], "totals": {"label": "Sum"}},
            {"title": "Second", "columns": ["K"], "rows": [[{"v": "0.5", "type": "percent"}]]}]},
        {"name": "twin", "columns": ["x"], "rows": [["1"]]},
        {"name": "Sources", "columns": ["x"], "rows": []}]}
    out = tmp_path / "t.xlsx"
    code, res = run(build_xlsx.main, ["--spec", str(write_json(tmp_path / "s.json", spec)), "--out", str(out)], capsys)
    assert code == 0
    wb = openpyxl.load_workbook(out)
    names = wb.sheetnames
    assert len(names) == 5 and names[-1] == "Sources"
    assert len(names[0]) == 31 and not set(names[0]) & set("[]:*?/\\")
    assert names[1:4] == ["Twin", "twin (2)", "Sources (2)"]   # Excel compares names without case
    ws = wb["Twin"]
    # Twin: row 1 "First", row 2 header, rows 3-4 data, row 5 totals, row 6 blank, row 7 "Second", row 8 header, row 9 data.
    assert ws["A1"].value == "First" and ws["A5"].value == "Sum"
    assert ws["B5"].value == pytest.approx(3.30) and ws["B4"].value == 2.2   # object row keyed by header
    assert ws["A7"].value == "Second" and ws["A9"].value == 0.5 and ws["A9"].number_format == "0.00%"
    assert ws.freeze_panes == "A3"
    first = wb[names[0]]
    # An empty table still gets its header and a totals row (just the label: there is nothing to sum).
    assert first["A1"].value == "Only" and first.max_row == 2 and first["A2"].value == "Total"


@pytest.mark.parametrize("spec, expected", [
    ({}, "sheets"),
    ({"sheets": []}, "sheets"),
    ({"sheets": [{"name": "S", "columns": [{"header": "x", "type": "euro"}], "rows": []}]}, "unknown type"),
    ({"sheets": [{"name": "S", "columns": ["a"], "rows": [["1", "2"]]}]}, "2 cells but only 1 columns"),
])
def test_xlsx_invalid_spec_fails_cleanly(tmp_path, capsys, spec, expected):
    out = tmp_path / "t.xlsx"
    code, res = run(build_xlsx.main, ["--spec", str(write_json(tmp_path / "s.json", spec)), "--out", str(out)], capsys)
    assert code != 0 and res["ok"] is False and expected in res["error"]
    assert not out.exists() and list(tmp_path.glob(".tmp-*")) == []


def test_xlsx_default_path_stays_in_outputs_and_rerun_overwrites(tmp_path, capsys):
    spec = dict(XLSX_SPEC, filename="../../escape.xlsx")
    path = write_json(tmp_path / "s.json", spec)
    code, res = run(build_xlsx.main, ["--spec", str(path)], capsys)
    assert code == 0
    assert Path(res["path"]) == tmp_path / "outputs" / "escape.xlsx"    # only the base name is used
    first = all_text(Path(res["path"]))
    code, res2 = run(build_xlsx.main, ["--spec", str(path)], capsys)
    assert code == 0 and res2["path"] == res["path"]
    assert all_text(Path(res["path"])) == first                        # same content, not appended
    assert sorted(p.name for p in (tmp_path / "outputs").iterdir()) == ["escape.xlsx"]   # no temp files left
    # Without a filename the title gives the name.
    code, res3 = run(build_xlsx.main, ["--spec", str(write_json(tmp_path / "s2.json", XLSX_SPEC))], capsys)
    assert Path(res3["path"]).name == "test-report.xlsx"


def test_xlsx_bad_json_is_a_json_error(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    code, res = run(build_xlsx.main, ["--spec", str(bad)], capsys)
    assert code != 0 and res["ok"] is False and "not valid JSON" in res["error"]


# ---------- build_pdf ----------

def long_table_spec(n: int) -> dict:
    return {"title": "Monthly close", "as_of": "2026-09-30",
            "sections": [{"blocks": [{"type": "table",
                                      "columns": ["Name", {"header": "Amount", "type": "money"}],
                                      "rows": [[f"Row {i:03d}", f"{i}.5"] for i in range(1, n + 1)]}]}]}


def test_pdf_long_table_splits_over_the_expected_number_of_pages(tmp_path, capsys):
    out = tmp_path / "long.pdf"
    spec = write_json(tmp_path / "p.json", long_table_spec(200))
    code, res = run(build_pdf.main, ["--spec", str(spec), "--out", str(out), "--generated-on", "2026-10-12"], capsys)
    assert code == 0 and out.read_bytes().startswith(b"%PDF")
    # Page count by hand. A4 is 841.89pt high; margins 18mm top (51.02pt) and 22mm bottom (62.36pt) leave a
    # 728.5pt frame, minus 6pt padding top and bottom = 716.5pt. A table row is one 11pt text line plus
    # 3pt padding above and below = 17pt, so a full page holds 42 rows: the repeated header + 41 data rows.
    # Page 1 first spends 24 (title) + 2 + 12 (as-of line) + 8 (spacer) = 46pt, leaving 670.5pt = 39 rows:
    # header + 38 data rows. 200 rows: 38 on page 1, then 41 + 41 + 41 = 161 after page 4, the last 39 on page 5.
    assert pdf_pages(out) == 5 and res["pages"] == 5
    text = pdf_text(out)
    assert "Monthly close" in text and "Row 001" in text and "Row 200" in text
    assert "200.50" in text                                            # money formatting of "200.5"
    assert text.count("Name") == 5                                     # header row repeated on every page
    assert text.count("Data as of 2026-09-30  |  Generated on 2026-10-12") == 5   # footer on every page
    for n in range(1, 6):
        assert f"Page {n} of 5" in text


def test_pdf_short_report_content_escaping_and_determinism(tmp_path, capsys):
    spec = {
        "title": "Q3 <b>report</b> & review", "subtitle": "For the household", "as_of": "2026-09-30",
        "sections": [
            {"heading": "Summary",
             "paragraphs": ["Payee was <i>RENT</i> & Co </para> <font size=40>x"],
             "bullets": ["First point", "Second point"],
             "key_figures": [{"label": "Net worth", "value": "EUR 228,607.98", "note": "all accounts"}],
             "tables": [{"caption": "Top holdings",
                         "columns": [{"header": "Name"}, {"header": "Value", "type": "money"},
                                     {"header": "Share", "type": "percent"}],
                         "rows": [["Demo World ETF", "15232", "0.5357"], ["Bitcoin", 7400, None]]}]},
            {"heading": "Second", "blocks": [{"type": "paragraph", "text": "Closing words"}]}],
        "footnotes": ["Prices are month-end closes."]}
    path = write_json(tmp_path / "p.json", spec)
    out = tmp_path / "r.pdf"
    code, res = run(build_pdf.main, ["--spec", str(path), "--out", str(out), "--generated-on", "2026-10-12"], capsys)
    assert code == 0 and res["pages"] == 1 and pdf_pages(out) == 1 and res["warnings"] == []
    text = pdf_text(out)
    # Markup in the data is printed literally, not interpreted.
    assert "Q3 <b>report</b> & review" in text
    assert "<i>RENT</i> & Co </para> <font size=40>x" in text
    for expected in ["For the household", "Summary", "First point", "Second point", "Net worth",
                     "EUR 228,607.98", "all accounts", "Top holdings", "Demo World ETF", "15,232.00",
                     "53.57%", "7,400.00", "Closing words", "Prices are month-end closes.", "Page 1 of 1"]:
        assert expected in text, expected
    first = out.read_bytes()
    code, _ = run(build_pdf.main, ["--spec", str(path), "--out", str(out), "--generated-on", "2026-10-12"], capsys)
    assert code == 0 and out.read_bytes() == first             # same spec and dates: byte-identical file


def test_pdf_warnings_and_errors(tmp_path, capsys):
    spec = {"title": "T", "sections": [{"paragraphs": ["Snowman ☃ and euro €"]}]}
    out = tmp_path / "w.pdf"
    code, res = run(build_pdf.main, ["--spec", str(write_json(tmp_path / "a.json", spec)), "--out", str(out)], capsys)
    assert code == 0 and pdf_pages(out) == 1
    assert any("1 character(s)" in w for w in res["warnings"])         # the snowman; the euro sign is fine
    assert any("as_of" in w for w in res["warnings"])
    assert "Data date not stated" in pdf_text(out)

    for bad, expected in [({"sections": []}, "title"),
                          ({"title": "T", "sections": [{"blocks": [{"type": "chart"}]}]}, "unknown block type"),
                          ({"title": "T", "sections": [{"blocks": [{"type": "table", "columns": []}]}]}, "columns")]:
        target = tmp_path / "bad.pdf"
        code, res = run(build_pdf.main, ["--spec", str(write_json(tmp_path / "b.json", bad)), "--out", str(target)], capsys)
        assert code != 0 and res["ok"] is False and expected in res["error"]
        assert not target.exists()


def test_pdf_default_output_path(tmp_path, capsys):
    code, res = run(build_pdf.main, ["--spec", str(write_json(tmp_path / "p.json", long_table_spec(3)))], capsys)
    assert code == 0 and Path(res["path"]) == tmp_path / "outputs" / "monthly-close.pdf"
    assert Path(res["path"]).exists()


# ---------- export_dashboard: local ----------

def dashboard(db_path, out, capsys, tools_dir, *extra):
    return run(export_dashboard.main, ["--db", str(db_path), "--as-of", AS_OF, "--out", str(out),
                                       "--tools-dir", str(tools_dir), *extra], capsys)


def test_dashboard_local_full(demo, no_tools, tmp_path, capsys):
    out = tmp_path / "dash.xlsx"
    code, res = dashboard(demo, out, capsys, no_tools)
    assert code == 0 and res["target"] == "local" and res["level"] == "full"
    assert res["net_worth"] == "228607.98" and res["assets"] == "486169.28" and res["liabilities"] == "257561.30"
    wb = openpyxl.load_workbook(out)
    assert wb.sheetnames == ["Overview", "Accounts", "Holdings", "Allocation", "Net worth history",
                             "Cash flow", "Data quality", "Sources"]

    ov = wb["Overview"]
    assert find_row(ov, "Net worth")[1].value == NET_WORTH and find_row(ov, "Net worth")[1].data_type == "n"
    assert find_row(ov, "Assets")[1].value == ASSETS
    assert find_row(ov, "Liabilities")[1].value == LIABILITIES
    assert find_row(ov, "As of")[1].value == dt.datetime(2026, 9, 30)
    assert find_row(ov, "Valuation complete")[1].value == "yes"
    # The seed stores no snapshots, so there is no change figure and the tab says why.
    assert find_row(ov, "Change vs previous snapshot")[1].value is None
    assert "No earlier snapshot" in find_row(ov, "Change vs previous snapshot")[2].value
    # Three sibling tools are missing in this run: three visible warnings.
    assert find_row(ov, "Data warnings")[1].value == 3 and res["data_warnings"] == 3

    acc = wb["Accounts"]
    hr = header_row_of(acc, "Institution")
    val, ref, date_c, stale = (header_index(acc, hr, h) for h in ("Value", "Reference (masked)", "Data date", "Stale"))
    checking = find_row(acc, "Checking", col=2)
    assert checking[val - 1].value == 14106.64
    assert checking[ref - 1].value == "**************0001"          # NL00DEMO0000000001 with 14 characters hidden
    assert checking[stale - 1].value == "no" and checking[date_c - 1].value == dt.datetime(2026, 9, 30)
    assert find_row(acc, "Brokerage", col=2)[val - 1].value == 21962.64
    assert find_row(acc, "Credit Card", col=2)[val - 1].value == -61.3
    assert find_row(acc, "Home", col=2)[date_c - 1].value == dt.datetime(2026, 6, 30)
    assert find_row(acc, "Net worth")[val - 1].value == NET_WORTH   # the seven account values add up to net worth
    assert acc.freeze_panes == f"A{hr + 1}"

    hold = wb["Holdings"]
    hr = header_row_of(hold, "Institution")
    col = lambda h: header_index(hold, hr, h) - 1
    acme = find_row(hold, "ACME", col=3)
    assert acme[col("Quantity")].value == 10 and acme[col("Price")].value == 280
    assert acme[col("Value (own currency)")].value == 2800          # 10 x 280 USD
    assert acme[col("Value")].value == 2500                         # 2800 / 1.12
    assert acme[col("Unrealised gain (EUR)")].value == 571.39       # 2500.00 - cost 1928.61
    wld = find_row(hold, "WLD", col=3)
    assert wld[col("Quantity")].value == 136 and wld[col("Value")].value == 15232
    assert wld[col("Cost basis (EUR)")].value == 13837              # 10000 + 3837 of monthly buys
    assert find_row(hold, "Net worth")[col("Value")].value == NET_WORTH

    for tab, tool in [("Allocation", "allocation.py"), ("Cash flow", "cashflow.py"), ("Data quality", "data_quality.py")]:
        assert f"Not available: tools/{tool} is not installed." in all_text_of(wb[tab])
        assert res["tools"][tool]["available"] is False
    # Allocation still shows the library's own breakdown: cash = 14106.64 + 22700 + 930.64 + 0 = 37737.28.
    assert find_row(wb["Allocation"], "cash")[1].value == 37737.28
    assert find_row(wb["Allocation"], "USD")[1].value == 2500

    hist = wb["Net worth history"]
    hr = header_row_of(hist, "As of")
    assert [c.value for c in hist[hr + 1]][:4] == [dt.datetime(2026, 9, 30), ASSETS, LIABILITIES, NET_WORTH]
    assert hist.max_row == hr + 1

    assert "NL00DEMO0000000001" not in all_text(out)                # a full reference never appears
    src = [r[0] for r in wb["Sources"].iter_rows(min_row=5, values_only=True)]
    assert set(src) == set(wb.sheetnames) - {"Sources"}             # every tab documents its origin


def all_text_of(ws) -> str:
    return "\n".join(str(c) for row in ws.iter_rows(values_only=True) for c in row if c is not None)


def test_dashboard_change_vs_previous_snapshot_and_history(demo, no_tools, tmp_path, capsys):
    conn = sqlite3.connect(demo)
    for d, a, l, nw in [("2026-06-30", "470000.00", "260000.00", "210000.00"),
                        ("2026-08-31", "478000.00", "258000.00", "220000.00"),
                        ("2026-10-31", "999999.00", "0.00", "999999.00")]:     # after the as-of date: ignored
        conn.execute("INSERT INTO snapshots VALUES (?, 'EUR', ?, ?, ?, '{}', '2026-10-01T00:00:00Z')", (d, a, l, nw))
    conn.commit()
    conn.close()
    out = tmp_path / "dash.xlsx"
    code, res = dashboard(demo, out, capsys, no_tools)
    assert code == 0
    # Change = 228607.98 - 220000.00 = 8607.98; 8607.98 / 220000 = 0.039127... -> 0.0391
    assert res["previous_snapshot"] == "2026-08-31"
    assert res["change_vs_previous"] == "8607.98" and res["change_pct"] == "0.0391"
    wb = openpyxl.load_workbook(out)
    ov = wb["Overview"]
    assert find_row(ov, "Change vs previous snapshot")[1].value == 8607.98
    assert find_row(ov, "Change vs previous snapshot (%)")[1].value == 0.0391
    assert find_row(ov, "Change vs previous snapshot (%)")[1].number_format == "0.00%"
    assert find_row(ov, "Previous snapshot date")[1].value == dt.datetime(2026, 8, 31)
    assert find_row(ov, "Net worth at previous snapshot")[1].value == 220000
    hist = wb["Net worth history"]
    hr = header_row_of(hist, "As of")
    rows = [[c.value for c in r][:5] for r in hist.iter_rows(min_row=hr + 1)]
    # Row changes: 220000 - 210000 = 10000; 228607.98 - 220000 = 8607.98.
    assert rows == [[dt.datetime(2026, 6, 30), 470000, 260000, 210000, None],
                    [dt.datetime(2026, 8, 31), 478000, 258000, 220000, 10000],
                    [dt.datetime(2026, 9, 30), ASSETS, LIABILITIES, NET_WORTH, 8607.98]]

    # A snapshot stored for the as-of date itself replaces the "valued now" row; "previous" stays 2026-08-31.
    conn = sqlite3.connect(demo)
    conn.execute("INSERT INTO snapshots VALUES ('2026-09-30', 'EUR', '486169.28', '257561.30', '228607.98', '{}', 'x')")
    conn.commit()
    conn.close()
    code, res = dashboard(demo, out, capsys, no_tools)
    hist = openpyxl.load_workbook(out)["Net worth history"]
    assert res["previous_snapshot"] == "2026-08-31" and hist.max_row == hr + 3
    assert hist.cell(row=hr + 3, column=7).value == "snapshot"


def test_dashboard_missing_price_and_missing_fx(demo, no_tools, tmp_path, capsys):
    conn = sqlite3.connect(demo)
    conn.execute("DELETE FROM prices WHERE instrument_id = 4")       # no BTC price at all
    conn.execute("DELETE FROM fx_rates")                             # no USD rate: ACME cannot be converted
    conn.commit()
    conn.close()
    out = tmp_path / "dash.xlsx"
    code, res = dashboard(demo, out, capsys, no_tools)
    assert code == 0
    # Left out of the totals: BTC 7400.00 and ACME 2500.00. Assets 486169.28 - 9900 = 476269.28;
    # net worth 228607.98 - 9900 = 218707.98. Nothing is guessed.
    assert res["net_worth"] == "218707.98" and res["assets"] == "476269.28" and res["complete"] is False
    wb = openpyxl.load_workbook(out)
    ov = wb["Overview"]
    assert find_row(ov, "Valuation complete")[1].value == "no"
    text = all_text_of(ov)
    assert "Left out of the totals; missing: price" in text and "Left out of the totals; missing: fx rate USD" in text
    assert find_row(ov, "Data warnings")[1].value == 5              # 2 not valued + 3 missing tools
    hold = wb["Holdings"]
    hr = header_row_of(hold, "Institution")
    btc = find_row(hold, "BTC", col=3)
    assert btc[header_index(hold, hr, "Value") - 1].value is None    # blank, not zero
    assert btc[header_index(hold, hr, "Missing") - 1].value == "price"
    acc = wb["Accounts"]
    hr = header_row_of(acc, "Institution")
    spot = find_row(acc, "Spot", col=2)
    assert spot[header_index(acc, hr, "Value") - 1].value == 0
    assert spot[header_index(acc, hr, "Not valued") - 1].value == "BTC: price"
    # Brokerage without ACME: 21962.64 - 2500 = 19462.64
    assert find_row(acc, "Brokerage", col=2)[header_index(acc, hr, "Value") - 1].value == 19462.64


def test_dashboard_stale_flags(demo, no_tools, tmp_path, capsys):
    out = tmp_path / "dash.xlsx"
    # 46 days after the last balances (2026-09-30): past the 35-day limit of every account.
    code, res = run(export_dashboard.main, ["--db", str(demo), "--as-of", "2026-11-15", "--out", str(out),
                                            "--tools-dir", str(no_tools)], capsys)
    assert code == 0 and res["net_worth"] == "228607.98"            # latest known data, flagged as old
    wb = openpyxl.load_workbook(out)
    acc = wb["Accounts"]
    hr = header_row_of(acc, "Institution")
    stale = header_index(acc, hr, "Stale") - 1
    assert find_row(acc, "Checking", col=2)[stale].value == "yes"
    assert find_row(acc, "Home", col=2)[stale].value == "no"        # a manual valuation is stale after a year
    # 9 stale lines (5 cash balances + 4 positions) + 3 missing tools = 12 warnings.
    assert find_row(wb["Overview"], "Data warnings")[1].value == 12


def test_dashboard_empty_ledger(tmp_path, no_tools, capsys):
    path = tmp_path / "empty.db"
    conn = db.connect(str(path), must_exist=False)
    db.init_schema(conn)
    conn.close()
    out = tmp_path / "dash.xlsx"
    code, res = dashboard(path, out, capsys, no_tools)
    assert code == 0 and res["net_worth"] == "0.00" and res["complete"] is True
    wb = openpyxl.load_workbook(out)
    assert len(wb.sheetnames) == 8
    assert find_row(wb["Overview"], "Net worth")[1].value == 0
    assert find_row(wb["Accounts"], "Net worth")[5].value == 0      # totals row of an empty table

    code, res = run(export_dashboard.main, ["--db", str(tmp_path / "missing.db"), "--out", str(out)], capsys)
    assert code != 0 and res["ok"] is False and "ledger not found" in res["error"]


FAKE_ALLOCATION = '''
import argparse, json
p = argparse.ArgumentParser(); p.add_argument("--db"); p.add_argument("--as-of"); a = p.parse_args()
print(json.dumps({"ok": True, "tool": "allocation.py", "as_of": a.as_of,
    "by_asset_class": {"etf": "15232.00", "cash": "37737.28"},
    "by_account": {"DemoBank / Checking": "14106.64"},
    "rows": [{"account": "Checking", "label": "Checking cash", "value": "1.00"}],
    "note": "Largest cash pile is Savings at DemoBank",
    "ref": "**************0001",
    "recurring": [{"key": "demo landlord bv", "monthly_cost": "1100.00"}],
    "liquid_kinds": ["checking", "savings"],
    "investment_accounts": {"buy": "-5765.61"},
    "account_count": 5}))
'''
FAKE_CASHFLOW = 'import json, sys\nprint(json.dumps({"ok": False, "error": "boom"}))\nsys.exit(1)\n'
FAKE_QUALITY = 'print("Traceback (most recent call last): oops")\n'


@pytest.fixture
def fake_tools(tmp_path):
    d = tmp_path / "fake_tools"
    d.mkdir()
    (d / "allocation.py").write_text(FAKE_ALLOCATION)
    (d / "cashflow.py").write_text(FAKE_CASHFLOW)
    (d / "data_quality.py").write_text(FAKE_QUALITY)
    return d


def test_dashboard_uses_sibling_tools_and_degrades(demo, fake_tools, tmp_path, capsys):
    out = tmp_path / "dash.xlsx"
    code, res = dashboard(demo, out, capsys, fake_tools)
    assert code == 0
    assert res["tools"]["allocation.py"]["available"] is True
    assert res["tools"]["cashflow.py"] == {"available": False, "items_hidden": 0,
                                           "note": "Not available: tools/cashflow.py failed: boom"}
    assert "did not return JSON" in res["tools"]["data_quality.py"]["note"]
    wb = openpyxl.load_workbook(out)
    alloc = wb["Allocation"]
    assert find_row(alloc, "As of")[1].value == dt.datetime(2026, 9, 30)     # the tool received --as-of
    assert find_row(alloc, "etf")[1].value == 15232 and find_row(alloc, "etf")[1].data_type == "n"
    assert find_row(alloc, "DemoBank / Checking")[1].value == 14106.64       # full level keeps account detail
    assert "Not available: tools/cashflow.py failed: boom" in all_text_of(wb["Cash flow"])
    assert "did not return JSON" in all_text_of(wb["Data quality"])
    assert find_row(wb["Overview"], "Data warnings")[1].value == 2           # the two tools that failed


def test_dashboard_totals_level_hides_names_references_and_account_detail(demo, fake_tools, tmp_path, capsys):
    out = tmp_path / "dash.xlsx"
    code, res = dashboard(demo, out, capsys, fake_tools, "--level", "totals")
    assert code == 0 and res["level"] == "totals" and res["net_worth"] == "228607.98"
    text = all_text(out)
    for name in DEMO_NAMES:
        assert name not in text, name
    assert "0001" not in text and "***" not in text                  # not even masked references
    # Removed from the fake allocation output: by_account, rows[0].account, rows[0].label, the note that
    # names Savings/DemoBank, the masked ref, and the lower-cased counterparty "demo landlord bv" = 6 items.
    assert res["tools"]["allocation.py"]["items_hidden"] == 6
    wb = openpyxl.load_workbook(out)
    alloc = wb["Allocation"]
    assert "6 account-level item(s) from allocation.py were left out" in all_text_of(alloc)
    assert "demo landlord" not in text.lower()
    # Kept: plain counts, and the kind words "checking"/"savings" although accounts carry those names.
    assert find_row(alloc, "Account count")[1].value == 5
    assert find_row(alloc, "checking")[0].value == "checking" and find_row(alloc, "savings")[0].value == "savings"
    assert find_row(alloc, "buy")[1].value == -5765.61
    assert find_row(alloc, "[hidden]")[1].value == 1100            # the amount stays, the counterparty does not
    assert find_row(wb["Overview"], "Net worth")[1].value == NET_WORTH

    acc = wb["Accounts"]
    hr = header_row_of(acc, "Account kind")
    val = header_index(acc, hr, "Value") - 1
    assert find_row(acc, "savings")[val].value == 22700 and find_row(acc, "savings")[2].value == 1
    assert find_row(acc, "Net worth")[val].value == NET_WORTH
    hold = wb["Holdings"]
    hr = header_row_of(hold, "Holding")
    val = header_index(hold, hr, "Value") - 1
    assert find_row(hold, "cash (EUR)")[val].value == 37737.28       # all cash accounts together
    assert find_row(hold, "etf positions (EUR)")[val].value == 15232   # WLD 136 x 112, without its name
    names = {str(c.value) for row in hold.iter_rows() for c in row if c.value is not None}
    assert not names & {"WLD", "ACME", "NLCO", "BTC", "Demo World ETF", "Acme Corp"}   # totals means no holdings
    assert find_row(hold, "Net worth")[val].value == NET_WORTH


FAKE_CASHFLOW_SUBCOMMANDS = '''
import argparse, json, sys
p = argparse.ArgumentParser(); p.add_argument("cmd", choices=["summary", "runway", "recurring"])
p.add_argument("--db"); p.add_argument("--as-of"); a = p.parse_args()
if a.cmd == "summary":
    print(json.dumps({"ok": True, "tool": "cashflow.py", "as_of": a.as_of,
                      "months": [{"month": "2026-09", "income": "3200.00", "spending": "1375.74",
                                  "spending_by_category": {"Housing": "1100.00"}}]}))
elif a.cmd == "runway":
    print(json.dumps({"ok": False, "error": "no spending history"})); sys.exit(1)
else:
    print(json.dumps({"ok": True, "recurring": [{"name": "RECURRING-SECTION-MARKER", "monthly_cost": "13.99"}]}))
'''
FAKE_CASHFLOW_PLAIN = '''
import argparse, json
p = argparse.ArgumentParser(); p.add_argument("--db"); p.add_argument("--as-of"); a = p.parse_args()
print(json.dumps({"ok": True, "net": "1824.26"}))
'''


def test_dashboard_cashflow_sections(demo, tmp_path, capsys):
    tools = tmp_path / "cf_tools"
    tools.mkdir()
    (tools / "cashflow.py").write_text(FAKE_CASHFLOW_SUBCOMMANDS)
    out = tmp_path / "dash.xlsx"
    code, res = dashboard(demo, out, capsys, tools)
    assert code == 0 and res["tools"]["cashflow.py"]["available"] is True
    note = res["tools"]["cashflow.py"]["note"]
    assert note.startswith("From tools/cashflow.py (summary, recurring).")
    assert "Missing sections: runway (Not available: tools/cashflow.py failed: no spending history)" in note
    ws = openpyxl.load_workbook(out)["Cash flow"]
    hr = header_row_of(ws, "Month")
    # One row per month; the nested category figures become their own column.
    assert [c.value for c in ws[hr]][:4] == ["Month", "Income", "Spending", "Spending by category: Housing"]
    assert [c.value for c in ws[hr + 1]][:4] == ["2026-09", 3200, 1375.74, 1100]
    assert "RECURRING-SECTION-MARKER" in all_text_of(ws)

    # Level 'totals': the recurring section (a list of counterparties) is not even requested.
    code, res = dashboard(demo, out, capsys, tools, "--level", "totals")
    text = all_text(out)
    assert code == 0 and "RECURRING-SECTION-MARKER" not in text and "shown at level 'full' only" in text
    assert find_row(openpyxl.load_workbook(out)["Cash flow"], "2026-09")[1].value == 3200

    # A cashflow.py without subcommands is called plainly.
    (tools / "cashflow.py").write_text(FAKE_CASHFLOW_PLAIN)
    code, res = dashboard(demo, out, capsys, tools)
    assert res["tools"]["cashflow.py"] == {"available": True, "note": "From tools/cashflow.py.", "items_hidden": 0}
    assert find_row(openpyxl.load_workbook(out)["Cash flow"], "Net")[1].value == 1824.26


def test_dashboard_masks_an_account_named_after_its_iban(demo, no_tools, tmp_path, capsys):
    conn = sqlite3.connect(demo)
    conn.execute("UPDATE accounts SET name = ext_ref WHERE id = 1")
    conn.commit()
    conn.close()
    out = tmp_path / "dash.xlsx"
    code, _ = dashboard(demo, out, capsys, no_tools)
    assert code == 0
    text = all_text(out)
    assert "NL00DEMO0000000001" not in text and "**************0001 cash" in text


def test_run_tool_never_raises(tmp_path, demo):
    d = tmp_path / "t"
    d.mkdir()
    assert dash.run_tool("nope.py", str(demo), AS_OF, d)["available"] is False
    (d / "list.py").write_text("print('[1, 2]')")
    assert "did not return JSON" in dash.run_tool("list.py", str(demo), AS_OF, d)["note"]
    (d / "crash.py").write_text("raise SystemExit(3)")
    res = dash.run_tool("crash.py", str(demo), AS_OF, d)
    assert res["available"] is False and "exit code 3" in res["note"]


# ---------- export_dashboard: Google (no real credentials: fake service, real planning code) ----------

class FakeRequest:
    def __init__(self, log, name, kwargs, reply):
        self.log, self.name, self.kwargs, self.reply = log, name, kwargs, reply

    def execute(self):
        self.log.append((self.name, self.kwargs))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class FakeSheets:
    """Stands in for googleapiclient's service: records every call that is executed."""

    def __init__(self, existing=("Overview", "Sheet1"), fail_on=None):
        self.log, self.existing, self.fail_on = [], list(existing), fail_on
        self.next_id = 100

    def spreadsheets(self):
        return self

    def values(self):
        return FakeValues(self)

    def _req(self, name, kwargs, reply):
        return FakeRequest(self.log, name, kwargs, RuntimeError("HttpError 500 backend") if name == self.fail_on else reply)

    def get(self, **kw):
        return self._req("get", kw, {"sheets": [{"properties": {"sheetId": i, "title": t}}
                                                for i, t in enumerate(self.existing)]})

    def create(self, **kw):
        return self._req("create", kw, {"spreadsheetId": "NEW-SHEET-ID"})

    def batchUpdate(self, **kw):
        replies = []
        for r in kw["body"]["requests"]:
            if "addSheet" in r:
                self.next_id += 1
                replies.append({"addSheet": {"properties": {"sheetId": self.next_id,
                                                            "title": r["addSheet"]["properties"]["title"]}}})
            else:
                replies.append({})
        return self._req("batchUpdate", kw, {"replies": replies})


class FakeValues:
    def __init__(self, parent):
        self.parent = parent

    def batchClear(self, **kw):
        return self.parent._req("values.batchClear", kw, {})

    def batchUpdate(self, **kw):
        return self.parent._req("values.batchUpdate", kw, {})


TABS = ["Overview", "Accounts", "Holdings", "Allocation", "Net worth history", "Cash flow", "Data quality", "Sources"]


def google_args(demo, tools_dir, *extra):
    return ["--db", str(demo), "--as-of", AS_OF, "--target", "google", "--tools-dir", str(tools_dir), *extra]


def test_google_plan_matches_the_workbook_and_is_plain_data(demo, no_tools):
    conn = db.connect(str(demo))
    spec, info = dash.build(conn, str(demo), AS_OF, "totals", no_tools)
    spec["sheets"][0]["notes"].append("=IMPORTXML(\"http://evil\")")
    plan = export_dashboard.google_plan(spec)
    assert [t["name"] for t in plan["tabs"]] == TABS
    json.dumps(plan["tabs"])                                         # only JSON types: sendable as is
    ov = plan["tabs"][0]["values"]
    assert ["Net worth", NET_WORTH, "Assets minus liabilities"] in ov
    assert ["As of", "2026-09-30", "Valuation date of every figure on this tab"] in ov
    assert any(row[0] == "=IMPORTXML(\"http://evil\")" for row in ov)  # kept as text; sent with RAW input
    assert len({len(r) for r in ov}) == 1                            # rectangular block
    assert plan["tabs"][0]["freeze_row"] == 6                         # one row lower: the note added above
    assert export_dashboard.a1("It's", "A1") == "'It''s'!A1"
    assert export_dashboard.raw_value(Decimal("136")) == 136 and export_dashboard.raw_value(None) == ""
    assert dash.leaks(spec, "totals", dash.full_refs(conn)) == []


def test_google_push_call_sequence(demo, no_tools):
    conn = db.connect(str(demo))
    spec, _ = dash.build(conn, str(demo), AS_OF, "totals", no_tools)
    plan = export_dashboard.google_plan(spec)
    svc = FakeSheets()
    result = export_dashboard.push_google(svc, "SHEET", plan)
    assert [name for name, _ in svc.log] == ["get", "batchUpdate", "values.batchClear", "values.batchUpdate", "batchUpdate"]
    added = [r["addSheet"]["properties"]["title"] for r in svc.log[1][1]["body"]["requests"]]
    assert added == TABS[1:] and result["tabs_added"] == TABS[1:]    # Overview already existed
    cleared = svc.log[2][1]["body"]["ranges"]
    assert cleared == [f"'{t}'" for t in TABS]                       # the user's own "Sheet1" is not touched
    body = svc.log[3][1]["body"]
    assert body["valueInputOption"] == "RAW"                         # nothing is parsed as a formula
    assert [d["range"] for d in body["data"]] == [f"'{t}'!A1" for t in TABS]
    assert all(kw["spreadsheetId"] == "SHEET" for _, kw in svc.log)
    freeze = svc.log[4][1]["body"]["requests"][0]["updateSheetProperties"]
    # Overview: title, one note, blank line, "Key figures", then the header in row 5.
    assert freeze["properties"] == {"sheetId": 0, "gridProperties": {"frozenRowCount": 5}}


def test_google_dry_run_defaults_to_totals_and_needs_no_credentials(demo, no_tools, tmp_path, capsys):
    def forbidden(_authorize):
        raise AssertionError("a dry run must not build a Google client")
    code, res = run(export_dashboard.main, google_args(demo, no_tools, "--dry-run"), capsys,
                    env_path=tmp_path / "absent.env", service_factory=forbidden)
    assert code == 0 and res["level"] == "totals" and res["dry_run"] is True and res["uploaded"] is False
    assert [t["name"] for t in res["tabs"]] == TABS
    assert res["scope"] == "https://www.googleapis.com/auth/drive.file"
    assert not (tmp_path / "outputs").exists()                       # nothing written locally either


def test_google_upload_with_fake_service(demo, no_tools, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("GOOGLE_SHEET_ID=SHEET-FROM-ENV\n")
    svc = FakeSheets()
    code, res = run(export_dashboard.main, google_args(demo, no_tools), capsys, env_path=env,
                    service_factory=lambda authorize: svc)
    assert code == 0 and res["uploaded"] is True and res["level"] == "totals"
    assert {kw["spreadsheetId"] for _, kw in svc.log} == {"SHEET-FROM-ENV"}
    sent = json.dumps(svc.log)
    for name in DEMO_NAMES:
        assert name not in sent, name                                # default level: no names leave the machine
    assert "0001" not in sent and "DEMO-" not in sent


def test_google_failure_is_a_json_error_and_leaves_the_local_file_alone(demo, no_tools, tmp_path, capsys):
    local = tmp_path / "outputs" / "dashboard.xlsx"
    code, res = run(export_dashboard.main, ["--db", str(demo), "--as-of", AS_OF, "--tools-dir", str(no_tools)], capsys)
    assert code == 0 and Path(res["path"]) == local                  # default local path: outputs/dashboard.xlsx
    before = hashlib.sha256(local.read_bytes()).hexdigest()
    env = tmp_path / ".env"
    env.write_text("GOOGLE_SHEET_ID=SHEET\n")

    def no_token(_authorize):
        raise export_dashboard.GoogleError("no valid token.json: run once in a terminal with --target google --authorize")
    code, res = run(export_dashboard.main, google_args(demo, no_tools), capsys, env_path=env, service_factory=no_token)
    assert code != 0 and res["ok"] is False and res["uploaded"] is False
    assert "google export failed" in res["error"] and "token.json" in res["error"]

    svc = FakeSheets(fail_on="values.batchUpdate")                   # the API breaks half-way
    code, res = run(export_dashboard.main, google_args(demo, no_tools), capsys, env_path=env,
                    service_factory=lambda a: svc)
    assert code != 0 and res["ok"] is False and "HttpError 500" in res["error"]
    assert hashlib.sha256(local.read_bytes()).hexdigest() == before  # byte for byte unchanged
    assert sorted(p.name for p in local.parent.iterdir()) == ["dashboard.xlsx"]


def test_google_sheet_id_rules(demo, no_tools, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEET_ID", "FROM-PROCESS-ENV")        # must be ignored: .env file only
    empty = tmp_path / ".env"
    empty.write_text("GOOGLE_SHEET_ID=\n")
    svc = FakeSheets()
    code, res = run(export_dashboard.main, google_args(demo, no_tools), capsys, env_path=empty,
                    service_factory=lambda a: svc)
    assert code != 0 and "GOOGLE_SHEET_ID is missing" in res["error"] and svc.log == []

    code, res = run(export_dashboard.main, google_args(demo, no_tools, "--create-sheet"), capsys, env_path=empty,
                    service_factory=lambda a: svc)
    assert code == 0 and res["created_sheet_id"] == "NEW-SHEET-ID" and "GOOGLE_SHEET_ID=NEW-SHEET-ID" in res["next_step"]
    assert svc.log[0][0] == "create" and svc.log[1][1]["spreadsheetId"] == "NEW-SHEET-ID"

    full = tmp_path / "full.env"
    full.write_text("GOOGLE_SHEET_ID=EXISTING\n")
    code, res = run(export_dashboard.main, google_args(demo, no_tools, "--create-sheet"), capsys, env_path=full,
                    service_factory=lambda a: FakeSheets())
    assert code != 0 and "already set" in res["error"]

    code, res = run(export_dashboard.main, ["--db", str(demo), "--dry-run"], capsys)
    assert code != 0 and "only apply to --target google" in res["error"]


def test_leak_gate_blocks_references_before_upload():
    def spec(cell):
        return {"sheets": [{"name": "Accounts", "tables": [{"columns": [{"header": "Ref"}], "rows": [[cell]]}]}]}
    refs = ["NL00DEMO0000000001", "DEMO-BRK-1"]
    assert dash.leaks(spec("NL00 DEMO 0000 0000 01"), "full", refs) == ["tab 'Accounts': a full account reference"]
    assert dash.leaks(spec({"v": "ref DEMO-BRK-1", "type": "text"}), "full", refs) == ["tab 'Accounts': a full account reference"]
    assert dash.leaks(spec("card 1234 5678 9012 3456"), "full", refs) == \
        ["tab 'Accounts': text that looks like an IBAN or account number"]
    assert dash.leaks(spec("**************0001"), "full", refs) == []
    assert dash.leaks(spec("**************0001"), "totals", refs) == \
        ["tab 'Accounts': a masked account reference at level 'totals'"]
    assert dash.leaks(spec("EUR 228607.98 on 2026-09-30"), "totals", refs) == []


def test_google_refuses_when_the_gate_finds_a_reference(demo, no_tools, tmp_path, capsys, monkeypatch):
    # Force a leak past the masking step to prove the upload path stops on it.
    monkeypatch.setattr(dash, "mask_spec", lambda spec: spec)
    conn = sqlite3.connect(demo)
    conn.execute("UPDATE accounts SET name = ext_ref WHERE id = 1")
    conn.commit()
    conn.close()
    svc = FakeSheets()
    env = tmp_path / ".env"
    env.write_text("GOOGLE_SHEET_ID=SHEET\n")
    code, res = run(export_dashboard.main, google_args(demo, no_tools, "--level", "full"), capsys, env_path=env,
                    service_factory=lambda a: svc)
    assert code != 0 and res["ok"] is False and res["error"].startswith("refused")
    assert any("Accounts" in p for p in res["problems"]) and svc.log == []
    assert "NL00DEMO0000000001" not in json.dumps(res)


# ---------- account-number guard ----------

@pytest.mark.parametrize("text, kinds", [
    ("Paid from NL00DEMO0000000001 today", ["iban"]),
    ("IBAN: NL00 DEMO 0000 0000 01.", ["iban"]),
    ("lower case nl91abna0417164300 too", ["iban"]),
    ("DE89370400440532013000", ["iban"]),                     # one finding, not also an account number
    ("card 1234 5678 9012 3456", ["account_number"]),
    ("account 123456789012", ["account_number"]),             # exactly 12 digits
    ("account 12345678901", []),                              # 11 digits: allowed
    ("ref **************0001, EUR 1,234,567.89", []),         # masked reference and an amount
    ("period 2026-01-01 2026-09-30 net 228607.98", []),       # dates are not account numbers
    ("at 2026-09-30T12:00:00Z value 123456", []),
    ("US10 YEAR BOND RATE and ISIN IE00DEMO0001", []),
    ("", []),
])
def test_find_account_numbers(text, kinds):
    found = delivery.find_account_numbers(text)
    assert [f["kind"] for f in found] == kinds
    for f in found:                                           # findings are safe to print: last four only
        assert set(f["masked"][:-4]) == {"*"} and len(f["masked"]) >= 12


def test_mask_account_numbers():
    assert delivery.mask_account_numbers("NL00DEMO0000000001 cash on 2026-09-30, card 1234 5678 9012 3456") == \
        "**************0001 cash on 2026-09-30, card ************3456"
    assert delivery.mask_account_numbers("EUR 228607.98") == "EUR 228607.98"


# ---------- send_email ----------

SMTP_PASSWORD = "s3cret-app-password"
ENV_EMAIL = (f"ALERT_EMAIL_TO=me@example.test\nSMTP_HOST=smtp.example.test\nSMTP_PORT=587\n"
             f"SMTP_USER=bot@example.test\nSMTP_PASSWORD={SMTP_PASSWORD}\nSMTP_FROM=Plutus <bot@example.test>\n")


@pytest.fixture
def email_env(tmp_path):
    p = tmp_path / "mail.env"
    p.write_text(ENV_EMAIL)
    return p


def no_smtp(*a, **kw):
    raise AssertionError("SMTP must not be used here")


def body_file(tmp_path, text):
    p = tmp_path / "body.txt"
    p.write_text(text, encoding="utf-8")
    return p


def test_email_dry_run(tmp_path, email_env, capsys, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL_TO", "attacker@evil.test")       # process environment must not count
    att = tmp_path / "report.pdf"
    att.write_bytes(b"%PDF-1.4 fake")
    body = body_file(tmp_path, "Net worth is EUR 228,607.98 as of 2026-09-30.\n")
    code, res = run(send_email.main, ["--subject", "Monthly close", "--body-file", str(body), "--attach", str(att),
                                      "--dry-run"], capsys, env_path=email_env, smtp_factory=no_smtp)
    assert code == 0 and res["ok"] is True and res["dry_run"] is True and res["sent"] is False
    assert res["to"] == "me@example.test" and res["from"] == "Plutus <bot@example.test>"
    assert res["subject"] == "Monthly close" and res["body"].startswith("Net worth is EUR 228,607.98")
    assert res["attachments"] == [{"name": "report.pdf", "bytes": 13}]
    assert res["smtp"] == {"host": "smtp.example.test", "port": 587, "starttls": True,
                           "user": "bot@example.test", "password_set": True}
    assert SMTP_PASSWORD not in json.dumps(res)
    assert SMTP_PASSWORD not in (tmp_path / "run_log.jsonl").read_text()


def test_email_has_no_recipient_argument(tmp_path, email_env, capsys):
    body = body_file(tmp_path, "hello")
    for flag in ("--to", "--recipient", "--cc", "--bcc"):
        with pytest.raises(SystemExit) as e:                          # argparse: unknown argument
            send_email.main(["--subject", "x", "--body-file", str(body), "--dry-run", flag, "x@evil.test"],
                            env_path=email_env, smtp_factory=no_smtp)
        assert e.value.code == 2
    capsys.readouterr()


def test_email_iban_guard(tmp_path, email_env, capsys):
    body = body_file(tmp_path, "Rent goes out from NL00DEMO0000000001 on the first.")
    argv = ["--subject", "Alert", "--body-file", str(body)]
    code, res = run(send_email.main, argv, capsys, env_path=email_env, smtp_factory=no_smtp)   # not even a dry run
    assert code != 0 and res["ok"] is False and res["sent"] is False and res["error"].startswith("refused")
    assert res["found"] == [{"kind": "iban", "masked": "**************0001", "where": "body"}]
    assert "NL00DEMO0000000001" not in json.dumps(res)
    code, res = run(send_email.main, argv + ["--dry-run"], capsys, env_path=email_env, smtp_factory=no_smtp)
    assert code != 0                                                  # the guard also applies to a dry run
    code, res = run(send_email.main, argv + ["--dry-run", "--allow-account-numbers"], capsys, env_path=email_env,
                    smtp_factory=no_smtp)
    assert code == 0 and res["account_numbers_allowed"][0]["masked"] == "**************0001"

    ok_body = body_file(tmp_path, "Account **************0001 received EUR 3,200.00 on 2026-09-25.")
    code, res = run(send_email.main, ["--subject", "card 1234 5678 9012 3456", "--body-file", str(ok_body), "--dry-run"],
                    capsys, env_path=email_env, smtp_factory=no_smtp)
    assert code != 0 and res["found"][0]["where"] == "subject"        # the subject is checked too
    csv = tmp_path / "export.csv"
    csv.write_text("iban,amount\nNL00DEMO0000000002,10.00\n")
    code, res = run(send_email.main, ["--subject", "ok", "--body-file", str(ok_body), "--attach", str(csv), "--dry-run"],
                    capsys, env_path=email_env, smtp_factory=no_smtp)
    assert code != 0 and res["found"][0]["where"] == "attachment export.csv"
    code, res = run(send_email.main, ["--subject", "ok", "--body-file", str(ok_body), "--dry-run"], capsys,
                    env_path=email_env, smtp_factory=no_smtp)
    assert code == 0                                                  # masked reference, amount and date pass


class FakeSMTP:
    instances: list = []
    supports_tls = True

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.calls, self.sent = host, port, [], None
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")
        return False

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self, context=None):
        if not self.supports_tls:
            raise smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
        assert context is not None
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg, to_addrs=None):
        self.calls.append("send")
        self.sent = (msg, to_addrs)


def test_email_send_path_with_fake_smtp(tmp_path, email_env, capsys, monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(FakeSMTP, "supports_tls", True)
    att = tmp_path / "numbers.xlsx"
    att.write_bytes(b"PK fake")
    body = body_file(tmp_path, "Line one\nLine two €\n")
    code, res = run(send_email.main, ["--subject", "Monthly\r\nBcc: x@evil.test", "--body-file", str(body),
                                      "--attach", str(att)], capsys, env_path=email_env, smtp_factory=FakeSMTP)
    assert code == 0 and res["sent"] is True and res["dry_run"] is False and "body" not in res
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example.test", 587)
    # TLS is negotiated before the password is sent.
    assert smtp.calls == ["ehlo", "starttls", "ehlo", ("login", "bot@example.test", SMTP_PASSWORD), "send", "quit"]
    msg, to_addrs = smtp.sent
    assert to_addrs == ["me@example.test"] and msg["To"] == "me@example.test"
    assert msg["Subject"] == "Monthly Bcc: x@evil.test" and msg["Bcc"] is None    # no header injection
    assert msg.get_body().get_content() == "Line one\nLine two €\n"
    assert [p.get_filename() for p in msg.iter_attachments()] == ["numbers.xlsx"]
    assert SMTP_PASSWORD not in json.dumps(res)


def test_email_refuses_a_server_without_starttls(tmp_path, email_env, capsys, monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(FakeSMTP, "supports_tls", False)
    body = body_file(tmp_path, "hello")
    code, res = run(send_email.main, ["--subject", "x", "--body-file", str(body)], capsys, env_path=email_env,
                    smtp_factory=FakeSMTP)
    assert code != 0 and res["ok"] is False and res["sent"] is False and "STARTTLS" in res["error"]
    assert "send" not in FakeSMTP.instances[0].calls and not any(isinstance(c, tuple) for c in FakeSMTP.instances[0].calls)


def test_email_input_errors(tmp_path, email_env, capsys, monkeypatch):
    body = body_file(tmp_path, "hello")
    code, res = run(send_email.main, ["--subject", "x", "--body-file", str(body), "--dry-run"], capsys,
                    env_path=tmp_path / "absent.env", smtp_factory=no_smtp)
    assert code != 0 and res["error"] == "missing in .env: ALERT_EMAIL_TO, SMTP_HOST"
    empty = tmp_path / "empty.txt"
    empty.write_text("  \n")
    code, res = run(send_email.main, ["--subject", "x", "--body-file", str(empty), "--dry-run"], capsys,
                    env_path=email_env, smtp_factory=no_smtp)
    assert code != 0 and "empty" in res["error"]
    code, res = run(send_email.main, ["--subject", "x", "--body-file", str(body), "--attach", str(tmp_path / "nope.pdf"),
                                      "--dry-run"], capsys, env_path=email_env, smtp_factory=no_smtp)
    assert code != 0 and "attachment not found" in res["error"]
    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO("from stdin"))      # body defaults to stdin
    code, res = run(send_email.main, ["--subject", "x", "--dry-run"], capsys, env_path=email_env, smtp_factory=no_smtp)
    assert code == 0 and res["body"] == "from stdin"


# ---------- send_telegram ----------

TOKEN = "123456:AAH-fake-token-for-tests"


@pytest.fixture
def tg_env(tmp_path):
    p = tmp_path / "tg.env"
    p.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID=4242\n")
    return p


def no_post(*a, **kw):
    raise AssertionError("no HTTP call expected")


def test_telegram_dry_run_never_shows_the_token(tmp_path, tg_env, capsys, monkeypatch):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "666")                    # process environment must not count
    body = body_file(tmp_path, "Radar: cash below 3 months.\n")
    code, res = run(send_telegram.main, ["--body-file", str(body), "--dry-run"], capsys, env_path=tg_env, post=no_post)
    assert code == 0 and res["dry_run"] is True and res["sent"] is False
    assert res["chat_id"] == "4242" and res["messages"] == ["Radar: cash below 3 months."]
    assert res["parts"] == 1 and res["part_lengths"] == [27] and res["truncated"] is False
    assert TOKEN not in json.dumps(res) and TOKEN not in (tmp_path / "run_log.jsonl").read_text()
    with pytest.raises(SystemExit) as e:                             # no recipient argument exists
        send_telegram.main(["--body-file", str(body), "--dry-run", "--chat-id", "1"], env_path=tg_env, post=no_post)
    assert e.value.code == 2
    capsys.readouterr()


def test_telegram_split_and_truncate():
    # 3000 A's, blank line, 3000 B's, blank line, 100 C's = 6104 characters. The first 4096 hold the A's, the
    # break and 1094 B's; the last paragraph break in that window is at 3000, so part 1 is the 3000 A's.
    # What remains (3000 + 2 + 100 = 3102) fits in one message.
    text = "A" * 3000 + "\n\n" + "B" * 3000 + "\n\n" + "C" * 100
    parts, dropped = send_telegram.split_message(text)
    assert [len(p) for p in parts] == [3000, 3102] and dropped == 0
    assert parts[0] == "A" * 3000 and parts[1].endswith("C" * 100)

    # 10000 characters without any break and at most 2 messages: 4096 + 4096 would leave 1808 unsent, and the
    # second message must also make room for the marker. Whatever is cut is reported: sent + dropped = 10000.
    parts, dropped = send_telegram.split_message("x" * 10000, max_parts=2)
    assert len(parts) == 2 and all(send_telegram.units(p) <= 4096 for p in parts)
    assert parts[1].endswith(f"[truncated: about {dropped} more characters not sent]")
    assert sum(p.count("x") for p in parts) + dropped == 10000 and dropped > 1808
    assert len(parts[0]) == 4096

    # Telegram counts UTF-16 units: an emoji is 2. 3000 emoji = 6000 units -> 2048 emoji fit in one message.
    assert send_telegram.units("\U0001F600") == 2
    parts, dropped = send_telegram.split_message("\U0001F600" * 3000)
    assert [len(p) for p in parts] == [2048, 952] and dropped == 0
    assert send_telegram.split_message("short") == (["short"], 0)
    assert send_telegram.split_message("word " * 1000)[0][0].endswith("word")   # breaks between words


class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._payload, self.text = status, payload or {"ok": True}, text

    def json(self):
        return self._payload


def test_telegram_send_path_with_fake_http(tmp_path, tg_env, capsys):
    calls = []

    def post(url, json=None, timeout=None):
        calls.append((url, json, timeout))
        return FakeResponse()
    body = body_file(tmp_path, "A" * 3000 + "\n\n" + "B" * 3000)
    code, res = run(send_telegram.main, ["--body-file", str(body)], capsys, env_path=tg_env, post=post)
    assert code == 0 and res["sent"] is True and res["parts"] == 2 and res["parts_sent"] == 2
    assert [c[0] for c in calls] == [f"https://api.telegram.org/bot{TOKEN}/sendMessage"] * 2
    assert calls[0][1] == {"chat_id": "4242", "text": "A" * 3000, "disable_web_page_preview": True}   # plain text: no parse_mode
    assert calls[1][1]["text"] == "B" * 3000 and calls[0][2] == 30
    assert TOKEN not in json.dumps(res) and "messages" not in res


def test_telegram_errors_never_leak_the_token(tmp_path, tg_env, capsys):
    body = body_file(tmp_path, "hello")

    def broken(url, json=None, timeout=None):
        raise ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")
    code, res = run(send_telegram.main, ["--body-file", str(body)], capsys, env_path=tg_env, post=broken)
    assert code != 0 and res["ok"] is False and res["sent"] is False and res["parts_sent"] == 0
    assert TOKEN not in json.dumps(res) and "bot***/sendMessage" in res["error"]

    def unauthorized(url, json=None, timeout=None):
        return FakeResponse(401, {"ok": False}, text=f'{{"ok":false,"description":"Unauthorized {TOKEN}"}}')
    code, res = run(send_telegram.main, ["--body-file", str(body)], capsys, env_path=tg_env, post=unauthorized)
    assert code != 0 and "HTTP 401" in res["error"] and TOKEN not in json.dumps(res)


def test_telegram_guard_and_settings(tmp_path, tg_env, capsys):
    body = body_file(tmp_path, "Transfer to NL00 DEMO 0000 0000 01 done")
    code, res = run(send_telegram.main, ["--body-file", str(body), "--dry-run"], capsys, env_path=tg_env, post=no_post)
    assert code != 0 and res["found"] == [{"kind": "iban", "masked": "**************0001"}]
    code, res = run(send_telegram.main, ["--body-file", str(body), "--dry-run", "--allow-account-numbers"], capsys,
                    env_path=tg_env, post=no_post)
    assert code == 0
    ok = body_file(tmp_path, "hello")
    code, res = run(send_telegram.main, ["--body-file", str(ok), "--dry-run"], capsys, env_path=tmp_path / "absent.env",
                    post=no_post)
    assert code != 0 and res["error"] == "missing in .env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID"
    code, res = run(send_telegram.main, ["--body-file", str(ok), "--max-parts", "0"], capsys, env_path=tg_env, post=no_post)
    assert code != 0 and "--max-parts" in res["error"]


# ---------- the tools as real commands ----------

def test_tools_run_as_commands(demo, no_tools, tmp_path):
    """One real subprocess per tool: the bootstrap line, --help text and JSON-only stdout."""
    import os
    import subprocess
    env = dict(os.environ)
    py = sys.executable

    def cli(*args, stdin=None):
        return subprocess.run([py, *map(str, args)], capture_output=True, text=True, input=stdin, env=env,
                              cwd=tmp_path)
    for tool in ("build_xlsx", "build_pdf", "export_dashboard", "send_email", "send_telegram"):
        helped = cli(ROOT / "tools" / f"{tool}.py", "--help")
        assert helped.returncode == 0 and "Usage: python tools/" in helped.stdout, tool

    out = tmp_path / "cli.xlsx"
    r = cli(ROOT / "tools" / "build_xlsx.py", "--spec", "-", "--out", out, stdin=json.dumps(XLSX_SPEC))
    assert r.returncode == 0 and json.loads(r.stdout)["ok"] is True and out.exists()
    pdf = tmp_path / "cli.pdf"
    r = cli(ROOT / "tools" / "build_pdf.py", "--spec", "-", "--out", pdf, stdin=json.dumps(long_table_spec(5)))
    assert r.returncode == 0 and json.loads(r.stdout)["pages"] == 1
    dash_out = tmp_path / "cli_dash.xlsx"
    r = cli(ROOT / "tools" / "export_dashboard.py", "--db", demo, "--as-of", AS_OF, "--out", dash_out,
            "--tools-dir", no_tools)
    assert r.returncode == 0 and json.loads(r.stdout)["net_worth"] == "228607.98"
    r = cli(ROOT / "tools" / "export_dashboard.py", "--db", tmp_path / "nope.db")
    assert r.returncode != 0 and json.loads(r.stdout)["ok"] is False
    # The guard runs before any setting is read, so this is safe whatever the real .env holds.
    r = cli(ROOT / "tools" / "send_email.py", "--subject", "x", "--dry-run", stdin="pay NL00DEMO0000000001")
    assert r.returncode != 0 and json.loads(r.stdout)["error"].startswith("refused")
    r = cli(ROOT / "tools" / "send_telegram.py", "--dry-run", stdin="card 1234 5678 9012 3456")
    assert r.returncode != 0 and json.loads(r.stdout)["error"].startswith("refused")
