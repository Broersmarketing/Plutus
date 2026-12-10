---
name: Allocation drift
description: A bucket of the portfolio is outside its target band
enabled: true
schedule: weekly:mon
check: drift.py
args: [--basis, portfolio]
silence_days: 30
find:
  - type: each
    path: outside_band
    key: [dimension, bucket]
    fingerprint_fields: [status]
    message: "{dimension} '{bucket}' is {actual:pct} of the portfolio ({status}); band {min:pct} to {max:pct}, target {target:pct}"
---
# Allocation drift Radar

## What it watches
Every row of the targets table with a band (asset class, currency, country or sector). `drift.py`
compares the actual share with the band; a finding is one bucket outside it. Moving from below the band
to above it counts as a new finding.

## After a trigger
1. Run `tools/drift.py` for the alert date and report, per bucket outside its band: actual share,
   target, band, and `amount_to_band` / `amount_to_target` (the distance in money).
2. State the basis (`portfolio` = positions only) and whether anything was unvalued or stale; an
   incomplete valuation shifts every share.
3. The amounts are distances, not instructions. Show the trade-offs of the usual ways to close a gap
   (direct new money there, or move existing money) without naming an instrument to buy or sell.
4. If the band itself no longer fits the owner's plan, say that changing the target is also an option.

## Changing it
Targets: `tools/goals_targets.py target set --dimension asset_class --bucket etf --target 0.60 --min 0.50 --max 0.70`.
For country or sector targets through funds add `--look-through` to `args`.
