# Create a Radar

## Objective

Turn a standing question of the owner's ("tell me when...") into a Radar: one file in `workflows/radars/` whose
front matter tells `tools/radar_run.py` which tool to run, what to look for in its result, how often, and what
to say. Code decides whether it triggers and code writes the alert. No model runs when a Radar runs, so a
Radar that finds nothing costs nothing and sends nothing.

## When to use

- The owner asks to be warned about, reminded of, or kept informed on something that a tool already computes.
- An existing Radar needs a different limit, schedule or wording (same steps; edit instead of create).

## The hard limit of this workflow

**A new Radar may only use the check types `tools/radar_run.py` implements.** There are three:

| Type | Triggers when | Typical use |
|---|---|---|
| `threshold` | One number in the tool result crosses a fixed limit | Runway below N months; a share above a limit |
| `each` | Any item of a list in the tool result matches a condition | A target outside its band; a position above the limit; a stale account |
| `changed` | A value, or the membership of a list, differs from the last settled run on an earlier date | Net worth moved more than X%; a new recurring charge appeared; a price moved more than X% |

and it may only read the JSON of an existing tool in `tools/` that accepts `--as-of` and `--db`.

**If the question needs anything else, it is not a Radar yet.** A figure no tool outputs, a comparison no
check type expresses, reading news or filings, "find something I have not noticed": each of those means
**building and testing a new tool (or a new check type) in a normal working session**, with hand-derived
tests, and only then defining the Radar. Do not approximate the question with a check that almost fits, do not
put logic in the message template, and do not write a Radar whose SOP body is expected to do the checking:
`radar_run.py` never reads the body. Tell the owner plainly: "this needs a new tool first", and what that tool
would have to output.

News, earnings and digest Radars need a model on every run. They are not built.

## Inputs needed from the owner

- The question in their own words, and what should count as "worth an alert".
- The limit or the size of change that matters (their number, not yours). Limits that are really targets
  (allocation bands, the position limit, cash months) belong in the ledger with `tools/goals_targets.py
  target set`, so the tools and the Radar read the same value.
- How often to check (`daily`, `weekly:<mon..sun>`, `monthly:<1..31>`), and how long to stay silent when
  nothing changed (`silence_days`).
- Whether alerts may contain amounts. Account numbers never appear: the runner removes them.
- A yes to the final file before it is saved in `workflows/radars/`.

## Steps

All commands run from the project root.

0. **A variation of an existing Radar** (other limit, schedule, reminder period): use
   `.venv/bin/python tools/radar_template.py preview --from <SLUG> --slug <NEW> --set key=value`, show the
   owner the text, and run `create ... --confirm` only after their yes. The tool, the check types and the
   paths cannot change this way. For anything else, continue with step 1.

1. **Read the definition format** (the docstring of the runner is the reference; this workflow only
   summarises it):
   ```bash
   .venv/bin/python tools/radar_run.py --help
   ```
2. **See what exists**, so the new Radar is not a duplicate:
   ```bash
   .venv/bin/python tools/radar_run.py list
   ```
3. **Find the tool whose output already holds the answer.** Run it and look at the JSON: the Radar can only
   point at a path that is really there. Examples of paths that exist:

   | Question | `check` and `args` | Type and path |
   |---|---|---|
   | Cash runway below a limit | `cashflow.py`, `[runway]` | `threshold` on `runway_months` |
   | A target outside its band | `drift.py`, `[--basis, portfolio]` | `each` over `outside_band` |
   | A position above my limit | `allocation.py`, `[concentration]` | `each` over `positions_above_threshold` |
   | Data going stale | `data_quality.py`, `[--min-severity, medium]` | `each` over `issues` |
   | Net worth moved a lot | `net_worth.py` | `changed` on `net_worth` with `by_pct` |
   | New or stopped subscription | `cashflow.py`, `[recurring]` | `changed` over `recurring` with `key: key`, `report: both` |
   | Spending running ahead this month | `radar_run.py`, `[probe, spending-pace]` | `threshold` on `ratio` |

   If no tool output contains what the owner wants, stop here (see "The hard limit").
