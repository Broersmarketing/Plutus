# A conversation about diversification and allocation

## Objective

Help the owner understand how their money is spread, decide on a target mix they can live with, and see how
new money gets them there. The owner decides; this workflow brings the figures, the trade-offs and, when asked,
sourced facts about candidate funds. It never ends in "buy X" or "sell Y", and it never calls a fund the best.

Used by the conversation in the app (Claude, `local_cfo/conversation.py`, whose instructions carry a condensed
version of these steps) and by an interactive session in this project, which follows `workflows/ask_cfo.md`
for every figure.

## When to use

"How diversified am I?", "Am I too concentrated?", "Help me choose a mix", "How much in bonds?", "Is my
regional spread sensible?", "How should I invest my monthly savings?", "Compare these two ETFs".

## Inputs

| From the ledger (tools) | From the owner |
|---|---|
| Allocation by asset class, region, currency, sector, with look-through; largest holdings | Horizon: when the money is needed, for what |
| Concentration over the owner's own limit; fund overlap | How they expect to react to a large fall (the profile may already say) |
| Drift against stored targets; fees per year | Return and volatility assumptions for any projection, or agreement to a low/middle/high spread |
| The owner's profile answers and stored targets | Which options they want compared; the final choice |

## Steps

1. **Data first.** The data check runs by code at the start of the conversation and each new day. Stale
   accounts, unvalued holdings or a missing look-through file (`lookthrough_missing`) change every share below:
   say so first, with its effect.
2. **The current picture.** One turn, several lookups:
   - `allocation` with `look_through` (asset class, region, currency, sector; largest holdings)
   - `concentration` (above the owner's single-position limit) and `fund_overlap`
   - `drift` (against stored targets; `basis` financial when cash has a target)
   - `fees` per year
   Describe; don't judge yet. Overlap is described, a fund is never called redundant.
3. **What the owner wants.** Read `owner_profile` and `targets` first; ask only what is missing: horizon,
   purpose, reaction to a fall, how much cash they want to keep. One or two questions at a time.
4. **Two or three candidate mixes.** Named by the owner or offered as plain alternatives (for example a more
   and a less defensive one). For each:
   - `stress_test` with `mix` and a named scenario (`equities_down_30`, `broad_risk_off`, ...): the loss of
     the mix next to today's actual holdings, from the tool's `comparison` block;
   - `monte_carlo_sensitivity` under assumptions the owner gives or agrees to (`plan_scenario.md`: real
     terms, never one case alone), labelled "model result, not a forecast".
   Show the trade-off: a smaller fall against a lower range of outcomes. No mix is "right".
5. **Facts on candidate funds (optional).** For each bucket the owner wants to fill, `propose_research` with a
   `fund_compare` question that names indexes and instruments but no amounts or weights. The owner sees the
   exact text and presses Run (or Skip). The memo comes back through `read_research` with checked quotations:
   index, costs, size, domicile, replication. Set the candidates side by side; the choice stays the owner's.
6. **The owner chooses.** `propose_targets` with the bands they chose (fractions of 1; `region` and
   `position` `*` for a single-holding limit; `cash_months` in months). The owner reviews the exact preview and
   presses Store; the app logs it. The conversation is told at its next turn.
7. **How new money closes the gap.** `drift` with `new_money` (and `dimension`): the split of a monthly
   deposit over the buckets below target. These are amounts toward targets, not orders; nothing is sold.
   Selling to rebalance is the owner's decision and may have tax effects: refer to a tax adviser.

## Output

Short, in the owner's language: the answer, the figures with their dates, the trade-offs, what is missing,
and the next step (a question back, a comparison, a proposal). Every number comes from a tool result, the
owner's own words or a checked quotation; the app checks this after every answer.

## Edge cases

- **No look-through data for a fund:** its money is in `fund_not_looked_through` for region and in the
  fund's own country otherwise. Say so; the owner can import the issuer's holdings file
  (`tools/import_fund_holdings.py`).
- **A country missing from `tools/lib/regions.json`:** it shows as `unmapped`, never guessed. The owner may
  edit the file (it follows the MSCI classification as known in 2025).
- **Euro-quoted world ETFs:** the currency of what is inside them is not in the ledger, so currency exposure
  and a currency shock are understated. Say so when currency comes up.
- **"Which ETF should I buy?"** Show the candidates side by side with sourced facts and what each does to
  the owner's own targets and limits; decline the verdict in one sentence.
- **Tax, inheritance, pension rules:** what the ledger shows, then refer on (`CLAUDE.md` rule 8).
- **At data scope `totals`** concentration, overlap, fees and holding names are not visible: say what cannot
  be seen and that `CLAUDE_SCOPE=investments` would show it (the owner's choice).

## Learned

(empty)
