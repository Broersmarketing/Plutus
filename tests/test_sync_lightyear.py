"""tools/sync_lightyear.py and tools/lib/lightyear_mcp.py against synthetic answers in Lightyear's MCP layout.
No network, no sign-in: the MCP server is a stand-in object."""
import json
import sqlite3
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
sys.path.insert(0, str(ROOT))
from tools import sync_lightyear as sl  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import lightyear_mcp as ly  # noqa: E402

ACME, WLD, COIN = "1e000000-0000-0000-0000-00000000000a", "1e000000-0000-0000-0000-00000000000b", "1e000000-0000-0000-0000-00000000000c"
BALANCES = {
    "currency": "EUR", "fxRates": {"EUR": 1, "USD": 0.9},
    "cash": [{"currency": "EUR", "amount": 12.34}, {"currency": "USD", "amount": 5.5}], "savings": [],
    "portfolios": [
        {"type": "PRIMARY", "positions": [
            {"instrumentId": ACME, "symbol": "ACME", "name": "Acme Corp", "isin": "US0000DEMO01", "type": "COMMON_STOCK",
             "currency": "USD", "quantity": 2, "value": 220.0, "valueInAccountCurrency": 198.0, "costBasis": 150.0},
            {"instrumentId": WLD, "symbol": "WLD", "name": "World ETF", "isin": "IE00DEMO0001", "type": "ETF",
             "currency": "EUR", "quantity": 3, "value": 300.0, "valueInAccountCurrency": 300.0, "costBasis": 270.0}]},
        {"type": "INVESTMENT_PLAN", "positions": [   # the same share again, in a plan: added up
            {"instrumentId": ACME, "symbol": "ACME", "name": "Acme Corp", "isin": "US0000DEMO01", "type": "COMMON_STOCK",
             "currency": "USD", "quantity": 0.5, "value": 55.0, "valueInAccountCurrency": 49.5, "costBasis": 40.0},
            {"instrumentId": COIN, "symbol": "DEMOCOIN", "name": "Demo coin", "type": "CRYPTO", "currency": "EUR",
             "quantity": 0.01, "value": 10.0, "valueInAccountCurrency": 10.0, "costBasis": 12.0}]}]}
INSTRUMENTS = {ACME: {"symbol": "ACME", "name": "Acme Corp", "isin": "US0000DEMO01", "type": "COMMON_STOCK", "currency": "USD"}}


def item(kind, when, amount=None, ccy="EUR", state="COMPLETE", instrument=None, details=None):
    out = {"type": kind, "state": state, "time": when, "bookedTime": when}
    if amount is not None:
        out["amount"] = {"amount": amount, "currency": ccy}
    if instrument:
        out["instrumentId"] = instrument
    if details:
        out["details"] = details
    return out


ACTIVITY = [{"instruments": INSTRUMENTS, "hasMore": False, "items": [
    item("DIVIDEND", "2026-11-20T05:00:00.123456Z", 1.7, "USD", instrument=ACME,
         details={"grossAmount": {"amount": 2.0, "currency": "USD"}, "taxAmount": {"amount": 0.3, "currency": "USD"},
                  "netAmount": {"amount": 1.7, "currency": "USD"}}),
    item("ORDER", "2026-11-15T13:00:00.000001Z", -100, instrument=ACME),
    item("DEPOSIT", "2026-11-14T09:00:00.000002Z", 250),
    item("WITHDRAWAL", "2026-11-13T09:00:00.000003Z", -40),
    item("DEPOSIT", "2026-11-12T09:00:00Z", 999, state="PENDING"),            # not finished: left out
    item("STOCK_TRANSFER", "2026-11-11T09:00:00Z", instrument=ACME),          # shares in: a warning
    item("CONVERSION", "2026-11-10T09:00:00Z", -50),
    item("DIVIDEND", "2026-11-09T05:00:00Z", 0.85, "EUR", instrument=ACME,    # paid in EUR, gross in USD: net only
         details={"grossAmount": {"amount": 1.0, "currency": "USD"}, "taxAmount": {"amount": 0.15, "currency": "USD"}}),
]}]


def run(tool, *args):
    res = subprocess.run([PY, str(ROOT / "tools" / tool), *args], capture_output=True, text=True)
    return json.loads(res.stdout)


@pytest.fixture
def conn(tmp_path):
    db_file = str(tmp_path / "ly.db")
    run("db_init.py", "--db", db_file)
    return db.connect(db_file)


