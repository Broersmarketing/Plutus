# Plutus: owner's guide

The long version. The short one, with a five-minute try on made-up data, is the [README](../README.md).

## What this is

A personal CFO that runs on your own machine, for one person: you.

- **A ledger** (`data/ledger.db`, SQLite) holds your accounts, transactions, holdings, prices, exchange rates,
  property, debts, goals and targets. Every row knows which file or entry it came from and on what date.
- **Tools** (`tools/*.py`) do all the maths: net worth, cash flow, allocation, returns, fees, stress tests,
  projections, debt schedules, the dashboard, reports and alerts. They are plain Python, give the same answer
  every time, and none of them calls an AI model.
- **Workflows** (`workflows/*.md`) are the step-by-step procedures.
- **The agent** (Claude, opened in this folder) reads the workflows, runs the tools and explains the results.
  Its rules are in `CLAUDE.md`. The short version: it may not state a number that a tool did not produce in
  that session, it may not do arithmetic itself, it tells you what data is missing before it answers, and it
  never tells you to buy or sell a specific investment.

It is read-only towards your banks and brokers. Nothing here can place an order or move money, and nothing
ever will.

Everything is built and tested against a **synthetic demo ledger**. Which bank and broker files are proven on
real exports is listed under "What is NOT built yet" at the end.

## First-time setup, in order

Run everything from the project folder.

1. **Decide where the project lives.** A folder on the Desktop or in Documents may sync to iCloud on a Mac. That
   would copy your unencrypted ledger to iCloud, and a live database in a synced folder can be corrupted. Keep the
   project in a folder that is not synced (for example `~/Plutus`), or accept the risk knowingly.
2. **Python environment:**
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
3. **Settings file.** Copy the example and fill in only what you use. Never share or commit `.env`.
   ```bash
   cp .env.example .env
   ```
   Everything in it is optional to start. Alerts need the email or Telegram lines; the Google Sheet needs
   `GOOGLE_SHEET_ID`; encrypted backups need a line `BACKUP_PASSPHRASE=...` (at least 12 characters).
4. **Create the ledger:**
   ```bash
   .venv/bin/python tools/db_init.py
   ```
5. **Add your accounts**, and your home, mortgage and other things no bank reports. Ask the agent: "Help me
   onboard my accounts" (it follows `workflows/onboard_account.md`), or do it yourself:
   ```bash
   .venv/bin/python tools/account.py add-institution --name "<BANK>" --kind bank --country NL
   .venv/bin/python tools/account.py add-account --institution "<BANK>" --name "<ACCOUNT>" --kind checking --ext-ref "<IBAN>"
   .venv/bin/python tools/account.py list
   ```
6. **First import.** Download an export from your bank (CAMT.053, MT940 or CSV) and from your broker (CSV),
   save the files in `data/imports/`, and ask: "Import this statement into <account>"
   (`workflows/import_statement.md`). A dry run comes first; nothing is written until the file adds up.
   After that first import, later exports can go in the import inbox (`data/imports/inbox/`, see
   "The import inbox" below): the daily job loads them when they add up.
   ```bash
   .venv/bin/python tools/import_bank_file.py --account "<BANK>/<ACCOUNT>" --file "data/imports/<FILE>" --profile <PROFILE> --dry-run
   ```
7. **Prices and exchange rates:**
   ```bash
   .venv/bin/python tools/fetch_fx.py
   .venv/bin/python tools/fetch_prices.py csv --from-file "data/imports/<PRICES FILE>"
   ```
   Exchange rates come from the European Central Bank, free. Prices come from a CSV you supply, from a price
   you type in (`fetch_prices.py set`), or from a paid feed if you add a key.
8. **Check the data, then build your first dashboard:**
   ```bash
   .venv/bin/python tools/data_quality.py
   .venv/bin/python tools/snapshot_net_worth.py
   .venv/bin/python tools/build_dashboard.py
   .venv/bin/python tools/export_dashboard.py
   ```
   `build_dashboard.py` writes the dashboard page, `outputs/dashboard.html`: open it in your browser. It is
   one local file that loads nothing from the internet. `export_dashboard.py` writes the same figures as an
   Excel workbook, `outputs/dashboard.xlsx`.
