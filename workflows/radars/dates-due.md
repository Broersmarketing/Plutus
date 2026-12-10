---
name: Dates coming up
description: A reminder, a loan end date, a goal date or a valuation review falls within 30 days
enabled: true
schedule: weekly:mon
check: dates.py
args: [list, --within, 30]
silence_days: 21
find:
  - type: each
    path: due
    key: [kind, name]
    message: "{name} ({kind}) is on {date}, in {days_until} days"
---
# Dates coming up Radar

## What it watches
`dates.py list --within 30`: your own reminders, the end date of each loan, the target date of each goal and
the day a manual valuation becomes more than a year old. A finding is anything dated within 30 days.

## After a trigger
1. Run `tools/dates.py list` and report the dates, soonest first, with where each comes from.
2. For a loan end or a fixed-rate reminder: say what the ledger holds about the loan and refer the owner to
   the lender for terms. For a valuation review: ask for a new value and record it with
   `tools/manual_asset.py` only after the owner gives one.

## Changing it
Change the window in `args`. Reminders are added with `tools/dates.py add` (ask the owner first).
