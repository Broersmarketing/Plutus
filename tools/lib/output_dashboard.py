"""Build the dashboard as a workbook spec (see output_xlsx.py) from the ledger.

Nothing here writes a file or talks to the network: export_dashboard.py renders the spec to xlsx or
to a Google Sheet. Valuation comes from valuation.holdings/summarize only. Allocation, cash flow and
data-quality figures come from the JSON of sibling tools when those exist; when one is missing or fails
the tab says so instead of showing numbers of its own.

Levels: 'full' shows accounts by name with masked references. 'totals' shows no account, institution or
manual-asset names, no references and no transaction-level rows.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from . import portfolio_common, valuation
from .db import base_currency
from .output_delivery import find_account_numbers, mask_account_numbers

TOOLS_DIR = Path(__file__).resolve().parents[1]
EXTERNAL = {"allocation": "allocation.py", "cashflow": "cashflow.py", "data_quality": "data_quality.py"}
CASHFLOW_SECTIONS = ["summary", "runway", "recurring"]
TOOL_TIMEOUT = 120
MAX_ROWS = 500           # per table taken from another tool's JSON
HIDDEN = "[hidden]"
ZERO = Decimal("0")

# Keys in another tool's JSON whose values are account-level or transaction-level detail.
_DETAIL_KEY = re.compile(r"^(accounts?|account_(names?|refs?)|by_account|institutions?|by_institution|ext_ref|"
                         r"counterpart(y|ies)|by_counterparty|memo|remittance|transactions|lines|label|"
                         r"merchants?|by_merchant|payees?)$|iban|description")
# Words the ledger itself uses for kinds and classes. An account that is simply called "Savings" must not
# make every mention of the kind "savings" disappear, so such names are only matched in their own spelling.
_VOCABULARY = {"checking", "savings", "brokerage", "pension", "crypto", "loan", "mortgage", "manual", "cash",
               "equity", "etf", "fund", "bond", "option", "commodity", "other", "property", "vehicle",
               "collectible", "income", "expense", "transfer", "investment", "investing", "deposit",
               "withdrawal", "dividend", "interest", "fee", "tax", "buy", "sell"}
_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MASKED = re.compile(r"\*{3,}[A-Za-z0-9]{1,4}")


# ---------- other tools ----------

def run_tool(script: str, db_path: str, as_of: str, tools_dir: Path = TOOLS_DIR,
             subcommand: str | None = None) -> dict:
    """Run a sibling tool and return {"available", "data", "note", "exit_code"}. Never raises: a missing,
    failing, slow or non-JSON tool becomes available=False with a note that is shown on the tab."""
    path = Path(tools_dir) / script
    if not path.is_file():
        return {"available": False, "data": None, "note": f"Not available: tools/{script} is not installed."}
    argv = [sys.executable, str(path)] + ([subcommand] if subcommand else [])
    try:
        proc = subprocess.run(argv + ["--db", str(db_path), "--as-of", as_of],
                              capture_output=True, text=True, timeout=TOOL_TIMEOUT, env=dict(os.environ))
    except subprocess.TimeoutExpired:
        return {"available": False, "data": None,
                "note": f"Not available: tools/{script} did not finish within {TOOL_TIMEOUT} seconds."}
    except OSError as e:
        return {"available": False, "data": None, "note": f"Not available: tools/{script} could not start ({e})."}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return {"available": False, "data": None, "exit_code": proc.returncode,
                "note": f"Not available: tools/{script} did not return JSON (exit code {proc.returncode})."}
    if proc.returncode != 0 or data.get("ok") is False:
        reason = str(data.get("error") or f"exit code {proc.returncode}")[:200]
        return {"available": False, "data": None, "exit_code": proc.returncode,
                "note": f"Not available: tools/{script} failed: {reason}"}
    return {"available": True, "data": data, "note": f"From tools/{script}.", "exit_code": 0}


def run_cashflow(db_path: str, as_of: str, level: str, tools_dir: Path = TOOLS_DIR) -> dict:
    """cashflow.py works with subcommands: the tab shows 'summary', 'runway' and, at level 'full',
    'recurring' (a list of counterparties, so it is skipped at 'totals'). A cashflow.py that takes no
    subcommand is called plainly instead. Sections that fail are named in the note."""
    script = EXTERNAL["cashflow"]
    wanted = CASHFLOW_SECTIONS if level == "full" else CASHFLOW_SECTIONS[:2]
    first = run_tool(script, db_path, as_of, tools_dir, wanted[0])
    if not first["available"] and first.get("exit_code") == 2:      # usage error: no such subcommand
        plain = run_tool(script, db_path, as_of, tools_dir)
        if plain["available"] or plain.get("exit_code") != 2:
            return plain
    if "exit_code" not in first:                                     # not installed, timed out or cannot start
        return first
    results = {wanted[0]: first}
    for sub in wanted[1:]:
        results[sub] = run_tool(script, db_path, as_of, tools_dir, sub)
    good = {sub: {k: v for k, v in r["data"].items() if k not in ("ok", "tool")}
            for sub, r in results.items() if r["available"]}
    failed = [f"{sub} ({r['note']})" for sub, r in results.items() if not r["available"]]
    if not good:
        return first
    note = f"From tools/{script} ({', '.join(good)})."
    if failed:
        note += " Missing sections: " + "; ".join(failed)
    if level != "full":
        note += " Recurring charges name counterparties and are shown at level 'full' only."
    return {"available": True, "data": good, "note": note, "exit_code": 0}


# ---------- privacy ----------

def hidden_names(conn: sqlite3.Connection) -> list[str]:
    """Every name that identifies an account, institution, manual asset or counterparty."""
    names: set[str] = set()
    for sql in ("SELECT name FROM accounts", "SELECT name FROM institutions", "SELECT name FROM manual_assets",
                "SELECT DISTINCT counterparty FROM transactions WHERE counterparty IS NOT NULL"):
        names.update(str(r[0]).strip() for r in conn.execute(sql) if r[0])
    return sorted((n for n in names if len(n) >= 3), key=len, reverse=True)


def full_refs(conn: sqlite3.Connection) -> list[str]:
    refs = [r[0] for r in conn.execute("SELECT ext_ref FROM accounts WHERE ext_ref IS NOT NULL")]
    refs += [r[0] for r in conn.execute(
        "SELECT DISTINCT counterparty_iban FROM transactions WHERE counterparty_iban IS NOT NULL")]
    return [r.replace(" ", "") for r in refs if r and len(r.replace(" ", "")) >= 6]


def name_pattern(names: list[str]) -> re.Pattern | None:
    """Matches any of the names as a whole word. Case is ignored (other tools may lower-case a
    counterparty), except for a name that is just a kind word such as "Savings"."""
    if not names:
        return None
    exact = [re.escape(n) for n in names if n.lower() in _VOCABULARY]
    loose = [re.escape(n) for n in names if n.lower() not in _VOCABULARY]
    parts = (["(?i:" + "|".join(loose) + ")"] if loose else []) + exact
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(parts) + r")(?![A-Za-z0-9_])")


def scrub(obj, pattern: re.Pattern | None, counter: list[int]):
    """Copy of another tool's JSON without account-level detail, for the 'totals' level.

    Drops entries whose key names account/transaction detail (unless the value is a plain number, such as
    a count), drops entries whose key is itself a known name, and replaces any text that mentions a known
    name, a masked reference or an account number. counter[0] counts what was removed.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = str(k)
            plain_number = isinstance(v, (int, float)) and not isinstance(v, bool)
            if _DETAIL_KEY.search(key.lower()) and not plain_number:
                counter[0] += 1
                continue
            if (pattern and pattern.search(key)) or _MASKED.search(key) or find_account_numbers(key):
                counter[0] += 1
                continue
            out[key] = scrub(v, pattern, counter)
        return out
    if isinstance(obj, list):
        return [scrub(v, pattern, counter) for v in obj]
    if isinstance(obj, str):
        if (pattern and pattern.search(obj)) or _MASKED.search(obj) or find_account_numbers(obj):
            counter[0] += 1
            return HIDDEN
    return obj


