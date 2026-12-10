---
name: Data stale
description: A serious data problem that makes the numbers unreliable
enabled: true
schedule: daily
check: data_quality.py
args: [--min-severity, high]
silence_days: 7
find:
  - type: each
    path: issues
    key: [code, subject]
    where: "severity == high"
    message: "{subject}: {detail}"
---
# Data stale Radar

## What it watches
`data_quality.py` issues of severity high: an account with no data, a held instrument without a price,
a missing FX rate, a manual asset without a valuation, and similar. Each one means a number in net
worth, allocation or cash flow is missing or wrong.

## After a trigger
1. Run `tools/data_quality.py` and list the high issues first, each with `how_to_fix` from the output.
2. Say which answers are affected until it is fixed (for example: net worth leaves out a position with
   no price).
3. Offer the fix that matches: import a newer export, `tools/fetch_prices.py`, `tools/fetch_fx.py`,
   `tools/manual_asset.py revalue`. Run nothing that writes to the ledger without the owner's yes.
4. Run this Radar again after the fix to confirm it is clear.

## Changing it
Use `--min-severity medium` in `args` and drop the `where` line to hear about medium issues too.
