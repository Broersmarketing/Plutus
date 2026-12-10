"""local_cfo/chat.py with CHAT_BACKEND=claude: a fake Anthropic client replays canned turns, the tools are real.
Nothing here reaches the network or spends API credit."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from local_cfo import chat  # noqa: E402
from tests.fixtures import seed_demo  # noqa: E402

TODAY = "2026-09-30"


@pytest.fixture
def demo(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    monkeypatch.setenv("PLUTUS_DB", str(path))
    return path


class Block:
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def to_dict(self, mode="python", exclude_none=False):
        return {k: v for k, v in self.__dict__.items() if not (exclude_none and v is None)}


def thinking(sig="sig-1"):
    return Block(type="thinking", thinking="", signature=sig)


def text(t):
    return Block(type="text", text=t, citations=None)


def tool_use(i, name, **inp):
    return Block(type="tool_use", id=i, name=name, input=inp)


class Reply:
    def __init__(self, *content, stop="end_turn"):
        self.content, self.stop_reason = list(content), stop
        self.usage = Block(input_tokens=1000, output_tokens=100, cache_read_input_tokens=800, cache_creation_input_tokens=None)


class FakeClient:
    """Records every request; answers with the next canned reply, streaming its text."""
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.beta = Block(messages=Block(stream=self._stream))

    def _stream(self, **params):
        self.requests.append(copy.deepcopy(params))
        reply = self.replies[len(self.requests) - 1]

        class Stream:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def __iter__(s):
                return iter([Block(type="text", text=b.text) for b in reply.content if b.type == "text"])

            def get_final_message(s):
                return reply
        return Stream()


def claude(client):
    def fn(model, messages, tools, **kw):
        return chat.claude_chat(model, messages, tools, client=client, **kw)
    fn.streams, fn.fixed_tools = True, True
    return fn


def assert_append_only(requests):
    """Each request repeats the previous one's system, tools and messages unchanged, then adds to the end."""
    for a, b in zip(requests, requests[1:]):
        assert a["system"] == b["system"] and a["tools"] == b["tools"]
        assert b["messages"][:len(a["messages"])] == a["messages"]


def test_a_tool_loop_sends_claudes_own_turn_back_unchanged_and_the_answer_is_verified(demo):
    client = FakeClient(
        Reply(thinking(), text("I'll look that up."), tool_use("toolu_1", "net_worth", as_of=TODAY), stop="tool_use"),
        Reply(thinking("sig-2"), text("Your net worth is EUR 228,607.98 on 2026-09-30.")))
    seen = []
    out = chat.ask("What is my net worth?", "claude-opus-5-5", claude(client), today=TODAY,
                   on_event=lambda kind, value=None: seen.append((kind, value)), scope="full")
    assert out["verified"] is True and out["answer"].startswith("Your net worth is EUR 228,607.98")
    first, second = client.requests
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default"
    assert first["betas"] == chat.CLAUDE_BETAS and first["tool_choice"] == {"type": "auto"}
    assert "Never add, subtract" in first["system"]
    # the assistant turn goes back as Claude produced it, thinking signature included; the result is a tool_result
    assert second["messages"][-2] == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig-1"}, {"type": "text", "text": "I'll look that up."},
        {"type": "tool_use", "id": "toolu_1", "name": "net_worth", "input": {"as_of": TODAY}}]}
    result = second["messages"][-1]["content"]
    assert len(result) == 1 and result[0]["tool_use_id"] == "toolu_1" and "228607.98" in result[0]["content"]
    assert_append_only(client.requests)
    assert ("text", "Your net worth is EUR 228,607.98 on 2026-09-30.") in seen          # streamed to the page
    assert out["usage"] == {"input_tokens": 2000, "output_tokens": 200, "cache_read_tokens": 1600, "cache_write_tokens": 0}


def test_an_untraced_number_is_sent_back_and_the_history_stays_append_only(demo):
    client = FakeClient(
        Reply(thinking(), tool_use("toolu_1", "net_worth", as_of=TODAY), stop="tool_use"),
        Reply(thinking("sig-2"), text("Your net worth is EUR 228,607.98, up 12,345.67.")),
        Reply(thinking("sig-3"), text("Your net worth is EUR 228,607.98 on 2026-09-30.")))
    out = chat.ask("net worth?", "claude-opus-5-5", claude(client), today=TODAY, scope="full")
    assert out["verified"] is True and out["retried"] is True
    assert "12,345.67" in client.requests[2]["messages"][-1]["content"][0]["text"]
    assert client.requests[2]["messages"][-2]["content"][0]["signature"] == "sig-2"     # the wrong answer, unchanged
    assert_append_only(client.requests)