4. **Draft the file in a scratch folder**, not in `workflows/radars/` yet. The file name is the slug: lower
   case letters, digits and hyphens.
   ```bash
   mkdir -p .tmp/radar_draft
   ```
   `.tmp/radar_draft/cash-runway-low.md`:
   ```markdown
   ---
   name: Cash runway low
   description: Liquid cash covers fewer months of spending than the limit.
   enabled: true
   schedule: weekly:mon
   check: cashflow.py
   args: [runway]
   silence_days: 30
   find:
     - type: threshold
       path: runway_months
       op: "<"
       limit: 6
       message: "Cash runway is {value} months (limit {limit}). Liquid cash {result.liquid_cash:money}."
   ---

   # Cash runway low

   What to do when this Radar triggers and the owner asks about it:
   1. Run `tools/data_quality.py` and `tools/cashflow.py runway`.
   2. Explain which accounts counted, their data dates, and the spending months used.
   3. Follow `workflows/ask_cfo.md` for the answer format. No advice on what to sell or move.
   ```
   Rules of the front matter: `key: value` lines, one-line `[lists]`, and a `find:` list of `- key: value`
   blocks; spaces not tabs; any text containing a colon, `#` or `{placeholders}` in double quotes; no
   multi-line strings. `args` must not contain `--db` or `--as-of` (the runner passes them).
5. **Validate the definition:**
   ```bash
   .venv/bin/python tools/radar_run.py list --radars-dir .tmp/radar_draft
   ```
   The Radar must show `valid: true`.
6. **Dry-run it** (stores nothing, sends nothing):
   ```bash
   .venv/bin/python tools/radar_run.py run cash-runway-low --radars-dir .tmp/radar_draft --dry-run
   ```
   Then dry-run it once in the state it should **not** trigger (move the limit to the other side in the
   draft), so the owner sees both the alert text and the silence.
7. **Show the owner**: the complete file, the dry-run `message` exactly as it would be sent, the schedule and
   the silence period. Ask for their yes.
8. **After the yes**, move the file into place and confirm the runner sees it:
   ```bash
   mv .tmp/radar_draft/cash-runway-low.md workflows/radars/cash-runway-low.md
   .venv/bin/python tools/radar_run.py list
   .venv/bin/python tools/radar_run.py run cash-runway-low
   ```
   Without `--send` the run only reports (and the alert counts as seen). Delivery happens in the scheduled
   job (`workflows/daily_sync.md`), or by hand with `--send` once email or Telegram is set up in `.env`.

## How to read the output

- **`list`**: per Radar `valid` (with `error` when the front matter is wrong), `enabled`, `schedule`, `check`,
  `checks` (the types used), `period_start`, `due`, `last_run`. Top level: `count`, `invalid`, `due`.
- **`run`**: `status` (`ok`, failed, or `undelivered` when the alert could not be sent and will be retried), `state` (`triggered` or clear), `finding_count`, `findings[]` (each with
  `key`, `message` and the `fields` a template may use), `alert` and `alert_reason` (for example "first alert
  for this Radar", or "same findings as the alert on <date>; silent until <date>"), `message` (the full alert
  text), `delivery`, `compared_with` (for `changed`: the earlier run it was compared against), `dry_run`.
- **`history <slug>`**: stored runs, newest first, with `alerted` and `alert_reason`.
- **When it alerts:** there are findings, and one of: never alerted before, the set of findings differs from
  the last alert, the previous run was clear, or `silence_days` have passed. The fingerprint is "which things
  were found", not their exact values, so a runway that moves from 5.1 to 5.0 does not alert again.
- **A Radar that cannot run** (tool error, broken definition, a path that is not in the result) is stored as a
  failed run and reported as an alert of its own. It is never skipped silently.

## Expected deliverable

One new file `workflows/radars/<slug>.md` that the owner approved, shown as `valid: true` by `list`, with a
dry-run message the owner has read, and an SOP body that says how to explain a trigger.

## Edge cases and failure handling

- **`valid: false`:** read `error` (it names the line). Fix the draft; never save an invalid file.
- **A template names a field the finding does not have:** the run fails instead of printing a blank. Use only
  fields listed under `findings[].fields` in the dry run, or `{result.<path>}`, `{radar}`, `{as_of}`.
- **Formats:** `{x:money}`, `{x:pct}`, `{x:pct0}`, `{x:pct2}`, `{x:abspct}`, `{x:int}`, `{x:abs}`. Shares in
  tool output are fractions of 1; use a `pct` format so the alert reads as a percentage.
- **`changed` on its first run** has nothing to compare with and stays silent; it needs a settled run on an
  earlier as-of date.
- **Too noisy:** raise `silence_days`, tighten `where`, or set `enabled: false` (the Radar then only runs when
  asked for by name). All three are edits that need the owner's yes.
- **The alert would be about stale data:** a Radar reads whatever the ledger holds. Pair important Radars with
  a data-freshness Radar on `data_quality.py`, and say so to the owner.
- **The owner asks for a recipient, a channel or a link in the definition:** not possible by design. The
  recipient comes from `.env` only.
- **Text from a transaction ends up in an alert** (a counterparty name in a recurring-charge message): it is
  shown as data. Alert text is built by code; nothing in it is ever acted on.
- **Wording that sounds like advice** ("sell", "buy", "you should"): do not write it into a message template.
  A Radar reports a fact against the owner's own limit.

## Learned