9. **Make a backup** somewhere outside this folder (`workflows/backup_and_restore.md`).
10. **Optional: the daily job.** It loads the statement files waiting in the import inbox, refreshes exchange
    rates, stores the day's net worth, runs the Radars that are due and rebuilds the dashboard, using Python
    only (no AI model, so it cannot spend money on its own).
    More steps switch on from `.env`: the Lightyear sync (when `LIGHTYEAR_CLIENT_ID` is there, see
    "Lightyear through its MCP server" below), the Bitvavo balance (when the view-only key is there and you
    have confirmed it once: `.venv/bin/python tools/sync_bitvavo.py --key-is-view-only`; until then that step
    fails and says so), free
    prices from Yahoo Finance (`DAILY_YAHOO_PRICES=yes`), and a backup as the last step (`BACKUP_DIR=` a
    folder outside this project; encrypted when `BACKUP_PASSPHRASE` is set). `schedule.py status` warns as
    long as the job makes no backup.
    Generate the job files, then run the install commands it prints in your own Terminal:
    ```bash
    .venv/bin/python tools/schedule.py generate --hour 7 --minute 30
    .venv/bin/python tools/schedule.py status
    ```
    Nothing is installed until you run those commands yourself. macOS protects the Desktop folder, so the job
    may need Full Disk Access or a project folder elsewhere; the tool's output explains this
    (`workflows/daily_sync.md`).

To try everything without your own data first, build the demo ledger in a scratch file and point any tool at
it with `--db`:

```bash
.venv/bin/python tests/fixtures/seed_demo.py --db .tmp/demo.db
.venv/bin/python tools/net_worth.py --db .tmp/demo.db --as-of 2026-09-30
```

## Ten things you can ask

Open Claude in this folder and ask in plain language. Each answer gives the direct answer first, then the
figures with their dates, then what is missing, old or assumed, and ends with a list of every figure and the
tool it came from. Before you see it, a checker (`tools/verify_answer.py`) confirms that every number in the
answer appears in a tool result from that session.

1. "What is my net worth, and what is it made of?"
2. "What did I earn, spend and save last month, and how does that compare with the months before?"
3. "Which subscriptions and recurring charges am I paying, and did any change price?"
4. "How many months could I live on my cash?"
5. "How is my portfolio spread over asset classes, currencies, countries and sectors, looking inside my ETFs?"
6. "Is any single position too large, and am I outside any of my target bands?"
7. "What return did my investments make this year, and what did I pay in fees and taxes?"
8. "What would a 30% fall in shares, or a 15% fall in the dollar, do to my net worth?"
9. "What are the chances I reach my goal by 2045 if I keep saving this much?" and "When could I stop working?"
   (you supply the return and risk assumptions; the answer is a range, not a prediction)
10. "What does my mortgage cost over its life, and what changes if I repay 200 extra a month, or invest it
    instead?"

Also: "Import this statement", "Do the monthly close", "What is wrong with my data?", "Warn me when...",
"Make a PDF of this", "Back up the ledger".

It will not tell you which investment to buy or sell, will not predict markets, and will not calculate your
tax. For tax, inheritance and mortgage terms it shows what the ledger holds and refers you to an adviser.

## What was added in the v3 upgrade

Each of these is a tool with `--help`; you can also just ask in plain language.

| You ask | Tool | What you get |
|---|---|---|
| "Why did my net worth change this month?" | `net_worth_change.py` | The change split into parts that add up exactly: income minus spending, investments, revaluations, debt repaid, newly added, closed or sold, moved to or from outside, unexplained |
| "Set a budget of 400 for groceries", "How are my budgets?" | `budget.py` | Spent, left, pace, and a "safe to spend" figure built from your own past income |
| "What did I receive in dividends?" | `income.py` | Dividends, interest and tax withheld per year, holding and country; the pattern of past payment dates (not a forecast) |
| "Am I on track for my goals?" | `goals_targets.py goal progress` | What is left, the amount per month that closes the gap without any growth, and what you actually save |
| "Remind me when my fixed rate ends", "What is coming up?" | `dates.py` | Your reminders plus loan end dates, goal dates and valuations due for review |
| "Do my funds overlap?" | `allocation.py overlap` | Shares held by more than one route, and the overlap between each pair of funds |
| "What would refinancing save me?" | `debt.py refinance` | Interest on both paths, the saving after costs, the month the costs are covered |
| "Rent or buy?" | `rent_vs_buy.py` | What each path leaves after N years under assumptions you give |
| "Compare staying with buying in 2029" | `plan.py` | Named plans with dated events (a down payment, a child, a raise), run on the same random paths |
| "Make the pack for my tax adviser" | `tax_year_pack.py` | Values at the start and end of the year, income, realised sales, costs, as JSON, Excel and PDF. No tax is calculated |
| "Make the emergency binder" | `emergency_binder.py` | A PDF map of where everything is, without amounts or account numbers |
| "What is connected, and how do I revoke it?" | `connections.py` | Every account's data route and every outside service that is switched on |
| "Suggest category rules" | `categorize.py suggest` | Rules implied by what you categorised by hand. It never writes: each rule still needs your yes |
| (after research in a separate session) | `verify_citations.py` | Fails a memo in which a quoted passage is not in the saved source |

