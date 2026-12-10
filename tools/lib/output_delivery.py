"""Shared rules for tools that send something off the machine (email, Telegram).

- Settings and recipients are read from the project's .env FILE only. Process environment variables and
  command-line arguments are ignored on purpose, so nothing an agent types can redirect a message.
- Outgoing text is scanned for things that look like a full IBAN or a long account number.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from dotenv import dotenv_values

from .db import ROOT, env_file

ENV_PATH = ROOT / ".env"

# An IBAN written without spaces (any case), or printed in groups of four ("NL00 DEMO 0000 0000 01").
_IBAN = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z]{2}\d{2}[A-Za-z0-9]{11,30}"
    r"|[A-Z]{2}\d{2}(?:[ \u00a0][A-Z0-9]{4}){2,7}(?:[ \u00a0][A-Z0-9]{1,3})?)(?![A-Za-z0-9])")
# 12 or more digits, optionally separated by single spaces or dashes.
_DIGITS = re.compile(r"(?<!\d)\d(?:[  -]?\d){11,}(?!\d)")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?")
IBAN_MIN_DIGITS = 8
_IBAN_ANYWHERE = re.compile(r"[A-Z]{2}\d{2}[A-Z]{4}\d{6,26}")      # country, check digits, bank code, digits
IBAN_COUNTRIES = {"NL", "BE", "DE", "FR", "ES", "IT", "PT", "IE", "LU", "AT", "FI", "EE", "LT", "LV", "GB",
                  "CH", "DK", "SE", "NO", "PL", "CZ", "GR", "MT", "CY", "SK", "SI", "HR", "BG", "RO", "HU"}


def load_settings(env_path: Path | None = None) -> dict[str, str]:
    """Key/value pairs from the .env file itself (empty values dropped). Never reads os.environ."""
    path = Path(env_path) if env_path else env_file()
    if path is None or not path.exists():
        return {}
    values = {k: v.strip() for k, v in dotenv_values(path).items() if v and v.strip()}
    old = sorted(k for k in values if k.startswith("INVESTER_"))       # the project's old name: no longer read
    if old:
        from tools.lib import db
        db.refuse_old_names(path)
    return values


def missing(settings: dict, keys: list[str]) -> list[str]:
    return [k for k in keys if not settings.get(k)]


PRIVATE_NAMES = {".env", "credentials.json", "token.json"}
PRIVATE_DIRS = ("data", "memory")


def refuse_private(path: str | Path) -> str | None:
    """Why this file may not be sent or printed, or None when it may. Secrets and the ledger never leave."""
    p = Path(path).resolve()
    if p.name in PRIVATE_NAMES or p.name.startswith(".env"):
        return f"{p.name} holds secrets and is never sent or printed"
    for d in PRIVATE_DIRS:
        try:
            p.relative_to((ROOT / d).resolve())
            return f"files under {d}/ are private and are never sent"
        except ValueError:
            pass
    return None


def read_body(arg: str | None) -> str:
    """Message text from a file, or from stdin when the argument is '-' or absent."""
    if arg in (None, "-"):
        return sys.stdin.read()
    why = refuse_private(arg)
    if why:
        raise PermissionError(why)
    return Path(arg).read_text(encoding="utf-8")


def _mask(found: str) -> str:
    compact = re.sub(r"[^A-Za-z0-9]", "", found)
    return "*" * (len(compact) - 4) + compact[-4:]


def find_account_numbers(text: str) -> list[dict]:
    """Things in `text` that look like a full IBAN or a 12+ digit account number.

    Returned masked (last four characters only) so the finding itself can be printed safely.
    Dates and timestamps are ignored. A match needs no valid checksum: looking like one is enough.
    """
    hits, seen = [], set()
    # also look at the text with separators removed, so "nl91 abna 0417 1643 00", "NL91-ABNA-0417-1643-00",
    # an IBAN broken over two lines or glued to a word are all found
    squeezed = re.sub(r"(?<=[A-Za-z0-9])[ \u00a0\t.\-\r\n]{1,3}(?=[A-Za-z0-9])", "", _ISO_DATE.sub(" | ", text or ""))
    for m in _IBAN_ANYWHERE.finditer(squeezed.upper()):
        compact = m.group()
        for size in range(min(len(compact), 34), 14, -1):
            cand = compact[:size]
            if sum(ch.isdigit() for ch in cand) >= IBAN_MIN_DIGITS and cand[:2] in IBAN_COUNTRIES:
                if not any(cand in s or s in cand for s in seen):
                    seen.add(cand)
                    hits.append({"kind": "iban", "masked": _mask(cand)})
                break
    for m in _IBAN.finditer(text or ""):
        compact = re.sub(r"[^A-Za-z0-9]", "", m.group())
        if 15 <= len(compact) <= 34 and sum(ch.isdigit() for ch in compact) >= IBAN_MIN_DIGITS:
            if compact.upper() not in seen:
                seen.add(compact.upper())
                hits.append({"kind": "iban", "masked": _mask(compact)})
    without_dates = _ISO_DATE.sub(" | ", text or "")
    for m in _DIGITS.finditer(without_dates):
        digits = re.sub(r"\D", "", m.group())
        if any(digits in s for s in seen):
            continue
        seen.add(digits)
        hits.append({"kind": "account_number", "masked": _mask(digits)})
    return hits


# An IBAN printed in groups, in any case, with spaces, dashes or dots between the groups.
_IBAN_GROUPED = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{2}\d{2}(?:[ \u00a0.\-]{1,2}[A-Za-z0-9]{4}){2,7}(?:[ \u00a0.\-]{1,2}[A-Za-z0-9]{1,3})?"
    r"(?![A-Za-z0-9])")


def mask_account_numbers(text: str) -> str:
    """The same text with every IBAN-like or 12+ digit number reduced to its last four characters."""
    def iban(m: re.Match) -> str:
        compact = re.sub(r"[^A-Za-z0-9]", "", m.group())
        ok = 15 <= len(compact) <= 34 and sum(ch.isdigit() for ch in compact) >= IBAN_MIN_DIGITS
        return _mask(compact) if ok else m.group()

    def grouped(m: re.Match) -> str:
        compact = re.sub(r"[^A-Za-z0-9]", "", m.group()).upper()
        ok = (15 <= len(compact) <= 34 and compact[:2] in IBAN_COUNTRIES
              and sum(ch.isdigit() for ch in compact) >= IBAN_MIN_DIGITS)
        return _mask(compact) if ok else m.group()

    text = _IBAN_GROUPED.sub(grouped, _IBAN.sub(iban, text))
    pieces = re.split(f"({_ISO_DATE.pattern})", text)      # odd pieces are dates: leave them alone
    return "".join(piece if i % 2 else _DIGITS.sub(lambda m: _mask(m.group()), piece)
                   for i, piece in enumerate(pieces))


def redact(text: str, secrets: list[str | None]) -> str:
    """Remove secret values from a message (library errors may quote a URL that holds a token)."""
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text
