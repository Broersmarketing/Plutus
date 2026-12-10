#!/usr/bin/env python3
"""Grade the tools, or saved agent answers, against hand-derived answers for the demo ledger.

Usage:
  python tools/run_evals.py tools   [--questions evals/questions.json] [--db PATH] [--only ID ...]
  python tools/run_evals.py answers --dir DIR [--questions evals/questions.json] [--log RUN_LOG] [--only ID ...]

evals/questions.json holds questions about the synthetic demo ledger (tests/fixtures/seed_demo.py, as-of
2026-09-30). Every expected value was worked out by hand from the seed script; the working is in the
question's "explanation". Grading is by numeric tolerance only; no language model is involved.

tools    For each question, run its tool command and compare the number at its JSON path with the
         expected value: pass when |actual - expected| <= tolerance. Without --db a fresh demo ledger is
         built in a temporary folder and removed afterwards. The tools' results are written to a
         temporary run log, not to the session's run log, so demo numbers can never vouch for a real
         answer (verify_answer.py reads that log).
answers  Grade a folder of saved answers, one file per question named <question id>.md (or .txt). An
         answer is correct when its closing figures block (format: see verify_answer.py) has a line whose
         value is within the tolerance of the expected value; for a question with unit "fraction" a line
         with a percent unit is divided by 100 first. With --log every answer is also checked with the
         rules of verify_answer.py against that run log, and passes only when it is correct AND verified.
         A missing file fails.
Exit code 1 when any question fails. Output: JSON with one result per question.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import radar_core, verify_core  # noqa: E402

TOOLS_DIR = Path(__file__).resolve().parent
QUESTIONS = db.ROOT / "evals" / "questions.json"
SEED = db.ROOT / "tests" / "fixtures" / "seed_demo.py"
REQUIRED = ["id", "question", "tool", "args", "path", "expected", "tolerance", "unit", "explanation"]
TIMEOUT = 300


def load_questions(path: Path, only: list[str] | None) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        db.fail(f"cannot read questions file {path}: {e}")
    questions = doc.get("questions") if isinstance(doc, dict) else None
    if not isinstance(questions, list) or not questions:
        db.fail("the questions file has no 'questions' list")
    seen = set()
    for q in questions:
        missing = [k for k in REQUIRED if k not in q]
        if missing:
            db.fail(f"question {q.get('id', '?')} lacks: {', '.join(missing)}")
        if q["id"] in seen:
            db.fail(f"question id {q['id']} appears twice")
        seen.add(q["id"])
        try:
            q["_expected"], q["_tolerance"] = Decimal(str(q["expected"])), Decimal(str(q["tolerance"]))
        except InvalidOperation:
            db.fail(f"question {q['id']}: expected and tolerance must be numbers")
        if not radar_core.CHECK_RE.match(str(q["tool"])) or not isinstance(q["args"], list):
            db.fail(f"question {q['id']}: tool must be a file name in tools/ and args a list")
    if only:
        unknown = sorted(set(only) - seen)
        if unknown:
            db.fail(f"unknown question id(s): {', '.join(unknown)}")
        questions = [q for q in questions if q["id"] in only]
    return {"as_of": doc.get("as_of", "2026-09-30"), "questions": questions}


def build_demo(path: Path) -> None:
    spec = importlib.util.spec_from_file_location("seed_demo", SEED)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.build(str(path))


def base(q: dict) -> dict:
    return {"id": q["id"], "question": q["question"], "expected": str(q["expected"]),
            "tolerance": str(q["tolerance"]), "unit": q["unit"]}


def grade_tool(q: dict, db_file: str, as_of: str, env: dict) -> dict:
    args = [str(a).replace("{db}", db_file).replace("{as_of}", as_of) for a in q["args"]]
    out = {**base(q), "command": f"{q['tool']} {' '.join(a if a != db_file else '<db>' for a in args)}",
           "path": q["path"], "actual": None, "difference": None, "passed": False, "error": None}
    try:
        proc = subprocess.run([sys.executable, str(TOOLS_DIR / q["tool"]), *args], capture_output=True,
                              text=True, timeout=TIMEOUT, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        out["error"] = f"could not run: {e}"
        return out
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        tail = (proc.stderr.strip().splitlines() or ["no output"])[-1]
        out["error"] = f"exit code {proc.returncode}, no JSON on stdout: {tail[:200]}"
        return out
    if proc.returncode != 0 or result.get("ok") is False:
        out["error"] = f"tool failed: {result.get('error') or 'exit code ' + str(proc.returncode)}"
        return out
    found, value = radar_core.get_path(result, q["path"])
    actual = radar_core.to_decimal(value) if found else None
    if actual is None:
        out["error"] = (f"no number at path '{q['path']}'" if not found
                        else f"value at '{q['path']}' is not a number: {json.dumps(value)[:80]}")
        return out
    out.update(actual=str(value), difference=str(actual - q["_expected"]),
               passed=abs(actual - q["_expected"]) <= q["_tolerance"])
    return out


def grade_answer(q: dict, folder: Path, entries: list[dict] | None) -> dict:
    out = {**base(q), "file": None, "correct": False, "matched_line": None, "verified": None,
           "passed": False, "error": None}
    file = next((folder / f"{q['id']}{ext}" for ext in (".md", ".txt") if (folder / f"{q['id']}{ext}").is_file()),
                None)
    if file is None:
        out["error"] = f"no answer file {q['id']}.md"
        return out
    out["file"] = file.name
    text = file.read_text(encoding="utf-8")
    parts = verify_core.split_answer(text)
    if parts["block"] is None:
        out["error"] = "the answer has no figures block"
    else:
        figures, bad = verify_core.parse_figures(parts["block"], parts["block_line"])
        for fig in figures:
            value = Decimal(fig["value"])
            if q["unit"] == "fraction" and fig["unit"].strip().lower() in verify_core.PERCENT_UNITS:
                value = value / 100
            if abs(value - q["_expected"]) <= q["_tolerance"]:
                out.update(correct=True, matched_line={k: fig[k] for k in ("label", "value", "unit", "tool", "as_of")})
                break
        if not out["correct"]:
            out["error"] = (f"no figures line within {q['tolerance']} of {q['expected']} "
                            f"({len(figures)} line(s) read, {len(bad)} unreadable)")
    if entries is not None:
        report = verify_core.verify(text, entries)
        out["verified"] = report["verified"]
        if not report["verified"]:
            out["untraced"] = {"figures": [f["label"] for f in report["untraced_figures"]],
                               "prose": [t["token"] for t in report["untraced_prose"]],
                               "problems": report["problems"] + [b["reason"] for b in report["bad_figures_lines"]]}
    out["passed"] = out["correct"] and out["verified"] is not False
    return out


def main(argv: list[str] | None = None) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="demo ledger to use (default: build a fresh one)")
    common.add_argument("--questions", default=str(QUESTIONS))
    common.add_argument("--only", nargs="+", metavar="ID", help="grade only these question ids")
    sub = p.add_subparsers(dest="mode", required=True)
    sub.add_parser("tools", parents=[common], help="run each question's tool command and compare")
    s = sub.add_parser("answers", parents=[common], help="grade saved answers by their figures blocks")
    s.add_argument("--dir", required=True, help="folder with <question id>.md files")
    s.add_argument("--log", help="run log to verify the answers against (optional)")
    args = p.parse_args(argv)

    doc = load_questions(Path(args.questions), args.only)
    out = {"mode": args.mode, "questions_file": str(args.questions), "as_of": doc["as_of"]}
    if args.mode == "tools":
        with tempfile.TemporaryDirectory(prefix="plutus_evals_") as tmp:
            if getattr(args, "db", None):
                db_file = str(Path(args.db))
                if not Path(db_file).is_file():
                    db.fail(f"ledger not found at {db_file}")
                out["ledger"] = db_file
            else:
                db_file = str(Path(tmp) / "demo.db")
                build_demo(Path(db_file))
                out["ledger"] = "fresh demo ledger (temporary)"
            env = {**os.environ, "PLUTUS_RUN_LOG": str(Path(tmp) / "run_log.jsonl")}
            results = [grade_tool(q, db_file, doc["as_of"], env) for q in doc["questions"]]
    else:
        folder = Path(args.dir)
        if not folder.is_dir():
            db.fail(f"answers folder not found: {folder}")
        entries = None
        if args.log:
            if not Path(args.log).is_file():
                db.fail(f"run log not found: {args.log}")
            entries, _ = verify_core.load_log(Path(args.log))
        out.update(answers_dir=str(folder), log=args.log)
        results = [grade_answer(q, folder, entries) for q in doc["questions"]]

    passed = sum(r["passed"] for r in results)
    out.update(total=len(results), passed=passed, failed=len(results) - passed,
               all_passed=passed == len(results),
               failed_ids=[r["id"] for r in results if not r["passed"]], results=results)
    out["ok"] = out["all_passed"]
    db.emit(out)
    if not out["all_passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
