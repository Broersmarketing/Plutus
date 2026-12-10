# Plutus

[![Donate](https://img.shields.io/badge/Donate-Stripe-635BFF?logo=stripe&logoColor=white)](https://donate.stripe.com/9B6eVfezSfth8sbf5XcQU02)

A personal CFO that runs on your own computer. Plutus keeps a private ledger of your money, works every figure out
with plain code, and lets an AI agent answer your questions from those figures.

It is for one person: you. There is no account to make, no server of ours, and nothing leaves your machine unless
you switch that on yourself.

> Plutus is a tool, not a financial adviser. It shows facts and trade-offs from your own data. It never tells you to
> buy or sell, it does not calculate tax due, and it cannot place an order or move money. Decisions are yours.

## How it works

- **A ledger** (`data/ledger.db`, SQLite) holds your accounts, transactions, holdings, prices, property, debts and
  goals. Every row knows the file it came from and its date.
- **Tools** (`tools/*.py`) do all the maths: net worth, cash flow, allocation, returns, fund costs, stress tests,
  projections, the dashboard and reports. They are deterministic Python. None of them calls an AI model.
- **Workflows** (`workflows/*.md`) are step-by-step procedures, written in plain language.
- **An agent** (Claude Code, opened in this folder) reads the workflows, runs the tools and explains the results.
  Its rules are in [`CLAUDE.md`](CLAUDE.md). The short version:
  - it may not state a number that a tool did not produce in that session;
  - it may not do arithmetic itself;
  - every balance comes with its date and its source;
  - it says what data is missing or out of date before it answers.

That split is the point. The model does the reasoning and the code does the sums, so every figure can be checked.

## What you can do with it

- Ask questions: "What is my net worth?", "Where did my money go last month?", "How exposed am I to the US?",
  "What do my funds cost me?", "What if I repay the mortgage early?"
- Import statements from your bank and broker (CAMT.053, MT940, CSV), and sync holdings read-only from Lightyear
  and Bitvavo.
- Look at a local dashboard and a small app in your browser, both served from your own machine.
- Set standing checks ("Radars") that warn you by email or Telegram: an unusual payment, a budget that ran over,
  a holding above your own limit, data that went stale.
- Run a daily job that refreshes prices, takes a snapshot, runs the Radars and makes a backup. It runs Python only
  and never an AI model.
- Make a year review, a pack for your tax adviser, a statement for a bank, and an emergency binder.

The reference set-up is a Dutch one (ING, Lightyear, Bitvavo). Other banks work through the generic CSV, CAMT.053
and MT940 importers; a new CSV layout is a small profile in `tools/lib/import_profiles.json`.

## Try it in five minutes

You need Python 3.12, which is what Plutus is built and tested on, and macOS: the daily job uses launchd.

```bash
git clone <this repository> Plutus && cd Plutus
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# a made-up ledger, so you can look around before adding anything real
.venv/bin/python tests/fixtures/seed_demo.py --db .tmp/demo.db
.venv/bin/python tools/net_worth.py --db .tmp/demo.db --as-of 2026-09-30
.venv/bin/python app/server.py --db .tmp/demo.db
```

The last command opens the app in your browser at `http://127.0.0.1:8765`. Every tool prints one JSON object and
has `--help`.

To use it with an agent, open the folder in [Claude Code](https://claude.com/claude-code) and ask a question. To
start on your own money, follow "First-time setup" in the [owner's guide](docs/OWNERS_GUIDE.md).

## Your data stays yours

- `data/` (the ledger and your statement files), `memory/` (your notes) and `outputs/` (dashboard and reports)
  are never committed and never uploaded. `.gitignore` covers them, and so do the agent's rules.
- Plutus is read-only towards banks and brokers. The Lightyear sign-in is limited to `account:read`, and the
  Bitvavo key must be view-only.
- Messages go only to the address you put in `.env`, and never contain an account number.
- Everything that sends something out is off until you switch it on: the Google Sheet, email and Telegram, Claude
  as the app's chat model, and the hosted app. The owner's guide has a table of
  [what leaves the machine](docs/OWNERS_GUIDE.md#where-your-data-lives-and-what-leaves-the-machine), and how to
  delete it again.

## Optional parts

| Part | What it is | Where to read |
|---|---|---|
| The chat in the app | Answers from a model on your own machine (Ollama), or from Claude through the Anthropic API at a scope you choose | [Owner's guide](docs/OWNERS_GUIDE.md) |
| The hosted app | The same app behind one password on Vercel, working on an encrypted copy of the ledger in Supabase | [`deploy/app/README.md`](deploy/app/README.md) |
| The MCP server | Read-only tools for the Claude desktop app | [`tools/README.md`](tools/README.md) |
| Research memos | A separate Claude session with web access and no ledger, with checked citations | [`workflows/deep_research.md`](workflows/deep_research.md) |

## Check that it works

```bash
.venv/bin/python -m pytest -q
.venv/bin/python tools/run_evals.py tools
```

The first runs the unit tests. The second asks questions of the demo ledger and compares each answer with a value
worked out by hand. Both use temporary files and never touch your ledger.

## Contributing and security

- [`CONTRIBUTING.md`](CONTRIBUTING.md) says how to propose a change and what a change needs (tests, synthetic data
  only).
- Found a security problem? Please report it privately; [`SECURITY.md`](SECURITY.md) says how.

## Support

- **Questions and bugs:** open an [issue](https://github.com/Broersmarketing/Plutus/issues). Never paste your own
  figures, statement files, account numbers or anything from `data/` or `memory/` into it. Reproduce the problem on
  the demo ledger (`tests/fixtures/seed_demo.py`) and share that instead.
- **Supporting the project:** Plutus is free and stays free. If it saves you time or money and you'd like to give
  something back, you can [donate through Stripe](https://donate.stripe.com/9B6eVfezSfth8sbf5XcQU02) or use the
  **Sponsor** button at the top of the repository. Donations are optional and don't buy support, features or
  priority.

## License

[MIT](LICENSE). The software comes without warranty. You are responsible for your own financial decisions and for
checking the figures you rely on.
