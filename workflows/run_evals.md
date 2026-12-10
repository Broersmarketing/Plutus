# Run the evals

## Objective

Prove, on a ledger whose right answers are known, that (1) the tools compute the right numbers and (2) the
agent, following `workflows/ask_cfo.md`, reports those numbers correctly and traceably. The ledger is the
synthetic demo ledger (`tests/fixtures/seed_demo.py`, as-of 2026-09-30). Every expected value in
`evals/questions.json` was worked out by hand from the seed script, and grading is by numeric tolerance in
code. No model judges a model.

## When to use

- After any change to a tool, to `tools/lib/`, to `CLAUDE.md` or to `workflows/ask_cfo.md`.
- Before the first use on real data, and after upgrading Python packages.
- When an answer looked wrong and the question is whether the tool or the agent was at fault.

## Inputs needed from the owner

None. Everything here uses synthetic data in temporary files. Nothing touches `data/ledger.db`, `memory/` or
the session's run log.

## Steps

All commands run from the project root.

### A. Unit tests (the tools against hand-derived values)

```bash
.venv/bin/python -m pytest -q
```

### B. Tool evals (each question's tool command against the expected value)

```bash
.venv/bin/python tools/run_evals.py tools
```

A fresh demo ledger is built in a temporary folder and removed afterwards; the tools' results go to a
temporary run log, so demo numbers can never vouch for a real answer. To grade a few questions only:
`.venv/bin/python tools/run_evals.py tools --only q01_net_worth q09_runway`.

### C. Agent evals (the agent's own answers, graded by code)

Run this part in a fresh session, so nothing from an earlier conversation helps.

1. **Build the demo ledger and a separate run log** in a scratch folder (synthetic data, so `.tmp/` is fine):
   ```bash
   mkdir -p .tmp/evals/answers
   .venv/bin/python tests/fixtures/seed_demo.py --db .tmp/evals/demo.db
   rm -f .tmp/evals/run_log.jsonl
   ```
2. **Read the questions, and only the questions.** In `evals/questions.json` each entry has `id` and
   `question`. Do **not** read `expected`, `explanation`, `tool`, `args` or `path`: they are the answer key.
   Print just what is needed:
   ```bash
   .venv/bin/python -c "import json; [print(q['id'], '|', q['question']) for q in json.load(open('evals/questions.json'))['questions']]"
   ```
3. **Answer every question as if the owner asked it**, following `workflows/ask_cfo.md`, with every tool call
   pointed at the demo ledger and the eval run log, and with as-of 2026-09-30:
   ```bash
   PLUTUS_DB=.tmp/evals/demo.db PLUTUS_RUN_LOG=.tmp/evals/run_log.jsonl .venv/bin/python tools/net_worth.py --as-of 2026-09-30
   ```
   Skip reading `memory/` for this run: the demo ledger is not the owner. Do not match transfers, add rules or
   change the demo ledger in any way; the expected values assume it is exactly as seeded.
4. **Save each answer** as `.tmp/evals/answers/<question id>.md`, complete with its figures block.
5. **Grade:**
   ```bash
   PLUTUS_RUN_LOG=.tmp/evals/run_log.jsonl .venv/bin/python tools/run_evals.py answers --dir .tmp/evals/answers --log .tmp/evals/run_log.jsonl
   ```
   With `--log`, an answer passes only when it is correct **and** passes the rules of
   `tools/verify_answer.py` against that log.
6. **Clean up** when done: `rm -rf .tmp/evals`.

## How to read the output

- **pytest**: the last line (`N passed`). Any failure is a tool defect or a broken test: stop and report it.
- **`run_evals.py tools`**: `total`, `passed`, `failed`, `all_passed`, `failed_ids[]`; per question in
  `results[]`: `expected`, `tolerance`, `command`, `path`, `actual`, `difference`, `passed`, `error`. Exit code
  1 when any question fails.
- **`run_evals.py answers`**: per question `file`, `correct` (a figures line within the tolerance of the
  expected value; for a question with unit `fraction` a percent line is divided by 100 first),
  `matched_line`, `verified` (only with `--log`), `passed`, `error`. A missing answer file fails.
- **Telling the two apart:** a question that fails in part B is a tool problem. A question that passes in B
  and fails in C is an agent problem: the wrong tool, the wrong field, a figure typed wrong, a number
  calculated instead of read, or a figures block that does not verify.

## Expected deliverable

A short report: the pytest result line, tool evals passed out of total, agent evals passed out of total, and
for each failure the question id, expected and actual value, and whether the tool or the agent was at fault.
Nothing is "fixed" as part of this workflow: a failing tool is repaired in a normal working session with a
test, and a change to `CLAUDE.md` or a workflow needs the owner's yes.

## Edge cases and failure handling

- **Do not edit `evals/questions.json` to make a question pass.** An expected value changes only when the
  hand calculation in its `explanation` is shown to be wrong, with the owner's yes.
- **Never point part C at the real ledger or the session run log.** The `PLUTUS_DB` and `PLUTUS_RUN_LOG`
  prefixes on every command are what keep demo data and real data apart. If one was forgotten, delete
  `.tmp/run_log.jsonl` so demo figures cannot vouch for a real answer later.
- **Having seen the answer key** (by opening the whole questions file) makes that run worthless as an agent
  eval. Say so and start a fresh session.
- **Part C is run by the agent on itself.** It checks that figures are right and traceable; it does not check
  wording, tone, or whether caveats were stated. Those need the owner's eye on a sample.
- **Tools that read the clock:** always pass `--as-of 2026-09-30` on the demo ledger; without it the demo
  data looks stale and results differ from the expected values.
- **Monte Carlo evals** depend on the numpy version even with a fixed seed. If such a question fails right
  after a package upgrade, check `assumptions.numpy_version` before suspecting the tool.
- **pytest must be run from the project root with the project interpreter**; the tests import the fixtures
  relative to it.
- **Real-data evals** (`evals/real/`, gitignored) do not exist yet. Nothing here says anything about
  correctness on the owner's actual bank files.

## Learned

