#!/usr/bin/env python3
"""Answer a fixed list of commands sent to your own Telegram bot, from your own chat. No model is involved.

Usage:
  python tools/telegram_bot.py poll  [--db PATH]     read new messages once, answer, stop
  python tools/telegram_bot.py serve [--db PATH]     keep listening (long polling) until stopped
  python tools/telegram_bot.py commands              list the commands

OFF unless .env says TELEGRAM_COMMANDS=yes, next to TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
What it does with a message:
  - from any chat other than TELEGRAM_CHAT_ID, and from any group: nothing. No reply, no tool run, not
    even an error. Use the id of your own private chat with the bot.
  - sent before the bot ran for the first time: skipped, so switching it on never answers old messages.
  - from your chat, exactly one of the commands below (nothing after it): runs the matching read-only
    tool and replies with a short text built by code from that tool's result. When the tool did not run,
    or the bot could not read its result, the reply says that the figure is not available.
  - from your chat, anything else: replies with the list of commands. The text is never interpreted,
    never passed to a tool, never shown to a model.
  - from your chat, a message whose reply cannot be built because the bot itself fails, or whose reply
    Telegram refuses as wrong (HTTP 4xx, not "too many requests"): one fixed line with the command and the
    kind of error, never the error's own text, and on to the next message. It is not tried again by itself.
Replies always go to TELEGRAM_CHAT_ID from .env, never to "whoever sent the message". Account numbers are
masked; amounts are included, as in alerts.
  /networth   net worth, assets and liabilities       /change     why net worth changed in the last 30 days
  /runway     months of spending covered by cash      /budget     budgets this month
  /dates      dates in the next 30 days               /freshness  how old each account's data is
  /help       this list
This is an inbound channel: anyone who gets hold of your phone's Telegram can read these figures. That is
why it is off by default and why it can only read.
Output: JSON saying how many messages were seen, answered and ignored (never their text). answer_failed
counts the messages that got that error line instead of an answer; errors counts the replies that could not
be sent, and those are tried again at the next poll.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import digest, send_telegram  # noqa: E402
from tools.lib import db, output_delivery as delivery  # noqa: E402

UPDATES = "https://api.telegram.org/bot{token}/getUpdates"
OFFSET_FILE = db.ROOT / ".tmp" / "telegram_offset"
HELP = ("Commands: /networth /change /runway /budget /dates /freshness /help\n"
        "Anything else is ignored. Figures are built by code from the ledger.")
# Two fixed lines: NO_FIGURE when a command could not read its tool's result, NO_ANSWER when building the reply
# fails in any other way or Telegram refuses it. Each holds the command as COMMANDS spells it and the class of
# the exception (or the HTTP status of the refusal), never the exception's own text: that can hold a figure, a
# path or an account name. NO_FIGURE says what the bot could not do, not whose fault it is: the same exception
# comes from a result of another shape and from a mistake in the bot's own code.
NO_FIGURE = "{command} is not available: the bot could not read the tool's result ({kind})."
NO_ANSWER = ("{command} could not be answered: the bot hit an error ({kind}). "
             "It is not tried again by itself; send it again to retry.")
money = digest.money


def offset_path() -> Path:
    return Path(os.environ.get("PLUTUS_TELEGRAM_OFFSET") or OFFSET_FILE)


def _failed(r: dict, what: str) -> str | None:
    return None if r.get("ok") else f"{what} is not available: {r.get('error', 'the tool did not run')}"


def cmd_networth(db_file: str, today: str) -> str:
    r = digest.run_tool("net_worth.py", ["--as-of", today], db_file)
    if _failed(r, "Net worth"):
        return _failed(r, "Net worth")
    c = r["base_currency"]
    lines = [f"Net worth on {r['as_of']}: {money(r['net_worth'], c)}",
             f"Assets {money(r['assets'], c)}, liabilities {money(r['liabilities'], c)}"]
    if r["stale"]:
        lines.append(f"Out of date: {len(r['stale'])} holding(s); oldest data {min(s['data_date'] for s in r['stale'])}.")
    if not r["complete"]:
        lines.append(f"Incomplete: {len(r['unvalued'])} holding(s) could not be valued and are left out.")
    return "\n".join(lines)


def cmd_change(db_file: str, today: str) -> str:
    start = (date.fromisoformat(today) - timedelta(days=30)).isoformat()
    r = digest.run_tool("net_worth_change.py", ["--from", start, "--to", today], db_file)
    if _failed(r, "The change"):
        return _failed(r, "The change")
    c = r["base_currency"]
    lines = [f"Net worth {start} to {today}: {money(r['change'], c, signed=True)}"]
    lines += [f"  {label}: {money(r['parts'][k], c, signed=True)}" for k, label in digest.PART_LABELS
              if Decimal(str(r["parts"][k])) != 0]      # through str, as money() reads it: a list is no amount
    if not r["complete"]:
        lines.append("Something could not be valued in this period.")
    return "\n".join(lines)


def cmd_runway(db_file: str, today: str) -> str:
    r = digest.run_tool("cashflow.py", ["runway", "--as-of", today], db_file)
    if _failed(r, "Runway"):
        return _failed(r, "Runway")
    c = r["base_currency"]
    if r.get("runway_months") is None:
        return f"Runway on {r['as_of']}: unknown. " + " ".join(r.get("notes", []))[:300]
    return (f"Cash you can reach on {r['as_of']}: {money(r['liquid_cash'], c)}\n"
            f"Average spending {money(r['average_monthly_spending'], c)} a month: covers {r['runway_months']} months")


def cmd_budget(db_file: str, today: str) -> str:
    r = digest.run_tool("budget.py", ["status", "--as-of", today], db_file)
    if _failed(r, "Budgets"):
        return _failed(r, "Budgets")
    if not r["budgets"]:
        return "No budgets are stored."
    c = r["base_currency"]
    lines = [f"Budgets {r['month']}, spending to {r['as_of']}:"]
    for b in r["budgets"]:
        state = f"over by {money(b['over_by'], c)}" if b["over_budget"] else f"{money(b['left'], c)} left"
        lines.append(f"  {b['category']}: {money(b['spent'], c)} of {money(b['monthly_limit'], c)}, {state}")
    return "\n".join(lines)


def cmd_dates(db_file: str, today: str) -> str:
    r = digest.run_tool("dates.py", ["list", "--within", "30", "--as-of", today], db_file)
    if _failed(r, "Dates"):
        return _failed(r, "Dates")
    lines = [f"{it['date']}: {it['name']} (in {it['days_until']} days)" for it in r["due"]]
    lines += [f"PASSED {it['date']}: {it['name']}" for it in r["overdue"]]
    return "\n".join(lines) or "Nothing dated in the next 30 days."


def cmd_freshness(db_file: str, today: str) -> str:
    r = digest.run_tool("data_quality.py", ["--as-of", today], db_file)
    if _failed(r, "Freshness"):
        return _failed(r, "Freshness")
    lines = [f"Data on {r['as_of']} ({r['status']}):"]
    for a in r["accounts"]:
        last = a["last_balance_date"] or a["last_position_date"] or "no data"
        lines.append(f"  {a['account']}: {last}" + (" OUT OF DATE" if a["stale"] else ""))
    return "\n".join(lines)


COMMANDS = {"/networth": cmd_networth, "/change": cmd_change, "/runway": cmd_runway, "/budget": cmd_budget,
            "/dates": cmd_dates, "/freshness": cmd_freshness, "/help": lambda db_file, today: HELP}


def command_of(text) -> str | None:
    """The command a message is, spelled as in COMMANDS, or None. Case and spaces around it are forgiven."""
    word = text.strip().lower() if isinstance(text, str) else ""
    return word if word in COMMANDS else None


def answer(text, db_file: str, today: str) -> str:
    """The reply to one message from the owner. Only an exact command runs anything. When the tool's result
    lacks a field the reply is built from, or an amount or list in it cannot be read as one, the whole reply
    says the figure is not available: no exception for that. A word or a date is not checked, nor whether
    an amount is a real number ("NaN" reads as an amount): those are shown as the tool gave them."""
    command = command_of(text)
    handler = COMMANDS.get(command)
    try:
        reply = handler(db_file, today) if handler else HELP
    except (LookupError, TypeError, ArithmeticError) as e:      # what reading a result of another shape raises
        reply = NO_FIGURE.format(command=command, kind=type(e).__name__)
    return delivery.mask_account_numbers(reply)


def get_updates(token: str, offset: int | None, wait: int, get) -> list[dict]:
    params = {"timeout": wait, "allowed_updates": '["message"]'}
    if offset is not None:
        params["offset"] = offset
    try:
        r = get(UPDATES.format(token=token), params=params, timeout=wait + 20)
        data = r.json()
    except Exception as e:  # noqa: BLE001 - the token must never reach an error text
        raise RuntimeError(f"could not reach Telegram: {type(e).__name__}") from None
    if not isinstance(data, dict) or not data.get("ok"):
        text = str(data.get("description", "") if isinstance(data, dict) else "")[:120]
        raise RuntimeError("Telegram refused the request: " + delivery.redact(text, [token]))
    result = data.get("result")
    return result if isinstance(result, list) else []


def save_offset(offset: int) -> None:
    path = offset_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(offset))


def send(token: str, chat: str, parts: list[str], post) -> int | None:
    """Send the parts of one reply, always to the chat from .env. None when every part arrived. The HTTP status
    when Telegram got a part and said no to it (4xx, but not 429: that means "later"): it would say no to the
    same part at every poll. Raises when a part did not get through, which the next poll can cure."""
    status = None

    def watched(*a, **kw):                            # post_part tells a failure in words; this keeps the number
        nonlocal status
        resp = post(*a, **kw)
        status = resp.status_code
        return resp

    for part in parts:
        status = None
        try:
            send_telegram.post_part(token, chat, part, post=watched)
        except RuntimeError:
            if isinstance(status, int) and 400 <= status < 500 and status != 429:
                return status
            raise
    return None


def run_once(db_file: str, settings: dict, wait: int = 0, get=None, post=None, today: str | None = None) -> dict:
    """Read new messages and answer them one by one. The position is saved after every message, so an
    interruption never answers a message twice. Two things can go wrong with a message and they are kept
    apart. A reply that could not be built gets one fixed line instead and the batch goes on: the same
    failure would come back at every poll, and waiting for it would keep every later message unanswered.
    A reply Telegram refuses is treated the same way, as long as Telegram does take the fixed line.
    A reply that could not be sent stops the batch, so that message is tried again on the next run
    instead of being dropped."""
    import requests
    get, post = get or requests.get, post or requests.post
    token, chat = settings["TELEGRAM_BOT_TOKEN"], str(settings["TELEGRAM_CHAT_ID"])
    try:
        offset = int(offset_path().read_text().strip())
    except (OSError, ValueError):
        offset = None
    out = {"seen": 0, "answered": 0, "ignored_other_chats": 0, "not_a_command": 0, "answer_failed": 0, "errors": 0}
    updates = get_updates(token, offset, wait, get)
    if offset is None:
        # first run: whatever was sent before the bot was switched on is skipped, not answered in a burst
        ids = [u["update_id"] for u in updates if isinstance(u, dict) and type(u.get("update_id")) is int]
        save_offset(max(ids) + 1 if ids else 0)
        out["skipped_backlog"] = len(updates)
        return out
    for u in updates:
        if not isinstance(u, dict) or type(u.get("update_id")) is not int:
            continue                                  # not an update: nothing to answer, nothing to advance
        out["seen"] += 1
        msg = u.get("message") if isinstance(u.get("message"), dict) else {}
        where = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        mine = str(where.get("id")) == chat and not isinstance(where.get("id"), bool) \
            and where.get("type") in (None, "private")      # a group is never the owner's chat
        if not mine:
            out["ignored_other_chats"] += 1
            save_offset(u["update_id"] + 1)
            continue
        text = msg.get("text")
        command = command_of(text)
        try:
            parts = send_telegram.split_message(answer(text, db_file, today or db.today()))[0]
            if not parts:                             # nothing to send would count as answered and say nothing
                raise ValueError("empty reply")
            counted = "answered" if command else "not_a_command"
        except Exception as e:  # noqa: BLE001 - one message that cannot be answered must not stop the rest
            parts = [NO_ANSWER.format(command=command or "That message", kind=type(e).__name__)]
            counted = "answer_failed"
        try:
            refused = send(token, chat, parts, post)
            if refused:
                # a no to this reply comes back at every poll, like a reply that cannot be built: the fixed line
                # takes its place. The position moves only when that line arrives, so a no to everything waits.
                parts = [NO_ANSWER.format(command=command or "That message", kind=f"HTTP {refused}")]
                counted = "answer_failed"
                refused = send(token, chat, parts, post)
            waits = bool(refused)
        except Exception:  # noqa: BLE001 - not sent: leave the position so this message is tried again
            waits = True
        if waits:
            out["errors"] += 1
            break
        out[counted] += 1
        save_offset(u["update_id"] + 1)
    return out


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("cmd", choices=("poll", "serve", "commands"))
    args = p.parse_args(argv)
    if args.cmd == "commands":
        db.emit({"commands": sorted(COMMANDS), "help": HELP})
        return
    settings = delivery.load_settings()
    if (settings.get("TELEGRAM_COMMANDS") or "").strip().lower() not in ("yes", "true", "1", "on"):
        db.fail("the command bot is off: set TELEGRAM_COMMANDS=yes in .env to switch it on")
    missing = delivery.missing(settings, ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"])
    if missing:
        db.fail("missing in .env: " + ", ".join(missing))
    db_file = str(db.db_path(args.db))
    if not Path(db_file).is_file():
        db.fail(f"ledger not found at {db_file}")
    if args.cmd == "poll":
        try:
            db.emit({"command": "poll", **run_once(db_file, settings)})
        except RuntimeError as e:
            db.fail(str(e))
        return
    while True:                                   # serve: one long poll after another; errors wait and retry
        try:
            # only a reply that was not sent waits: its message is still first in line, so the next poll
            # comes back at once. After answer_failed the position has moved on and the long poll is the pause.
            if run_once(db_file, settings, wait=50)["errors"]:
                time.sleep(30)
        except Exception:  # noqa: BLE001 - a listener that stops on one odd answer is no listener
            time.sleep(30)


if __name__ == "__main__":
    main()
