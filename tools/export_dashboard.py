#!/usr/bin/env python3
"""Build the dashboard from the ledger: a local Excel file (default) or one Google Sheet.

Usage: python tools/export_dashboard.py [--as-of YYYY-MM-DD] [--level totals|full] [--out PATH] [--db PATH]
       python tools/export_dashboard.py --target google [--level totals|full] [--dry-run]
       python tools/export_dashboard.py --target google --authorize          (once, in a terminal: opens a browser)
       python tools/export_dashboard.py --target google --create-sheet       (once: makes the sheet, prints its id)
Output: JSON with the totals shown, the tabs written, and which sibling tools were available.

Tabs: Overview, Accounts, Holdings, Allocation, Net worth history, Cash flow, Data quality, Sources.
Valuation comes from the valuation library. Allocation, Cash flow and Data quality use the JSON of
tools/allocation.py, tools/cashflow.py and tools/data_quality.py when present; a missing or failing tool
gives a visible "Not available" note on its tab, never a made-up number.

--target local writes outputs/dashboard.xlsx (or --out). Default level: full (the file stays on this machine).
--target google writes the same tabs to the spreadsheet named by GOOGLE_SHEET_ID in .env, using OAuth
  installed-app credentials (credentials.json / token.json in the project root) with the drive.file scope:
  the tool can only touch spreadsheets it created itself, so create the sheet once with --create-sheet.
  Default level: totals (no account, institution or asset names, no references, no transaction rows).
  --level full must be asked for explicitly and still shows masked references only.
  The local file is never touched by --target google. A failed upload exits non-zero with a JSON error.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, output_dashboard as dash, output_delivery as delivery, output_xlsx  # noqa: E402

SCOPES = ["https://www.googleapis.com/auth/drive.file"]   # only files this app created
CREDENTIALS = db.ROOT / "credentials.json"
TOKEN = db.ROOT / "token.json"
SHEET_TITLE = "Plutus dashboard"


class GoogleError(RuntimeError):
    pass


# ---------- Google: everything up to the API calls is plain data ----------

def a1(tab: str, cell: str = "") -> str:
    return "'" + tab.replace("'", "''") + "'" + (f"!{cell}" if cell else "")


def raw_value(value):
    """A cell as the Sheets API takes it with valueInputOption=RAW (text can never become a formula)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() and abs(value) < 10 ** 15 else float(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def google_plan(spec: dict) -> dict:
    """What would be written to the spreadsheet: tab names, one block of values per tab, frozen rows."""
    sheets, meta = output_xlsx.layout(spec)
    tabs = []
    for sh in sheets:
        width = max((len(r) for r in sh["rows"]), default=1)
        values = [[raw_value(c[0]) for c in row] + [""] * (width - len(row)) for row in sh["rows"]]
        tabs.append({"name": sh["name"], "values": values, "freeze_row": sh["freeze_row"] or 0})
    return {"tabs": tabs, "meta": meta}


def push_google(service, sheet_id: str, plan: dict) -> dict:
    """Write the plan to the spreadsheet: add missing tabs, clear our tabs, write values, freeze headers.
    Tabs that are not part of the dashboard are left alone."""
    api = service.spreadsheets()
    existing = api.get(spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)").execute()
    have = {s["properties"]["title"]: s["properties"]["sheetId"] for s in existing.get("sheets", [])}
    add = [{"addSheet": {"properties": {"title": t["name"]}}} for t in plan["tabs"] if t["name"] not in have]
    if add:
        reply = api.batchUpdate(spreadsheetId=sheet_id, body={"requests": add}).execute()
        for r in reply.get("replies", []):
            props = r.get("addSheet", {}).get("properties", {})
            if "title" in props:
                have[props["title"]] = props["sheetId"]
    names = [t["name"] for t in plan["tabs"]]
    api.values().batchClear(spreadsheetId=sheet_id, body={"ranges": [a1(n) for n in names]}).execute()
    data = [{"range": a1(t["name"], "A1"), "values": t["values"]} for t in plan["tabs"] if t["values"]]
    api.values().batchUpdate(spreadsheetId=sheet_id, body={"valueInputOption": "RAW", "data": data}).execute()
    freeze = [{"updateSheetProperties": {
        "properties": {"sheetId": have[t["name"]], "gridProperties": {"frozenRowCount": t["freeze_row"]}},
        "fields": "gridProperties.frozenRowCount"}} for t in plan["tabs"] if t["name"] in have]
    if freeze:
        api.batchUpdate(spreadsheetId=sheet_id, body={"requests": freeze}).execute()
    return {"tabs_added": [r["addSheet"]["properties"]["title"] for r in add],
            "cells_written": sum(len(r) for t in plan["tabs"] for r in t["values"])}


def create_sheet(service) -> str:
    reply = service.spreadsheets().create(body={"properties": {"title": SHEET_TITLE}},
                                          fields="spreadsheetId").execute()
    return reply["spreadsheetId"]


def google_service(authorize: bool):   # pragma: no cover - needs real Google credentials
    """Sheets API client from token.json; the browser sign-in only runs with --authorize."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if TOKEN.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if creds and not creds.valid and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        _save_token(creds)
    if not creds or not creds.valid:
        if not authorize:
            raise GoogleError("no valid token.json: run once in a terminal with --target google --authorize")
        if not CREDENTIALS.exists():
            raise GoogleError("credentials.json not found in the project root (OAuth client of type 'Desktop app')")
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS), SCOPES)
        with contextlib.redirect_stdout(sys.stderr):   # keep stdout for the one JSON object
            creds = flow.run_local_server(port=0)
        _save_token(creds)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def _save_token(creds) -> None:   # pragma: no cover
    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())


def export_google(spec: dict, info: dict, args, conn, env_path: Path | None, service_factory) -> dict:
    """Checks first, network last. Any problem ends in db.fail (non-zero exit, JSON error)."""
    problems = dash.leaks(spec, info["level"], dash.full_refs(conn))
    if problems:
        db.fail("refused: the dashboard contains data that must not leave this machine", problems=problems,
                target="google", uploaded=False)
    try:
        plan = google_plan(spec)
    except output_xlsx.SpecError as e:
        db.fail(f"dashboard could not be laid out: {e}", target="google", uploaded=False)
    tabs = [{"name": t["name"], "rows": len(t["values"])} for t in plan["tabs"]]
    if args.dry_run:
        return {"dry_run": True, "uploaded": False, "tabs": tabs, "scope": SCOPES[0]}

    sheet_id = delivery.load_settings(env_path).get("GOOGLE_SHEET_ID")
    if args.create_sheet and sheet_id:
        db.fail("GOOGLE_SHEET_ID is already set in .env; remove it first if you really want a new sheet",
                target="google", uploaded=False)
    if not sheet_id and not args.create_sheet:
        db.fail("GOOGLE_SHEET_ID is missing in .env. Create the dashboard sheet once with "
                "--target google --create-sheet and put the id it prints in .env.", target="google", uploaded=False)
    created = None
    try:
        service = service_factory(args.authorize)
        if args.create_sheet:
            sheet_id = created = create_sheet(service)
        result = push_google(service, sheet_id, plan)
    except Exception as e:  # googleapiclient/auth/network errors: report, never a traceback
        text = " ".join(f"{type(e).__name__}: {e}".split())[:400]
        hint = ""
        if "404" in text or "403" in text:
            hint = (" With the drive.file scope this tool can only open a spreadsheet it created itself: "
                    "use --create-sheet once and put that id in .env.")
        db.fail(f"google export failed: {text}.{hint} The sheet may be partly updated; run again to fix it. "
                "The local dashboard file was not touched.", target="google", uploaded=False,
                created_sheet_id=created)
    out = {"dry_run": False, "uploaded": True, "tabs": tabs, "scope": SCOPES[0], **result}
    if created:
        out["created_sheet_id"] = created
        out["next_step"] = f"Add this line to .env: GOOGLE_SHEET_ID={created}"
    return out


def main(argv: list[str] | None = None, env_path: Path | None = None, service_factory=google_service) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter   # keep the usage lines as written
    p.add_argument("--as-of", default=db.today(), help="valuation date (default: today)")
    p.add_argument("--target", choices=["local", "google"], default="local")
    p.add_argument("--level", choices=["totals", "full"],
                   help="detail shown (default: full for local, totals for google)")
    p.add_argument("--out", help="local output path (default: outputs/dashboard.xlsx)")
    p.add_argument("--dry-run", action="store_true", help="google only: build and check everything, upload nothing")
    p.add_argument("--authorize", action="store_true", help="google only: allow the browser sign-in")
    p.add_argument("--create-sheet", action="store_true", help="google only: create the dashboard spreadsheet")
    p.add_argument("--tools-dir", default=str(dash.TOOLS_DIR), help="where the sibling tools live (default: tools/)")
    args = p.parse_args(argv)
    try:
        date.fromisoformat(args.as_of)
    except ValueError:
        db.fail(f"--as-of must be YYYY-MM-DD, got '{args.as_of}'")
    if args.target == "local" and (args.dry_run or args.authorize or args.create_sheet):
        db.fail("--dry-run, --authorize and --create-sheet only apply to --target google")
    if args.target == "google" and args.out:
        db.fail("--out only applies to --target local")
    level = args.level or ("full" if args.target == "local" else "totals")

    conn = db.connect(args.db)
    spec, info = dash.build(conn, str(db.db_path(args.db)), args.as_of, level, Path(args.tools_dir))
    out = {"tool": "export_dashboard.py", "target": args.target, **info}

    if args.target == "local":
        path = output_xlsx.resolve_out(args.out, "dashboard.xlsx", None, ".xlsx")
        try:
            meta = output_xlsx.write_workbook(spec, path)
        except (output_xlsx.SpecError, OSError) as e:
            db.fail(f"dashboard not written: {e}", target="local")
        out.update({"path": str(path), "tabs": [{"name": s["name"], "rows": s["rows"]} for s in meta["sheets"]]
                    + [{"name": output_xlsx.SOURCES_SHEET, "rows": meta["sources"]}],
                    "warnings": meta["warnings"]})
    else:
        out.update(export_google(spec, info, args, conn, env_path, service_factory))
    db.emit(out)


if __name__ == "__main__":
    main()