def statement_history(conn):
    """What a statement import leaves: Lightyear EUR and USD accounts, a USD position, a deposit on 2026-11-14."""
    inst = conn.execute("INSERT INTO institutions(name, kind, country, created_at) VALUES ('Lightyear','broker','EE','x')").lastrowid
    eur = conn.execute("INSERT INTO accounts(institution_id, name, kind, currency, sync_method, created_at) "
                       "VALUES (?, 'Lightyear EUR', 'brokerage', 'EUR', 'file', 'x')", (inst,)).lastrowid
    usd = conn.execute("INSERT INTO accounts(institution_id, name, kind, currency, sync_method, created_at) "
                       "VALUES (?, 'Lightyear USD', 'brokerage', 'USD', 'file', 'x')", (inst,)).lastrowid
    iid = conn.execute("INSERT INTO instruments(symbol, isin, name, asset_class, currency) "
                       "VALUES ('ACME','US0000DEMO01','ACME','equity','USD')").lastrowid
    src = db.start_source(conn, "file", "import_lightyear.py", "statement.csv")
    conn.execute("INSERT INTO positions(account_id, instrument_id, as_of, quantity, cost_basis, source_id) "
                 "VALUES (?,?,?,?,?,?)", (usd, iid, "2026-11-01", "2.5", "210.00", src))
    conn.execute("INSERT INTO transactions(account_id, booked_date, amount, currency, kind, source_id, dedupe_key) "
                 "VALUES (?, '2026-11-14', '250', 'EUR', 'deposit', ?, 'stmt-1')", (eur, src))
    conn.commit()
    return eur, usd


# ---------- reading ----------

def test_snapshot_adds_up_portfolios_and_prices_from_value_over_quantity():
    snap = sl.read_snapshot(BALANCES)
    assert snap["account_currency"] == "EUR" and snap["cash"] == {"EUR": Decimal("12.34"), "USD": Decimal("5.50")}
    by = {p["symbol"]: p for p in snap["positions"]}
    acme = by["ACME"]                     # 2 + 0.5 shares; 220 + 55 = 275 USD; cost 150 + 40 = 190 EUR
    assert (acme["quantity"], acme["value"], acme["cost_basis"], acme["portfolios"]) == (
        Decimal("2.5"), Decimal("275.0"), Decimal("190.0"), 2)
    assert acme["price"] == Decimal("110")             # 275 / 2.5, in USD
    assert by["WLD"]["price"] == Decimal("100") and by["DEMOCOIN"]["type"] == "CRYPTO"
    with pytest.raises(ValueError):
        sl.read_snapshot({"cash": []})


def test_activity_stores_money_in_and_out_and_income_only():
    txs, inside, warnings = sl.read_activity(ACTIVITY)
    got = [(t["date"], t["kind"], t["amount"], t["currency"], t["leg"]) for t in txs]
    assert got == [
        ("2026-11-20", "dividend", Decimal("2.0"), "USD", "gross"),
        ("2026-11-20", "tax", Decimal("-0.3"), "USD", "tax"),
        ("2026-11-14", "deposit", Decimal("250"), "EUR", "cash"),
        ("2026-11-13", "withdrawal", Decimal("-40"), "EUR", "cash"),
        ("2026-11-09", "dividend", Decimal("0.85"), "EUR", "net"),
    ]
    assert inside == {"ORDER": 1, "STOCK_TRANSFER": 1, "CONVERSION": 1}
    assert len(warnings) == 1 and "2026-11-11" in warnings[0]


def test_activity_day_is_the_day_in_amsterdam():
    assert sl.local_date("2026-11-30T23:30:00Z") == "2026-12-01"
    assert sl.local_date("2026-07-01T21:59:00Z") == "2026-07-01"


# ---------- ledger ----------

