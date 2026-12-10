---
name: Budget exceeded
description: Spending in a budget category is above its monthly limit
enabled: true
schedule: weekly:mon
check: budget.py
args: [status]
silence_days: 14
find:
  - type: each
    path: over_budget
    key: [category]
    message: "{category}: spent {spent:money} of a monthly limit of {monthly_limit:money}, over by {over_by:money} {result.base_currency} (spending through {result.as_of})"
---
# Budget exceeded Radar

## What it watches
`budget.py status`: for each budget, spending this month against the limit you set. A finding is a category
whose spending is above its limit. It stays silent while there are no budgets.

## After a trigger
1. Run `tools/budget.py status` and report limit, spent and what is over, with the date spending runs to.
2. Check `notes`: uncategorised spending sits outside every budget, and a refund lowers spending.
3. Show which transactions make up the category this month (`tools/cashflow.py summary`), largest first.
4. Do not suggest what to cut. Ask whether the limit or the month was unusual.

## Changing it
The limit is yours: `tools/budget.py set --category NAME --monthly AMOUNT` (ask the owner first).