Also new:

- **Return with a risk-free rate you give:** `performance.py --risk-free 0.02` adds the Sharpe ratio.
- **Gain split into price and currency** for an account kept in another currency (see "What is NOT built
  yet" for when the split cannot be made).
- **A weekly and a monthly summary** (`digest.py`), built by code. Look at it first with
  `tools/digest.py show weekly`; it is only sent when `.env` has `DIGEST=weekly`, `monthly` or both.
- **A new section on the dashboard page**, "What changed, and what is coming".
- **A read-only MCP server** (`mcp_server.py`), so the Claude desktop app on this Mac can ask the ledger.
  Print the settings block with `tools/mcp_server.py config`. It shows totals only unless `.env` has
  `MCP_SCOPE=full`. Whatever it returns goes to that app's model provider, as when you ask here.
- **A Telegram command bot** (`telegram_bot.py`): `/networth`, `/change`, `/runway`, `/budget`, `/dates`,
  `/freshness`. Fixed commands, answered by code, only for your chat. **It is off** until `.env` has
  `TELEGRAM_COMMANDS=yes`, and nothing starts it by itself.

## What was added on 2026-10-15

| You ask | Tool | What you get |
|---|---|---|
| "What am I missing?", "Find my blind spots" | `health_check.py` | One pass over the existing checks (concentration, idle cash, overlap, drift, fees, recurring charges, uncategorised spending, old valuations, budgets). Data gaps first, then each finding with its euro size, ordered largest first, and what could not be checked and why |
| "What matters today?" | `today.py` | Today's Radar results (dismissed ones left out), dates due, stale data, large price moves on what you hold and the top health findings, ranked. For today it also says when the system itself is the problem: the daily job failed at a step or stopped running, no alert channel is set so alerts reach nobody, or prices are stale while no price source is on. Silent on a quiet day |
| "How was my year?" | `year_review.py`, `build_dashboard.py --year-review 2026` | Net-worth change by part, income, spending, top categories, largest months, dividends, budgets kept, Radars fired; gaps first. The page is `outputs/year_review_YYYY.html` |
| "Update my home's value" | `house_index.py` | Your last real valuation moved by the published CBS house-price index, stored only after `--confirm` and always labelled an estimate. It never silences the yearly reminder to revalue |

Also new:

- **The answer check reads labels.** `verify_answer.py` now fails a right number written under the wrong
  label (the runway on a "net worth" line). A label it does not recognise is marked `label_checked: false`:
  a weaker check, not a pass. The local model's chat answers have no figures block yet, so they are still
  checked on numbers only.
- **A daily digest:** `DIGEST` takes `daily`, `weekly`, `monthly`, separated by commas. `daily` sends what
  matters today, only on a day with something new since the last one, at the totals level (no holding or
  counterparty names, no prices). Look first with `tools/digest.py show daily`.
- **The MCP server** also answers `health_check` and `today`. At the default totals scope, findings about
  single holdings (concentration, overlap, fees, recurring charges, price moves) are only counted.
- **`fetch_fx.py --list`** names the currencies the ledger can convert (read-only); the app's forms use it.

## What was added on 2026-10-28

| You ask | Where | What you get |
|---|---|---|
| "How diversified am I?", "Help me choose a mix" | The app, with Claude | A conversation that remembers what was said, is saved on this Mac, and follows `workflows/allocation_talk.md`: today's spread, your answers, options compared, targets proposed for you to store |
| "How is my money spread over regions?" | `allocation.py` | `by.region` next to asset class, currency, country and sector: North America, Europe, Japan, Pacific ex Japan, emerging, other, from the editable `tools/lib/regions.json` (MSCI classification as known in 2025). Region targets in `goals_targets.py` and `drift.py` |
| "How should I split 500 a month?" | `drift.py --new-money 500` | The deposit split over the buckets below target, in proportion to each shortfall, parts adding up to the cent. Nothing is sold |
| "What would a 70/30 mix lose in a crash, compared to mine?" | `stress_test.py --mix asset_class:equity=0.7,bond=0.3` | The same scenario on a portfolio of today's value with that mix, next to your actual holdings, with the difference |
| "Compare these two world ETFs" | The app's research step (`local_cfo/research.py`) | A memo from web sources with every quotation checked against the saved pages, in `outputs/research/` |

The first region target you store rebuilds the targets table of your ledger once (an older ledger does not
allow the region dimension yet); every existing target is kept, and the change is logged.

## What was added on 2026-10-30

Three things a personal CFO does that this project did not do yet:

| You ask | Tool | What you get |
|---|---|---|
| "How exposed am I to the US / tech / the dollar / Nvidia?", "What does this news mean for me?" | `allocation.py exposure --country US --sector "Information Technology"` | Everything that matches, held directly and inside your ETFs, as a value and a share. Where the ledger does not know (a fund without holdings data, a fund inside a fund, a line marked "Diversified") you get a range, never a guess. A misspelt sector is named, with the spellings the ledger has, so a typo never reads as "no exposure" |
| "How liquid am I?", "What if I need money fast?", "What goes out in the coming months?" | `cashflow.py ladder` | What you own by how fast it becomes spendable (now, within days, not quickly), your debts apart, and a month-by-month calendar of the outflows the ledger already knows: recurring charges on their own rhythm and loan payments from start to end date. A charge close to a loan's payment is flagged, because the same money may be counted twice |
| "That 5,000 in August was a gift from my parents", "What was that big transfer?" | `txn_note.py` | Your own note on what a transaction was for (gift, loan, inheritance, down payment, tax refund, ...). `candidates` lists large one-offs without a note; `set` shows the note first and stores it only with `--confirm`, and refuses an account number or a move between your own accounts. The tax-year pack lists the noted transactions of the year |

The app's conversation with Claude can read `exposure` and `liquidity_ladder` (and at scope `full` your
transaction notes); none of them writes. A Radar may run `txn_note.py candidates` (never `set`); the Radar
itself is `workflows/radars/note-missing.md`, run weekly.

