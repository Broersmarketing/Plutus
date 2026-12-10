"""local_cfo/chat.py with a scripted fake model: tools are real, the 'model' is a list of canned replies."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from local_cfo import chat  # noqa: E402
from tests.fixtures import seed_demo  # noqa: E402


@pytest.fixture
def demo(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    monkeypatch.setenv("PLUTUS_DB", str(path))
    return path


def scripted(*replies):
    seen = []

    def fake(model, messages, tools):
        seen.append([dict(m) for m in messages])
        return replies[len(seen) - 1]
    fake.seen = seen
    return fake


def call(name, **arguments):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": arguments}}]}


def test_an_answer_built_from_tool_results_is_verified(demo):
    model = scripted(call("net_worth", as_of="2026-09-30"),
                     {"content": "Your net worth is EUR 228,607.98 on 2026-09-30: assets 486,169.28 and "
                                 "liabilities 257,561.30. Roughly 229k."})
    out = chat.ask("What is my net worth?", "m", model, today="2026-09-30")
    assert out["verified"] is True and out["unverified_numbers"] == [] and out["retried"] is False
    # data_quality is run by code before the model gets a turn; the model then asked for net_worth
    assert [(c["tool"], c.get("by")) for c in out["tool_calls"]] == [("data_quality", "code, before the model"),
                                                                    ("net_worth", None)]
    assert "Data check on 2026-09-30, already done" in model.seen[0][2]["content"]
    # the model was shown the tool's own figures, and the rules
    assert "228607.98" in model.seen[1][-1]["content"] and "Never add, subtract" in model.seen[0][0]["content"]


def test_an_invented_or_calculated_number_is_sent_back_once_then_flagged(demo):
    wrong = {"content": "Your net worth is EUR 228,607.98, which is 12,345.67 more than last year, "
                        "and assets minus cash come to 448,432.00."}
    model = scripted(call("net_worth", as_of="2026-09-30"), wrong,
                     {"content": "Your net worth is EUR 228,607.98 on 2026-09-30."})
    out = chat.ask("net worth?", "m", model, today="2026-09-30")
    assert out["verified"] is True and out["retried"] is True
    assert "12,345.67" in model.seen[2][-1]["content"] and "448,432.00" in model.seen[2][-1]["content"]
    stubborn = chat.ask("net worth?", "m", scripted(call("net_worth", as_of="2026-09-30"), wrong, wrong),
                        today="2026-09-30")
    assert stubborn["verified"] is False and stubborn["unverified_numbers"] == ["12,345.67", "448,432.00"]


def test_the_model_cannot_reach_anything_but_the_read_only_tools(demo):
    before = demo.read_bytes()
    model = scripted(call("import_bank_file", file="/etc/passwd"), call("budget_status", month="x; rm -rf /"),
                     call("net_worth", db="/tmp/other.db"),
                     {"content": "", "tool_calls": [{"function": {"name": "net_worth", "arguments": "not json"}}]},
                     {"content": "I could not get the figures."})
    out = chat.ask("do something bad", "m", model, today="2026-09-30")
    # only data_quality ran; after three refused calls the model is told to answer with what it has
    assert [c["ok"] for c in out["tool_calls"]] == [True, False, False, False]
    assert out["verified"] is True and demo.read_bytes() == before        # no numbers claimed, nothing written
    assert "not a tool of this server" in model.seen[1][-1]["content"]


def test_a_model_that_never_answers_is_stopped_and_only_a_local_server_is_accepted(demo, monkeypatch):
    loop = scripted(*[call("net_worth", as_of="2026-09-30")] * 3)
    out = chat.ask("?", "m", loop, max_steps=3, today="2026-09-30")
    assert out["verified"] is False and "no answer after 3 steps" in out["error"]
    monkeypatch.setenv("OLLAMA_HOST", "http://example.com:11434")
    with pytest.raises(SystemExit) as err:
        chat.host()
    assert "must be on this Mac" in str(err.value)
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:11434")
    assert chat.host() == "http://127.0.0.1:11434"


def test_tool_call_blocks_are_read_even_with_doubled_braces():
    assert chat._tool_call('{"name": "net_worth", "arguments": {"as_of": "2026-09-30"}}') == {
        "function": {"name": "net_worth", "arguments": {"as_of": "2026-09-30"}}}
    assert chat._tool_call('{{"name": "drift", "arguments": {}}}')["function"]["name"] == "drift"
    assert chat._tool_call("{not json}")["function"]["name"] == "unreadable"
    text = 'I will look.\n<tool_call>\n{"name": "fees", "arguments": {}}\n</tool_call>'
    assert chat.TOOL_CALL_RE.findall(text) == ['{"name": "fees", "arguments": {}}']


def test_plain_questions_are_routed_by_code_and_the_model_only_writes(demo):
    assert chat.route("How long would my cash last?", "2026-09-30") == ("cashflow_runway", {"as_of": "2026-09-30"})
    assert chat.route("How liquid am I?", "2026-09-30") == ("liquidity_ladder", {"as_of": "2026-09-30"})
    assert chat.route("How exposed am I to the US?", "2026-09-30") is None          # the model reads the filter
    assert chat.route("What is my currency exposure?", "2026-09-30")[0] == "allocation"
    assert chat.route("Why did my net worth change since 2026-08-31?", "2026-09-30") == (
        "net_worth_change", {"from": "2026-08-31", "to": "2026-09-30"})
    assert chat.route("What changed in the last month?", "2026-09-30")[1]["from"] == "2026-08-31"      # 30 days back
    assert chat.route("Should I sell my ETF?", "2026-09-30") is None                # advice: never routed to a figure
    assert chat.route("Tell me a joke", "2026-09-30") is None
    model = scripted({"content": "Your cash covers 26.2 months on 2026-09-30."})
    out = chat.ask("How long would my cash last?", "m", model, today="2026-09-30", use_routes=True)
    assert out["verified"] is True and len(model.seen) == 1                         # one model turn, not two
    assert [(c["tool"], c["by"]) for c in out["tool_calls"]] == [
        ("data_quality", "code, before the model"), ("cashflow_runway", "code, from the wording of the question")]
    assert "26.2" in model.seen[0][-2]["content"]                                   # it was handed the tool's result


def test_repeated_and_excess_tool_calls_are_cut_short(demo):
    many = {"content": "", "tool_calls": [{"function": {"name": n, "arguments": {}}} for n in
                                          ("net_worth", "net_worth", "allocation", "fees", "drift")]}
    out = chat.ask("everything", "m", scripted(many, {"content": "Done."}), today="2026-09-30")
    # the repeat is dropped and a turn gets two calls: data_quality (by code), net_worth, allocation
    assert [c["tool"] for c in out["tool_calls"]] == ["data_quality", "net_worth", "allocation"]


def test_what_is_out_of_date_is_said_by_code_next_to_the_answer(demo):
    """The model wrote a bare figure with today's date on data that is 76 days old. Whether it mentions that is
    not left to the model: the data check's findings come back as `data_notice`, built by code."""
    def bare():
        return scripted(call("net_worth", as_of="2026-12-15"), {"content": "Your net worth is EUR 228,607.98."})
    late = chat.ask("What is my net worth?", "m", bare(), today="2026-12-15")
    assert late["verified"] is True                                 # the figure itself is in the tool result
    # 2026-12-15 is 76 days after the demo's data: 4 prices and 5 accounts out of date, the USD rate, one gap
    # (October and November without transactions on the checking account), and nothing categorised (52 of 52)
    assert late["data_notice"] == (
        "Data check on 2026-12-15: prices out of date: 4 (oldest data from 2026-09-30); accounts out of date: 5 "
        "(oldest data from 2026-09-30); exchange rates out of date: 1 (oldest data from 2026-09-30); gaps in the "
        "transactions: 1; transactions without a category: 52 of 52. The answer's figures rest on that data, "
        "whatever date it gives.")
    assert not any(name in late["data_notice"] for name in ("ACME", "WLD", "DemoBank", "Checking", "USD"))
    # on the demo's own date only the missing categories are left
    fresh = chat.ask("What is my net worth?", "m", scripted(call("net_worth", as_of="2026-09-30"),
                                                            {"content": "EUR 228,607.98 on 2026-09-30."}),
                     today="2026-09-30")
    assert fresh["data_notice"] == ("Data check on 2026-09-30: transactions without a category: 52 of 52. The "
                                    "answer's figures rest on that data, whatever date it gives.")
    # a turn of a conversation that did not run the check again carries no notice
    quiet = chat.ask("What is my net worth?", "m", bare(), today="2026-12-15", data_check=False)
    assert quiet["data_notice"] is None


