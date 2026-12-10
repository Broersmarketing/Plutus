---
name: Concentration
description: A single holding above the position limit, counting what funds hold as well
enabled: true
schedule: weekly:mon
check: allocation.py
args: [concentration]
silence_days: 30
find:
  - type: each
    path: positions_above_threshold
    key: key
    message: "{name} is {share_of_portfolio:pct} of the portfolio ({total_value:money} {result.base_currency}); the limit is {threshold:pct}"
---
# Concentration Radar

## What it watches
Each holding's share of the portfolio after look-through (a share held directly plus the part held
through funds). The limit is the `position` row in the targets table (`*` for all holdings, or one row
per symbol or ISIN); `allocation.py concentration` reads it. A finding is one holding above its limit.
The Radar alerts when the set of holdings above the limit changes, and reminds after `silence_days`.

## After a trigger
1. Run `tools/data_quality.py` first. If a held fund has no or old look-through data, say so before
   anything else: the shares below are then incomplete.
2. Run `tools/allocation.py concentration` for the same date. Use `positions_above_threshold` (direct and
   indirect value, which funds it comes through) and `issuers`.
3. Explain each finding: how much is held directly, how much through which fund, and the limit it is
   compared with (`threshold_source` says where the limit comes from).
4. Entries such as "Rest of US" are remainder lines of a fund's holdings file, not one company. Say
   that plainly; they point at a coarse holdings file, not at a concentrated position.
5. If the owner asks what would bring a holding under the limit, give the amount above the limit from
   the tool figures. Do not name anything to buy or sell.

## Changing it
The limit lives in the ledger: `tools/goals_targets.py target set --dimension position --bucket '*' --max 0.10`.
The schedule and the reminder period are in the front matter above.
