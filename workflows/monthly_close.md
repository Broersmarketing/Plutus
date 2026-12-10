# Monthly close

## Objective

Once a month, bring the ledger up to the last day of the month just ended, prove it balances, store that
month's net worth in the history, refresh the dashboard, and give the owner a one-page view of the month. The
month-end snapshot is what every trend, return and "how did I do" answer is later built on, so it is only
stored when the data behind it is complete.

## When to use

- In the first week of each month, for the month that just ended.
- To catch up after a gap: run it once per missed month, oldest first.

## Inputs needed from the owner

- Export files for every account covering the whole month (bank, broker, card), saved in `data/imports/`.
- Brokerage cash balances on the month-end date.
- New values for manual assets or debts if there are any (a mortgage statement, a valuation letter).
- A price file for the month end, unless a price feed is configured.
- A yes for each category rule proposed, and a yes before anything is emailed or uploaded.

In this document `<MONTH END>` is the last day of the month being closed, as `YYYY-MM-DD`, and `<YYYY-MM>` is
that month.

## Steps

All commands run from the project root. Stop at the first tool that returns `ok: false` and deal with it
before continuing.

1. **Back up first** (`workflows/backup_and_restore.md`), so a bad import can be undone:
   ```bash
   .venv/bin/python tools/backup_ledger.py create --out "<BACKUP DIR>" --encrypt
   ```
2. **Import every statement** for the month: `workflows/import_statement.md`, once per file.
3. **Update manual items** that have new figures:
   ```bash
   .venv/bin/python tools/manual_asset.py list --as-of <MONTH END>
   .venv/bin/python tools/manual_asset.py revalue --asset "<ASSET>" --value <VALUE> --method statement --note "<SOURCE>" --as-of <MONTH END>
   ```
4. **Exchange rates and prices** for the month end:
   ```bash
   .venv/bin/python tools/fetch_fx.py
   .venv/bin/python tools/fetch_prices.py csv --from-file "data/imports/<PRICES FILE>" --as-of <MONTH END>
   ```
   (or `tools/fetch_prices.py set ...` per instrument, or `tools/fetch_prices.py eodhd --as-of <MONTH END>`
   with a key in `.env`).
