---
name: Large move
description: Net worth or the price of a holding moved a lot since the previous run
enabled: true
schedule: daily
check: net_worth.py
args: [--lines]
silence_days: 7
find:
  - type: changed
    path: net_worth
    by_pct: 5
    message: "Net worth moved {direction} {change_pct:abspct} since {previous_as_of}: from {previous:money} to {current:money} {result.base_currency}"
  - type: changed
    over: lines
    key: [account, label]
    where: "type == position"
    path: price
    by_pct: 10
    message: "{label} price moved {direction} {change_pct:abspct} since {previous_as_of}: from {previous} to {current} {currency}; the holding is now worth {value_base:money} {result.base_currency}"
---
# Large move Radar

## What it watches
Two things, each compared with the previous run of this Radar on an earlier date:
- net worth moving more than 5%;
- the price of any held position moving more than 10%.
Run daily, "previous run" is yesterday, or the last day the job ran. The first run only records the
starting values. A price that did not update does not move, so stale prices keep this Radar quiet:
the data-stale Radar covers that.

## After a trigger
1. Run `tools/net_worth.py --lines` for the date of the alert and for the date it was compared with
   (`compared_with` in the run result). Report both with their data dates.
2. For a net worth move, find the cause in the lines that differ: a price, a new valuation of a manual
   asset, a deposit or withdrawal, or an account that was imported or went missing. A jump caused by
   new or missing data is a data event, not a market event; say which it is.
3. For a price move, give the old and new price with their price dates and the effect on the holding's
   value. Check `tools/data_quality.py` for a wrong price (for example a price in pence, or a split).
4. No forecasts, and no suggestion to buy or sell.

## Changing it
Edit `by_pct` in the front matter. Use `by_abs` for a fixed amount instead of a percentage.