def spec_strings(spec: dict):
    """Every piece of text in a workbook spec, with the tab it sits on."""
    for sh in spec.get("sheets", []):
        name = sh.get("name", "")
        yield name, name
        for text in [sh.get("title")] + list(sh.get("notes") or []):
            if text:
                yield name, str(text)
        for s in sh.get("sources") or []:
            for v in s.values():
                yield name, str(v)
        for t in sh.get("tables") or []:
            if t.get("title"):
                yield name, str(t["title"])
            for c in t["columns"]:
                yield name, str(c.get("header", ""))
            for row in t["rows"]:
                for cell in row:
                    v = cell.get("v") if isinstance(cell, dict) else cell
                    if isinstance(v, str):
                        yield name, v


def mask_spec(spec: dict) -> dict:
    """Mask anything shaped like a full IBAN or account number in every text of the spec, in place.
    Covers an account that was named after its IBAN and text taken from other tools."""
    fix = lambda v: mask_account_numbers(v) if isinstance(v, str) else v
    for sh in spec.get("sheets", []):
        sh["title"] = fix(sh.get("title"))
        sh["notes"] = [fix(n) for n in sh.get("notes") or []]
        sh["sources"] = [{k: fix(v) for k, v in s.items()} for s in sh.get("sources") or []]
        for t in sh.get("tables") or []:
            t["title"] = fix(t.get("title"))
            for c in t["columns"]:
                c["header"] = fix(c.get("header"))
            t["rows"] = [[{**cell, "v": fix(cell.get("v"))} if isinstance(cell, dict) else fix(cell)
                          for cell in row] for row in t["rows"]]
    return spec


