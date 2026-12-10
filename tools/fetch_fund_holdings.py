#!/usr/bin/env python3
"""Download what is inside the ETFs you hold (look-through data) from the fund issuer and load it.

Usage:
  python tools/fetch_fund_holdings.py [--fund VUAA] [--as-of YYYY-MM-DD] [--dry-run] [--db PATH]

Issuers (public data, no account, no key, GET or read-only queries):
  State Street (SPDR)  the daily holdings file (XLSX) from ssga.com. The fund is found by its ISIN in State
                       Street's public list of European ETFs, which is downloaded whole: that request carries
                       nothing about you. Then the holdings file of each State Street fund you hold.
  Vanguard             the monthly holdings from the data behind vanguard.co.uk. The fund is looked up by its
                       ISIN, so Vanguard is sent the ISIN of each held fund that State Street does not list.
A fund of another issuer is listed under not_supported: download its file by hand and load it with
tools/import_fund_holdings.py.

Checked before anything is stored: the answer is for the same ISIN as the ledger; all holdings carry one date,
which becomes the as-of date; the weights add up to 100% within 1 percentage point. There is no override
here: a gap goes through tools/import_fund_holdings.py --allow-gap in an interactive session. The issuer's
answer is saved in the imports folder next to the ledger (data/imports/) as
<issuer>_<symbol>_holdings_<date>.xlsx|json and the import log points at it; --dry-run saves and stores
nothing. Loading is the code of import_fund_holdings.py, so a second run changes nothing. Only ETFs and funds
held on --as-of (default today) are fetched, unless --fund names one. A fund that fails is reported and the
others still load. Never run by the daily job: issuers publish monthly or daily and a month-old set is fine.
Output: JSON per fund (loaded, replaced, unchanged or checked), errors, not_supported, and what was sent where.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import import_fund_holdings as ifh  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import reference_util as ru  # noqa: E402

TOOL = "fetch_fund_holdings.py"
USER_AGENT = "Mozilla/5.0 (Plutus; personal use)"
SSGA_LIST = "https://www.ssga.com/bin/v1/ssmp/fund/fundfinder"
SSGA_LIST_PARAMS = {"country": "ie", "language": "en_gb", "role": "intermediary", "product": "etfs",
                    "ui": "fund-finder"}
SSGA_FILE = "https://www.ssga.com/library-content/products/fund-data/etfs/emea/holdings-daily-emea-en-{slug}.xlsx"
SSGA_SLUG = re.compile(r"^[a-z0-9]+-[a-z]{2}$")   # ticker-exchange, e.g. spyw-gy
VANGUARD = "https://www.vanguard.co.uk/gpx/graphql"
VANGUARD_HEADERS = {"apollographql-client-name": "gpx", "x-consumer-id": "uk0"}   # what the site itself sends
VANGUARD_FUND = ("query Fund($isins: [String!]) { funds(isins: $isins) { profile { portId fundFullName "
                 "identifiers { altIdCode altIdValue } } } }")
VANGUARD_HOLDINGS = ("query Holdings($portIds: [String!], $lastItemKey: String) { borHoldings(portIds: $portIds) "
                     "{ holdings(limit: 1500, lastItemKey: $lastItemKey) { totalHoldings lastItemKey items { "
                     "securityLongDescription issuerName isin securityType gicsSectorDescription "
                     "bloombergIsoCountry marketValuePercentage effectiveDate } } } }")
VANGUARD_MAX_PAGES = 20
# Vanguard security type prefix -> asset class word import_fund_holdings understands; others are kept as given
VANGUARD_CLASS = {"EQ": "equity", "FI": "bond", "MM": "cash", "CRNY": "cash", "CASH": "cash",
                  "DE": "derivative", "CT": "derivative", "FX": "derivative"}


class FetchError(Exception):
    """The issuer could not be reached or its answer cannot be trusted for this fund."""


def http(method: str, url: str, *, params: dict | None = None, body: dict | None = None,
         headers: dict | None = None) -> tuple[int, bytes]:
    """(status, body). Status 0 with the error name as body when the site cannot be reached."""
    import requests
    try:
        r = requests.request(method, url, params=params, json=body, timeout=60,
                             headers={"User-Agent": USER_AGENT, **(headers or {})})
    except requests.RequestException as e:
        return 0, type(e).__name__.encode()
    return r.status_code, r.content


def _get(transport, who: str, method: str, url: str, **kw) -> bytes:
    status, body = transport(method, url, **kw)
    if status != 200:
        raise FetchError(f"{who}: HTTP {status}" if status else f"{who}: network error ({body.decode(errors='replace')})")
    return body


# ---------- State Street ----------

def ssga_list(transport) -> dict[str, str]:
    """ISIN -> holdings file slug (e.g. 'spyw-gy') for every ETF in State Street's public European list."""
    body = _get(transport, "State Street fund list", "GET", SSGA_LIST, params=SSGA_LIST_PARAMS)
    try:
        funds = json.loads(body)["data"]["funds"]["etfs"]["datas"]
    except (ValueError, KeyError, TypeError):
        raise FetchError("State Street fund list: unexpected answer") from None
    out: dict[str, str] = {}
    for f in funds if isinstance(funds, list) else []:
        slug = str(f.get("fundFilter") or "").strip().lower()
        if not SSGA_SLUG.match(slug):
            continue
        for word in str(f.get("keywords") or "").split(","):
            word = word.strip().upper()
            if ru.ISIN_RE.match(word):
                out.setdefault(word, slug)
    return out


