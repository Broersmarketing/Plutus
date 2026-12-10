---
name: Weekly spending
description: Spending so far this month is well above the same point in previous months
enabled: true
schedule: weekly:mon
check: radar_run.py
args: [probe, spending-pace, --months, 3]
silence_days: 14
find:
  - type: threshold
    path: ratio
    op: ">"
    limit: 1.25
    message: "Spending so far in {result.month} is {result.spending_to_date:money} {result.base_currency}: {value:pct0} of the usual {result.average_to_date:money} by day {result.day_of_month} of the month (average of the previous {result.months_used} months)"
---
# Weekly spending Radar

## What it watches
`radar_run.py probe spending-pace`: spending from the 1st of the month to the check date, against the
average of the same days in the previous three months. A finding means this month runs more than 25%
above that pace. All amounts come from `cashflow.py summary`.

## After a trigger
1. Run `tools/radar_run.py probe spending-pace` for the alert date and report this month's figure, each
   previous month's figure and the average.
2. Run `tools/cashflow.py compare` and `tools/cashflow.py summary --months 4` to see which categories
   differ. Report the largest changes by category from the tool output.
3. Check for one-off causes before calling it a trend: a yearly bill, a large single payment, a transfer
   that was not matched (`tools/match_transfers.py`), or uncategorised transactions.
4. Early in a month one early bill can move the ratio a lot; mention the day of the month.

## Changing it
Edit `limit` (1.25 = 25% above the usual pace) or `--months` in the front matter.
