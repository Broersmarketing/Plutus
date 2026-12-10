#!/usr/bin/env python3
"""Score the chat model (local, or Claude with CHAT_BACKEND=claude) on the eval questions about the synthetic demo ledger. No real data is used.

Usage: python local_cfo/evaluate.py [--model NAME] [--only ID ...] [--out FILE] [--repeat 1]

For every question in evals/questions.json (each has an answer worked out by hand) the model is asked the
question as written, against a fresh demo ledger, with "today" set to the ledger's date. One result each:
  correct     a number in the answer equals the hand-derived value within the question's tolerance
              (for a share, the percentage counts too)
  verified    every number in the answer was found in the tool results (the check of chat.py)
  right_tool  the tool that holds the answer was among the tools the model called
  answerable  whether that tool is one the local model can reach at all; when it is not, the right
              behaviour is to say so, and "correct" is not expected
The score that matters is correct AND verified over the answerable questions. Grading is numeric only;
no model judges a model. Output: JSON, also written to --out (default .tmp/local_model_eval.json).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from local_cfo import chat  # noqa: E402
from tools import mcp_server  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import verify_core as vc  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def exposed_name(q: dict) -> str | None:
    """The local tool that runs this question's command, or None when it is not exposed."""
    words = [a for a in q["args"] if not a.startswith("-") and a not in ("{db}", "{as_of}")]
    for name, spec in mcp_server.SPEC.items():
        if spec["script"] == q["tool"] and (not spec["args"] or words[:len(spec["args"])] == spec["args"]):
            if spec["args"] or not (words and words[0] in ("concentration", "overlap", "summary", "recurring",
                                                            "runway", "compare", "check")):
                return name
    return None


def has_value(answer: str, q: dict) -> bool:
    expected, tol = Decimal(q["expected"]), Decimal(q["tolerance"])
    for tok in vc.prose_tokens(answer):
        value = abs(tok["value"]).scaleb(tok["scale"])
        cands = [value]
        if q["unit"] == "fraction" and tok["percent"]:
            cands = [value / 100]
        if any(abs(c - abs(expected)) <= tol for c in cands):
            return True
    return False


def tokens(rows: list[dict]) -> dict | None:
    """Tokens used over the run (a hosted model reports them; a local one does not)."""
    total: dict[str, int] = {}
    for r in rows:
        for k, n in (r.get("usage") or {}).items():
            total[k] = total.get(k, 0) + n
    return total or None


