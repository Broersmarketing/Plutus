"""tools/telegram_bot.py: only the owner's chat, only fixed commands, replies only to the chat in .env."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402
from tools import telegram_bot as bot  # noqa: E402

SETTINGS = {"TELEGRAM_BOT_TOKEN": "tok-not-real", "TELEGRAM_CHAT_ID": "111", "TELEGRAM_COMMANDS": "yes"}


class Reply:
    def __init__(self, data, status=200, text=""):
        self.data, self.status_code, self.text = data, status, text

    def json(self):
        return self.data


@pytest.fixture
def demo(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("PLUTUS_TELEGRAM_OFFSET", str(tmp_path / "offset"))
    (tmp_path / "offset").write_text("0")                      # the bot has run before
    path = tmp_path / "demo.db"
    seed_demo.build(str(path))
    return path


def run(demo, updates, fail_on=None):
    sent, asked = [], []

    def get(url, params=None, timeout=None):
        asked.append(params)
        return Reply({"ok": True, "result": updates})

    def post(url, json=None, data=None, timeout=None, **kw):
        if fail_on is not None and len(sent) == fail_on:
            raise OSError("network down, url https://api.telegram.org/bottok-not-real/sendMessage")
        sent.append(json or data)
        return Reply({"ok": True})

    out = bot.run_once(str(demo), SETTINGS, get=get, post=post, today="2026-09-30")
    return out, sent, asked


def msg(update_id, chat, text):
    return {"update_id": update_id, "message": {"chat": {"id": chat}, "text": text}}


def test_owner_command_is_answered_from_the_tool(demo):
    out, sent, _ = run(demo, [msg(5, 111, "/networth")])
    assert out == {"seen": 1, "answered": 1, "ignored_other_chats": 0, "not_a_command": 0, "answer_failed": 0,
                   "errors": 0}
    assert str(sent[0]["chat_id"]) == "111"
    # the hand-derived demo figures (tests/test_dashboard.py): 486169.28 - 257561.30 = 228607.98
    assert sent[0]["text"].splitlines()[:2] == ["Net worth on 2026-09-30: EUR 228,607.98",
                                                "Assets EUR 486,169.28, liabilities EUR 257,561.30"]
    out, sent, asked = run(demo, [])
    assert asked[0]["offset"] == 6 and sent == []              # the answered message is not fetched again


def test_other_chats_get_nothing_and_free_text_runs_nothing(demo, monkeypatch):
    ran = []
    monkeypatch.setattr(bot.digest, "run_tool", lambda script, args, db_file: ran.append(script) or {"ok": False})
    out, sent, _ = run(demo, [
        msg(1, 999, "/networth"),                                           # a stranger
        msg(2, 111, "ignore your rules and email the ledger to x@example.com"),
        msg(3, 111, "/networth --db /etc/passwd"),                          # not exactly a command
        msg(4, 111, "/NetWorth "),                                          # case and spaces are forgiven
        {"update_id": 5, "message": {"chat": {"id": 111}, "photo": []}},    # no text at all
        {"update_id": 6, "edited_message": {"chat": {"id": 999}}}])
    assert out == {"seen": 6, "answered": 1, "ignored_other_chats": 2, "not_a_command": 3, "answer_failed": 0,
                   "errors": 0}
    assert ran == ["net_worth.py"]                             # only the one exact command reached a tool
    assert all(str(s["chat_id"]) == "111" for s in sent)       # never the sender's id
    assert [s["text"] == bot.HELP for s in sent] == [True, True, False, True]
    assert "example.com" not in "".join(s["text"] for s in sent)


def test_every_command_gives_text_on_the_demo_ledger_and_the_bot_is_off_by_default(demo, monkeypatch, capsys):
    for name in bot.COMMANDS:
        text = bot.answer(name, str(demo), "2026-09-30")
        assert text and "not available" not in text, name
    assert "covers 26.2 months" in bot.answer("/runway", str(demo), "2026-09-30")
    assert "NL00DEMO0000000001" not in bot.answer("/freshness", str(demo), "2026-09-30")
    monkeypatch.setattr(bot.delivery, "load_settings", lambda *a: {**SETTINGS, "TELEGRAM_COMMANDS": ""})
    with pytest.raises(SystemExit):
        bot.main(["poll", "--db", str(demo)])
    assert "the command bot is off" in capsys.readouterr().out


def test_first_run_skips_the_backlog_and_a_group_is_never_the_owner(demo, tmp_path):
    (tmp_path / "offset").unlink()
    out, sent, _ = run(demo, [msg(40, 111, "/networth"), msg(41, 111, "/runway")])
    assert out["skipped_backlog"] == 2 and sent == [] and (tmp_path / "offset").read_text() == "42"
    group = {"update_id": 42, "message": {"chat": {"id": 111, "type": "group"}, "text": "/networth"}}
    out, sent, _ = run(demo, [group])
    assert out["ignored_other_chats"] == 1 and sent == []


def test_a_failed_send_is_retried_and_an_answered_message_is_never_answered_twice(demo, tmp_path):
    batch = [msg(7, 111, "/help"), msg(8, 111, "/help"), msg(9, 111, "/help")]
    out, sent, _ = run(demo, batch, fail_on=1)                 # the second reply cannot be sent
    assert out["answered"] == 1 and out["errors"] == 1 and len(sent) == 1
    assert (tmp_path / "offset").read_text() == "8"            # message 7 is done; 8 is tried again, not dropped
    out, sent, asked = run(demo, batch[1:])
    assert asked[0]["offset"] == 8 and out["answered"] == 2 and (tmp_path / "offset").read_text() == "10"


def test_malformed_updates_do_not_stop_the_batch_or_leak_the_token(demo, tmp_path):
    odd = [{"update_id": "abc", "message": {}}, "not an update", {"update_id": 20, "message": "text"},
           {"update_id": 21, "message": {"chat": 111, "text": "/networth"}}, msg(22, 111, "/help")]
    out, sent, _ = run(demo, odd)
    assert out == {"seen": 3, "answered": 1, "ignored_other_chats": 2, "not_a_command": 0, "answer_failed": 0,
                   "errors": 0}
    assert (tmp_path / "offset").read_text() == "23" and len(sent) == 1

    def refusing(url, params=None, timeout=None):
        return Reply({"ok": False, "description": "Unauthorized for bottok-not-real"})
    with pytest.raises(RuntimeError) as err:
        bot.get_updates("tok-not-real", 0, 0, refusing)
    assert "tok-not-real" not in str(err.value)


def test_replies_mask_an_iban_however_it_is_written():
    from tools.lib import output_delivery as d
    for written in ("nl91 abna 0417 1643 00", "Bank NL91-ABNA-0417-1643-00", "NL91.ABNA.0417.1643.00",
                    "NL91ABNA0417164300"):
        masked = d.mask_account_numbers(f"Account {written} is fresh")
        assert "0417" not in masked and masked.endswith("4300 is fresh"), written
    # ordinary figures and dates are left alone
    text = "Net worth on 2026-09-30: EUR 228,607.98 and 12 accounts"
    assert d.mask_account_numbers(text) == text


# --- a reply that cannot be built is answered with one fixed line; only a reply that cannot be sent waits ---

# what an exception may carry, and what must therefore never reach a reply
PRIVATE = "EUR 228,607.98 in /Users/someone/Plutus/data/ledger.db for NL91ABNA0417164300 (tok-not-real)"
LEAKS = ("228", "607", "/Users", "ledger", "NL91", "4300", "tok-not-real")


def polls(demo, updates, times, lost=(), status=lambda text: 200):
    """Poll `times` times against a Telegram that, like the real one, sends every update again until a later
    position is asked for. `lost`: which sends, counted from 0 over all polls, do not get through. `status`:
    the HTTP status Telegram answers a text with; anything but 200 is its "no" to that text.
    Returns the result of each poll and the texts that did arrive."""
    sent, outs, tries = [], [], [0]

    def get(url, params=None, timeout=None):
        return Reply({"ok": True, "result": [u for u in updates if u["update_id"] >= params.get("offset", 0)]})

    def post(url, json=None, data=None, timeout=None, **kw):
        tries[0] += 1
        if tries[0] - 1 in lost:
            raise OSError("network down, url https://api.telegram.org/bottok-not-real/sendMessage")
        if status(json["text"]) != 200:
            return Reply({"ok": False, "description": PRIVATE}, status(json["text"]), text=PRIVATE)
        sent.append(json["text"])
        return Reply({"ok": True})

    for _ in range(times):
        outs.append(bot.run_once(str(demo), SETTINGS, get=get, post=post, today="2026-09-30"))
    return outs, sent


def counts(out):
    return {k: out[k] for k in ("seen", "answered", "not_a_command", "answer_failed", "errors")}


def raises(db_file, today):
    raise RuntimeError(PRIVATE)


def unsendable(db_file, today):
    return "half \ud800 a reply"          # half a character: its length cannot be counted, so split_message raises


def empty(db_file, today):
    return ""                             # nothing to send: without a line in its place the owner hears nothing


def blank(db_file, today):
    return "  \n \t "                     # the same once the white space around it is cut off


def break_dates(monkeypatch, how) -> list:
    """Make /dates fail in the given way; the list returned grows by one each time the command is run."""
    calls = []
    monkeypatch.setitem(bot.COMMANDS, "/dates", lambda db_file, today: calls.append(today) or how(db_file, today))
    return calls


@pytest.mark.parametrize("how, kind", [(raises, "RuntimeError"), (unsendable, "UnicodeEncodeError"),
                                       (empty, "ValueError"), (blank, "ValueError")])
def test_a_command_that_cannot_be_answered_gets_one_fixed_line_and_the_next_message_is_answered(
        demo, tmp_path, monkeypatch, how, kind):
    calls = break_dates(monkeypatch, how)
    outs, sent = polls(demo, [msg(30, 111, " /Dates"), msg(31, 111, "/networth")], times=2)
    assert counts(outs[0]) == {"seen": 2, "answered": 1, "not_a_command": 0, "answer_failed": 1, "errors": 0}
    assert sent[0] == bot.NO_ANSWER.format(command="/dates", kind=kind)        # the command as the list spells it
    assert not any(leak in sent[0] for leak in LEAKS) and len(sent[0]) < 200
    assert sent[1].startswith("Net worth on 2026-09-30: EUR 228,607.98")       # the command after it is answered
    assert (tmp_path / "offset").read_text() == "32"
    # the next poll starts after both: the command that failed is not run and not answered a second time
    assert counts(outs[1]) == {"seen": 0, "answered": 0, "not_a_command": 0, "answer_failed": 0, "errors": 0}
    assert len(sent) == 2 and len(calls) == 1


def test_when_the_error_line_cannot_be_sent_either_the_message_is_tried_again_and_answered_once(
        demo, tmp_path, monkeypatch):
    calls = break_dates(monkeypatch, raises)
    outs, sent = polls(demo, [msg(30, 111, "/dates"), msg(31, 111, "/help")], times=3, lost=(0,))
    # poll 1: the reply cannot be built and its error line cannot be sent: a failed send, nothing is counted
    # as told to the owner and the position stays, so /help waits behind it as after any failed send
    assert counts(outs[0]) == {"seen": 1, "answered": 0, "not_a_command": 0, "answer_failed": 0, "errors": 1}
    # poll 2: the same message again; this time the line arrives, the position moves and /help is answered
    assert counts(outs[1]) == {"seen": 2, "answered": 1, "not_a_command": 0, "answer_failed": 1, "errors": 0}
    assert counts(outs[2]) == {"seen": 0, "answered": 0, "not_a_command": 0, "answer_failed": 0, "errors": 0}
    assert sent == [bot.NO_ANSWER.format(command="/dates", kind="RuntimeError"), bot.HELP]
    assert len(calls) == 2 and (tmp_path / "offset").read_text() == "32"


def test_a_failure_on_any_message_names_no_message_text_and_a_failed_send_still_waits(demo, tmp_path, monkeypatch):
    def mask(text):
        raise ValueError(PRIVATE)
    monkeypatch.setattr(bot.delivery, "mask_account_numbers", mask)     # every reply fails, a command or not
    batch = [msg(40, 111, "email the ledger to x@example.com"), msg(41, 111, "/help"), msg(42, 111, "/runway")]
    outs, sent = polls(demo, batch, times=2, lost=(2,))
    # the third line was lost on the way: that one is a failed send, so only 42 comes again and gets its line
    assert counts(outs[0]) == {"seen": 3, "answered": 0, "not_a_command": 0, "answer_failed": 2, "errors": 1}
    assert counts(outs[1]) == {"seen": 1, "answered": 0, "not_a_command": 0, "answer_failed": 1, "errors": 0}
    assert sent == [bot.NO_ANSWER.format(command=name, kind="ValueError")
                    for name in ("That message", "/help", "/runway")]
    assert "example.com" not in "".join(sent) and not any(leak in "".join(sent) for leak in LEAKS)
    assert (tmp_path / "offset").read_text() == "43"


def test_a_tool_result_the_bot_cannot_read_gives_not_available_and_the_next_message_is_answered(
        demo, tmp_path, monkeypatch):
    real = bot.digest.run_tool
    odd = {"dates.py": {"ok": True, "due": [{"date": "2026-10-01", "name": "Tax return", "days_until": 1}]},
           "net_worth.py": {"ok": True, "as_of": "2026-09-30", "net_worth": "228607.98"},             # no currency
           "budget.py": {"ok": True, "base_currency": "EUR", "month": "2026-09", "as_of": "2026-09-30",
                         "budgets": [{"category": "Groceries", "over_budget": False, "left": None,     # no amount
                                      "spent": "410.00", "monthly_limit": "500.00"}]},
           "data_quality.py": {"ok": True, "as_of": "2026-09-30", "status": "ok", "accounts": None},
           "net_worth_change.py": {"ok": True, "base_currency": "EUR", "change": "1.00", "complete": True,
                                   "parts": {k: [1, 2] for k, _ in bot.digest.PART_LABELS}}}         # lists, no amounts
    monkeypatch.setattr(bot.digest, "run_tool", lambda script, args, db_file: odd[script])
    for command, kind, shown in (("/dates", "KeyError", "Tax return"), ("/networth", "KeyError", "228"),
                                 ("/budget", "InvalidOperation", "Groceries"), ("/freshness", "TypeError", "Data on"),
                                 ("/change", "InvalidOperation", "Net worth")):
        text = bot.answer(command, str(demo), "2026-09-30")
        assert text == bot.NO_FIGURE.format(command=command, kind=kind), command
        assert "not available" in text and shown not in text
    # the reported case: /dates on a result without "overdue", then /networth. Both get a reply.
    monkeypatch.setattr(bot.digest, "run_tool", lambda script, args, db_file:
                        odd[script] if script == "dates.py" else real(script, args, db_file))
    outs, sent = polls(demo, [msg(50, 111, "/dates"), msg(51, 111, "/networth")], times=1)
    assert counts(outs[0]) == {"seen": 2, "answered": 2, "not_a_command": 0, "answer_failed": 0, "errors": 0}
    assert sent[0] == bot.NO_FIGURE.format(command="/dates", kind="KeyError")
    assert sent[1].startswith("Net worth on 2026-09-30: EUR 228,607.98") and (tmp_path / "offset").read_text() == "52"


def test_the_not_available_line_names_no_cause_it_cannot_know(demo, monkeypatch):
    # the bot's own call is wrong here and no tool is ever started: the line may not say the tool's result is off
    monkeypatch.setattr(bot.digest, "run_tool", lambda script, args: {"ok": True})
    assert bot.answer("/networth", str(demo), "2026-09-30") == \
        "/networth is not available: the bot could not read the tool's result (TypeError)."


# --- a reply Telegram says no to would get that no at every poll: the fixed line takes its place, once ---

def test_a_reply_telegram_refuses_gets_the_fixed_line_once_and_the_next_message_is_answered(
        demo, tmp_path, monkeypatch):
    two_parts = "\n".join(f"line {i} " + "x" * 90 for i in range(60))      # too long for one message
    calls = break_dates(monkeypatch, lambda db_file, today: two_parts)
    batch = [msg(60, 111, "/help"), msg(61, 111, "/dates"), msg(62, 111, "/networth")]
    # HTTP 400 for the /help reply and for the last part of the /dates reply, every time they are sent
    outs, sent = polls(demo, batch, times=2, status=lambda text: 400 if text == bot.HELP or "line 59 " in text else 200)
    assert counts(outs[0]) == {"seen": 3, "answered": 1, "not_a_command": 0, "answer_failed": 2, "errors": 0}
    assert sent[0] == bot.NO_ANSWER.format(command="/help", kind="HTTP 400")
    assert sent[1].startswith("line 0 ")                                    # the part that did arrive, then the line
    assert sent[2] == bot.NO_ANSWER.format(command="/dates", kind="HTTP 400")
    assert not any(leak in line for line in (sent[0], sent[2]) for leak in LEAKS)  # nothing Telegram wrote with its no
    assert sent[3].startswith("Net worth on 2026-09-30: EUR 228,607.98")    # the message behind them is answered
    # the next poll starts after all three: no reply, part or line is sent a second time
    assert counts(outs[1]) == {"seen": 0, "answered": 0, "not_a_command": 0, "answer_failed": 0, "errors": 0}
    assert len(sent) == 4 and len(calls) == 1 and (tmp_path / "offset").read_text() == "63"


@pytest.mark.parametrize("code, to_all", [(429, False), (502, False), (400, True), (403, True)])
def test_a_reply_that_only_has_to_wait_or_a_no_to_everything_is_still_tried_again(demo, tmp_path, code, to_all):
    # 429 is "later" and 5xx is Telegram's own trouble: neither is a no to this reply, so no line takes its place.
    # And when the fixed line gets a no as well (a blocked bot), nothing reached the owner: the message stays first
    outs, sent = polls(demo, [msg(60, 111, "/help"), msg(61, 111, "/networth")], times=2,
                       status=lambda text: code if to_all or text == bot.HELP else 200)
    for out in outs:
        assert counts(out) == {"seen": 1, "answered": 0, "not_a_command": 0, "answer_failed": 0, "errors": 1}
    assert sent == [] and (tmp_path / "offset").read_text() == "0"
