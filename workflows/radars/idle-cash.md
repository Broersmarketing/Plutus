---
name: Idle cash
description: Liquid cash covers more months of spending than the limit
enabled: true
schedule: monthly:1
check: cashflow.py
args: [runway, --months, 6]
silence_days: 90
find:
  - type: threshold
    path: runway_months
    op: ">"
    limit: 12
    message: "Liquid cash of {result.liquid_cash:money} {result.base_currency} covers {value} months of spending (average {result.average_monthly_spending:money} a month); this Radar's limit is {limit} months"
---
# Idle cash Radar

## What it watches
`cashflow.py runway`: cash in checking and savings accounts divided by average monthly spending over the
last 6 complete months. A finding means the cash covers more than 12 months of spending.

## After a trigger
1. Run `tools/cashflow.py runway` and report liquid cash, the accounts counted, average monthly
   spending and the months it covers, each with its data date.
2. Check the spending side before the cash side: uncategorised transactions and unmatched transfers
   distort the average (`notes`, and `tools/cashflow.py summary`). If spending is understated, the
   number of months is overstated.
3. Compare with the owner's own cash target (`target` in the output, from the `cash_months` row).
4. Ask what the cash is for (a planned purchase, tax bill, buffer) before calling it idle. Present
   options as trade-offs; do not recommend a product.

## Changing it
Edit `limit` in the front matter. The owner's own target is separate:
`tools/goals_targets.py target set --dimension cash_months --bucket '*' --target 6 --min 3`.