def test_first_sync_moves_positions_to_the_eur_account_and_adds_no_statement_row_twice(conn):
    eur, usd = statement_history(conn)
    span = sl.window(conn, "2026-12-07")
    assert span == {"from": "2026-11-14", "last_statement_day": "2026-11-14", "last_synced_day": None}
    txs, _, _ = sl.read_activity(ACTIVITY)
    txs, dropped = sl.drop_overlap(conn, txs, span["last_statement_day"])
    # before the last statement day: withdrawal and EUR dividend; on that day: the deposit the statement holds
    assert dropped == 3 and [t["kind"] for t in txs] == ["dividend", "tax"]
    out = sl.store(conn, sl.read_snapshot(BALANCES), txs, "2026-12-07")
    conn.commit()
    assert out["accounts_switched_to_sync"] == ["Lightyear EUR", "Lightyear USD"]
    assert out["no_longer_held_since_previous"] == {"Lightyear USD": ["ACME"]}
    assert out["transactions_inserted"] == 2
    assert {d["symbol"] for d in out["instruments_created"]} == {"WLD", "DEMOCOIN"}
    rows = conn.execute("SELECT a.name, n.symbol, p.quantity, p.cost_basis FROM positions p JOIN accounts a ON a.id = p.account_id "
                        "JOIN instruments n ON n.id = p.instrument_id WHERE p.as_of = '2026-12-07' ORDER BY a.name, n.symbol")
    assert [tuple(r) for r in rows] == [("Lightyear EUR", "ACME", "2.5", "190.00"), ("Lightyear EUR", "DEMOCOIN", "0.01", "12.00"),
                                        ("Lightyear EUR", "WLD", "3", "270.00"), ("Lightyear USD", "ACME", "0", None)]
    assert dict(conn.execute("SELECT account_id, amount FROM balances WHERE as_of = '2026-12-07'")) == {eur: "12.34", usd: "5.50"}
    assert {tuple(r) for r in conn.execute("SELECT sync_method, stale_after_days FROM accounts")} == {("api", 7)}
    assert tuple(conn.execute("SELECT p.close, p.currency FROM prices p JOIN instruments n ON n.id = p.instrument_id "
                              "WHERE n.symbol = 'ACME'").fetchone()) == ("110", "USD")
    classes = dict(conn.execute("SELECT symbol, asset_class FROM instruments"))
    assert classes == {"ACME": "equity", "WLD": "etf", "DEMOCOIN": "crypto"}


def test_a_second_run_the_same_day_replaces_the_snapshot_and_adds_no_transaction(conn):
    statement_history(conn)
    txs, _, _ = sl.read_activity(ACTIVITY)
    for _ in range(2):
        out = sl.store(conn, sl.read_snapshot(BALANCES), txs, "2026-12-07")
        conn.commit()
    assert out["transactions_inserted"] == 0 and out["transactions_already_there"] == len(txs)
    assert conn.execute("SELECT COUNT(*) FROM positions WHERE as_of = '2026-12-07'").fetchone()[0] == 4
    # the next sync reads from ten days before the last synced activity (2026-11-20), never before the last
    # statement day (2026-11-14)
    assert sl.window(conn, "2026-12-08")["from"] == "2026-11-14"


def test_a_sold_holding_becomes_zero_the_next_day(conn):
    sl.store(conn, sl.read_snapshot(BALANCES), [], "2026-12-07")
    later = json.loads(json.dumps(BALANCES))
    later["portfolios"][1]["positions"] = []
    out = sl.store(conn, sl.read_snapshot(later), [], "2026-12-08")
    assert out["no_longer_held_since_previous"] == {"Lightyear EUR": ["DEMOCOIN"]}
    assert out["accounts_created"] == []


def test_statement_import_is_refused_once_lightyear_is_synced(conn, tmp_path):
    statement_history(conn)
    sl.store(conn, sl.read_snapshot(BALANCES), [], "2026-12-07")
    conn.commit()
    f = tmp_path / "statement.csv"
    f.write_text('"Date","Reference","Ticker","ISIN","Type","Quantity","CCY","Price/share","Gross Amount","FX Rate",'
                 '"Fee","Net Amt.","Tax Amt."\n"03/12/2026 09:00:00","DT-9","","","Deposit","","EUR","","10.00","",'
                 '"0.00","10.00",""\n', encoding="utf-8")
    out = run("import_lightyear.py", "--db", str(tmp_path / "ly.db"), "--file", str(f), "--dry-run")
    assert out["ok"] is False and "counted twice" in out["error"]


# ---------- the read-only client ----------