`cashflow.py recurring` changed with this: a one-off to the same party (a deposit to the landlord, a bonus from
work) is now set aside under `one_offs_left_out` instead of hiding the whole series, so the first Subscriptions
Radar run afterwards can announce a long-running charge as new, once.

## What was added on 2026-10-31

| You ask | Tool | What you get |
|---|---|---|
| "What do my funds cost?" | `fund_costs.py` | What your ETFs take out each year inside the fund, which never shows up as a transaction. You store each rate from the factsheet (`set`, saved only with `--confirm`); a fund without a rate is named, never read as free. `report --compare-ter 0.07%` shows the same year at another rate, and `--years 20 --real-return 0.02,0.04` what it does over time under your assumptions |
| "Anything unusual in my spending?" | `spending_check.py` | A first payment to a new party, an amount at least twice the usual one, the same charge twice, a category that jumped. Each is a question, not an error; one you explained with `txn_note.py` is not asked again |
| "Why did I buy this?" | `holding_note.py` | Why you hold something, in your words at the time, with the price of that day. A new note never overwrites an old one. `check` brings a note back when its revisit date comes, a price passes your level, the weight passes your limit or the holding is gone. It never says buy or sell |
| "Make a statement for the bank" | `financial_statement.py --name "..." --pdf` | What you own and owe on one date, debts with rate and payment, average income and spending. Every line says what its value rests on, estimates are totalled apart, investments are shown per class unless you add `--with-holdings`, and accounts appear by name, never by number. It says it is your own document: unaudited, and no replacement for what a lender asks for |

Fund rates and holding notes are settings you confirm. Two Radars run weekly: `spending-unusual` (over the last 45
days, because statements can arrive late) and `holding-notes`. The app's conversation can read the costs
and, as counts only at the lower scopes, the spending checks; your holding notes reach it only at scope `full`.

## Lightyear through its MCP server

Lightyear is read through its own MCP server, read-only, by `tools/sync_lightyear.py`. Setup, once:

1. Lightyear knows a program by the address of a small public JSON document. Print it for the address you
   will publish it at: `.venv/bin/python tools/sync_lightyear.py client-metadata --url https://<address>.json`.
   It holds no secret: a name, the return address on this Mac (`http://127.0.0.1:8767/callback`) and the
   scope `account:read`.
2. Publish that document at that address and put `LIGHTYEAR_CLIENT_ID=<address>` in `.env`. The raw file
   address of a small public GitHub repo of your own works
   (`https://raw.githubusercontent.com/<you>/<repo>/main/lightyear-client.json`). GitHub Pages may not: the
   address must serve the document itself, with no redirect, and match its `client_id` exactly.
3. `.venv/bin/python tools/sync_lightyear.py login` opens Lightyear's sign-in. Approve read access. A token
   that was granted anything but `account:read` is refused and not stored, at sign-in and at every refresh;
   only four read tools can be called at all.
4. `.venv/bin/python tools/sync_lightyear.py sync --dry-run`, then `sync`. The daily job runs it from then on.

The first sync moves every Lightyear position into "Lightyear EUR" (Lightyear states cost basis in EUR) and
sets the old positions of "Lightyear USD" to zero that day; "Lightyear USD" keeps the dollar cash.

## The import inbox

Keeping the ledger current used to need a session for every export. Now you save the file in one folder and the
daily job does the rest, or refuses and says why.

- **The folder:** `data/imports/inbox/`. It is made, private, the first time the tool runs. Putting a file
  there is your yes for that file.