def leaks(spec: dict, level: str, refs: list[str]) -> list[str]:
    """Reasons this spec must not leave the machine (empty list = fine). Checked before any upload:
    a full account reference or anything shaped like an IBAN/account number at every level, and even
    a masked reference at the 'totals' level."""
    problems = []
    for tab, text in spec_strings(spec):
        compact = text.replace(" ", "")
        if any(r in compact for r in refs):
            problems.append(f"tab '{tab}': a full account reference")
        elif find_account_numbers(text):
            problems.append(f"tab '{tab}': text that looks like an IBAN or account number")
        elif level == "totals" and _MASKED.search(text):
            problems.append(f"tab '{tab}': a masked account reference at level 'totals'")
    return sorted(set(problems))


# ---------- another tool's JSON -> tables ----------

def label(key) -> str:
    s = str(key).replace("_", " ").strip()
    return s[:1].upper() + s[1:] if s else s


def typed(value) -> dict:
    """Guess how to show a JSON value: money for 2-decimal strings, numbers, dates, else text."""
    if value is None:
        return {"v": None, "type": "text"}
    if isinstance(value, bool):
        return {"v": "yes" if value else "no", "type": "text"}
    if isinstance(value, int):
        return {"v": value, "type": "integer"}
    if isinstance(value, float):
        return {"v": value, "type": "number"}
    if isinstance(value, str):
        if _NUMBER.match(value):
            return {"v": value, "type": "money" if re.search(r"\.\d\d$", value) else "number"}
        if _ISO.match(value):
            return {"v": value, "type": "date"}
        return {"v": value, "type": "text"}
    if isinstance(value, list) and all(not isinstance(x, (dict, list)) for x in value):
        return {"v": ", ".join(str(x) for x in value), "type": "text"}
    return {"v": json.dumps(value, ensure_ascii=False, default=str)[:300], "type": "text"}


def _is_scalar(v) -> bool:
    return not isinstance(v, (dict, list))


def _flatten(rec: dict, prefix: str = "") -> dict:
    """{"a": {"b": 1}} -> {"a: b": 1}, so nested figures (spending by category) become columns."""
    out = {}
    for k, v in rec.items():
        if isinstance(v, dict) and v:
            out.update(_flatten(v, f"{prefix}{k}: "))
        else:
            out[f"{prefix}{k}"] = v
    return out


def _record_table(title: str, key_header: str | None, records: list[tuple]) -> dict:
    """Table from (key, dict) records; columns are the union of the dict keys in first-seen order."""
    records = [(key, _flatten(rec)) for key, rec in records]
    keys: list[str] = []
    for _, rec in records:
        for k in rec:
            if k not in keys:
                keys.append(k)
    rows = []
    for key, rec in records[:MAX_ROWS]:
        row = [typed(rec.get(k)) for k in keys]
        rows.append(([{"v": str(key), "type": "text"}] if key_header else []) + row)
    columns = ([{"header": key_header}] if key_header else []) + [{"header": label(k)} for k in keys]
    offset = 1 if key_header else 0
    for i in range(len(keys)):   # a column whose cells all share one numeric type is right-aligned as such
        kinds = {r[i + offset]["type"] for r in rows if r[i + offset]["v"] is not None}
        if len(kinds) == 1:
            columns[i + offset]["type"] = kinds.pop()
    if len(records) > MAX_ROWS:
        title = f"{title} (first {MAX_ROWS} of {len(records)} rows)"
    return {"title": title, "columns": columns, "rows": rows}