5. **Link transfers, then categorise** (this order):
   ```bash
   .venv/bin/python tools/match_transfers.py
   .venv/bin/python tools/categorize.py apply
   .venv/bin/python tools/categorize.py uncategorised --as-of <MONTH END> --limit 20
   ```
   Propose rules for what is left as in `workflows/review_data_quality.md` step 4 (owner's yes per rule).
   Then the month's large one-offs: `.venv/bin/python tools/txn_note.py candidates --month <YYYY-MM>`.
   Ask the owner what each was for and store a note only after their yes (`set ... --confirm`).
6. **Prove the books balance:**
   ```bash
   .venv/bin/python tools/reconcile.py
   .venv/bin/python tools/cashflow.py check --as-of <MONTH END>
   .venv/bin/python tools/data_quality.py --as-of <MONTH END>
   ```
   Do not go on to step 7 while `reconcile.py` shows differences or `data_quality.py` shows a high issue,
   unless the owner knowingly accepts it.
7. **Store the month-end net worth:**
   ```bash
   .venv/bin/python tools/snapshot_net_worth.py --as-of <MONTH END> --dry-run
   .venv/bin/python tools/snapshot_net_worth.py --as-of <MONTH END>
   ```
8. **The month's figures** (each is a tool result; nothing here is calculated by the agent):
   ```bash
   .venv/bin/python tools/net_worth.py --as-of <MONTH END>
   .venv/bin/python tools/cashflow.py summary --from <YYYY-MM> --to <YYYY-MM> --as-of <MONTH END>
   .venv/bin/python tools/cashflow.py compare --end <YYYY-MM> --months 1 --as-of <MONTH END>
   .venv/bin/python tools/cashflow.py recurring --as-of <MONTH END>
   .venv/bin/python tools/spending_check.py --month <YYYY-MM>
   .venv/bin/python tools/cashflow.py runway --as-of <MONTH END>
   .venv/bin/python tools/cashflow.py ladder --horizon 3 --as-of <MONTH END>
   .venv/bin/python tools/performance.py --from <PREVIOUS MONTH END> --to <MONTH END>
   .venv/bin/python tools/allocation.py concentration --as-of <MONTH END>
   .venv/bin/python tools/drift.py --as-of <MONTH END>
   ```
9. **Refresh the dashboard** (local file, full detail, stays on this machine):
   ```bash
   .venv/bin/python tools/export_dashboard.py --as-of <MONTH END>
   ```
   Only if the owner uses the Google Sheet: preview, then upload. The default level for Google is `totals`
   (no account, institution or asset names, no references, no transactions); `--level full` only when the
   owner asks for it in so many words:
   ```bash
   .venv/bin/python tools/export_dashboard.py --target google --as-of <MONTH END> --dry-run
   .venv/bin/python tools/export_dashboard.py --target google --as-of <MONTH END>
   ```
10. **Write the month summary** for the owner in the answer format of `workflows/ask_cfo.md` (short answer,
    figures with as-of dates, what is missing, figures block, verification). Optional file versions, built from
    a JSON spec that contains only values copied from the tool results of step 8:
    ```bash
    .venv/bin/python tools/build_pdf.py --spec "<SPEC.json>"
    .venv/bin/python tools/build_xlsx.py --spec "<SPEC.json>"
    ```
    Spec formats are in each tool's `--help`. Write the spec file to `outputs/`, not `.tmp/`: it holds
    financial figures. Both tools write to `outputs/` by default.
11. **Send it, only if the owner asks.** Dry run, show the owner the exact text, then send:
    ```bash
    .venv/bin/python tools/send_email.py --subject "Monthly close <YYYY-MM>" --body-file "<BODY FILE>" --dry-run
    .venv/bin/python tools/send_email.py --subject "Monthly close <YYYY-MM>" --body-file "<BODY FILE>"
    ```
    The recipient is fixed in `.env`; there is no way to name another one, by design.
12. **Back up again** now that the month is closed, and verify:
    ```bash
    .venv/bin/python tools/backup_ledger.py create --out "<BACKUP DIR>" --encrypt
    .venv/bin/python tools/backup_ledger.py verify "<BACKUP FILE>"
    ```

## How to read the output

- **`snapshot_net_worth.py`**: `status` is `stored`, `updated` (a number changed since an earlier run; shows
  `previous_net_worth`), `unchanged`, or the run exits 1 with `ok: false` when something could not be valued
  (`unvalued[]` says what and why). A refusal is the tool protecting the history: fix the missing price, rate
  or valuation. `--allow-incomplete` stores it anyway, marked `complete: false`; only with the owner's yes.
- **`cashflow.py summary`**: per month `income`, `spending`, `net`, `savings_rate` (a fraction; `null` without
  income), `spending_by_category` (uncategorised shows as `(uncategorised)`), `transfers` (`internal_moved`,
  `to_investments`, and `unmatched_*` = transfers with no partner found), `investment_accounts` (activity
  inside brokerage, crypto and pension accounts, which is **not** income or spending). `partial: true` marks a
  month the data does not cover completely. `complete: false` with `unconverted[]` means a currency had no rate.
- **`cashflow.py compare`**: `current`, `previous`, `change`, `change_pct` for income, spending, net and
  money moved to investments, and the categories that moved most.
- **`cashflow.py recurring`**: `active_monthly_cost`, each series with `cadence`, `last_amount`,
  `price_changes[]`; `stopped[]` means no charge for more than one and a half intervals, which can also be a
  missing import.
- **`cashflow.py runway`**: `runway_months` = liquid cash divided by average monthly spending; `accounts_counted`
  with each balance's `data_date`; `target.status` against the `cash_months` target. It assumes income stops
  completely.
- **`performance.py`**: `start_value`, `end_value`, `net_external_flows`, `gain`; `money_weighted_return` and
  `time_weighted_return` are fractions; over one month `xirr_annualised` is an extrapolation, so quote
  `return_over_period`. `risk` figures are estimates from few observations and are labelled so. `warnings[]`
  and `complete` say when the result is built on old or missing data.
- **`allocation.py concentration`**: `positions_above_threshold` (after looking through funds), with
  `threshold_source`.
- **`drift.py`**: `rows[]` per target with `status` (`within_band`, `below_min`, `above_max`), `outside_band`,
  `all_within_bands`. Amounts are distances to the target, not instructions.
- **`export_dashboard.py`**: `path`, `tabs[]`, `tools{}` (a sibling tool that was unavailable shows "Not
  available" on its tab), `data_warnings`.

## Expected deliverable

- A stored snapshot for `<MONTH END>` (`status: stored`, `updated` or `unchanged`).
- `outputs/dashboard.xlsx` rebuilt for `<MONTH END>`. For the dashboard page, also run
  `.venv/bin/python tools/build_dashboard.py --as-of <MONTH END>` (writes `outputs/dashboard.html`).
- A month summary to the owner: net worth and its change against the previous snapshot (from
  `export_dashboard.py`: `change_vs_previous`), income, spending, savings rate, the biggest category changes,
  recurring charges that changed price or stopped, runway, portfolio return for the month, anything above the
  concentration limit or outside its band, and the open data-quality items. Every figure with its as-of date.
- A verified backup.

## Edge cases and failure handling

- **A statement is not available yet:** close what there is, tell the owner the snapshot is refused or
  incomplete and why, and finish the close when the file arrives. Snapshots update themselves when re-run.
- **First ever close:** there is no previous snapshot, so the dashboard shows no change figure
  (`previous_snapshot: null`). To build history for months already imported:
  `.venv/bin/python tools/snapshot_net_worth.py --backfill <FROM> <TO>` (month ends; refused dates are listed
  under `refused_dates` and the run still exits 0).
- **Month end on a weekend or holiday:** there is no ECB rate and usually no price for that day. Valuation
  uses the latest earlier one, and reports its date. Quote that date.
- **Everything is uncategorised:** income and spending totals are still right (counted by sign), but the
  category breakdown is empty and `fi_date.py --from-ledger` may overstate spending. Say so.
- **Dividends, interest and fees inside investment accounts** are not part of income, spending or the savings
  rate; they are under `investment_accounts` and in `performance.py` (`income`, `costs`).
- **`performance.py --account` and `fees.py --account`** take an account id or bare account name, not
  `Institution/Name`.
- **Google upload fails half-way:** the sheet can be left partly empty until the next successful run; the
  local file is never touched by a Google run. Tell the owner; run it again.
- **Email or Telegram refused because the text contains an account number:** the guard is working. Remove the
  number. Do not pass `--allow-account-numbers` unless the owner insists for that one message.
- **The scheduled daily job** (`workflows/daily_sync.md`) does not replace this workflow: the close needs
  files and decisions only the owner can supply.

## Learned

