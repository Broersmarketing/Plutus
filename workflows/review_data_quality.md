# Review data quality

## Objective

Find out how fresh and how complete the ledger is, fix what can be fixed, and leave the owner with a clear
list of what is still missing. An answer is only as good as the data under it, so this runs before any
question that matters and at every monthly close.

## When to use

- Before answering a question with figures (`workflows/ask_cfo.md` runs step 1 of this workflow).
- After an import, during `workflows/monthly_close.md`, or when a figure looks wrong.
- When the dashboard's Overview tab shows data warnings.

## Inputs needed from the owner

- Nothing to start.
- To fix things: new export files, a value for a manual asset, a yes for each category rule, a decision on any
  balance conflict.

## Steps

All commands run from the project root.

1. **Run the report:**
   ```bash
   .venv/bin/python tools/data_quality.py
   ```
   For a past date add `--as-of <YYYY-MM-DD>`; to see only what matters most add `--min-severity medium`.
2. **Check that the books balance:**
   ```bash
   .venv/bin/python tools/reconcile.py
   .venv/bin/python tools/cashflow.py check
   ```
3. **Work through the issues, worst first.** Each issue has a `code`; the fix is in the table below.
4. **Uncategorised transactions** (the most common issue):
   ```bash
   .venv/bin/python tools/match_transfers.py --dry-run
   .venv/bin/python tools/match_transfers.py
   .venv/bin/python tools/categorize.py apply
   .venv/bin/python tools/categorize.py uncategorised --limit 20
   .venv/bin/python tools/categorize.py categories
   ```
   For each group the owner wants covered, **propose** a rule and show what it would touch (without
   `--confirm` nothing is written):
   ```bash
   .venv/bin/python tools/categorize.py add-rule --field counterparty --match-type contains --pattern "<PATTERN>" --category "<CATEGORY>"
   ```
   Show the owner `would_categorise` (count, total, sample). Only after their yes:
   ```bash
   .venv/bin/python tools/categorize.py add-rule --field counterparty --match-type contains --pattern "<PATTERN>" --category "<CATEGORY>" --confirm
   ```
   A category that does not exist yet (also with the owner's yes):
   ```bash
   .venv/bin/python tools/categorize.py categories add --name "<CATEGORY>" --kind expense
   ```
   One-off transactions get a manual category instead of a rule (ids come from the `uncategorised` output):
   ```bash
   .venv/bin/python tools/categorize.py set --id <TX_ID> --category "<CATEGORY>"
   ```
5. **Run the report again** and compare `issue_counts` with step 1.

## Issue codes and their fixes

| Code | Severity | What it means | Fix |
|---|---|---|---|
| `account_no_data` | high | Open account with no balance and no positions: it is not in net worth | `workflows/onboard_account.md` step 5, or import a statement |
| `account_stale` | medium / high | Newest balance or snapshot is older than the account's `stale_after_days` | New export: `workflows/import_statement.md`; or `tools/account.py set-balance` |
| `balance_behind_transactions` | medium | Transactions exist after the last stored balance | `tools/account.py set-balance --account "<INSTITUTION>/<ACCOUNT>" --date <YYYY-MM-DD> --amount <AMOUNT>` from a statement |
| `price_missing` | high | A held position has no price at all: it is left out of every total | `tools/fetch_prices.py csv --from-file ...` or `tools/fetch_prices.py set ...` |
| `price_stale` | medium / high | Last price older than 7 days (high: 30) | Same |
| `fx_missing`, `fx_stale` | high / medium | No ECB rate, or an old one, for a currency that is held | `.venv/bin/python tools/fetch_fx.py` (first time for long history: `--full`) |
| `cost_basis_missing` | low | Position without cost basis: no gain or loss can be shown | Import the transaction history, then `tools/rebuild_positions.py` |
| `lookthrough_missing`, `lookthrough_stale` | medium / low | An ETF or fund has no constituents, or they are older than 45 days | `tools/import_fund_holdings.py` with the issuer's holdings file |
| `transaction_gap` | medium | A calendar month without any transaction on an open current account | Import the missing period |
| `valuation_missing` | high | Manual asset or debt without a value | `tools/manual_asset.py revalue ...` |
| `valuation_stale` | medium | Manual value older than a year | Ask the owner for a current figure and its source; `manual_asset.py revalue` |
| `uncategorised` | low / medium | Income or spending transactions without a category (medium above 20%) | Step 4 |

## How to read the output

- `status`: `ok` (no high or medium issue), `attention` (medium issues), `problems` (at least one high).
- `net_worth_complete: false` or `unvalued_items > 0`: net worth is **understated or overstated** by whatever
  is missing. Any net-worth answer must say so first.
- `accounts[]`: per account the date of the newest balance, snapshot and transaction, `days_old` and `stale`.
  These dates are the as-of dates to quote in answers.
- `issues[]`: sorted worst first; each has `detail`, `data_date` and a plain `how_to_fix`.
- `reconcile.py`: `all_ok` and `differences`. A difference means missing, duplicated or misread data. Nothing
  is corrected automatically, and it must not be "corrected" by setting a balance that hides it.
- `cashflow.py check`: `mismatch_count` and `mismatches[]` per account and month (`difference` = change in
  stored balance minus sum of transactions).

## Expected deliverable

A short status for the owner: overall status, what was fixed in this session, and what is still open with the
effect of each open item on answers ("the brokerage snapshot is from <date>: portfolio figures are as of
then"). No judgement beyond what the tools reported.

## Edge cases and failure handling

- **Empty ledger:** `data_quality.py` runs and reports no accounts. Go to `workflows/onboard_account.md`.
- **`ledger not found`:** run `.venv/bin/python tools/db_init.py`.
- **A rule would match more than intended:** `shadowed_by_earlier_rule` and `would_change_on_recategorise` in
  the `add-rule` preview show overlaps. Narrow the pattern or use `--match-type equals`. Remove a wrong rule
  with `tools/categorize.py remove-rule --id <N>` (preview) and `--confirm` (owner's yes), then
  `tools/categorize.py apply --recategorise`.
- **Regex rules:** allowed (`--match-type regex`), but prefer `contains` or `equals`; a pattern the owner
  cannot read is a rule the owner cannot check.
- **Ambiguous or weak transfer pairs:** `match_transfers.py` lists them and links nothing. `--allow-weak` links
  unique pairs that have no evidence; only with the owner's yes after they looked at the pairs. A wrong link
  is undone with `tools/match_transfers.py --unmatch <GROUP_ID>` (the bank leg keeps kind `transfer`).
- **Transactions already categorised as income or expense are skipped by `match_transfers.py`.** If a transfer
  was categorised first by mistake, clear it with `tools/categorize.py set --id <TX_ID> --clear`, then match.
- **Reconciliation difference that cannot be explained:** stop and report it with the dates and amounts. Do
  not set a balance, add a transaction or delete a row to close the gap.
- **Not checked by the tool:** the age of the last backup, prices and FX of instruments no longer held, and
  transaction gaps on accounts other than current accounts.

## Learned