class Answer:
    def __init__(self, status=200, body=None, headers=None, text=None):
        self.status_code, self._body, self.headers = status, body, headers or {"Content-Type": "application/json"}
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeLightyear:
    """Stands in for the MCP server and the token endpoint; records every request."""

    def __init__(self, expire_first=False):
        self.calls, self.expire_first = [], expire_first

    def post(self, url, json=None, data=None, headers=None, timeout=None):
        self.calls.append((url, json or data, headers or {}))
        if url == ly.TOKEN_URL:
            return Answer(body={"access_token": "new-access", "expires_in": 3600, "scope": "account:read"})
        if self.expire_first:
            self.expire_first = False
            return Answer(401, {})
        method = json.get("method")
        if method == "initialize":
            return Answer(body={"jsonrpc": "2.0", "id": json["id"], "result": {"protocolVersion": "2025-06-18"}},
                          headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-1"})
        if method == "notifications/initialized":
            return Answer(202, None, text="")
        payload = {"jsonrpc": "2.0", "id": json["id"],
                   "result": {"content": [{"type": "text", "text": '{"items": [{"id": "acc-1"}]}'}]}}
        return Answer(text="event: message\ndata: " + __import__("json").dumps(payload) + "\n\n",
                      headers={"Content-Type": "text/event-stream"})


def token_file(tmp_path, scope="account:read", expires_in=3600):
    f = tmp_path / "lightyear_token.json"
    f.write_text(json.dumps({"version": ly.TOKEN_FILE_VERSION, "client_id": "https://example.invalid/c.json",
                             "access_token": "old-access", "refresh_token": "r-1",
                             "expires_at": int(time.time()) + expires_in, "scope": scope}))
    return f


def test_client_calls_a_read_tool_over_an_event_stream_and_keeps_the_session(tmp_path):
    fake = FakeLightyear()
    c = ly.Client(token_file(tmp_path), "https://example.invalid/c.json", session=fake)
    assert c.call("listAccounts") == {"items": [{"id": "acc-1"}]}
    methods = [body.get("method") for _, body, _ in fake.calls]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    assert fake.calls[-1][2]["Mcp-Session-Id"] == "sess-1" and fake.calls[-1][2]["Authorization"] == "Bearer old-access"


def test_client_refuses_any_tool_that_is_not_a_read_tool_before_a_request(tmp_path):
    fake = FakeLightyear()
    c = ly.Client(token_file(tmp_path), "https://example.invalid/c.json", session=fake)
    for name in ("draftOrders", "updateInvestmentPlan", "createPriceAlert", "deleteWatchlist", "submitFeedback"):
        with pytest.raises(ly.LightyearError):
            c.call(name, {"accountId": "acc-1"})
    assert fake.calls == []


def test_a_token_that_can_write_is_refused(tmp_path):
    with pytest.raises(ly.LightyearError):
        ly.check_scope("account:read order_proposal:write")
    with pytest.raises(ly.LightyearError):
        ly.Client(token_file(tmp_path, scope="account:read investment_plan:write"), "https://example.invalid/c.json",
                  session=FakeLightyear())
    ly.check_scope("account:read")
    ly.check_scope(None)


def test_an_expired_or_rejected_token_is_refreshed_once_and_stored_privately(tmp_path):
    f = token_file(tmp_path)
    fake = FakeLightyear(expire_first=True)
    c = ly.Client(f, "https://example.invalid/c.json", session=fake)
    c.call("listAccounts")
    assert [u for u, _, _ in fake.calls].count(ly.TOKEN_URL) == 1
    stored = json.loads(f.read_text())
    assert stored["access_token"] == "new-access" and stored["refresh_token"] == "r-1"   # kept when not rotated
    assert f.stat().st_mode & 0o777 == 0o600


def test_not_signed_in_or_signed_in_for_another_client_is_refused(tmp_path):
    with pytest.raises(ly.LightyearError):
        ly.Client(tmp_path / "missing.json", "https://example.invalid/c.json", session=FakeLightyear())
    with pytest.raises(ly.LightyearError):
        ly.Client(token_file(tmp_path), "https://other.invalid/c.json", session=FakeLightyear())


def test_sign_in_asks_for_read_access_only_with_pkce():
    url = ly.authorize_url("https://example.invalid/c.json", "st", "ch")
    assert "scope=account%3Aread&" in url and "write" not in url and "code_challenge_method=S256" in url
    doc = ly.client_metadata("https://example.invalid/c.json")
    assert doc["scope"] == "account:read" and doc["redirect_uris"] == [ly.REDIRECT_URI]
    with pytest.raises(ly.LightyearError):
        ly.client_metadata("http://example.invalid/c.json")


def test_test_mode_never_uses_the_owners_sign_in():
    assert ly.token_path() is None
    out = run("sync_lightyear.py", "login")
    assert out["ok"] is False
