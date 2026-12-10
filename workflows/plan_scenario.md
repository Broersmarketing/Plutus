# Plan a scenario

## Objective

Answer a "what if" or "when" question with a model whose assumptions are chosen in the open: a stress test on
today's holdings, a Monte Carlo projection of a goal or a retirement pot, a financial-independence date, or a
debt calculation (schedule, extra repayments, repay or invest). The result is always a range under stated
assumptions. It is never a prediction, and it never ends in "so buy" or "so sell".

## When to use

| The owner asks | Model | Tool |
|---|---|---|
| "What happens to my net worth if shares fall 30%?", "if the dollar drops?", "if crypto crashes?" | Instant shock on current holdings | `tools/stress_test.py` |
| "What are the chances I reach X by year Y?", "Will this pot last 30 years if I take out Z a month?" | Monte Carlo, in today's money | `tools/monte_carlo.py` |
| "When could I stop working?", "How much do I need?" | Deterministic compound growth | `tools/fi_date.py` |
| "What does my mortgage cost over its life?", "What if I repay 200 extra a month?", "Repay or invest?" | Loan arithmetic | `tools/debt.py` |

## Inputs needed from the owner

| Model | The owner must supply | The ledger can supply |
|---|---|---|
| Stress test | Which scenario or which shocks; optionally monthly spending for the cash-months line | Holdings and their values |
| Monte Carlo | **Expected real return, volatility**, years, monthly contribution or withdrawal, target (or a goal name) | Start value (`--from-ledger invested` or `net_worth`), goal amount |
| FI date | **Real return, withdrawal rate, monthly saving** | Invested assets, annual spending |
| Debt | Annuity or linear; extra monthly amount or lump sum; for repay-or-invest the **assumed return** | Balance, rate, end date of a stored mortgage or loan (`--from-asset`) |

## How to choose assumptions

1. **The owner chooses; the tools never do.** Return, volatility, withdrawal rate and saving are required
   arguments on purpose. Ask for them.
2. **Do not supply a market forecast.** If the owner has no view and asks what to use, do not state a number
   as "the expected return". Offer to run a **spread** instead (a low, a middle and a high case that the owner
   names or agrees to) and show all of them side by side. The sensitivity commands below do exactly that.
   A figure quoted from the owner's own notes in `memory/preferences.md` ("I plan with 4% real") may be used,
   named as theirs.
3. **Real terms.** Monte Carlo and FI date work in today's money: the return is after inflation and spending
   stays constant. Say so in the answer. Do not mix a nominal return into them.
4. **Never one case alone.** Every projection is shown with at least the neighbouring cases:
   `fi_date.py` prints the date at one point lower and higher return by itself; for Monte Carlo run
   `sensitivity`; for repay-or-invest quote `breakeven_annual_return` next to the assumed return.
5. **Check the data first.** A model run on stale holdings gives a precise answer to the wrong question:
   ```bash
   .venv/bin/python tools/data_quality.py
   ```
   Report high and medium issues before the result. Every `--from-ledger` output also carries `unvalued`,
   `stale` and `complete`.
6. **Keep it reproducible.** Monte Carlo uses `--seed 42` and 10000 trials by default; quote the seed and
   trial count so the run can be repeated.
7. **Structured facts go in the ledger, not in the conversation.** A goal amount belongs in
   `tools/goals_targets.py goal set` (owner's yes), so `--goal` can read it.

## Steps

All commands run from the project root. Add `--as-of <YYYY-MM-DD>` to value the ledger on a past date.

### A. Stress test

1. Show the shipped scenarios, all hypothetical round numbers, none a replay of a historical event:
   ```bash
   .venv/bin/python tools/stress_test.py --list
   ```
2. Run a named scenario. Use `--look-through` when ETFs or funds are held, so the shock reaches what is
   inside them:
   ```bash
   .venv/bin/python tools/stress_test.py --scenario equities_down_30 --look-through --monthly-spending <AMOUNT>
   ```
   `--monthly-spending` adds the liquid-cash-in-months line; take the amount from
   `tools/cashflow.py runway` (`average_monthly_spending`), not from memory.
3. Or the owner's own shocks (`dimension:bucket=fraction`; dimensions `asset_class`, `currency`, `country`,
   `sector`, `instrument`):
   ```bash
   .venv/bin/python tools/stress_test.py --shock asset_class:equity=-0.3 --shock currency:USD=-0.15 --look-through
   ```

### B. Monte Carlo