def json_tables(data: dict, prefix: str = "", depth: int = 0) -> list[dict]:
    """Turn a tool's JSON result into stacked tables without knowing its shape in advance."""
    tables, scalars = [], []
    for k, v in data.items():
        if depth == 0 and k in ("ok", "tool"):
            continue
        title = f"{prefix}{label(k)}"
        if _is_scalar(v):
            scalars.append([label(k), typed(v)])
        elif isinstance(v, list):
            if not v:
                scalars.append([label(k), {"v": "none", "type": "text"}])
            elif all(isinstance(x, dict) for x in v):
                tables.append(_record_table(title, None, [(None, x) for x in v]))
            else:
                tables.append({"title": title, "columns": [{"header": label(k)}],
                               "rows": [[typed(x)] for x in v[:MAX_ROWS]]})
        elif isinstance(v, dict):
            if not v:
                scalars.append([label(k), {"v": "none", "type": "text"}])
            elif all(_is_scalar(x) for x in v.values()):
                tables.append({"title": title, "columns": [{"header": "Item"}, {"header": "Value"}],
                               "rows": [[str(kk), typed(x)] for kk, x in list(v.items())[:MAX_ROWS]]})
            elif all(isinstance(x, dict) and all(_is_scalar(y) for y in x.values()) for x in v.values()):
                tables.append(_record_table(title, "Item", list(v.items())))
            elif depth < 3:
                tables += json_tables(v, prefix=f"{title} / ", depth=depth + 1)
            else:
                scalars.append([label(k), typed(v)])
    if scalars:
        tables.insert(0, {"title": (prefix.rstrip(" /") or "Summary"),
                          "columns": [{"header": "Item"}, {"header": "Value"}], "rows": scalars})
    return tables


# ---------- tabs ----------

def _money(header: str, base: str, **kw) -> dict:
    return {"header": header, "type": "money", "currency": base, **kw}


def _oldest(dates) -> str | None:
    dates = [d for d in dates if d]
    return min(dates) if dates else None


def previous_snapshot(conn: sqlite3.Connection, as_of: str):
    return conn.execute("SELECT * FROM snapshots WHERE as_of < ? ORDER BY as_of DESC LIMIT 1", (as_of,)).fetchone()


def change_vs_previous(summary: dict, prev) -> dict:
    """Net worth now minus the latest earlier snapshot. No figure when there is no snapshot or the
    snapshot is in another currency."""
    out = {"previous_as_of": None, "previous_net_worth": None, "change": None, "change_pct": None, "note": None}
    if prev is None:
        out["note"] = "No earlier snapshot in the ledger, so there is no change figure yet."
        return out
    out["previous_as_of"] = prev["as_of"]
    if prev["base_currency"] != summary["base_currency"]:
        out["note"] = f"The previous snapshot is in {prev['base_currency']}; change not calculated."
        return out
    before = valuation.D(prev["net_worth"])
    out["previous_net_worth"] = valuation.q2(before)
    out["change"] = valuation.q2(summary["net_worth"] - before)
    if before != ZERO:
        out["change_pct"] = (out["change"] / abs(before)).quantize(Decimal("0.0001"))
    return out


def overview_tab(summary: dict, change: dict, warnings: list[dict], level: str) -> dict:
    base = summary["base_currency"]
    m = lambda v: {"v": v, "type": "money"}
    rows = [
        ["Net worth", m(summary["net_worth"]), "Assets minus liabilities"],
        ["Assets", m(summary["assets"]), None],
        ["Liabilities", m(summary["liabilities"]), None],
        ["Change vs previous snapshot", m(change["change"]), change["note"]],
        ["Change vs previous snapshot (%)", {"v": change["change_pct"], "type": "percent"}, None],
        ["Previous snapshot date", {"v": change["previous_as_of"], "type": "date"}, None],
        ["Net worth at previous snapshot", m(change["previous_net_worth"]), None],
        ["As of", {"v": summary["as_of"], "type": "date"}, "Valuation date of every figure on this tab"],
        ["Base currency", {"v": base, "type": "text"}, None],
        ["Valuation complete", {"v": "yes" if summary["complete"] else "no", "type": "text"},
         None if summary["complete"] else "Some holdings could not be valued and are left out of the totals"],
        ["Data warnings", {"v": len(warnings), "type": "integer"}, "Listed below" if warnings else None],
    ]
    figures = {"title": "Key figures",
               "columns": [{"header": "Item", "width": 34}, _money("Value", base, width=20),
                           {"header": "Note", "width": 60}],
               "rows": rows}
    if level == "full":
        wt = {"title": "Data warnings",
              "columns": [{"header": "Kind"}, {"header": "Item"}, {"header": "Account"}, {"header": "Detail"}],
              "rows": [[w["kind"], w.get("item"), w.get("account"), w["detail"]] for w in warnings]}
    else:
        wt = {"title": "Data warnings", "columns": [{"header": "Kind"}, {"header": "Detail"}],
              "rows": [[w["kind"], w["detail"]] for w in warnings]}
    if not warnings:
        wt["rows"] = [["none", None, None, "No data warnings."] if level == "full" else ["none", "No data warnings."]]
    return {"name": "Overview", "title": f"Net worth overview on {summary['as_of']}",
            "notes": [f"All values in {base}. Level: {level}."], "tables": [figures, wt],
            "sources": [{"item": "Net worth, assets, liabilities", "as_of": summary["as_of"],
                         "origin": "valuation.holdings + valuation.summarize (ledger)"},
                        {"item": "Change vs previous snapshot", "as_of": change["previous_as_of"] or "",
                         "origin": "snapshots table (latest snapshot before the as-of date)"}]}