def held_out(args) -> None:
    """Questions on synthetic ledgers and in phrasings the training never saw. The key figure is the one the
    tool gives (this checks routing and copying, not the tools: those have their own hand-derived tests)."""
    data = ROOT / "local_cfo" / "training" / "data"
    rows = [json.loads(line) for line in (data / "held_out.jsonl").read_text().splitlines()]
    if args.limit and args.limit < len(rows):
        step = len(rows) / args.limit
        rows = [rows[int(i * step)] for i in range(args.limit)]
    model = args.model or chat.model_name()
    state = chat.check(model)
    if not state["ok"]:
        print(json.dumps(state, indent=2))
        sys.exit(1)
    out_rows = []
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["PLUTUS_RUN_LOG"] = str(Path(tmp) / "run_log.jsonl")
        for q in rows:
            os.environ["PLUTUS_DB"] = str(data / q["ledger"])
            t0 = time.monotonic()
            try:
                out = chat.ask(q["question"], model, chat.backend()[1], scope=chat.scope(), today=q["today"])
            except Exception as e:  # noqa: BLE001
                out = {"answer": "", "verified": False, "tool_calls": [], "error": type(e).__name__}
            called = [c["tool"] for c in out["tool_calls"] if c.get("by") is None]
            right_tool = (not called) if q["tool"] is None else q["tool"] in called
            has_key = True if q["key"] is None else has_value(out.get("answer", ""), {"expected": q["key"].lstrip("-"),
                                                                                    "tolerance": "0.005", "unit": "x"})
            ok = right_tool and has_key and bool(out.get("verified")) and bool(out.get("answer"))
            out_rows.append({**q, "tools_called": called, "right_tool": right_tool, "has_key_figure": has_key,
                             "verified": bool(out.get("verified")), "pass": ok, "seconds": round(time.monotonic() - t0, 1),
                             "usage": out.get("usage"),
                             "answer": out.get("answer", "")[:1200]})
            print(f"{q['kind']:<14} {'ok ' if ok else '-- '}tool={'y' if right_tool else 'n'} key={'y' if has_key else 'n'} "
                  f"verified={'y' if out.get('verified') else 'n'} {out_rows[-1]['seconds']}s", file=sys.stderr, flush=True)
    summary = {"model": model, "backend": chat.backend()[0], "scope": chat.scope(), "questions": len(out_rows),
               "pass": sum(r["pass"] for r in out_rows), "right_tool": sum(r["right_tool"] for r in out_rows),
               "has_key_figure": sum(r["has_key_figure"] for r in out_rows), "verified": sum(r["verified"] for r in out_rows),
               "average_seconds": round(sum(r["seconds"] for r in out_rows) / max(len(out_rows), 1), 1),
               "tokens": tokens(out_rows)}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps({"summary": summary, "results": out_rows}, indent=1, ensure_ascii=False))
    print(json.dumps(summary, indent=2))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model")
    p.add_argument("--only", nargs="*")
    p.add_argument("--out", default=str(ROOT / ".tmp" / "local_model_eval.json"))
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--held-out", action="store_true",
                   help="score local_cfo/training/data/held_out.jsonl instead: ledgers and phrasings never trained on")
    p.add_argument("--limit", type=int, default=0, help="with --held-out: score only every Nth-spaced sample of this size")
    args = p.parse_args()
    if args.held_out:
        held_out(args)
        return
    doc = json.loads((ROOT / "evals" / "questions.json").read_text())
    model = args.model or chat.model_name()
    state = chat.check(model)
    if not state["ok"]:
        print(json.dumps(state, indent=2))
        sys.exit(1)
    sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
    import seed_demo
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        ledger = Path(tmp) / "demo.db"
        os.environ["PLUTUS_RUN_LOG"] = str(Path(tmp) / "run_log.jsonl")     # demo figures never reach the session log
        seed_demo.build(str(ledger))
        os.environ["PLUTUS_DB"] = str(ledger)
        for q in doc["questions"]:
            if args.only and q["id"] not in args.only:
                continue
            want = exposed_name(q)
            if want and want not in mcp_server.available(chat.scope()):
                want = None                   # the tool exists, but this scope leaves it out
            for n in range(args.repeat):
                t0 = time.monotonic()
                try:
                    out = chat.ask(q["question"], model, chat.backend()[1], scope=chat.scope(), today=doc["as_of"])
                except Exception as e:  # noqa: BLE001
                    out = {"answer": "", "verified": False, "tool_calls": [], "error": type(e).__name__}
                called = [c["tool"] for c in out["tool_calls"] if c.get("by") is None]
                rows.append({"id": q["id"], "run": n + 1, "answerable": want is not None, "expected_tool": want or q["tool"],
                             "tools_called": called, "right_tool": want in called if want else None,
                             "correct": has_value(out.get("answer", ""), q), "verified": bool(out.get("verified")),
                             "retried": out.get("retried"), "error": out.get("error"), "usage": out.get("usage"),
                             "seconds": round(time.monotonic() - t0, 1), "answer": out.get("answer", "")[:1500]})
                print(f"{q['id']:<36} {'ok ' if rows[-1]['correct'] and rows[-1]['verified'] else '-- '}"
                      f"tool={'y' if rows[-1]['right_tool'] else 'n'} verified={'y' if rows[-1]['verified'] else 'n'} "
                      f"{rows[-1]['seconds']}s", file=sys.stderr, flush=True)
    can = [r for r in rows if r["answerable"]]
    summary = {
        "model": model, "backend": chat.backend()[0], "scope": chat.scope(), "questions": len(rows), "answerable": len(can),
        "correct_and_verified": sum(1 for r in can if r["correct"] and r["verified"]),
        "correct": sum(1 for r in can if r["correct"]), "verified": sum(1 for r in can if r["verified"]),
        "right_tool": sum(1 for r in can if r["right_tool"]),
        "not_answerable_but_gave_the_number": sum(1 for r in rows if not r["answerable"] and r["correct"]),
        "average_seconds": round(sum(r["seconds"] for r in rows) / len(rows), 1) if rows else None,
        "tokens": tokens(rows),
    }
    result = {"summary": summary, "results": rows}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(result, indent=1, ensure_ascii=False))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
