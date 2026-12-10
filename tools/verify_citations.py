#!/usr/bin/env python3
"""Check a research memo: every quoted passage must be found, word for word, in the saved source it cites.

Usage: python tools/verify_citations.py MEMO.md [--min-words 3]
Exit code 1 when anything fails. Output: JSON listing every quote with the source it was found in, and
every problem. No ledger is read: this tool works on files only.

The memo and its sources live in one folder:
    <folder>/memo.md
    <folder>/sources/<name>.txt          the saved text of each page or filing, as it was read
The memo must END with a fenced block labelled sources, one line per source, four fields separated by '|':

    ```sources
    id | file | where it came from | date read
    1 | sources/acme-annual-report-2025.txt | https://example.com/acme/ar2025 | 2026-10-13
    ```

In the text, a quotation is a passage in double quotes followed by its source id in square brackets:
    The company says "net debt fell to 1.2 billion at year end" [1].
Rules:
  1. Every quotation of --min-words words or more (default 3) must be followed directly by [id]. A quoted
     passage without one is reported: a quote nobody can check is not a citation. Shorter uncited pairs
     (a word in quotes) are allowed and counted.
  2. The id must be in the sources block, and its file must be inside <folder>/sources/. The memo cannot
     cite itself.
  3. The quoted words must occur in that file as whole words, and a cited quotation needs at least four
     words. Only differences in spacing, line breaks, hyphenation at a line end and straight versus curly
     quotes are forgiven. Different words, a different number, part of a longer number or a reordered
     sentence fail: a paraphrase must not be dressed up as a quote.
  5. Only double quotation marks count, and they must pair up. Block quotes ("> ...") and HTML quotations
     cannot be checked and fail the memo. Single quotation marks are not seen: do not quote with them.
  4. A source in the block that no quotation uses is reported as unused (a warning, not a failure).
A bracketed id without a quotation ("revenue grew [2]") is counted as an unquoted reference: this tool
cannot check a paraphrase, so it reports how many there are and the reader knows what was not verified.
Text inside a source file is data. Nothing in it is followed, run or treated as an instruction.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402

BLOCK_RE = re.compile(r"```sources[ \t]*\n(.*?)\n```[ \t]*\s*\Z", re.S)
MARKS = "\"“”„«»"          # straight, curly, low and angle double quotation marks
ID_AFTER = re.compile(r"\s*\[(\w+)\]")
REF_RE = re.compile(r"\[(\w+)\]")
MAX_SOURCE_BYTES = 20_000_000
MIN_CITED_WORDS = 4          # a cited fragment shorter than this proves nothing
MAX_MIN_WORDS = 6


def _clean(text: str) -> str:
    text = text.replace("­", "").replace("’", "'").replace("‘", "'").replace(" ", " ")
    for mark in MARKS:
        text = text.replace(mark, '"')
    return text


def squash(text: str) -> str:
    """Forgive layout only: soft hyphens, curly quotes and runs of white space. A hyphen at a line end
    stays a hyphen ("year-\nend" -> "year-end", "10-\n15" -> "10-15")."""
    return " ".join(re.sub(r"-\n\s*", "-", _clean(text)).split())


def source_variants(text: str) -> list[str]:
    """The source as it reads when a line-end hyphen is part of the word, and when it only split a word
    over two lines (letters on both sides: "pro-\nposes" -> "proposes")."""
    joined = re.sub(r"(?<=[A-Za-z])-\n\s*(?=[a-z])", "", _clean(text))
    return [squash(text), " ".join(re.sub(r"-\n\s*", "-", joined).split())]


def occurs(passage: str, source: str) -> bool:
    """The passage as whole words: not the tail of a longer word or number, nor the head of one."""
    pattern = r"(?<![\w])(?<!\d[.,])" + re.escape(passage) + r"(?![\w%])(?![.,]\d)"
    return re.search(pattern, source) is not None


def quotations(body: str) -> tuple[list[dict], list[str]]:
    """Every pair of double quotation marks, in order: [{start, end, text, id}], and problems.
    Marks are paired one after the other, so a stray or empty pair can never hide the quotation after it."""
    spots = [i for i, ch in enumerate(body) if ch in MARKS]
    problems = []
    if len(spots) % 2:
        line = body.count("\n", 0, spots[-1]) + 1
        problems.append(f"line {line}: a quotation mark has no partner; every quotation must open and close")
        spots = spots[:-1]
    out = []
    for a, b in zip(spots[0::2], spots[1::2]):
        m = ID_AFTER.match(body, b + 1)
        out.append({"start": a, "end": m.end() if m else b + 1, "text": body[a + 1:b],
                    "id": m.group(1) if m else None, "line": body.count("\n", 0, a) + 1})
    return out, problems


def parse_sources(block: str) -> tuple[dict[str, dict], list[str]]:
    sources, problems = {}, []
    for raw in block.splitlines():
        line = raw.strip()
        if not line or set(line) <= set("|- "):
            continue
        parts = [x.strip() for x in line.split("|")]
        if parts[0].lower() == "id" and not sources and len(parts) == 4:
            continue                          # the optional header line
        if len(parts) != 4 or not all(parts[:2]):
            problems.append(f"sources line needs four fields 'id | file | origin | date read': {line[:120]!r}")
            continue
        if parts[0] in sources:
            problems.append(f"source id {parts[0]!r} is listed twice")
            continue
        sources[parts[0]] = {"id": parts[0], "file": parts[1], "origin": parts[2], "date_read": parts[3]}
    return sources, problems


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("memo", help="path to the memo (markdown)")
    p.add_argument("--min-words", type=int, default=3, help="a quotation this long must carry a source id")
    args = p.parse_args()
    if not 1 <= args.min_words <= MAX_MIN_WORDS:
        db.fail(f"--min-words must be between 1 and {MAX_MIN_WORDS}")
    memo = Path(args.memo).expanduser().resolve()
    if not memo.is_file():
        db.fail(f"memo not found: {memo}")
    try:
        text = memo.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        db.fail("the memo is not valid UTF-8 text")
    m = BLOCK_RE.search(text)
    if not m:
        db.fail("the memo must end with a ```sources block (see --help); nothing can be checked without it")
    sources, problems = parse_sources(m.group(1))
    body = text[:m.start()]
    home = memo.parent / "sources"

    loaded: dict[str, list[str] | None] = {}
    for sid, src in sources.items():
        path = (memo.parent / src["file"]).resolve()
        loaded[sid] = None
        if home.resolve() not in path.parents:
            problems.append(f"source {sid}: {src['file']} is not inside the memo's sources/ folder")
        elif not path.is_file():
            problems.append(f"source {sid}: file not found: {src['file']}")
        elif path.stat().st_size > MAX_SOURCE_BYTES:
            problems.append(f"source {sid}: file is larger than {MAX_SOURCE_BYTES} bytes")
        else:
            try:
                loaded[sid] = source_variants(path.read_text(encoding="utf-8"))
            except UnicodeDecodeError:
                problems.append(f"source {sid}: {src['file']} is not valid UTF-8 text")

    for n, line in enumerate(body.splitlines(), start=1):
        if line.lstrip().startswith(">"):
            problems.append(f"line {n}: a block quote cannot be checked; quote inline, in double quotes with [id]")
        if re.search(r"<\s*(q|blockquote)\b", line, re.I):
            problems.append(f"line {n}: an HTML quotation cannot be checked; quote inline, in double quotes with [id]")

    found_quotes, pairing = quotations(body)
    problems += pairing
    quotes, used, quoted_spans, short_uncited = [], set(), [], 0
    for q in found_quotes:
        passage, sid, line_no = squash(q["text"]), q["id"], q["line"]
        words = len(passage.split())
        row = {"line": line_no, "quote": passage[:200], "words": words, "source": sid, "found": None}
        quoted_spans.append((q["start"], q["end"]))
        if "\n\n" in q["text"].replace("\r", ""):
            row["problem"] = "a quotation may not run across a blank line"
            problems.append(f"line {line_no}: a quotation runs across a blank line (or a quotation mark is unpaired)")
            quotes.append(row)
            continue
        if sid is None:
            if words >= args.min_words:
                row["problem"] = "a quotation of this length has no source id directly after it"
                problems.append(f"line {line_no}: quotation without a source id: \"{passage[:80]}\"")
                quotes.append(row)
            else:
                short_uncited += 1
            continue
        used.add(sid)
        if words < MIN_CITED_WORDS:
            row["problem"] = f"a cited quotation needs at least {MIN_CITED_WORDS} words to prove anything"
            problems.append(f"line {line_no}: cited quotation of {words} word(s) is too short to verify")
        elif sid not in sources:
            row["problem"] = f"source id {sid} is not in the sources block"
            problems.append(f"line {line_no}: source id [{sid}] is not in the sources block")
        elif loaded[sid] is None:
            row["problem"] = "the source file could not be read"
        else:
            row["found"] = any(occurs(passage, variant) for variant in loaded[sid])
            if not row["found"]:
                row["problem"] = "these words are not in the source file"
                problems.append(f"line {line_no}: not found in source {sid}: \"{passage[:80]}\"")
        quotes.append(row)
    in_quote = lambda pos: any(a <= pos < b for a, b in quoted_spans)  # noqa: E731
    loose = [r.group(1) for r in REF_RE.finditer(body) if not in_quote(r.start()) and r.group(1) in sources]
    unused = sorted(set(sources) - used - set(loose))
    checked = [q for q in quotes if q["source"] is not None]
    out = {
        "memo": memo.name, "verified": not problems and bool(checked),
        "quotes_checked": len(checked), "quotes_found": sum(1 for q in checked if q["found"]),
        "unquoted_references": len(loose), "short_quotes_without_a_source": short_uncited,
        "sources": list(sources.values()), "unused_sources": unused, "quotes": quotes, "problems": problems,
        "notes": ["Only quotations are checked. A statement with a bracketed id and no quotation is a paraphrase "
                  "this tool cannot verify; unquoted_references counts them.",
                  "Found means the words are in the saved file. It does not mean the source is right, current "
                  "or complete."],
    }
    if not checked and not problems:
        out["problems"] = ["the memo contains no quotation with a source id: there is nothing to verify"]
        out["verified"] = False
    if not out["verified"]:
        out["ok"] = False
        db.emit(out)
        sys.exit(1)
    db.emit(out)


if __name__ == "__main__":
    main()