- **What it takes:** a Lightyear account statement (until Lightyear is synced through its MCP server; after
  that a Lightyear statement stays in the folder, refused), a CAMT.053 or MT940 file, and an ING CSV export. The file
  itself must say which account it is for (the IBAN inside it), and that account must be open in the ledger.
  Other CSV layouts stay in the folder with the reason: import those in a session or in the app.
- **When a file is loaded:** only when it adds up, checked before anything is written. A bank file must carry
  balances, its opening balance plus its entries must be its closing balance, and the ledger must still
  reconcile with the file in it (that is what fails when an earlier statement is missing). A Lightyear
  statement is first loaded into a private copy of the ledger, removed straight after: the history must be
  complete. No override is ever used: what a session would refuse, the inbox refuses.
- **Afterwards:** a loaded file moves to `data/imports/inbox/imported/` with the date in front. The category
  rules you already approved are applied and transfers with evidence are linked. Nothing new is decided.
- **When a file is refused:** it stays where it is, the daily run counts as failed and the alert and the
  morning brief say so until you replace the file or take it out. The reason is one command away:

```bash
.venv/bin/python tools/import_inbox.py scan     # what is waiting and what would happen; writes nothing
.venv/bin/python tools/import_inbox.py run      # load what adds up now, without waiting for the daily job
```

Two statements dropped together are loaded in the order that connects them. A file still downloading is left
for the next run. Alerts and the heartbeat carry counts only, never a file name.

## The app

Double-click `app/Start Plutus.command` (or run `.venv/bin/python app/server.py`). A page opens in
your browser at `http://127.0.0.1:8765`. It runs on this Mac only and stops when you close the window it
started in.

- **Home** is the conversation: a greeting, your net worth, a box to ask a question and a few suggested
  questions. The answer comes from the model on this Mac (start the Ollama app first), or from Claude when
  you switch it on (see "Claude instead of the local model"); every number in it is checked against the
  tools, and an unchecked number is shown under a warning. When the data check finds accounts, prices or
  rates out of date, a note above the answer says so, with the date of the oldest data; code writes that
  note, so it is there whatever the model wrote. The line under the box says which one answers.
  With Claude, Home holds real conversations: it remembers what was said, asks you questions back, shows
  short notes while it works, and saves each conversation on this Mac (*Earlier conversations* lists them;
  open one to continue it, or remove it). When it proposes target bands or a research question, a card shows
  exactly what would be stored or sent, and nothing happens until you press Store or Run. Each answer shows
  an estimate of what it cost.
- **Dashboard** is the dashboard page, rebuilt from the ledger each time you open it.
- **Your money:** *Accounts* (where each figure comes from and how old it is, and the way in to importing a
  statement), *Spending* (transactions without a category, largest first; pick a category and see what the
  rule would touch before it is stored) and *Budgets*.
- **Your plan:** *Goals*, *Targets* (the split you want, the most in one holding, cash to keep) and *Dates*.
- **Watching:** *Radars* shows every standing check, when it last ran and what it found, and an inbox of
  results with New / Kept / Dismissed / Adviser. Marking a result never changes what you are alerted about.
  *New Radar from a template* copies an existing Radar with other limits or timing; the page shows the exact
  file before it is created.
- **Setup:** *Questions about you* is a short conversation you can answer in your own words; it fills in
  your goal, limits and how you want answers. *Import a statement* checks a file before loading it.
- Every change is shown back to you before it is stored, goes through the same tool the agent uses, and is
  written to `data/app_audit.jsonl`.

*Accounts* can also add an account, a manual asset (a home, a car) or a mortgage or loan with its first
value. After an answer on *Home* from the model on this Mac, two or three follow-up questions are offered, picked
by code from the tool that answered; Claude asks its own next question instead.

Not in the app yet: removing a rule, changing a Radar's tool or check, and the switches for alerts and
backups. Until then those go through the agent in this folder.
The page only answers this Mac's own browser, and only with a one-time code the app hands it at start, so
another website cannot make it change anything.

## A model that runs on this Mac

`local_cfo/chat.py` answers questions with a language model that runs here, in Ollama, so nothing about
your money leaves the machine:

```bash
open ~/Applications/Ollama.app                      # starts the local model server (once per login)
.venv/bin/python local_cfo/chat.py --check
.venv/bin/python local_cfo/chat.py "What is my net worth and what changed this month?"
.venv/bin/python local_cfo/chat.py                  # interactive
```

- **What is the same as asking Claude here:** the model never sees the ledger and cannot do the maths. It
  can only call the read-only tools; code runs the freshness check first; every number in the answer is
  looked up in the tool results, and an answer with a number that is not there is sent back once and then
  shown under a warning.