def data_warnings(summary: dict, lines: list[dict], tools: dict, level: str) -> list[dict]:
    out = []
    if level == "full":
        for u in summary["unvalued"]:
            out.append({"kind": "not valued", "item": u["label"], "account": u["account"],
                        "detail": "Left out of the totals; missing: " + ", ".join(u["missing"])})
        for s in summary["stale"]:
            out.append({"kind": "stale", "item": s["label"], "account": s["account"],
                        "detail": f"Data from {s['data_date']}"
                                  + (f", price from {s['price_date']}" if s.get("price_date") else "")})
    else:
        if summary["unvalued"]:
            what = sorted({m for u in summary["unvalued"] for m in u["missing"]})
            out.append({"kind": "not valued", "detail": f"{len(summary['unvalued'])} holding(s) left out of "
                        f"the totals; missing: {', '.join(what)}"})
        if summary["stale"]:
            oldest = _oldest(s["data_date"] for s in summary["stale"])
            out.append({"kind": "stale", "detail": f"{len(summary['stale'])} holding(s) with stale data; "
                        f"oldest data from {oldest}"})
    for key, res in tools.items():
        if not res["available"]:
            out.append({"kind": "tool", "item": EXTERNAL[key], "account": None, "detail": res["note"]})
    # Issues reported by data_quality.py, when it ran and has a list of them (already scrubbed at 'totals').
    quality = tools.get("data_quality", {})
    issues = (quality.get("data") or {}).get("issues") if quality.get("available") else None
    for issue in issues if isinstance(issues, list) else []:
        if isinstance(issue, dict):
            severity = issue.get("severity")
            out.append({"kind": f"data quality ({severity})" if severity else "data quality",
                        "item": str(issue.get("subject") or issue.get("code") or ""), "account": None,
                        "detail": str(issue.get("detail") or issue.get("message") or issue.get("code") or "")})
    return out