def preamble(rows: list[list], label: str):
    """The value next to a 'Label:' cell above the table, or None."""
    for row in rows[:15]:
        if row and str(row[0] or "").strip().rstrip(":").lower() == label and len(row) > 1:
            return row[1]
    return None


def ssga_read(path: Path, isin: str) -> tuple[list[list], int, dict[str, int], str]:
    """(rows, header index, columns, holdings date) of a State Street holdings file, after checking its ISIN."""
    try:
        rows = ru.read_table(path)
    except Exception as e:  # noqa: BLE001 - a broken download is reported for this fund, not raised
        raise FetchError(f"State Street file is not readable: {type(e).__name__}") from None
    stated = str(preamble(rows, "isin") or "").strip().upper()
    if stated != isin:
        raise FetchError(f"State Street's file is for ISIN {stated or 'unknown'}, not {isin}")
    raw = preamble(rows, "holdings as of")
    if isinstance(raw, datetime):
        as_of = raw.date().isoformat()
    elif isinstance(raw, date):
        as_of = raw.isoformat()
    else:
        try:
            as_of = datetime.strptime(str(raw or "").strip(), "%d-%b-%Y").date().isoformat()
        except ValueError:
            raise FetchError(f"State Street's file states no readable holdings date ({raw!r})") from None
    head, cols, _ = ru.match_header(rows, ifh.COLUMNS, ifh.REQUIRED)
    if head is None:
        raise FetchError("State Street's file layout changed: no header row with a name and a weight column")
    return rows, head, cols, as_of


# ---------- Vanguard ----------

def vanguard_ask(transport, query: str, variables: dict) -> dict:
    body = _get(transport, "Vanguard", "POST", VANGUARD, body={"query": query, "variables": variables},
                headers=VANGUARD_HEADERS)
    try:
        answer = json.loads(body, parse_float=Decimal)
    except ValueError:
        raise FetchError("Vanguard: the answer is not JSON") from None
    if not isinstance(answer, dict) or answer.get("errors") or not isinstance(answer.get("data"), dict):
        message = str(((answer.get("errors") or [{}])[0] if isinstance(answer, dict) else {}).get("message", ""))
        raise FetchError(f"Vanguard: query refused {message[:160]}".rstrip())
    return answer["data"]


def vanguard_fund(transport, isin: str) -> dict | None:
    """Vanguard's profile of the share class with exactly this ISIN, or None when Vanguard has none."""
    for f in vanguard_ask(transport, VANGUARD_FUND, {"isins": [isin]}).get("funds") or []:
        p = (f or {}).get("profile") or {}
        ids = {i.get("altIdCode"): str(i.get("altIdValue") or "").upper() for i in p.get("identifiers") or []}
        if ids.get("ISIN") == isin and p.get("portId"):
            return p
    return None