- **What is different:** the model (`qwen2.5:7b`, about 4.7 GB, chosen to fit 16 GB of memory) is far
  smaller than Claude. It looks figures up and reports them well. It reasons less well, can attach a right
  number to a wrong label, cannot import, categorise, set up Radars or follow the workflows, and takes 20
  to 60 seconds per answer. Use it for lookups; use Claude in this folder for anything that needs judgement.
- **It is not a model trained on your data, and neither is Silvia's.** Their own published material
  describes third-party foundation models plus a harness of tools and retrieval. The harness is the part
  that makes answers right, and that part you already own: the tools, the checks and the rules.
- **Training it (tried 2026-10-13).** `local_cfo/training/make_dataset.py` builds examples from synthetic
  ledgers only; `local_cfo/evaluate.py` scores a model on the hand-derived questions and on held-out
  questions. The 7B model cannot be trained in 16 GB of memory; the 3B version can. 300 steps took the 3B
  model from 8 to 11 of 19 answerable questions and from 9 to 13 of 44 held-out ones: better, still below
  the untrained 7B model with a good prompt, so the 7B model stays the default. The trained adapter is in
  `local_cfo/models/cfo-adapter` (not committed); serve it with
  `.venv-train/bin/python local_cfo/training/server.py --adapter local_cfo/models/cfo-adapter` and set
  `LOCAL_BACKEND=mlx`.
- Another model: `ollama pull <name>`, then `LOCAL_MODEL=<name>` in `.env`. It must support tool calling.
- To remove it: delete `~/Applications/Ollama.app` and the folder `~/.ollama` (the downloaded model).

### Claude instead of the local model

The same tools and the same number check, with Claude answering instead of qwen. It is much better at
questions with more than one step, and in the app it holds a conversation. Switch it on in `.env`:

```bash
CHAT_BACKEND=claude
ANTHROPIC_API_KEY=...            # from the Anthropic Console; you paste it, nobody else reads .env
CLAUDE_SCOPE=investments         # what it may read; see below (default totals)
# CLAUDE_MODEL=claude-opus-5-5   # the default; claude-sonnet-5-5 costs about half
# CLAUDE_EFFORT=medium           # low, medium (default), high: deeper answers cost more
```

Then `.venv/bin/python local_cfo/chat.py --check` asks the API whether the key and the model work, without
spending anything. The app's question box uses Claude from its next start.

- **What leaves this Mac:** your question, the instructions, and the tool results the model reads, to
  Anthropic. How much is `CLAUDE_SCOPE`:
  - `totals` (the default): no names of accounts, institutions or instruments; the tools about single
    holdings (concentration, fund overlap, fees) are off, exactly as with the MCP server at scope totals.
  - `investments` (for talking about your portfolio): what you hold and its weights, concentration, fund
    overlap, fees per year, your targets and the answers in *Questions about you* (including birth year and
    tax country), stress tests and simulations. Every account and bank name is removed, also from text,
    and counterparties, transactions and recurring charges stay here. A test runs every tool on the demo
    ledger to prove no account, bank or counterparty name gets through.
  - `full`: the complete results; account references are still masked.

  The ledger, your statement files and `memory/` are never sent. The questions in *Questions about you*
  are still read by the model on this Mac only. A conversation keeps the scope it started with.
- **Research:** when Claude proposes a research question, you see the exact text (you can edit it) and
  press Run. A separate Claude session with only web search and web fetch, and no access to your ledger,
  reads sources and writes a memo; every quotation in it must be found word for word in the saved pages,
  or the memo is not used. Everything is kept in `outputs/research/<run>/` (memo, sources, run.json) and
  the run is logged in `data/app_audit.jsonl`. A question that carries one of your amounts or weights is
  refused. PDF factsheets can only be quoted when `pypdf` is installed (it is in `requirements.txt`).
- **What it costs:** API credit per answer; the app shows an estimate under each answer and per
  conversation (the Anthropic Console has the real figure). A research run costs more than an answer:
  searches plus the pages it reads. Code caps the lookups per answer and the searches per run, so neither
  can run away; set a monthly spend limit in the Anthropic Console as well. The daily job never calls it.
- **Is it worth it:** `.venv/bin/python local_cfo/evaluate.py` with `CHAT_BACKEND=claude` scores Claude on
  the same hand-derived questions about the synthetic demo ledger (no real data) and reports the tokens
  the run used. That run spends credit.
- To go back: remove `CHAT_BACKEND` from `.env`.

## Checking assumptions against history

`tools/history_check.py` learns return and risk from one stretch of a market's history and checks the range
that implies against the years that followed:

