#!/usr/bin/env python3
"""Send one plain-text Telegram message through your own bot.

Usage: python tools/send_telegram.py --body-file alert.txt [--dry-run] [--max-parts N]
       echo "text" | python tools/send_telegram.py [--dry-run]
Output: JSON saying what was sent (or would be sent with --dry-run). The bot token is never printed.

The bot and the chat come from TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env and nothing else: there is
no recipient argument. Text is sent as plain text (no Markdown or HTML parsing). Telegram allows 4096
characters per message: longer text is split at paragraph or line breaks into at most --max-parts messages
(default 3) and anything beyond that is cut with a visible "[truncated]" marker and reported.
The message is refused when it contains something that looks like a full IBAN or a 12+ digit account
number, unless --allow-account-numbers is given.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, output_delivery as delivery  # noqa: E402

REQUIRED = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
LIMIT = 4096          # Telegram's limit, counted in UTF-16 code units
TIMEOUT = 30
API = "https://api.telegram.org/bot{token}/sendMessage"


def units(text: str) -> int:
    """Length the way Telegram counts it (an emoji counts as two)."""
    return len(text.encode("utf-16-le")) // 2


def _cut(text: str, limit: int) -> int:
    """Largest index i such that text[:i] fits in `limit` units."""
    if units(text) <= limit:
        return len(text)
    i = min(len(text), limit)
    while units(text[:i]) > limit:
        i -= 1
    return i


def split_message(text: str, limit: int = LIMIT, max_parts: int = 3) -> tuple[list[str], int]:
    """Split into parts of at most `limit` units, preferring paragraph, then line, then word breaks.
    Returns (parts, characters dropped). When the text needs more than `max_parts`, the last part ends
    with a marker saying how much was left out."""
    rest = text.strip()
    parts: list[str] = []
    while rest:
        if units(rest) <= limit:
            parts.append(rest)
            rest = ""
            break
        end = _cut(rest, limit)
        window = rest[:end]
        for sep in ("\n\n", "\n", " "):
            at = window.rfind(sep)
            if at >= end // 2:          # do not produce tiny parts just to hit a break
                end = at
                break
        parts.append(rest[:end].rstrip())
        rest = rest[end:].lstrip()
    if len(parts) <= max_parts:
        return parts, 0
    kept = parts[:max_parts]
    dropped = sum(len(p) for p in parts[max_parts:])
    marker = "\n[truncated: about {n} more characters not sent]"
    room = limit - units(marker.format(n=10 ** 9))
    last = kept[-1]
    if units(last) > room:
        cut = _cut(last, room)
        dropped += len(last) - cut
        last = last[:cut].rstrip()
    kept[-1] = last + marker.format(n=dropped)
    return kept, dropped


def post_part(token: str, chat_id: str, text: str, post=requests.post) -> None:
    """One sendMessage call. Raises RuntimeError with a message that never contains the token."""
    try:
        resp = post(API.format(token=token),
                    json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                    timeout=TIMEOUT)
        ok = resp.status_code == 200 and resp.json().get("ok") is True
        detail = "" if ok else f"HTTP {resp.status_code}: {str(resp.text)[:200]}"
    except Exception as e:  # requests errors quote the URL, which holds the token
        ok, detail = False, f"{type(e).__name__}: {e}"
    if not ok:
        raise RuntimeError(delivery.redact(detail, [token]))


def main(argv: list[str] | None = None, env_path: Path | None = None, post=requests.post) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter   # keep the usage lines as written
    p.add_argument("--body-file", help="text file with the message (default: stdin)")
    p.add_argument("--dry-run", action="store_true", help="print what would be sent; send nothing")
    p.add_argument("--max-parts", type=int, default=3, help="most messages to split a long text into (default 3)")
    p.add_argument("--allow-account-numbers", action="store_true",
                   help="send even if the text contains a full IBAN or long account number")
    args = p.parse_args(argv)
    if args.max_parts < 1:
        db.fail("--max-parts must be at least 1")

    try:
        body = delivery.read_body(args.body_file)
    except OSError as e:
        db.fail(f"cannot read body: {e}")
    if not body.strip():
        db.fail("the message is empty")

    found = delivery.find_account_numbers(body)
    if found and not args.allow_account_numbers:
        db.fail("refused: the message contains something that looks like a full IBAN or account number. "
                "Mask it (last 4 characters) or pass --allow-account-numbers.", found=found, sent=False)

    settings = delivery.load_settings(env_path)
    lacking = delivery.missing(settings, REQUIRED)
    if lacking:
        db.fail(f"missing in .env: {', '.join(lacking)}", sent=False)
    token, chat_id = settings["TELEGRAM_BOT_TOKEN"], settings["TELEGRAM_CHAT_ID"]

    parts, dropped = split_message(body, LIMIT, args.max_parts)
    out = {
        "tool": "send_telegram.py", "dry_run": args.dry_run, "sent": False, "chat_id": chat_id,
        "token_set": True, "parts": len(parts), "part_lengths": [units(x) for x in parts],
        "truncated": dropped > 0, "characters_dropped": dropped, "parts_sent": 0,
        "account_numbers_allowed": found,
    }
    if args.dry_run:
        out["messages"] = parts
        db.emit(out)
        return
    for i, part in enumerate(parts):
        try:
            post_part(token, chat_id, part, post)
        except RuntimeError as e:
            db.fail(f"telegram message not sent (part {i + 1} of {len(parts)}): {e}",
                    sent=False, parts_sent=i)
        out["parts_sent"] = i + 1
    out["sent"] = True
    db.emit(out)


if __name__ == "__main__":
    main()
