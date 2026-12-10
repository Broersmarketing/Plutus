# Onboard an account, asset or debt

## Objective

Get one new thing into the ledger so that it shows up in net worth with a date and a source: a bank account,
a brokerage or crypto account, a credit card, or something no institution reports (home, car, private stake,
pension, mortgage, loan).

## When to use

- First-time setup, once per account.
- The owner opens a new account or buys or sells a property, car or private holding.
- `tools/data_quality.py` reports `account_no_data` or `valuation_missing`.

Not for loading statements into an account that already exists: that is `workflows/import_statement.md`.

## Inputs needed from the owner

| For | Ask |
|---|---|
| Any account | Institution name and country; what to call the account; kind (checking, savings, brokerage, pension, crypto, credit_card, loan, mortgage, manual); currency |
| Bank account or card | The IBAN or account number. The owner types it into the command or the terminal; it is stored in the ledger and shown masked from then on |
| Brokerage, crypto | Tax wrapper if any (for example `taxable`, `pension`); whether the broker offers a portfolio export or only a transactions export |
| Starting point | A balance on a known date (from a statement), preferably the day before the first transaction that will be imported |
| Property, vehicle, private holding | A value, its date, how it was arrived at, purchase date and price if known |
| Mortgage or loan | Amount still owed and the date of that figure, annual interest rate, monthly payment, end date, annuity or linear, which asset it is secured on |

Do not ask for, and do not accept, online-banking passwords, card numbers or API keys with trading or payment
rights. This system is read-only towards banks and brokers.

## Steps

All commands run from the project root. They act on `data/ledger.db` unless `--db PATH` is given.

The app's Accounts screen can add an account, a manual asset, or a mortgage or loan with its first value. It
shows what will be stored first and logs each change in `data/app_audit.jsonl`. A new value for an existing
item, or closing one, still goes through the steps below. To keep a home's value current between real
valuations: `tools/house_index.py fetch --region <code>`, then `tools/house_index.py estimate --asset "<ASSET>"`;
show the owner the preview and add `--confirm` only after they agree. The result is an estimate from a
published price index, never a valuation, and it never resets the yearly revalue reminder.

1. **Make sure the ledger exists** (safe to repeat):
   ```bash
   .venv/bin/python tools/db_init.py
   ```
2. **See what is already there**, so nothing is added twice:
   ```bash
   .venv/bin/python tools/account.py list
   .venv/bin/python tools/manual_asset.py list
   ```
3. **Add the institution** (returns `created: false` and changes nothing if it exists):
   ```bash
   .venv/bin/python tools/account.py add-institution --name "<INSTITUTION>" --kind bank --country NL
   ```
   Kinds: `bank`, `broker`, `exchange`, `wallet`, `pension`, `manual`.
4. **Add the account.** Pick the variant that fits:
   ```bash
   # bank account
   .venv/bin/python tools/account.py add-account --institution "<INSTITUTION>" --name "<ACCOUNT>" --kind checking --currency EUR --ext-ref "<IBAN>"
   # brokerage or crypto account
   .venv/bin/python tools/account.py add-account --institution "<INSTITUTION>" --name "<ACCOUNT>" --kind brokerage --currency EUR --tax-wrapper taxable
   # credit card (a debt: balances are the amount owed, as a positive number)
   .venv/bin/python tools/account.py add-account --institution "<INSTITUTION>" --name "<ACCOUNT>" --kind credit_card --liability
   # an account you will only ever update by hand
   .venv/bin/python tools/account.py add-account --institution "<INSTITUTION>" --name "<ACCOUNT>" --kind savings --sync-method manual --stale-after-days 95
   ```
   `--stale-after-days` (default 35) is how old the newest balance may get before the account is reported as
   stale. Raise it for accounts that only get a quarterly or yearly statement.
5. **Give it a starting point.**
   - If statements will be imported, record the opening balance on the day before the first imported entry.
     This creates the one `opening_balance` transaction and the matching balance, so every later import can be
     reconciled from that date:
     ```bash
     .venv/bin/python tools/account.py opening-balance --account "<INSTITUTION>/<ACCOUNT>" --date <YYYY-MM-DD> --amount <AMOUNT>
     ```
   - If the account is updated by hand, record a statement balance instead (repeat whenever there is a new
     statement; the same date is replaced, not duplicated):
     ```bash
     .venv/bin/python tools/account.py set-balance --account "<INSTITUTION>/<ACCOUNT>" --date <YYYY-MM-DD> --amount <AMOUNT>
     ```
   - A bank CSV with a running-balance column, a CAMT.053 file and an MT940 file carry their own opening and
     closing balances. For those, import first (`workflows/import_statement.md`), then add the opening balance
     for the date the import reports as `balances[role=opening].as_of`.