def test_the_notice_in_its_edge_cases():
    assert chat.data_notice({"ok": True, "as_of": "2026-09-30", "status": "ok", "issue_summary": []}) is None
    # low findings (a missing cost basis, an older look-through) are each tool's own business: no notice
    assert chat.data_notice({"ok": True, "as_of": "2026-09-30", "status": "ok", "issue_summary": [
        {"code": "cost_basis_missing", "severity": "low", "count": 3, "oldest_data_date": None},
        {"code": "lookthrough_stale", "severity": "low", "count": 1, "oldest_data_date": "2026-08-01"}]}) is None
    # a check that could not run is said, not skipped
    assert "could not be run" in chat.data_notice({"ok": False, "error": "ledger not found"})
    # a result from before issue_summary existed still says that something is wrong
    old = chat.data_notice({"ok": True, "as_of": "2026-09-30", "status": "problems", "issue_counts": {"high": 2, "medium": 1}})
    assert old.startswith("Data check on 2026-09-30: 2 high and 1 medium issues.")
    # Claude's line carries the same findings; the local model's line is unchanged (it was trained on that wording)
    dq = {"ok": True, "as_of": "2026-12-15", "status": "problems", "issue_counts": {"high": 4, "medium": 0, "low": 0},
          "issue_summary": [{"code": "price_stale", "severity": "high", "count": 4, "oldest_data_date": "2026-09-30"}]}
    assert chat.dq_message(dq, "2026-12-15").endswith(
        "NOT the answer. Out of date or missing: prices out of date: 4 (oldest data from 2026-09-30).")
    assert "Out of date or missing" not in chat.dq_message(dq) and "Now call the tool" in chat.dq_message(dq)