def accounts_tab(lines: list[dict], summary: dict, level: str) -> dict:
    base, as_of = summary["base_currency"], summary["as_of"]
    groups: dict[tuple, dict] = {}
    for ln in lines:
        key = ("manual", ln["manual_asset_id"]) if ln["type"] == "manual" else ("account", ln["account_id"])
        g = groups.setdefault(key, {
            "institution": ln["institution"], "account": ln["account"],
            "kind": ln["asset_class"] if ln["type"] == "manual" else ln["account_kind"],
            "ref": ln["account_ref"], "side": "liability" if ln["is_liability"] else "asset",
            "value": ZERO, "dates": [], "stale": False, "missing": []})
        if ln["value_base"] is not None:
            g["value"] += ln["value_base"]
        g["dates"].append(ln["data_date"])
        g["stale"] = g["stale"] or bool(ln["stale"])
        if ln["value_base"] is None:
            g["missing"].append(f"{ln['label']}: {', '.join(ln['missing'])}")
    ordered = sorted(groups.values(), key=lambda g: (-abs(g["value"]), g["institution"], g["account"]))
    src = [{"item": "Account values", "as_of": as_of, "origin": "valuation.holdings (ledger)"}]
    if level == "full":
        table = {"columns": [{"header": "Institution"}, {"header": "Account"}, {"header": "Kind"},
                             {"header": "Reference (masked)"}, {"header": "Side"}, _money("Value", base),
                             {"header": "Data date", "type": "date"}, {"header": "Stale"},
                             {"header": "Not valued", "width": 40}],
                 "rows": [[g["institution"], g["account"], g["kind"], g["ref"], g["side"],
                           valuation.q2(g["value"]), _oldest(g["dates"]), "yes" if g["stale"] else "no",
                           "; ".join(g["missing"]) or None] for g in ordered],
                 "totals": {"label": "Net worth"}}
        notes = [f"Values in {base} on {as_of}; liabilities are negative. References show the last 4 characters only.",
                 "Data date is the oldest balance, position snapshot or valuation behind the account's value."]
    else:
        kinds: dict[tuple, dict] = {}
        for g in ordered:
            k = kinds.setdefault((g["kind"], g["side"]), {"n": 0, "value": ZERO, "dates": [], "stale": 0, "missing": 0})
            k["n"] += 1
            k["value"] += g["value"]
            k["dates"] += g["dates"]
            k["stale"] += 1 if g["stale"] else 0
            k["missing"] += len(g["missing"])
        table = {"columns": [{"header": "Account kind"}, {"header": "Side"},
                             {"header": "Accounts", "type": "integer"}, _money("Value", base),
                             {"header": "Oldest data date", "type": "date"},
                             {"header": "Stale accounts", "type": "integer"},
                             {"header": "Holdings not valued", "type": "integer"}],
                 "rows": [[kind, side, k["n"], valuation.q2(k["value"]), _oldest(k["dates"]), k["stale"], k["missing"]]
                          for (kind, side), k in sorted(kinds.items(), key=lambda kv: -abs(kv[1]["value"]))],
                 "totals": {"label": "Net worth"}}
        notes = [f"Values in {base} on {as_of}; liabilities are negative.",
                 "Level 'totals': grouped by kind of account, without names or references."]
    return {"name": "Accounts", "title": f"Accounts on {as_of}", "notes": notes, "tables": [table], "sources": src}