```bash
.venv/bin/python tools/history_check.py fetch --symbol ^SP500TR --from 1995-12-01
.venv/bin/python tools/history_check.py split --csv .tmp/history/sp500tr.csv --train-from 2006-01-01 --split 2016-01-01 --to 2026-01-01
.venv/bin/python tools/history_check.py walk  --csv .tmp/history/sp500tr.csv --train-years 10 --horizon-years 10
```

Use it before you give `monte_carlo.py` or `plan.py` a return and a volatility: it shows how often a range
built from the previous ten years actually contained the next ten. It is a check on assumptions, not a
forecast, and it never feeds a number into another tool by itself.

## How Radars work

A Radar is a standing question that is checked on a schedule and only speaks up when the answer changes.

- Each Radar is one file in `workflows/radars/`. The block at the top of the file is the whole definition:
  which tool to run, what to look for in its result, how often, how long to stay quiet, and the message text.
- **Code decides and code writes the message.** `tools/radar_run.py` runs the tool, compares the result with
  the rule, and builds the alert from the tool's numbers. No AI model is involved, so a Radar that finds
  nothing costs nothing and sends nothing.
- Three kinds of check exist: a number crossing a fixed limit, any item of a list matching a condition, and a
  change since the previous run.
- An alert is sent when there is a finding and it is new, different from last time, back after being clear,
  or the silence period has passed. A Radar that cannot run reports that as an alert of its own.
- Alerts go by email and/or Telegram to the address fixed in `.env`. Account numbers are removed from every
  alert. Radars are run by the daily job; without it, run them yourself with
  `.venv/bin/python tools/radar_run.py run-due`.
- Starter Radars: allocation drift, budget over, concentration, stale data, dates due, idle cash, large move,
  subscriptions, weekly spending. See them, and whether each is due:
  ```bash
  .venv/bin/python tools/radar_run.py list
  ```
- To add one, ask "Warn me when ..." (`workflows/create_radar.md`). If your question needs something no tool
  computes yet, the agent will say that a new tool has to be built first, rather than fake it.
- After an alert, ask the agent about that Radar: the rest of the Radar's file tells it how to explain the
  finding.

## Where your data lives, and what leaves the machine

On this machine, in this folder, and nowhere else unless you choose it:

| Folder | Holds | Committed to git? |
|---|---|---|
| `data/ledger.db` | The ledger | Never |
| `data/imports/` | The statement files you downloaded. `inbox/` holds the ones waiting for the daily job, `inbox/imported/` the ones it loaded | Never |
| `memory/` | Notes on your goals, preferences and decisions (no balances) | Never |
| `outputs/` | Dashboard and reports | Never |
| `.tmp/` | Scratch files, the log of tool results from recent sessions (contains figures), the daily job's heartbeat | Never |
| `.env`, `credentials.json`, `token.json` | Keys and sign-in tokens | Never |

What leaves the machine:

| Destination | What is sent | How to delete it |
|---|---|---|
| The AI model provider (Claude) | Your questions, and the tool results the agent reads to answer them: totals, holdings, category sums, masked account references. Not your statement files, and not full account numbers | According to your Claude account's data-retention settings. Local session transcripts are under `~/.claude` |
| Google Sheets, **only if you set it up** | The dashboard tabs. Totals only (no account, bank or asset names, no transactions) unless you ask for full detail | Delete the spreadsheet and its version history in Google Drive; revoke the app's access in your Google account; delete `token.json` |
| Your email provider, **only if you set it up** | Alert and report text, and attachments you asked for. Never account numbers | Delete the messages in your mailbox (sent and received) |
| Telegram, **only if you set it up** | Alert text. Never account numbers | Delete the messages; delete the bot |
| European Central Bank | A download of public exchange rates. Nothing about you | Nothing to delete |
| Price vendor (EODHD), **only if you add a key** | The symbols of what you hold, to fetch prices | Per the vendor's account settings |
| Yahoo Finance, **only when `fetch_prices.py yahoo` runs** | The symbols of what you hold, one request each, without an account or key. No quantities or amounts | Nothing to delete: there is no account |
| Bitvavo, **only if you add a view-only key** | Signed read requests for your own balance. Nothing from the ledger | Delete the API key at Bitvavo |
| Anthropic's API, **only with `CHAT_BACKEND=claude` in `.env`** | The questions you ask in the app and the tool results Claude reads, at the scope `CLAUDE_SCOPE` sets: totals (the default), investments or full. Never the ledger file, statement files or `memory/` | Per your Anthropic Console settings |
| Supabase and Vercel, **only if you set up the hosted app** (`deploy/app/README.md`) | Supabase: one fixed bundle (the ledger, the app's log, saved conversations, files uploaded in the app), encrypted on your machine before it is sent. Vercel: the app's code and the key that opens the bundle while it runs | Delete the bucket in Supabase and the project on Vercel; remove `VAULT_KEY` from `.env` |
| Lightyear, **only if you sign in with `sync_lightyear.py login`** | Read requests for your own account (holdings, cash, activity), with a token limited to `account:read`. Nothing from the ledger | Revoke Plutus under connected apps in the Lightyear app; delete `lightyear_token.json` |

There are no analytics, no tracking and no accounts with us. Deleting this folder removes the ledger, imports,
memory and outputs. It does not remove backups you made elsewhere, or anything in the table above.

## How to back up

```bash
.venv/bin/python tools/backup_ledger.py create --out "<FOLDER OUTSIDE THIS PROJECT>" --encrypt
.venv/bin/python tools/backup_ledger.py verify "<BACKUP FILE>"
```

- The folder must be outside the project (another disk, or a synced folder if you encrypt). A folder that
  syncs to a cloud service (iCloud Drive, Dropbox, Google Drive, OneDrive) is refused without `--encrypt`, so
  an unencrypted ledger never ends up there, including from the daily job.
- `--encrypt` uses `BACKUP_PASSPHRASE` from `.env`. Keep that passphrase in a password manager: without it the
  backup cannot be opened.
- The tool backs up the ledger only. Copy `data/imports/`, `memory/` and `.env` yourself.
- Restoring is a deliberate manual procedure: `workflows/backup_and_restore.md`.

## How to check that it still works

```bash
.venv/bin/python -m pytest -q
.venv/bin/python tools/run_evals.py tools
```

The first runs the unit tests; the second asks thirty-five questions of a synthetic demo ledger and compares each
tool's answer with a value worked out by hand. Both use temporary files and never touch your ledger. Run them
after any change to the tools (`workflows/run_evals.md`).

## What is NOT built yet

- **Only two sources are proven on real files:** the ING current-account CSV (910 rows, balance reconciled to
  the cent) and the Lightyear account statement (`tools/import_lightyear.py`). The Rabobank and DEGIRO
  profiles are written from the published layouts and marked unverified.
- **Lightyear comes in through its MCP server** (`tools/sync_lightyear.py`), no longer by statement file.
  The sync stores holdings, cost basis (Lightyear's, in EUR), prices and cash every day, and of the activity
  only deposits, withdrawals and income. Trades, conversions and moves inside Lightyear after the last
  statement are not stored as transactions, so realised gains and per-trade fees after that day are not in
  the ledger (the tax pack still uses Lightyear's own capital gains statement). Lightyear Savings is not
  handled yet: the sync refuses rather than leave it out of net worth. Once synced, statement files are
  refused, because the same deposits would be counted twice.
- **Gain on a holding in an account kept in another currency** is split into a price part and a currency
  part only when the ledger holds the purchases and an exchange rate for each purchase date
  (`fetch_fx.py --full` loads the whole ECB history). Otherwise only the price part is shown, and the answer
  says so. The rate used is the ECB rate of the trade date, not the rate at which you changed the money.
- **Money moved to a broker can show twice** in "to investments" when the bank payment has an investment
  category and the broker deposit is not matched to it. Run `match_transfers.py` first.
- **Live connections** to banks, brokers and wallets. Bitvavo (balances, not trades) and Lightyear (through
  its MCP server, read-only) are read live;
  everything else comes in through export files and manual entries.
- **Email, Telegram, Google Sheets and the paid price feed** are written but have never been run against the
  real services (no credentials existed during the build).
- **PDF statements** cannot be imported. No importer was built without a real file to prove it on.
- **Bitvavo trades, deposits and withdrawals** are not read, only balances. The account's history holds
  entries (margin loan, RFQ settlement, a coin deposited from outside) that a simple cost-basis import
  would get wrong, so cost basis, gain and return for Bitvavo stay "unknown".
- **Live bank sync.** ING still comes in by export file. A connection through a licensed aggregator
  depends on a sign-up that has not been tried.
- **Earnings-date and dividend-date Radars** need a data feed with a calendar; none is configured.
- **Historical replay of a past crisis** in the stress test: the ledger holds no index history. The
  scenarios stay hypothetical.
- **Tax**: no calculation of tax due for any country. `build_tax_lots.py` is FIFO bookkeeping, not a tax
  return.
- **An unattended AI agent.** The scheduled job is Python only, and it never runs the local model either.
- **Scheduled backups** only run when `BACKUP_DIR` is set in `.env`; without it you run the backup yourself.
- **Corporate actions** other than splits (mergers, spin-offs, ISIN changes, securities transferred in or
  out), options valuation, retirement, insurance and estate planning.
- **Multiple users, SMS or voice.** This is a single-user tool. The app runs on your own machine; putting it
  behind a password on a server of your own is optional (`deploy/app/README.md`).