def vanguard_holdings(transport, port_id: str) -> list[dict]:
    items: list[dict] = []
    key, total = None, None
    for _ in range(VANGUARD_MAX_PAGES):
        data = vanguard_ask(transport, VANGUARD_HOLDINGS, {"portIds": [port_id], "lastItemKey": key})
        try:
            block = data["borHoldings"][0]["holdings"]
        except (KeyError, IndexError, TypeError):
            raise FetchError("Vanguard: no holdings in the answer") from None
        items += block.get("items") or []
        total, key = block.get("totalHoldings"), block.get("lastItemKey")
        if not key:
            break
    else:
        raise FetchError(f"Vanguard: more than {VANGUARD_MAX_PAGES} pages of holdings")
    if total is not None and len(items) != int(total):
        raise FetchError(f"Vanguard: {len(items)} of {total} holdings received")
    return items


def vanguard_table(items: list[dict]) -> tuple[list[list], int, dict[str, int], str]:
    """The holdings as a table in import_fund_holdings' layout, and their one date."""
    dates = sorted({str(i.get("effectiveDate") or "") for i in items})
    if len(dates) != 1 or not re.match(r"^\d{4}-\d{2}-\d{2}$", dates[0]):
        raise FetchError(f"Vanguard's holdings do not carry one date ({', '.join(dates[:3]) or 'none'})")
    rows: list[list] = [["name", "isin", "weight", "country", "sector", "asset class"]]
    for i in items:
        kind = str(i.get("securityType") or "")
        weight = i.get("marketValuePercentage")
        rows.append([i.get("securityLongDescription") or i.get("issuerName") or "", i.get("isin") or "",
                     "" if weight is None else weight, i.get("bloombergIsoCountry") or "",
                     i.get("gicsSectorDescription") or "", VANGUARD_CLASS.get(kind.split(".")[0].upper(), kind)])
    head, cols, _ = ru.match_header(rows, ifh.COLUMNS, ifh.REQUIRED)
    return rows, head, cols, dates[0]


# ---------- saving and loading ----------