1. Saving towards a goal, starting from what is invested today:
   ```bash
   .venv/bin/python tools/monte_carlo.py run --from-ledger invested --monthly-contribution <AMOUNT> --years <N> --real-return <R> --volatility <V> --goal "<GOAL NAME>"
   ```
   With a plain amount instead of a stored goal: `--target <AMOUNT>`. With an explicit start:
   `--start-value <AMOUNT>` instead of `--from-ledger`.
2. Living off a pot:
   ```bash
   .venv/bin/python tools/monte_carlo.py run --start-value <AMOUNT> --monthly-withdrawal <AMOUNT> --years <N> --real-return <R> --volatility <V>
   ```
3. Always follow with the grid around the owner's case:
   ```bash
   .venv/bin/python tools/monte_carlo.py sensitivity --from-ledger invested --monthly-contribution <AMOUNT> --years <N> --real-return <R> --volatility <V> --target <AMOUNT> --returns <R_LOW>,<R>,<R_HIGH> --vols <V_LOW>,<V>,<V_HIGH>
   ```

### C. Financial-independence date

1. From the ledger (invested assets, and spending averaged over the last complete months):
   ```bash
   .venv/bin/python tools/fi_date.py --from-ledger --monthly-saving <AMOUNT> --real-return <R> --withdrawal-rate <W>
   ```
2. With the owner's own spending figure (it wins over the ledger's):
   ```bash
   .venv/bin/python tools/fi_date.py --from-ledger --annual-spending <AMOUNT> --monthly-saving <AMOUNT> --real-return <R> --withdrawal-rate <W>
   ```
   Check `from_ledger.spending` before trusting step 1: its definition differs from `tools/cashflow.py` and it
   overstates spending when transfers are unmatched or transactions uncategorised (see edge cases).

### D. Debt

1. What is stored, and the schedule that follows from it:
   ```bash
   .venv/bin/python tools/manual_asset.py list
   .venv/bin/python tools/debt.py schedule --from-asset "<LOAN>" --type annuity
   ```
   Ask the owner whether the loan is annuity or linear; the ledger does not store it and the tool assumes
   annuity. Explicit `--principal`, `--rate`, `--months` work without any ledger.
2. Extra repayments:
   ```bash
   .venv/bin/python tools/debt.py payoff --from-asset "<LOAN>" --extra <MONTHLY EXTRA> --type annuity
   ```
   (`--lump-sum <AMOUNT>` for a one-off, alone or together with `--extra`.)
3. Repay early or invest the same money:
   ```bash
   .venv/bin/python tools/debt.py prepay-vs-invest --from-asset "<LOAN>" --extra <MONTHLY EXTRA> --return <R> --type annuity
   ```

### E. Plans, rent or buy, refinancing

- Named plans with life events: `tools/plan.py` (`set`, `event add`, `run`, `compare`). The owner gives the
  return and volatility on every run. `compare` uses the same random paths for every plan.
- Rent or buy: `tools/rent_vs_buy.py`. Run it for at least two sets of growth and return assumptions and
  show both; if the answer flips between them, say that the model does not decide it.
