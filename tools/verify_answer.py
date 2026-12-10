#!/usr/bin/env python3
"""Check that every figure in an answer came from a tool result. Exit code 1 when one did not.

Usage: python tools/verify_answer.py ANSWER.md [--log PATH] [--since 2026-10-12T09:00:00Z]
       python tools/verify_answer.py - < answer.md          (answer on stdin)
Output: JSON with verified true/false, the offenders (untraced_figures, untraced_prose,
bad_figures_lines, problems) and, for every traced figure, the logged run and JSON path it came from.

The run log is .tmp/run_log.jsonl or $PLUTUS_RUN_LOG (--log overrides both). Every tool appends its
result there through db.emit. --since limits the check to entries logged at or after that UTC timestamp
(use the start of the current session, so an old run cannot vouch for a new answer). Failed tool runs
(ok: false) and the output of verify_answer.py and run_evals.py never count as a source.

THE FIGURES BLOCK. An answer that contains figures must END with a fenced block labelled figures, one
line per figure, five fields separated by '|':

    ```figures
    label | value | unit | tool | as_of
    Net worth | 228607.98 | EUR | net_worth.py | 2026-09-30
    ETF share | 53.57 | % | drift.py | 2026-09-30
    Runway | 26.2 | months | cashflow.py runway | 2026-09-30
    ```

  label   free text, not empty.
  value   a plain number: digits, an optional decimal point, an optional sign. No thousands separators.
  unit    free text (EUR, %, months, count ...). '%', pct or percent switch on the percentage rule below.
  tool    the tool file that produced it, optionally followed by words that were among its arguments
          (cashflow.py runway). A run of exactly that tool with those words must be in the log.
  as_of   the data date, YYYY-MM-DD (or YYYY-MM). It must occur in that log entry: in the tool's
          arguments or anywhere in its result.
The header line and a |---| separator line are optional. Nothing may follow the block.

RULE 1, figures lines. A line is traced when the logged output of that tool run holds a number that,
rounded to the number of decimals shown (half-up or half-even), equals the value. 228607.98 logged
supports 228607.98, 228608.0 and 228608, not 228607.9, 228600 or 229000: in the block, rounding is to decimals
only. The sign must be the same. With a percent unit the logged number may also be a fraction of 1:
0.5357 logged supports 53.57 % and 53.6 %.

RULE 2, prose. Every numeric token in the text outside the block must correspond to a traced figures
line. Comma is read as thousands separator and point as decimal point. A token corresponds to a line when
it is the same number or a simple presentation rounding of it:
  - fewer decimals: 1,404.2 or 1,404 for 1404.24;
  - a scale word: 229k, 0.23m, 1.4 thousand, 0.23 million (rounded at the last digit shown);
  - round thousands: 229,000 or 230,000 for 228607.98, as long as two significant digits remain
    (200,000 is refused);
  - a fraction shown as a percentage: 53.6% for a line with value 0.5357.
  Signs are not compared in prose ("fell by 110.40" matches -110.40).
Not checked in prose:
  - dates and times: 2026-09-30, 2026-09, 30-09-2026, 30 September 2026, September 30, Sep 2026, 14:30
    (English month names capitalised, Dutch month names in lower case);
  - years: a bare four-digit whole number from 1900 to 2100;
  - whole numbers below 13 written bare (3 accounts, top 5): no currency sign, decimals, % or scale word;
  - ordinals (1st, 25th), numbered list markers at the start of a line, URLs;
  - digits glued to letters (Q3, IE00DEMO0001, 401k as a word).
Everything else, including a number the writer calculated from two figures, is reported as untraced:
the agent may not do arithmetic, so a difference or a sum has to come from a tool and get its own line.

RULE 3, labels. A figures line whose label names a known concept (English or Dutch: net worth / vermogen,
cash / spaargeld, runway / buffer in maanden, spending / uitgaven, income, dividends, fees / kosten, share
with a % unit / aandeel, drift, return / rendement, budget left, goal remaining ...) must find its number in a
field of that concept in the tool it cites. "Net worth | 26.2 | months | cashflow.py runway" fails: 26.2 is
there, but as runway_months. The table is LABEL_CONCEPTS in tools/lib/verify_core.py. It is conservative:
  - every concept the label names counts ("Net worth change" accepts net worth fields and change fields);
  - item words (ETF, crypto, USD, savings account ...) never make a label recognised on their own, but next
    to a concept they also accept that tool's per-item values ("Crypto assets" -> by_asset_class.crypto);
  - only tools in LABEL_COVERED_TOOLS (those behind the read-only MCP tools) can fail on a label.
Each traced figure reports label_checked: true when its label was recognised and the number sits in a field
of that concept; false when the label was not recognised (or the tool has no label table) and only the
number was checked, with label_note saying why. figures_label_checked counts the true ones.

Known gaps: numbers written as words (two thirds, half, double) are not seen; a label that is not
recognised (label_checked false) can still carry a right number under a wrong name, and a label that names
two concepts accepts the fields of either.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import verify_core as core  # noqa: E402


def log_path(explicit: str | None) -> Path:
    return Path(explicit or os.environ.get("PLUTUS_RUN_LOG") or db.RUN_LOG)


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("answer", help="text or markdown file with the answer, or - for stdin")
    p.add_argument("--log", help="run log to check against (default: $PLUTUS_RUN_LOG or .tmp/run_log.jsonl)")
    p.add_argument("--since", help="only use log entries at or after this UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)")
    args = p.parse_args(argv)

    if args.since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?", args.since):
        db.fail("--since must be a UTC timestamp like 2026-10-12T09:00:00Z (or a date)")
    try:
        text = sys.stdin.read() if args.answer == "-" else Path(args.answer).read_text(encoding="utf-8")
    except OSError as e:
        db.fail(f"cannot read the answer: {e}")
    if not text.strip():
        db.fail("the answer is empty")
    log = log_path(args.log)
    if not log.is_file():
        db.fail(f"run log not found at {log}; no tool has logged a result yet")
    entries, skipped = core.load_log(log, args.since)

    report = core.verify(text, entries)
    out = {
        "ok": report["verified"],
        "answer": "stdin" if args.answer == "-" else str(args.answer),
        "log": str(log), "since": args.since,
        "log_entries_used": len(entries), "log_lines_skipped": skipped,
        **report,
    }
    db.emit(out)
    if not report["verified"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