def keep_file(folder: Path, stem: str, suffix: str, content: bytes) -> Path:
    """Save the issuer's answer; an existing file with other content is never overwritten."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    n = 1
    while True:
        path = folder / (f"{stem}{suffix}" if n == 1 else f"{stem}_{n}{suffix}")
        if not path.exists():
            path.write_bytes(content)
            return path
        if path.read_bytes() == content:
            return path
        n += 1


def fetch_one(conn, fund, *, transport, ssga: dict[str, str], imports: Path, dry_run: bool, sent: list[str]) -> dict:
    """Fetch, check and load one fund. Raises FetchError or HoldingsError; {'not_supported': True} when
    neither issuer has the ISIN."""
    isin = fund["isin"].upper()
    label = fund["symbol"] or isin
    kept = None
    with tempfile.TemporaryDirectory() as tmp:
        if isin in ssga:
            issuer, slug = "statestreet", ssga[isin]
            url = SSGA_FILE.format(slug=slug)
            sent.append(f"ssga.com: the holdings file {slug}")
            content = _get(transport, "State Street holdings file", "GET", url)
            if not content.startswith(b"PK"):
                raise FetchError("State Street did not return an XLSX file")
            suffix = ".xlsx"
            scratch = Path(tmp) / f"download{suffix}"
            scratch.write_bytes(content)
            rows, head, cols, as_of = ssga_read(scratch, isin)
            source = {"issuer": "State Street", "url": url}
        else:
            sent.append(f"vanguard.co.uk: ISIN {isin}")
            profile = vanguard_fund(transport, isin)
            if profile is None:
                return {"not_supported": True}
            port_id = str(profile["portId"])
            sent.append(f"vanguard.co.uk: the holdings of fund {port_id}")
            items = vanguard_holdings(transport, port_id)
            rows, head, cols, as_of = vanguard_table(items)
            issuer, suffix = "vanguard", ".json"
            content = json.dumps({"source": VANGUARD, "isin": isin, "port_id": port_id,
                                  "fund": profile.get("fundFullName"), "holdings": items},
                                 indent=1, default=str, ensure_ascii=False).encode()
            scratch = Path(tmp) / f"download{suffix}"
            scratch.write_bytes(content)
            source = {"issuer": "Vanguard", "url": VANGUARD, "fund_name": profile.get("fundFullName"),
                      "port_id": port_id}
        note = f"downloaded by {TOOL} from {source['url']}"
        # check first, so a refused set leaves no file behind
        out = ifh.store_holdings(conn, fund, rows, head, cols, path=scratch, as_of=as_of, dry_run=True, tool=TOOL)
        if not dry_run and out["status"] != "unchanged":
            stem = f"{issuer}_{re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')}_holdings_{as_of}"
            kept = keep_file(imports, stem, suffix, content)
            out = ifh.store_holdings(conn, fund, rows, head, cols, path=kept, as_of=as_of, tool=TOOL, note=note)
    return {"fund": label, "isin": isin, **source, "holdings_date": as_of, "status": out["status"],
            "constituents": out["constituents"], "weight_sum_pct": out["weight_sum_pct"],
            "gap_pct_points": out["gap_pct_points"], "without_isin": out["without_isin"],
            "unmapped_countries": out["unmapped_countries"], "skipped_count": out["skipped_count"],
            "top_holdings": out["top_holdings"][:5], "file": kept.name if kept else None,
            "source_id": out["source_id"], "warnings": out["warnings"]}


def fetch_all(conn, funds, *, imports: Path, dry_run: bool = False, transport=http) -> dict:
    loaded, errors, not_supported, sent = [], [], [], []
    ssga, ssga_error = None, None
    for fund in funds:
        label = fund["symbol"] or fund["isin"] or str(fund["id"])
        isin = (fund["isin"] or "").strip().upper()
        if not ru.ISIN_RE.match(isin):
            not_supported.append({"fund": label, "reason": "no ISIN in the ledger; add it with "
                                                           "tools/instrument.py update --set-isin"})
            continue
        if ssga is None:
            sent.append("ssga.com: the public list of State Street's European ETFs")
            try:
                ssga = ssga_list(transport)
            except FetchError as e:
                ssga, ssga_error = {}, str(e)
        try:
            result = fetch_one(conn, fund, transport=transport, ssga=ssga, imports=imports, dry_run=dry_run, sent=sent)
        except FetchError as e:
            errors.append({"fund": label, "isin": isin, "error": str(e)})
            continue
        except ifh.HoldingsError as e:
            errors.append({"fund": label, "isin": isin, "error": str(e), **e.extra})
            continue
        if result.get("not_supported"):
            reason = "not listed by State Street or Vanguard: download the issuer's holdings file and run " \
                     "tools/import_fund_holdings.py"
            if ssga_error:
                reason += f" (State Street could not be checked: {ssga_error})"
            not_supported.append({"fund": label, "isin": isin, "reason": reason})
            continue
        loaded.append(result)
    return {"funds": loaded, "errors": errors, "not_supported": not_supported, "sent": sent}


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--fund", help="only this ETF/fund: symbol, ISIN or instrument id (held or not)")
    p.add_argument("--as-of", default=db.today(), help="date that decides what is held (default: today)")
    p.add_argument("--dry-run", action="store_true", help="download and check; save and store nothing")
    args = p.parse_args()
    conn = db.connect(args.db)
    as_of = ru.parse_date(args.as_of, "--as-of")
    if args.fund:
        fund = ru.resolve_instrument(conn, args.fund)
        if fund["asset_class"] not in ("etf", "fund"):
            db.fail(f"{fund['symbol'] or fund['isin']} is a {fund['asset_class']}, not an etf or fund")
        funds = [fund]
    else:
        held = ru.held_instrument_ids(conn, as_of)
        funds = [r for r in conn.execute("SELECT * FROM instruments WHERE asset_class IN ('etf', 'fund') ORDER BY id")
                 if r["id"] in held]
    out = fetch_all(conn, funds, imports=db.db_path(args.db).parent / "imports", dry_run=args.dry_run)
    db.emit({"as_of": as_of, "scope": f"only {args.fund}" if args.fund else f"ETFs and funds held on {as_of}",
             "dry_run": args.dry_run, **out,
             "notes": ["Holdings are the issuer's own data on holdings_date; weights are shares of the fund.",
                       "Sent: only what is listed under 'sent'. No amounts, accounts or other holdings."]})


if __name__ == "__main__":
    main()