def test_the_fast_road_hands_the_lookup_over_as_text_and_keeps_the_tool_set(demo):
    client = FakeClient(Reply(thinking(), text("Your cash covers 26.2 months on 2026-09-30.")))
    out = chat.ask("How long would my cash last?", "claude-opus-5-5", claude(client), today=TODAY,
                   use_routes=True, scope="totals")
    assert out["verified"] is True and len(client.requests) == 1
    req = client.requests[0]
    assert req["tool_choice"] == {"type": "none"} and req["tools"]                     # same tools, none may be called
    handed = req["messages"][-2]["content"][0]["text"]
    assert handed.startswith("Looked up by code before your turn: cashflow_runway") and "26.2" in handed
    assert not any(b.get("type") == "tool_use" for m in req["messages"] for b in m["content"])  # nothing put in its mouth


def test_at_scope_totals_the_tools_about_single_holdings_are_not_offered(demo):
    client = FakeClient(Reply(thinking(), text("At this setting I cannot see single holdings.")))
    out = chat.ask("Is any single holding too large?", "claude-opus-5-5", claude(client), today=TODAY,
                   use_routes=True, scope="totals")
    names = {t["name"] for t in client.requests[0]["tools"]}
    assert "concentration" not in names and "net_worth" in names
    assert [c["tool"] for c in out["tool_calls"]] == ["data_quality"]                  # the route was not taken
    assert client.requests[0]["tool_choice"] == {"type": "auto"}


def test_calls_beyond_the_turn_limit_are_answered_as_not_run(demo):
    client = FakeClient(
        Reply(thinking(), tool_use("a", "net_worth", as_of=TODAY), tool_use("b", "fees", as_of=TODAY),
              tool_use("c", "drift", as_of=TODAY), stop="tool_use"),
        Reply(thinking("sig-2"), text("Done.")))
    out = chat.ask("everything", "claude-opus-5-5", claude(client), today=TODAY, scope="full")
    assert [c["tool"] for c in out["tool_calls"]] == ["data_quality", "net_worth", "fees"]
    results = client.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]
    assert results[2]["is_error"] is True and results[2]["content"].startswith("not run")


def test_a_refusal_or_a_cut_off_tool_call_runs_nothing(demo):
    before = demo.read_bytes()
    out = chat.ask("?", "claude-opus-5-5", claude(FakeClient(Reply(stop="refusal"))), today=TODAY, scope="full")
    assert out["answer"].startswith("The model declined") and [c["tool"] for c in out["tool_calls"]] == ["data_quality"]
    cut = FakeClient(Reply(thinking(), tool_use("x", "net_worth", as_of="2026-0"), stop="max_tokens"),
                     Reply(thinking("sig-2"), text("No answer.")))
    out = chat.ask("?", "claude-opus-5-5", claude(cut), today=TODAY, scope="full")
    assert [c["tool"] for c in out["tool_calls"]] == ["data_quality"] and demo.read_bytes() == before


def test_after_a_fallback_the_declined_models_blocks_are_left_out():
    raw = [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "Part "},
           {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}}, {"type": "thinking", "thinking": "", "signature": "t"},
           {"type": "text", "text": "rest."}]
    assert chat._echo(raw) == [raw[1], raw[3], raw[4]]
    assert chat._echo(raw[:2]) == raw[:2]


def test_settings_choose_the_backend_model_and_scope(monkeypatch):
    monkeypatch.setattr(chat, "settings", lambda: {})
    for k in ("CHAT_BACKEND", "LOCAL_BACKEND", "CLAUDE_MODEL", "CLAUDE_SCOPE", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert chat.backend()[0] == "ollama" and chat.scope() == "full" and not chat.leaves_this_mac()
    monkeypatch.setenv("CHAT_BACKEND", "claude")
    assert chat.backend() == ("claude", chat.claude_chat) and chat.model_name() == "claude-opus-5-5"
    assert chat.scope() == "totals" and chat.leaves_this_mac()                       # names stay out unless asked
    monkeypatch.setenv("CLAUDE_SCOPE", "everything")
    assert chat.scope() == "totals"
    monkeypatch.setenv("CLAUDE_SCOPE", "full")
    monkeypatch.setenv("CLAUDE_MODEL", "claude-sonnet-5-5")
    assert chat.scope() == "full" and chat.model_name() == "claude-sonnet-5-5"
    state = chat.check("claude-opus-5-5")
    assert state["ok"] is False and "ANTHROPIC_API_KEY is not set" in state["error"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    assert chat.check("claude-opus-5-5")["ok"] is True                               # no network without live=True