6. **Property, vehicles, private holdings, pensions without a feed** are manual assets, not accounts:
   ```bash
   .venv/bin/python tools/manual_asset.py add --name "<ASSET>" --kind property --value <VALUE> --as-of <YYYY-MM-DD> --method user_estimate --note "<WHERE THE VALUE CAME FROM>" --acquired-date <YYYY-MM-DD> --acquired-cost <COST>
   ```
   Kinds: `property`, `vehicle`, `private_investment`, `collectible`, `pension`, `cash`, `other`.
   Methods: `user_estimate`, `official_valuation`, `appraisal`, `statement`, `purchase_price`, `index_adjusted`,
   `market_listing`, `other`. The note is required: it is the source of the number.
7. **Mortgages and loans** are manual liabilities. The value is the amount still owed, entered positive:
   ```bash
   .venv/bin/python tools/manual_asset.py add --name "<LOAN>" --kind mortgage --value <OWED> --as-of <YYYY-MM-DD> --method statement --note "<LENDER STATEMENT, DATE>" --interest-rate <RATE> --monthly-payment <PAYMENT> --end-date <YYYY-MM-DD> --linked-to "<ASSET>"
   ```
   `--interest-rate` is an annual fraction (`0.0385` = 3.85%). The ledger has no field for annuity or linear;
   ask the owner and, with their yes, record it in the `--notes` text so `workflows/plan_scenario.md` can pass
   the right `--type` to `tools/debt.py`.
8. **Later revaluations** (a new valuation letter, a yearly mortgage statement):
   ```bash
   .venv/bin/python tools/manual_asset.py revalue --asset "<ASSET>" --value <VALUE> --method official_valuation --note "<SOURCE>" --as-of <YYYY-MM-DD>
   ```
9. **Check the result:**
   ```bash
   .venv/bin/python tools/net_worth.py
   .venv/bin/python tools/data_quality.py
   ```

## How to read the output

- `account.py add-*`: `created: true` means a new row; `false` means it already existed and nothing changed.
  `account.ref` is the masked reference (last four characters).
- `account.py opening-balance`: `warning` appears when transactions already exist before the chosen date. Then
  the date is wrong: use `--replace` with an earlier date.
- `manual_asset.py add`: `asset.is_liability` is set by the kind (mortgage and loan are liabilities).
  `warnings` says so when no value was given (the item is then unvalued) or the value date is in the future.
- `net_worth.py`: the new item must appear under `by_account` (accounts as `Institution / Name`, manual items
  as `Manual / Name`). Anything listed under `unvalued` is in the ledger but not in the total, with the reason
  in `missing`.
- `data_quality.py`: `account_no_data` for the new account means step 5 was skipped.

## Expected deliverable

The new account, asset or debt is listed by `account.py list` or `manual_asset.py list`, has at least one dated
balance or valuation, and appears in `net_worth.py` with no entry under `unvalued`. Tell the owner the as-of
date and the source of the figure that was stored.

## Edge cases and failure handling

- **Any tool returns `ok: false`:** stop, show the `error` text, fix the cause. Do not work around a refusal
  by editing the database.
- **Account in another currency:** pass `--currency`. Its value needs an ECB rate: run
  `.venv/bin/python tools/fetch_fx.py` and check `ledger_currencies_without_rate` is empty.
- **Ambiguous account reference** (two accounts with the same name): use `Institution/Name` or the id from
  `account.py list`.
- **A loan that is an account at a bank** (the lender gives a transaction export): add it as an account with
  `--kind loan --liability` instead of a manual liability. Payments to it that are matched as internal
  transfers then drop out of spending completely, including the interest part, unless the lender books
  interest as its own transaction. Say this to the owner when cash flow is discussed.
- **Brokerage cash:** the broker positions import does not read a cash line. Record broker cash with
  `account.py set-balance` whenever positions are imported.
- **Closing an account or selling an asset:** `tools/account.py close --account "<INSTITUTION>/<ACCOUNT>" --date <YYYY-MM-DD>`
  (warns if the last balance is not zero) and
  `tools/manual_asset.py close --asset "<ASSET>" --date <YYYY-MM-DD> --note "<WHY>"`. History is kept.
- **The owner wants a joint or business account included:** stop and ask first. The plan assumes only the
  owner's own, privately held accounts.

## Learned

