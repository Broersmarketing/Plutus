# Year-end pack for a tax adviser

## Objective
Hand the owner the facts of one calendar year in a form a tax adviser can use. No tax is calculated.

## Steps
1. `tools/data_quality.py`: stale accounts, missing prices and missing cost basis go at the top.
2. `tools/txn_note.py candidates --months 12 --as-of <YYYY>-12-31`: go through the large one-off
   transactions with the owner. For each one they explain, propose a purpose (`txn_note.py purposes`) and a
   short note in their words, show the `set` preview, and store it with `--confirm` after their yes. Gifts,
   loans and inheritances are what an adviser asks about; the pack lists every noted transaction of the year.
3. `tools/tax_year_pack.py --year YYYY --xlsx --pdf`, plus `--lightyear-gains "data/imports/<GAINS FILE>"`
   when the owner has Lightyear's capital gains statement for that year.
4. Report: the values at the start and the end per group, income and tax withheld, realised sales,
   the noted transactions per purpose (notes.by_purpose), each
   with its date; then what is incomplete (`complete`, `problems`, `unvalued`).
5. Say what the pack is not: it does not place anything in a box, applies no rate or allowance and does
   not choose a route. Refer the owner to a tax adviser.

## Edge cases
- A year that is not finished: the pack says `partial` and runs to today.
- An account without cost basis (Bitvavo): its sales and gains are unknown. Say so; do not estimate.

## Learned
(empty)
