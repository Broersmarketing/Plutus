"""local_cfo/conversation.py and the app's conversations: a fake Anthropic client replays canned turns, the tools
are real. Nothing here reaches the network or spends API credit."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from local_cfo import chat, conversation as cv  # noqa: E402
from tests.test_claude_backend import (FakeClient, Reply, TODAY, assert_append_only, demo, text,  # noqa: E402,F401
                                       thinking, tool_use)

MODEL = "claude-opus-5-5"


def claude(client):
    def fn(model, messages, tools, **kw):
        return chat.claude_chat(model, messages, tools, client=client, **kw)
    fn.streams, fn.fixed_tools, fn.limits = True, True, chat.CLAUDE_LIMITS
    return fn


def user_texts(message: dict) -> list[str]:
    return [b["text"] for b in message["content"] if b.get("type") == "text"]


def test_a_second_turn_sends_the_first_unchanged_and_may_repeat_its_figures(demo, tmp_path):
    client = FakeClient(
        Reply(thinking(), tool_use("toolu_1", "net_worth", as_of=TODAY), stop="tool_use"),
        Reply(thinking("sig-2"), text("Your net worth is EUR 228,607.98 on 2026-09-30.")),
        Reply(thinking("sig-3"), text("As I said, EUR 228,607.98 on 2026-09-30. What is the money for?")))
    conv, where = cv.new(MODEL, "full", about="wants short answers"), tmp_path / "conversations"
    first = cv.take_turn(conv, "What is my net worth?", claude(client), today=TODAY, where=where)
    assert first["verified"] and first["kept"] and conv["checked_on"] == TODAY
    conv = cv.load(where, conv["id"])                              # picked up again from the file
    second = cv.take_turn(conv, "Say that again?", claude(client), today=TODAY, where=where)
    assert second["verified"] is True and second["tools"] == []    # a figure of an earlier turn may be repeated
    assert_append_only(client.requests)                            # same system and tools; history never edited
    last = client.requests[2]
    assert "wants short answers" in last["system"] and "Today is" not in last["system"]
    assert user_texts(last["messages"][-1]) == ["Say that again?"]  # same day: no second data check
    assert last["messages"][:-1] == cv.load(where, conv["id"])["api_messages"][:-2]
    names = {t["name"] for t in last["tools"]}
    assert {"propose_targets", "propose_research", "read_research", "concentration"} <= names
    saved = cv.load(where, conv["id"])
    assert [t["q"] for t in saved["turns"]] == ["What is my net worth?", "Say that again?"]
    assert saved["title"] == "What is my net worth?" and saved["usage"]["input_tokens"] == 3000
    assert saved["cost_usd"] and (where / f"{conv['id']}.json").stat().st_mode & 0o777 == 0o600


def test_a_new_day_brings_a_fresh_data_check_and_the_owners_numbers_may_be_repeated(demo):
    client = FakeClient(Reply(thinking(), text("Noted.")),
                        Reply(thinking("sig-2"), text("With 1,500 a month added, the gap closes sooner.")))
    conv = cv.new(MODEL, "full")
    cv.take_turn(conv, "Hello", claude(client), today=TODAY)
    out = cv.take_turn(conv, "I can add 1,500 a month.", claude(client), today="2026-10-01")
    assert out["verified"] is True                                 # the owner's own number, not an invention
    added = client.requests[1]["messages"][len(conv["api_messages"]) - 3:]
    assert any(t.startswith("Today is 2026-10-01. Data check on 2026-10-01") for m in added for t in user_texts(m)
               if m["role"] == "user")
    assert conv["checked_on"] == "2026-10-01"


def test_an_invented_number_is_still_caught_across_turns(demo):
    client = FakeClient(Reply(thinking(), text("Fine.")),
                        Reply(thinking("sig-2"), text("You will have 412,000 by then.")),
                        Reply(thinking("sig-3"), text("You will have 412,000 by then.")))
    conv = cv.new(MODEL, "full")
    cv.take_turn(conv, "Hi", claude(client), today=TODAY)
    out = cv.take_turn(conv, "How much will I have?", claude(client), today=TODAY)
    assert out["verified"] is False and out["unverified"] == ["412,000"]
    assert "the owner's own words" in user_texts(client.requests[2]["messages"][-1])[0]


def test_a_refused_turn_stays_out_of_the_history_and_notes_wait_for_the_next_turn(demo):
    client = FakeClient(Reply(thinking(), text("Hello.")), Reply(stop="refusal"), Reply(thinking("sig-3"), text("Seen.")))
    conv = cv.new(MODEL, "full")
    cv.take_turn(conv, "Hi", claude(client), today=TODAY)
    kept = list(conv["api_messages"])
    refused = cv.take_turn(conv, "?", claude(client), today=TODAY)
    assert refused["kept"] is False and refused["answer"].startswith("The model declined") and conv["api_messages"] == kept
    cv.add_note(conv, "From the app, not typed by the owner: the owner pressed Store on proposal t1.")
    cv.take_turn(conv, "Did it work?", claude(client), today=TODAY)
    req = client.requests[2]
    assert req["messages"][:len(kept)] == kept                     # continues from the last good turn
    assert [user_texts(m)[0] for m in req["messages"][len(kept):]] == [
        "From the app, not typed by the owner: the owner pressed Store on proposal t1.", "Did it work?"]
    assert conv["notes"] == []


def test_target_bands_are_proposed_never_stored_and_their_numbers_are_traceable(demo):
    seen = []
    rows = [{"dimension": "asset_class", "bucket": "equity", "target": 0.7, "min": 0.6, "max": 0.8},
            {"dimension": "position", "bucket": "*", "max": 0.1}]
    client = FakeClient(
        Reply(thinking(), tool_use("toolu_1", "propose_targets", rows=rows, reason="You chose 70/30."), stop="tool_use"),
        Reply(thinking("sig-2"), text("I have put equity at 70% (band 60% to 80%) in front of you; press Store if it is right.")))
    conv = cv.new(MODEL, "full")
    before = demo.read_bytes()
    out = cv.take_turn(conv, "Let's go with 70/30.", claude(client), on_event=lambda k, v=None: seen.append((k, v)),
                       today=TODAY)
    assert out["verified"] is True and demo.read_bytes() == before                    # nothing written
    prop = conv["proposals"]["t1"]
    assert prop["status"] == "open" and prop["rows"][0] == {"dimension": "asset_class", "bucket": "equity",
                                                            "target": "0.7", "min": "0.6", "max": "0.8"}
    [(kind, shown)] = [e for e in seen if e[0] == "proposal"]
    assert shown["id"] == "t1" and "--dimension='position' --bucket='*' --max='0.1'" in shown["commands"][1]
    assert out["proposals"][0]["id"] == "t1"


@pytest.mark.parametrize("rows, why", [
    ([{"dimension": "asset_class", "bucket": "equity", "min": 0.8, "target": 0.7}], "min must not exceed"),
    ([{"dimension": "asset_class", "bucket": "equity", "target": 1.5}], "between 0 and 1"),
    ([{"dimension": "asset_class", "bucket": "equity"}], "at least one"),
    ([{"dimension": "account", "bucket": "x", "max": 0.1}], "dimension"),
    ([{"dimension": "region", "bucket": "emerging", "max": 0.1}] * 2, "twice"),
    ([], "1 to 12")])
def test_a_badly_shaped_proposal_is_refused(rows, why):
    with pytest.raises(ValueError, match=why):
        cv.check_target_rows(rows)


def test_a_conversation_continues_only_with_its_own_model_and_scope(tmp_path):
    conv = cv.new(MODEL, "investments")
    assert cv.why_closed(conv, MODEL, "investments") is None
    assert "held with claude-opus-5-5" in cv.why_closed(conv, "claude-sonnet-5-5", "investments")
    assert "data scope 'investments'" in cv.why_closed(conv, MODEL, "full")
    conv["turns"] = [{}] * cv.MAX_TURNS
    assert "reached" in cv.why_closed(conv, MODEL, "investments")
    with pytest.raises(ValueError):
        cv.load(tmp_path, "../../data/ledger")                   # only ids of the expected form are opened
    assert cv.listing(tmp_path / "none") == []


def test_cost_is_an_estimate_from_the_price_table():
    usage = {"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_read_tokens": 1_000_000, "cache_write_tokens": 0}
    # by hand: 1M input at 4.00 + 0.1M output at 20.00 + 1M cache reads at 0.20 = 4.00 + 2.00 + 0.20
    assert cv.cost("claude-opus-5-5", usage) == 6.2
    assert cv.cost("some-other-model", usage) is None


# ---------- through the app ----------

@pytest.fixture
def claude_app(tmp_path, monkeypatch):
    from tests.test_app import KEY, TOKEN  # noqa: F401
    from app import server
    import threading
    from tests.fixtures import seed_demo
    ledger = tmp_path / "demo.db"
    seed_demo.build(str(ledger))
    monkeypatch.setenv("CHAT_BACKEND", "claude")
    monkeypatch.setenv("CLAUDE_SCOPE", "full")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    client = FakeClient()
    monkeypatch.setattr(chat, "claude_client", lambda: client)
    httpd, _, _ = server.serve(0, str(ledger), audit=tmp_path / "audit.jsonl", token=TOKEN, launch_key=KEY)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {"port": httpd.server_address[1], "ledger": ledger, "audit": tmp_path / "audit.jsonl", "client": client,
           "where": tmp_path / "conversations"}
    httpd.shutdown()


def test_the_app_holds_a_conversation_and_stores_a_proposal_only_on_the_owners_click(claude_app):
    from tests.test_app import call
    app, client = claude_app, claude_app["client"]
    client.replies += [
        Reply(thinking(), text("Shall we look at your mix?")),
        Reply(thinking("sig-2"), tool_use("toolu_1", "propose_targets", reason="Your choice.",
                                          rows=[{"dimension": "asset_class", "bucket": "equity", "target": 0.7}]), stop="tool_use"),
        Reply(thinking("sig-3"), text("Proposed: equity at 70%. Press Store if it is right.")),
        Reply(thinking("sig-4"), text("Stored, thank you."))]
    status, one = call(app, "/api/ask", {"question": "Let's talk about\ndiversification."})
    assert status == 200 and one["ok"] and one["conversation"] and one["title"] == "Let's talk about diversification."
    conv_id = one["conversation"]
    status, two = call(app, "/api/ask", {"question": "70/30 please", "conversation": conv_id})
    assert two["ok"] and two["proposals"][0]["id"] == "t1" and two["verified"]
    assert client.requests[1]["messages"][0]["content"][0]["text"] == "Let's talk about\ndiversification."
    status, listed = call(app, "/api/conversations")
    assert [c["id"] for c in listed["conversations"]] == [conv_id] and listed["conversations"][0]["turns"] == 2
    # the page asks for the preview, then the owner clicks Store: the rows come from the saved conversation
    args = {"conversation": conv_id, "proposal": "t1"}
    status, preview = call(app, "/api/action", {"action": "targets_batch", "args": args, "preview": True})
    assert status == 200 and preview["summary"].startswith("target asset class / equity: target 0.7")
    assert not app["audit"].exists()
    status, done = call(app, "/api/action", {"action": "targets_batch", "args": args})
    assert status == 200 and done["ok"]
    logged = [json.loads(line) for line in app["audit"].read_text().splitlines()]
    assert [e["stage"] for e in logged] == ["asked", "done"] and logged[0]["action"] == "targets_batch"
    status, again = call(app, "/api/action", {"action": "targets_batch", "args": args})
    assert status == 400 and "already stored" in again["error"]
    status, view = call(app, f"/api/conversation?id={conv_id}")
    assert view["conversation"]["proposals"]["t1"]["status"] == "stored" and view["closed"] is None
    assert "api_messages" not in view["conversation"] and "system" not in view["conversation"]
    status, three = call(app, "/api/ask", {"question": "Done?", "conversation": conv_id})
    sent = [b["text"] for m in client.requests[-1]["messages"][-2:] for b in m["content"] if b.get("type") == "text"]
    assert sent[0].startswith("From the app, not typed by the owner: the owner pressed Store on proposal t1. Stored: target")
    # a closed conversation is refused; a deleted one is gone
    assert call(app, "/api/ask", {"question": "x", "conversation": "20260101T000000-deadbeef"})[1]["error"] == \
        "that conversation was not found"
    assert call(app, "/api/conversation/delete", {"id": conv_id})[0] == 200
    assert call(app, "/api/conversations")[1]["conversations"] == []
    assert call(app, "/api/ask", {"question": "x" * 4001})[0] == 400


# ---------- found in review ----------

def test_a_proposal_does_not_vouch_for_a_number_written_into_its_free_text(demo):
    rows = [{"dimension": "sector", "bucket": "250000", "max": 0.1}]
    client = FakeClient(
        Reply(thinking(), tool_use("toolu_1", "propose_targets", rows=rows, reason="x"), stop="tool_use"),
        Reply(thinking("sig-2"), text("Your net worth is EUR 250,000.")),
        Reply(thinking("sig-3"), text("Your net worth is EUR 250,000.")))
    conv = cv.new(MODEL, "full")
    out = cv.take_turn(conv, "Propose something", claude(client), today=TODAY)
    assert out["verified"] is False and out["unverified"] == ["EUR 250,000"]
    assert "250000" not in conv["numbers"] and "0.1" in conv["numbers"]          # only the bands count


def test_a_cut_off_answer_is_an_error_and_its_proposals_are_withdrawn(demo):
    client = FakeClient(
        Reply(thinking(), tool_use("toolu_1", "propose_targets", reason="x",
                                   rows=[{"dimension": "asset_class", "bucket": "equity", "target": 0.7}]), stop="tool_use"),
        Reply(thinking("sig-2"), text("Equity at 70% because"), stop="max_tokens"))
    conv = cv.new(MODEL, "full")
    out = cv.take_turn(conv, "Propose", claude(client), today=TODAY)
    assert out["kept"] is False and "cut off" in out["error"] and conv["api_messages"] == []
    assert conv["proposals"]["t1"]["status"] == "withdrawn" and out["proposals"][0]["status"] == "withdrawn"


def test_store_waits_for_a_running_answer(claude_app):
    from app import server
    from tests.test_app import call
    app, client = claude_app, claude_app["client"]
    client.replies += [Reply(thinking(), tool_use("toolu_1", "propose_targets", reason="x",
                                                  rows=[{"dimension": "asset_class", "bucket": "equity", "target": 0.7}]),
                             stop="tool_use"),
                       Reply(thinking("sig-2"), text("Proposed."))]
    conv_id = call(app, "/api/ask", {"question": "Propose"})[1]["conversation"]
    lock = server.conversation_lock(conv_id)
    lock.acquire()                                               # as if a turn were running
    try:
        args = {"conversation": conv_id, "proposal": "t1"}
        status, out = call(app, "/api/action", {"action": "targets_batch", "args": args})
        assert status == 400 and "still answering" in out["error"]
    finally:
        lock.release()
    assert not app["audit"].exists()                             # nothing stored, nothing logged
    assert call(app, "/api/action", {"action": "targets_batch", "args": args})[1]["ok"] is True