- Refinancing: `tools/debt.py refinance`. The new rate and the switching costs come from the lender.
- Closing step: offer a PDF of the options, assumptions and trade-offs (`tools/build_pdf.py`), and offer to
  record the decision in `memory/decisions.md` (the owner's yes is needed for that write).

## How to read the output

**Stress test**: `net_worth_before`, `net_worth_after`, `loss`, `loss_pct_of_net_worth`; `positions[]` (what a
shock touched, largest loss first, with `shocks_applied`); `not_covered[]` and `not_covered_value` (holdings
no shock touched: usually property, cash and debt); `shocks_without_match[]` (a shock that hit nothing, often
a sign `--look-through` was forgotten or a bucket is misspelled); `liquid_cash.months_before/after`;
`assumptions.not_modelled`; `warnings[]`.

**Monte Carlo**: `end_value.p5 ... p95` (percentiles of the final value in today's money);
`target.probability_reached` with `std_error`; for withdrawals `withdrawal.probability_not_depleted`;
`path_by_year[]`; `assumptions` (everything that went in, plus `not_modelled`); `statement` (the caveat to
repeat). In `sensitivity`, `grid[]` holds one cell per return and volatility pair; `is_base_case` marks the
owner's.

**FI date**: `target_amount` (annual spending divided by the withdrawal rate), `fi.date` and `fi.years`
(`reached: false` when not reached within `--max-years`), `gap_today`, `progress_pct_today`,
`sensitivity_return[]` (one point lower, base, one point higher), `table[]` per year, `assumptions.sources`
(which inputs came from the ledger and which from the owner), `warnings[]`.

**Debt**: `assumptions[]` (each with its source), `stored_loan`, `payment_check` (appears when the stored
monthly payment differs from the calculated one: the loan type, rate or end date in the ledger is probably
not what the lender uses; resolve this with the owner before quoting anything), `summary` (payoff month,
total interest), `difference.months_sooner` and `interest_saved`, and for repay-or-invest `prepay`, `invest`,
`end_value_invest_minus_prepay`, `breakeven_annual_return`, `note`.

## How to present the result

1. **Label it first:** "Model result, not a forecast."
2. **Assumptions before numbers**, each marked with where it came from: the owner (said today), the owner's
   notes (file and date), or the ledger (as-of date).
3. **The range, not the middle.** For Monte Carlo give p5, p50 and p95 together, and the probability with its
   standard error. For FI give the three dates from `sensitivity_return`. For a stress test give the loss and
   what was not covered.
4. **What the model leaves out**, taken from `not_modelled` in the output: taxes, fees, changing rates,
   early-repayment penalties, fat tails, one flow direction per run.
5. **Trade-offs, no verdict.** For repay or invest: repaying saves a known amount of interest; investing gives
   an uncertain result that can be negative; the break-even return is the dividing line. Which side to choose
   is the owner's decision. Never name an instrument to buy or sell.
6. **Where law decides, refer on.** Mortgage interest deduction, box 3, early-repayment penalties and pension
   rules are not modelled: point to the lender's terms and a tax adviser.
7. **Figures block and verification** as in `workflows/ask_cfo.md`. The assumptions (return, volatility,
   years, extra payment) are echoed in the tool output, so each gets its own figures line with the model tool
   as its source. The checker needs the `as_of` date of a line to occur in that tool run: `monte_carlo.py`
   with `--start-value` prints no date, so pass `--as-of <YYYY-MM-DD>` (today) on such runs and use that date.
8. **Offer to record the decision** if the owner makes one: propose the entry for `memory/decisions.md`
   (decision, reasoning, assumptions at the time) and write it only after their yes.

## Expected deliverable

An answer with: the label, the assumptions and their sources, the range of outcomes, what is not modelled, the
trade-off in plain words, the data-quality caveats, and the figures block. Optionally a PDF or workbook built
with `tools/build_pdf.py` / `tools/build_xlsx.py` from the same tool results.

## Edge cases and failure handling

- **A required assumption is missing:** the tool exits with code 2 and a plain usage message, not JSON. Ask the
  owner for the missing input.
- **`fi_date.py --from-ledger` spending is overstated** when internal transfers are not matched or
  transactions are uncategorised (every uncategorised outflow counts). Run `tools/match_transfers.py` and
  `tools/categorize.py apply` first. With twelve complete months in the ledger, the spending figure of
  `.venv/bin/python tools/cashflow.py summary --months 12` (`total.spending`, when `total.months` is 12) can be
  passed as `--annual-spending`. With fewer months there is no tool that annualises it: ask the owner for
  their annual spending instead of multiplying yourself.
- **Fewer than twelve complete months:** `fi_date.py` warns and averages what there is.
- **"Invested assets"** means all priced positions plus manual assets of kind pension or private_investment.
  Broker cash, property and all debts are excluded. The definition is printed in the output; repeat it.
- **A euro-quoted world ETF gets no USD shock**, even with `--look-through`: fund constituents carry no
  currency. Say that currency stress is understated for such funds.
- **Without `--look-through`, the equity scenarios treat every ETF and fund as an equity fund,** so a bond ETF
  is shocked as equity; and country or sector shocks do not reach funds at all (the tool warns).
- **A goal in another currency than the base currency:** `--goal` refuses. Use `--target` with an amount the
  owner gives in the base currency.
- **Saving first, then withdrawing** cannot be done in one Monte Carlo run. Run the saving phase, then let the
  owner choose a start value for the withdrawal phase (for example the p25 or p50 of the first run, quoted
  from that output), and say that the two runs are chained by hand.
- **After extra repayments the tool keeps the regular payment and shortens the term.** Many Dutch lenders
  lower the payment instead. Ask the owner which applies; the tool only models the first.
- **`payment_check` on the demo mortgage** (stored payment 1050.00 against a calculated 1163.59) is the tool
  working as intended, not an error.
- **Monte Carlo figures can change after a numpy upgrade** even with the same seed; `numpy_version` is in the
  output. Re-run rather than compare with an old report.
- **Net worth at or below zero:** `loss_pct_of_net_worth` is `null`. Give the amounts only.

## Learned

