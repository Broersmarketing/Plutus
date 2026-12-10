"""tools/mcp_server.py: a real MCP conversation over stdin/stdout against the synthetic demo ledger."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools import mcp_server  # noqa: E402


@pytest.fixture
def demo(tmp_path) -> Path:
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    return path


def talk(db: Path, scope: str, *messages: dict) -> list[dict]:
    env = {**os.environ, "PLUTUS_DB": str(db), "MCP_SCOPE": scope,
           "PLUTUS_RUN_LOG": str(db.parent / "run_log.jsonl")}
    text = "".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages)
    proc = subprocess.run([sys.executable, str(ROOT / "tools" / "mcp_server.py"), "serve"], input=text,
                          capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr
    return [json.loads(line) for line in proc.stdout.splitlines()]


def call(name: str, arguments: dict, mid: int = 9) -> dict:
    return {"id": mid, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def payload(reply: dict) -> dict:
    return json.loads(reply["result"]["content"][0]["text"])


def test_handshake_lists_only_read_tools_and_a_notification_gets_no_reply(demo):
    out = talk(demo, "totals",
               {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
               {"method": "notifications/initialized"},
               {"id": 2, "method": "tools/list"}, {"id": 3, "method": "ping"}, {"id": 4, "method": "resources/list"})
    assert [r["id"] for r in out] == [1, 2, 3, 4]                 # the notification produced nothing
    assert out[0]["result"]["protocolVersion"] == "2025-06-18" and "tools" in out[0]["result"]["capabilities"]
    assert "do no arithmetic" in out[0]["result"]["instructions"]
    names = {t["name"] for t in out[1]["result"]["tools"]}
    assert {"net_worth", "net_worth_change", "data_quality", "budget_status"} <= names
    assert not names & {"concentration", "fund_overlap", "cashflow_recurring", "fees"}     # full scope only
    assert all(t["annotations"]["readOnlyHint"] is True for t in out[1]["result"]["tools"])
    assert out[2]["result"] == {} and out[3]["error"]["code"] == -32601


def test_no_exposed_tool_can_write(demo):
    # every wrapped command line is one of the read-only forms; no import, send, set, add or delete is reachable
    allowed = {("net_worth.py",), ("net_worth_change.py",), ("cashflow.py", "summary"), ("cashflow.py", "recurring"),
               ("cashflow.py", "runway"), ("allocation.py", "weights"), ("allocation.py", "concentration"),
               ("allocation.py", "overlap"), ("drift.py",), ("performance.py",), ("income.py",), ("fees.py",),
               ("budget.py", "status"), ("goals_targets.py", "goal", "progress"), ("dates.py", "list"),
               ("data_quality.py",), ("health_check.py",), ("today.py",),
               ("allocation.py", "exposure"), ("cashflow.py", "ladder"), ("txn_note.py", "list"),
               ("fund_costs.py", "report"), ("spending_check.py",), ("holding_note.py", "check"),
               # the conversation's scenario and planning tools: lists and model runs, nothing stored
               ("goals_targets.py", "target", "list"), ("goals_targets.py", "profile", "get"), ("stress_test.py",),
               ("monte_carlo.py", "run"), ("monte_carlo.py", "sensitivity")}
    assert {(s["script"], *s["args"]) for s in mcp_server.SPEC.values()} == allowed
    model = {"from_ledger": "invested", "years": 5, "real_return": 0.03, "volatility": 0.15}
    args = {"net_worth_change": {"from": "2026-08-31"}, "monte_carlo": model, "monte_carlo_sensitivity": model,
            "stress_test": {"scenario": "equities_down_30", "mix": "asset_class:equity=0.7,cash=0.3"},
            "drift": {"new_money": 1000}, "exposure": {"country": ["US"], "sector": ["Technology"]}}
    before = demo.read_bytes()
    replies = talk(demo, "full", *[call(n, args.get(n, {}), i) for i, n in enumerate(mcp_server.SPEC, start=1)])
    assert len(replies) == len(mcp_server.SPEC) and all(r["result"]["isError"] is False for r in replies)
    assert demo.read_bytes() == before                         # every call later the ledger is byte-identical


def test_totals_scope_gives_the_tools_number_without_any_name(demo):
    out = talk(demo, "totals", call("net_worth", {"as_of": "2026-09-30"}, 1), call("concentration", {}, 2),
               call("performance", {"to": "2026-09-30"}, 3))
    nw = payload(out[0])
    assert nw["net_worth"] == "228607.98" and nw["as_of"] == "2026-09-30"     # the hand value in test_dashboard.py
    assert "by_account" not in nw and "stale" not in nw and "unvalued" not in nw
    text = json.dumps([payload(r) for r in out])
    for name in ("DemoBank", "DemoBroker", "Checking", "WLD", "ACME", "NLCO", "Acme"):
        assert name not in text
    assert out[1]["result"]["isError"] is True and "scope 'full'" in payload(out[1])["error"]
    assert "positions" not in payload(out[2]) and "cash_flows" not in payload(out[2])["money_weighted_return"]


def test_full_scope_gives_detail_and_masks_account_references(demo):
    out = talk(demo, "full", call("net_worth", {"as_of": "2026-09-30"}, 1), call("data_quality", {}, 2))
    assert "DemoBank / Checking" in payload(out[0])["by_account"]
    assert "NL00DEMO0000000001" not in out[1]["result"]["content"][0]["text"]


def test_arguments_are_checked_before_anything_runs(demo):
    bad = [call("net_worth", {"as_of": "2026-09-30; rm -rf /"}, 1), call("net_worth", {"db": "/etc/passwd"}, 2),
           call("net_worth", {"as_of": "--db=/tmp/x"}, 3), call("cashflow_summary", {"months": "12"}, 4),
           call("cashflow_summary", {"months": 9999}, 5), call("net_worth_change", {}, 6),
           call("goal_progress", {"basis": "delete"}, 7), call("import_bank_file", {}, 8),
           call("net_worth", ["--as-of", "2026-09-30"], 9), call("allocation", {"look_through": "yes"}, 10)]
    out = talk(demo, "full", *bad)
    assert len(out) == 10 and all(r["result"]["isError"] is True for r in out)
    assert "unknown argument" in payload(out[1])["error"] and "not a tool of this server" in payload(out[7])["error"]
    assert not (demo.parent / "run_log.jsonl").exists()        # nothing was run, so nothing was logged
    talk(demo, "full", call("net_worth", {}, 1))
    assert (demo.parent / "run_log.jsonl").exists()            # a real call lands in the run log


def test_connections_shows_routes_and_setting_names_never_values(demo, tmp_path, monkeypatch):
    from tools import connections
    from tools.lib import output_delivery
    monkeypatch.setattr(output_delivery, "load_settings", lambda *a: {
        "BITVAVO_API_KEY": "key-value-not-real", "BITVAVO_API_SECRET": "secret-value-not-real",
        "TELEGRAM_BOT_TOKEN": "tok-value-not-real", "DIGEST": "weekly", "MCP_SCOPE": "full"})
    monkeypatch.setattr(sys, "argv", ["connections.py", "--db", str(demo), "--as-of", "2026-09-30"])
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        connections.main()
    out = json.loads(buf.getvalue())
    svc = {s["service"]: s for s in out["services"]}
    assert svc["Bitvavo balance sync"]["on"] is True and svc["EODHD prices"]["on"] is False
    assert svc["Telegram alerts"]["on"] is False and svc["Telegram alerts"]["settings_without_a_value"] == ["TELEGRAM_CHAT_ID"]
    assert svc["Telegram commands"]["on"] is False and svc["Weekly / monthly summary"]["on"] is True
    assert svc["MCP server"]["scope"] == "full"
    assert "not-real" not in buf.getvalue()                      # no value of any setting is printed
    acc = {a["account"]: a for a in out["accounts"]}
    assert acc["DemoBank / Checking"]["arrives_by"] == "file import" and acc["DemoBank / Checking"]["out_of_date"] is False
    assert all("ref" not in k for a in out["accounts"] for k in a)


def test_bad_messages_never_end_the_server(demo):
    env = {**os.environ, "PLUTUS_DB": str(demo), "MCP_SCOPE": "totals",
           "PLUTUS_RUN_LOG": str(demo.parent / "run_log.jsonl")}
    lines = ['{"jsonrpc":"2.0","id":1,"method":"tools/call","params":["net_worth"]}',
             '{"jsonrpc":"2.0","id":2,"method":"initialize","params":"x"}',
             '{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}',
             "[" * 100000,
             '{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
             '{"jsonrpc":"2.0","id":true,"method":"ping"}',
             '{"jsonrpc":"2.0","id":99,"method":"ping"}']
    proc = subprocess.run([sys.executable, str(ROOT / "tools" / "mcp_server.py"), "serve"], input="\n".join(lines) + "\n",
                          capture_output=True, text=True, env=env, timeout=120)
    out = [json.loads(line) for line in proc.stdout.splitlines()]       # every line is valid JSON
    assert proc.returncode == 0 and len(out) == 7
    assert out[0]["error"]["code"] == -32602 and out[1]["error"]["code"] == -32602
    assert out[3]["error"]["code"] == -32700 and out[4]["error"]["code"] == -32600
    assert out[-1] == {"jsonrpc": "2.0", "id": 99, "result": {}}         # still alive after all of that


def test_dates_must_be_real_and_totals_scope_leaks_no_fund_name(demo):
    import sqlite3
    conn = sqlite3.connect(demo)
    conn.execute("DELETE FROM fund_holdings")                 # the fund can no longer be looked through
    conn.commit()
    conn.close()
    out = talk(demo, "totals", call("net_worth", {"as_of": "2026-02-31"}, 1), call("fees", {}, 2),
               call("net_worth", {"as_of": "\uff12\uff10\uff12\uff16-09-30"}, 3),
               call("net_worth", {"as_of": "0000-00-00"}, 4), call("budget_status", {"month": "2026-13"}, 5),
               call("allocation", {"as_of": "2026-09-30", "look_through": True}, 6),
               call("net_worth", {"as_of": "2027-06-30"}, 7))
    assert all(out[i]["result"]["isError"] is True for i in (0, 2, 3, 4))
    assert "wrong form" in payload(out[0])["error"]
    assert "WLD" not in out[5]["result"]["content"][0]["text"] and out[5]["result"]["isError"] is False
    # nine months after the data ends: the detail is left out, the fact that things are out of date is not
    assert payload(out[6])["left_out_at_this_scope"]["stale_items"] > 0


def test_blind_spots_and_today_at_totals_scope_have_the_numbers_and_no_names(demo):
    out = talk(demo, "totals", {"id": 1, "method": "tools/list"},
               call("health_check", {"as_of": "2026-09-30"}, 2), call("today", {"as_of": "2026-09-30"}, 3),
               call("today", {"within": 9999}, 4))
    assert {"health_check", "today"} <= {t["name"] for t in out[0]["result"]["tools"]}
    hc, td = payload(out[1]), payload(out[2])
    assert out[1]["result"]["isError"] is False and hc["level"] == "totals"
    # largest blind spot, worked out in tests/test_health.py: 36806.64 - 6 x 1404.24 = 28381.20
    assert hc["findings"][0]["what"] == "idle_cash" and hc["findings"][0]["euro"] == "28381.20"
    assert td["items"][0]["euro"] == "28381.20" and td["level"] == "totals"
    text = out[1]["result"]["content"][0]["text"] + out[2]["result"]["content"][0]["text"]
    for name in ("DemoBank", "DemoBroker", "DemoExchange", "Checking", "WLD", "ACME", "NLCO", "Acme", "Bitcoin",
                 "BTC", "Rest of US", "Landlord", "GymFit", "StreamCo", "Werkgever", "Home"):
        assert name not in text, name
    assert out[3]["result"]["isError"] is True and "wrong form" in payload(out[3])["error"]