def holdings_tab(lines: list[dict], summary: dict, level: str, gains: dict | None = None) -> dict:
    base, as_of = summary["base_currency"], summary["as_of"]
    key = lambda ln: (ln["value_base"] is None, -abs(ln["value_base"] or ZERO), ln["label"])
    src = [{"item": "Holdings, prices and FX", "as_of": as_of,
            "origin": "valuation.holdings (balances, positions, prices, fx_rates, valuations)"}]

    def cost_of(ln):
        """Cost in the base currency: at purchase-date rates where the ledger knows them, else today's rate."""
        part = (gains or {}).get((ln.get("account_id"), ln.get("instrument_id")))
        if part and part["cost_at_purchase"] is not None:
            return part["cost_at_purchase"]
        return ln.get("cost_basis_base")

    def gain(ln):
        if cost_of(ln) is None or ln["value_base"] is None:
            return None
        return valuation.q2(ln["value_base"] - cost_of(ln))

    if level == "full":
        rows = [[ln["institution"], ln["account"], ln["label"], ln.get("instrument"), ln["type"], ln["asset_class"],
                 ln["currency"], ln["quantity"], ln["price"], ln["price_date"], ln["value_local"], ln["value_base"],
                 cost_of(ln), gain(ln), ln["data_date"], "yes" if ln["stale"] else "no",
                 ", ".join(ln["missing"]) or None, ln["source_id"]] for ln in sorted(lines, key=key)]
        table = {"columns": [{"header": "Institution"}, {"header": "Account"}, {"header": "Holding"},
                             {"header": "Name"}, {"header": "Type"}, {"header": "Asset class"},
                             {"header": "Currency"}, {"header": "Quantity", "type": "number"},
                             {"header": "Price", "type": "number"}, {"header": "Price date", "type": "date"},
                             {"header": "Value (own currency)", "type": "number"}, _money("Value", base),
                             {"header": f"Cost basis ({base})", "type": "number"},
                             {"header": f"Unrealised gain ({base})", "type": "number"},
                             {"header": "Data date", "type": "date"}, {"header": "Stale"},
                             {"header": "Missing"}, {"header": "Source id", "type": "integer"}],
                 "rows": rows, "totals": {"label": "Net worth"}}
        notes = [f"Every cash balance, position and manual asset valued on {as_of}; liabilities are negative.",
                 "A holding with something missing has no value and is left out of the total.",
                 "Cost basis of a holding in an account kept in another currency is converted at the rates "
                 "of the purchase dates where the ledger knows them, otherwise at today's rate (the gain then "
                 "leaves out the currency effect). tools/performance.py says which applies per holding."]
    else:
        merged: dict[tuple, dict] = {}
        for ln in lines:
            if ln["type"] == "position":      # totals level: no instrument names, one row per class and currency
                k = ("position", ln["asset_class"], ln["currency"])
                name, shown = None, f"{ln['asset_class']} positions ({ln['currency']})"
            else:
                k = (ln["type"], ln["asset_class"], ln["currency"])
                name, shown = None, f"{ln['asset_class']} ({ln['currency']})"
            g = merged.setdefault(k, {"label": shown, "name": name, "class": ln["asset_class"],
                                      "currency": ln["currency"], "qty": None, "price": None,
                                      "price_date": ln["price_date"], "value": ZERO, "cost": ZERO,
                                      "cost_known": ln["type"] == "position", "valued": True,
                                      "dates": [], "stale": False})
            if ln["type"] == "position":
                if cost_of(ln) is None:
                    g["cost_known"] = False
                else:
                    g["cost"] += cost_of(ln)
            if ln["value_base"] is None:
                g["valued"] = False
            else:
                g["value"] += ln["value_base"]
            g["dates"].append(ln["data_date"])
            g["stale"] = g["stale"] or bool(ln["stale"])
        rows = []
        for g in sorted(merged.values(), key=lambda g: (-abs(g["value"]), g["label"])):
            cost = valuation.q2(g["cost"]) if g["cost_known"] else None
            value = valuation.q2(g["value"])
            rows.append([g["label"], g["name"], g["class"], g["currency"], g["qty"], g["price"], g["price_date"],
                         value, cost, valuation.q2(value - cost) if cost is not None and g["valued"] else None,
                         _oldest(g["dates"]), "yes" if g["stale"] else "no", "yes" if g["valued"] else "no"])
        table = {"columns": [{"header": "Holding"}, {"header": "Name"}, {"header": "Asset class"},
                             {"header": "Currency"}, {"header": "Quantity", "type": "number"},
                             {"header": "Price", "type": "number"}, {"header": "Price date", "type": "date"},
                             _money("Value", base), {"header": f"Cost basis ({base})", "type": "number"},
                             {"header": f"Unrealised gain ({base})", "type": "number"},
                             {"header": "Oldest data date", "type": "date"}, {"header": "Stale"},
                             {"header": "Fully valued"}],
                 "rows": rows, "totals": {"label": "Net worth"}}
        notes = [f"Valued on {as_of}; liabilities are negative.",
                 "Level 'totals': everything is added up per asset class and currency. No account, institution "
                 "or instrument names are shown."]
    return {"name": "Holdings", "title": f"Holdings on {as_of}", "notes": notes, "tables": [table], "sources": src}


def tool_tab(name: str, title: str, key: str, res: dict, as_of: str, extra_tables: list[dict],
             extra_notes: list[str], hidden: int) -> dict:
    notes = [res["note"]] + extra_notes
    tables = list(extra_tables)
    if res["available"]:
        tables += json_tables(res["data"])
        if hidden:
            notes.append(f"Level 'totals': {hidden} account-level item(s) from {EXTERNAL[key]} were left out.")
    origin = f"tools/{EXTERNAL[key]}" if res["available"] else f"tools/{EXTERNAL[key]} (not available)"
    return {"name": name, "title": title, "notes": notes, "tables": tables,
            "sources": [{"item": title, "as_of": as_of, "origin": origin}]}


def history_tab(conn: sqlite3.Connection, summary: dict) -> dict:
    as_of, base = summary["as_of"], summary["base_currency"]
    snaps = conn.execute("SELECT * FROM snapshots WHERE as_of <= ? ORDER BY as_of", (as_of,)).fetchall()
    points = [(s["as_of"], valuation.D(s["assets"]), valuation.D(s["liabilities"]), valuation.D(s["net_worth"]),
               s["base_currency"], "snapshot") for s in snaps]
    if not any(p[0] == as_of for p in points):
        points.append((as_of, summary["assets"], summary["liabilities"], summary["net_worth"], base,
                       "valued now (no snapshot stored for this date)"))
    rows, prev = [], None
    for d, a, l, nw, ccy, origin in points:
        same = prev is not None and prev[1] == ccy
        rows.append([d, valuation.q2(a), valuation.q2(l), valuation.q2(nw),
                     valuation.q2(nw - prev[0]) if same else None, ccy, origin])
        prev = (nw, ccy)
    notes = [f"One row per stored snapshot up to {as_of}."]
    if not snaps:
        notes.append("No snapshots are stored yet: history starts once snapshots are taken.")
    table = {"columns": [{"header": "As of", "type": "date"}, {"header": "Assets", "type": "money"},
                         {"header": "Liabilities", "type": "money"}, {"header": "Net worth", "type": "money"},
                         {"header": "Change vs previous row", "type": "number"}, {"header": "Currency"},
                         {"header": "Origin", "width": 40}], "rows": rows}
    return {"name": "Net worth history", "title": "Net worth history", "notes": notes, "tables": [table],
            "sources": [{"item": "History", "as_of": as_of, "origin": "snapshots table"}]}


