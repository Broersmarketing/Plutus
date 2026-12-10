"""Scope 'investments' (tools/mcp_server.py): what Claude may read in a conversation about the portfolio.
The guarantee is this test, not the list of removed keys: every tool offered at this scope runs on the demo
ledger, and no account label, institution name or counterparty of that ledger may appear in what it returns."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import mcp_server  # noqa: E402
from tests.fixtures import seed_demo  # noqa: E402

AS_OF = "2026-09-30"
ARGS = {"net_worth_change": {"from": "2026-08-31", "to": AS_OF}, "performance": {"to": AS_OF},
        "allocation": {"as_of": AS_OF, "look_through": True},
        "stress_test": {"scenario": "equities_down_30", "look_through": True},
        "monte_carlo": {"from_ledger": "invested", "years": 10, "real_return": 0.03, "volatility": 0.15,
                        "monthly_contribution": 500},
        "monte_carlo_sensitivity": {"from_ledger": "invested", "years": 10, "real_return": 0.03, "volatility": 0.15,
                                    "returns": "0.02,0.04", "vols": "0.1,0.15"},
        "drift": {"as_of": AS_OF, "new_money": 1000},
        "exposure": {"as_of": AS_OF, "country": ["US"]}}


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    """The demo ledger with personal account names, as a real owner might type them ("Joint account Sam
    and Alex"): a plain account name must not leave either, not only the "Bank / Account" label."""
    path = tmp_path_factory.mktemp("scope") / "demo.db"
    seed_demo.build(str(path))
    conn = sqlite3.connect(path)
    for (acc_id, name) in list(conn.execute("SELECT id, name FROM accounts")):
        conn.execute("UPDATE accounts SET name = ? WHERE id = ?", (f"{name} of Sam Jansen", acc_id))
    conn.commit()
    conn.close()
    return path


def private_strings(path: Path) -> set[str]:
    """Names that must never leave at this scope: institutions, account names and labels, counterparties."""
    conn = sqlite3.connect(path)
    insts = {r[0] for r in conn.execute("SELECT name FROM institutions")} - {"Manual"}
    accounts = {r[0] for r in conn.execute("SELECT name FROM accounts")}
    labels = {f"{i} / {a}" for i, a in conn.execute(
        "SELECT i.name, a.name FROM accounts a JOIN institutions i ON i.id = a.institution_id")}
    parties = {r[0] for r in conn.execute("SELECT DISTINCT counterparty FROM transactions") if r[0]}
    conn.close()
    return insts | accounts | labels | parties | {"Sam Jansen"}


def test_every_tool_says_what_it_shows_at_scope_investments():
    # a tool added later is off at this scope until someone decides what of it may leave
    assert all("investments" in spec for spec in mcp_server.SPEC.values())


def test_no_account_institution_or_counterparty_name_leaves_at_scope_investments(demo, monkeypatch):
    monkeypatch.setenv("PLUTUS_DB", str(demo))
    secret = private_strings(demo)
    assert {"DemoBank", "DemoBroker / Brokerage of Sam Jansen", "Savings of Sam Jansen", "Demo Landlord BV"} <= secret
    offered = mcp_server.available("investments")
    assert "cashflow_recurring" not in offered
    assert {"concentration", "fund_overlap", "fees", "allocation", "performance"} <= set(offered)
    seen = {}
    for name, spec in offered.items():
        args = ARGS.get(name, {"as_of": AS_OF} if "as_of" in spec["params"] else {})
        result, failed = mcp_server.call_tool(name, args, "investments")
        assert not failed, (name, result)
        text = json.dumps(result, ensure_ascii=False)
        leaked = sorted(s for s in secret if s in text)
        assert not leaked, f"{name} leaks {leaked}"
        assert result["scope"].startswith("investments")
        seen[name] = result
    # what the conversation needs is there: holdings by name, positions, fees per year
    holdings = json.dumps(seen["allocation"]["top_holdings"])
    assert "Acme Corp" in holdings and "by" in seen["allocation"] and "account" not in seen["allocation"]["by"]
    assert seen["performance"]["positions"][0]["instrument"] and "cash_flows" not in json.dumps(seen["performance"])
    assert seen["fees"]["by_year"] and "rows" not in seen["fees"]
    assert "accounts" not in seen["data_quality"] and "issue_counts" in seen["data_quality"]


def test_a_name_in_free_text_is_replaced_and_keys_are_removed_at_every_depth(demo, tmp_path):
    patterns = mcp_server.private_names(str(demo))
    got = mcp_server.scrub(mcp_server.strip_private({
        "what": "deposit (DemoBroker / Brokerage of Sam Jansen)", "note": "demobank exports were late",
        "rows": [{"account": "x", "label": "Savings of Sam Jansen cash", "value": "1.00",
                  "inner": {"accounts": ["x"], "name": "Acme Corp"}}],
        "plain": "Savings rate and DemoBankers stay"}), patterns)
    assert got == {"what": "deposit ([account or institution])", "note": "[account or institution] exports were late",
                   "rows": [{"label": "[account or institution] cash", "value": "1.00", "inner": {"name": "Acme Corp"}}],
                   "plain": "Savings rate and DemoBankers stay"}
    with pytest.raises(sqlite3.Error):                       # unreadable names: the caller sends nothing
        mcp_server.private_names(str(tmp_path / "missing.db"))


def test_the_scope_setting_accepts_investments(monkeypatch):
    from local_cfo import chat
    monkeypatch.setattr(chat, "settings", lambda: {})
    monkeypatch.setenv("CHAT_BACKEND", "claude")
    monkeypatch.setenv("CLAUDE_SCOPE", "investments")
    assert chat.scope() == "investments"
    monkeypatch.setenv("MCP_SCOPE", "investments")
    assert mcp_server.scope() == "investments"
