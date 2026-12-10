---
name: Subscriptions
description: A recurring charge is new, changed price or stopped
enabled: true
schedule: weekly:mon
check: cashflow.py
args: [recurring]
silence_days: 30
find:
  - type: changed
    over: recurring
    key: key
    report: appeared
    message: "New recurring charge: {name}, {last_amount:money} {currency} {cadence} (about {annual_cost:money} a year)"
  - type: changed
    over: recurring
    key: key
    path: last_amount
    by_abs: 0
    message: "{name} changed price: from {previous:money} to {current:money} {currency} ({cadence}, last charged {last_date})"
  - type: changed
    over: stopped
    key: key
    report: appeared
    message: "{name} seems to have stopped: last charge of {last_amount:money} {currency} on {last_date}"
---
# Subscriptions Radar

## What it watches
The list of recurring charges from `cashflow.py recurring`, compared with the previous run of this Radar:
a charge that is new on the list, one whose last amount differs, and one that moved to the stopped list.
The first run only records the list.

## After a trigger
1. Run `tools/cashflow.py recurring` and report the charge, its cadence, last date and amount, and the
   monthly and yearly cost.
2. For a price change give the old and new amount and the yearly difference from the tool output
   (`price_changes`). Do not calculate it yourself.
3. "Stopped" means no charge for more than one and a half intervals. Check `tools/data_quality.py`
   first: if the account has no recent import, the charge is probably just not imported yet.
4. A "new" charge needs at least three occurrences to be recognised, so it started months ago. Give
   the first date.
5. The same merchant under two spellings shows up as one stopping and one starting. Say so when the
   names and amounts suggest it.

## Changing it
Yearly charges need `--min-occurrences 2` in `args` to be seen within two years.