def breakdown_tables(summary: dict) -> list[dict]:
    base = summary["base_currency"]
    return [{"title": "By asset class (from the valuation library)",
             "columns": [{"header": "Asset class"}, _money("Value", base)],
             "rows": [[k, v] for k, v in summary["by_asset_class"].items()], "totals": {"label": "Net worth"}},
            {"title": "By currency (from the valuation library)",
             "columns": [{"header": "Currency"}, _money("Value", base)],
             "rows": [[k, v] for k, v in summary["by_currency"].items()], "totals": {"label": "Net worth"}}]


def build(conn: sqlite3.Connection, db_path: str, as_of: str, level: str,
          tools_dir: Path = TOOLS_DIR) -> tuple[dict, dict]:
    """The whole dashboard as (workbook spec, info for the tool's JSON output)."""
    if level not in ("totals", "full"):
        raise ValueError("level must be 'totals' or 'full'")
    base = base_currency(conn)
    lines = valuation.holdings(conn, as_of)
    summary = valuation.summarize(lines, base, as_of)
    change = change_vs_previous(summary, previous_snapshot(conn, as_of))

    tools, hidden = {}, {}
    pattern = name_pattern(hidden_names(conn)) if level == "totals" else None
    for key, script in EXTERNAL.items():
        res = (run_cashflow(db_path, as_of, level, tools_dir) if key == "cashflow"
               else run_tool(script, db_path, as_of, tools_dir))
        counter = [0]
        if res["available"] and level == "totals":
            data = scrub(res["data"], pattern, counter)
            if key == "allocation" and isinstance(data, dict):   # per-holding lists are not totals
                data = {k: v for k, v in data.items() if k not in ("top_holdings", "funds")}
                if isinstance(data.get("by"), dict):
                    data["by"] = {k: v for k, v in data["by"].items() if k != "account"}
            res = {**res, "data": data}
        tools[key], hidden[key] = res, counter[0]

    warnings = data_warnings(summary, lines, tools, level)
    quality_notes = [f"{len(summary['unvalued'])} holding(s) not valued and {len(summary['stale'])} stale on "
                     f"{as_of} according to the valuation library; they are listed on the Overview tab."]
    sheets = [
        overview_tab(summary, change, warnings, level),
        accounts_tab(lines, summary, level),
        holdings_tab(lines, summary, level, portfolio_common.gain_parts(conn, lines)),
        tool_tab("Allocation", f"Allocation on {as_of}", "allocation", tools["allocation"], as_of,
                 breakdown_tables(summary), [f"Values in {base}; liabilities are negative."], hidden["allocation"]),
        history_tab(conn, summary),
        tool_tab("Cash flow", f"Cash flow up to {as_of}", "cashflow", tools["cashflow"], as_of, [], [],
                 hidden["cashflow"]),
        tool_tab("Data quality", f"Data quality on {as_of}", "data_quality", tools["data_quality"], as_of,
                 [], quality_notes, hidden["data_quality"]),
    ]
    spec = mask_spec({"title": f"Plutus dashboard {as_of}", "sheets": sheets})
    info = {
        "as_of": as_of, "level": level, "base_currency": base,
        "net_worth": summary["net_worth"], "assets": summary["assets"], "liabilities": summary["liabilities"],
        "complete": summary["complete"], "previous_snapshot": change["previous_as_of"],
        "change_vs_previous": change["change"], "change_pct": change["change_pct"],
        "data_warnings": len(warnings),
        "tools": {EXTERNAL[k]: {"available": v["available"], "note": v["note"], "items_hidden": hidden[k]}
                  for k, v in tools.items()},
    }
    return spec, info
