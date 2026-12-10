-- Plutus ledger schema.
-- Conventions:
--   * Money, quantities, prices and rates are TEXT holding a decimal string ("1234.56").
--     Tools read them with decimal.Decimal; never rely on SQLite float arithmetic.
--   * Dates are TEXT ISO "YYYY-MM-DD"; timestamps are UTC ISO "YYYY-MM-DDTHH:MM:SSZ".
--   * Every data row points at import_log.id through source_id, so each number has a provenance.
--   * Amounts on liability accounts are stored as positive "amount owed"; valuation code flips the sign.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- One row per sync, file import, manual entry or seed run.
CREATE TABLE IF NOT EXISTS import_log (
  id          INTEGER PRIMARY KEY,
  kind        TEXT NOT NULL CHECK (kind IN ('file','api','manual','seed','derived')),
  tool        TEXT NOT NULL,
  ref         TEXT,                 -- file name, endpoint or free text
  file_hash   TEXT UNIQUE,          -- sha256 of an imported file; NULL for non-file sources
  account_id  INTEGER REFERENCES accounts(id),
  started_at  TEXT NOT NULL,
  row_count   INTEGER NOT NULL DEFAULT 0,
  status      TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok','partial','failed')),
  note        TEXT
);

CREATE TABLE IF NOT EXISTS institutions (
  id         INTEGER PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  kind       TEXT NOT NULL CHECK (kind IN ('bank','broker','exchange','wallet','pension','manual')),
  country    TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
  id               INTEGER PRIMARY KEY,
  institution_id   INTEGER NOT NULL REFERENCES institutions(id),
  name             TEXT NOT NULL,
  kind             TEXT NOT NULL CHECK (kind IN ('checking','savings','brokerage','pension','crypto','credit_card','loan','mortgage','manual')),
  currency         TEXT NOT NULL,
  ext_ref          TEXT,              -- IBAN, account number or wallet address
  is_liability     INTEGER NOT NULL DEFAULT 0,
  sync_method      TEXT NOT NULL DEFAULT 'file' CHECK (sync_method IN ('file','api','manual')),
  tax_wrapper      TEXT,              -- e.g. 'taxable', 'pension'
  stale_after_days INTEGER NOT NULL DEFAULT 35,
  closed_at        TEXT,
  created_at       TEXT NOT NULL,
  UNIQUE (institution_id, name)
);

CREATE TABLE IF NOT EXISTS instruments (
  id          INTEGER PRIMARY KEY,
  symbol      TEXT,
  isin        TEXT,
  figi        TEXT,
  name        TEXT NOT NULL,
  asset_class TEXT NOT NULL CHECK (asset_class IN ('equity','etf','fund','bond','crypto','option','commodity','other')),
  currency    TEXT NOT NULL,          -- currency the price is quoted in
  exchange    TEXT,                   -- MIC of the listing, when known
  price_symbol TEXT,                  -- symbol to use at the price source, when it differs from symbol
  quote_factor TEXT NOT NULL DEFAULT '1',  -- multiply the stored close by this to get currency units (0.01 for GBX pence)
  multiplier  TEXT NOT NULL DEFAULT '1',   -- contract multiplier (100 for most equity options)
  country     TEXT,
  sector      TEXT,
  UNIQUE (symbol, currency),
  UNIQUE (isin, currency)             -- one row per listing: the same ISIN may trade in several currencies
);

-- Look-through data for ETFs and funds. weight is a fraction (0.0712 = 7.12%).
CREATE TABLE IF NOT EXISTS fund_holdings (
  fund_instrument_id INTEGER NOT NULL REFERENCES instruments(id),
  as_of              TEXT NOT NULL,
  constituent_key    TEXT NOT NULL,   -- ISIN when known, else upper-cased name
  constituent_name   TEXT NOT NULL,
  constituent_isin   TEXT,
  weight             TEXT NOT NULL,
  country            TEXT,
  sector             TEXT,
  asset_class        TEXT,
  source_id          INTEGER REFERENCES import_log(id),
  PRIMARY KEY (fund_instrument_id, as_of, constituent_key)
);

-- Cash balance of an account on a date (account currency).
CREATE TABLE IF NOT EXISTS balances (
  id         INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  as_of      TEXT NOT NULL,
  amount     TEXT NOT NULL,
  source_id  INTEGER REFERENCES import_log(id),
  UNIQUE (account_id, as_of)
);

-- Holdings snapshot. All rows of one account that share an as_of form ONE complete snapshot:
-- an instrument missing from the latest snapshot is no longer held.
CREATE TABLE IF NOT EXISTS positions (
  id            INTEGER PRIMARY KEY,
  account_id    INTEGER NOT NULL REFERENCES accounts(id),
  instrument_id INTEGER NOT NULL REFERENCES instruments(id),
  as_of         TEXT NOT NULL,
  quantity      TEXT NOT NULL,
  cost_basis    TEXT,                 -- total cost in account currency; NULL when unknown
  source_id     INTEGER REFERENCES import_log(id),
  UNIQUE (account_id, instrument_id, as_of)
);

CREATE TABLE IF NOT EXISTS categories (
  id        INTEGER PRIMARY KEY,
  name      TEXT NOT NULL UNIQUE,
  parent_id INTEGER REFERENCES categories(id),
  kind      TEXT NOT NULL CHECK (kind IN ('income','expense','transfer','investment'))
);

-- Deterministic categorisation rules. The agent may PROPOSE rules; code applies them.
CREATE TABLE IF NOT EXISTS category_rules (
  id          INTEGER PRIMARY KEY,
  priority    INTEGER NOT NULL DEFAULT 100,   -- lower runs first
  field       TEXT NOT NULL CHECK (field IN ('description','counterparty','counterparty_iban')),
  match_type  TEXT NOT NULL CHECK (match_type IN ('contains','equals','regex')),
  pattern     TEXT NOT NULL,
  category_id INTEGER NOT NULL REFERENCES categories(id),
  created_by  TEXT NOT NULL DEFAULT 'user',
  created_at  TEXT NOT NULL,
  UNIQUE (field, match_type, pattern)
);

CREATE TABLE IF NOT EXISTS transactions (
  id                INTEGER PRIMARY KEY,
  account_id        INTEGER NOT NULL REFERENCES accounts(id),
  booked_date       TEXT NOT NULL,
  value_date        TEXT,
  amount            TEXT NOT NULL,     -- signed cash effect in account currency (+ in, - out); '0' for non-cash events
  currency          TEXT NOT NULL,
  kind              TEXT NOT NULL DEFAULT 'cash' CHECK (kind IN ('cash','opening_balance','buy','sell','dividend','interest','fee','tax','transfer','deposit','withdrawal','split','other')),
  description       TEXT,
  counterparty      TEXT,
  counterparty_iban TEXT,
  ext_id            TEXT,              -- id given by the bank/broker, when present
  instrument_id     INTEGER REFERENCES instruments(id),
  quantity          TEXT,              -- units bought (+) or sold (-); split ratio for kind='split'
  price             TEXT,              -- per unit, instrument currency
  fee               TEXT,
  fx_rate           TEXT,              -- rate the bank/broker actually applied (instrument ccy per account ccy), when given
  category_id       INTEGER REFERENCES categories(id),
  category_source   TEXT CHECK (category_source IN ('rule','manual')),
  transfer_group_id TEXT,              -- same value on both legs of an internal transfer
  source_id         INTEGER REFERENCES import_log(id),
  dedupe_key        TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_tx_account_date ON transactions(account_id, booked_date);
CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category_id);

-- Derived by tools/build_tax_lots.py from buy/sell/split transactions (FIFO).
CREATE TABLE IF NOT EXISTS tax_lots (
  id                 INTEGER PRIMARY KEY,
  account_id         INTEGER NOT NULL REFERENCES accounts(id),
  instrument_id      INTEGER NOT NULL REFERENCES instruments(id),
  acquired_date      TEXT NOT NULL,
  quantity           TEXT NOT NULL,
  remaining_quantity TEXT NOT NULL,
  cost_per_unit      TEXT NOT NULL,    -- account currency, fees included
  source_id          INTEGER REFERENCES import_log(id)
);

CREATE TABLE IF NOT EXISTS prices (
  instrument_id INTEGER NOT NULL REFERENCES instruments(id),
  date          TEXT NOT NULL,
  close         TEXT NOT NULL,
  currency      TEXT NOT NULL,
  source_id     INTEGER REFERENCES import_log(id),
  PRIMARY KEY (instrument_id, date)
);

-- ECB convention: 1 EUR = rate units of quote currency.
CREATE TABLE IF NOT EXISTS fx_rates (
  date      TEXT NOT NULL,
  quote     TEXT NOT NULL,
  rate      TEXT NOT NULL,
  source_id INTEGER REFERENCES import_log(id),
  PRIMARY KEY (date, quote)
);

CREATE TABLE IF NOT EXISTS manual_assets (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL UNIQUE,
  kind          TEXT NOT NULL CHECK (kind IN ('property','vehicle','private_investment','collectible','pension','cash','other','mortgage','loan')),
  currency      TEXT NOT NULL,
  is_liability  INTEGER NOT NULL DEFAULT 0,
  acquired_date TEXT,
  acquired_cost TEXT,
  interest_rate TEXT,                 -- liabilities: annual rate as a fraction (0.0385)
  monthly_payment TEXT,               -- liabilities
  end_date      TEXT,                 -- liabilities: end of term
  linked_asset_id INTEGER REFERENCES manual_assets(id),  -- e.g. the mortgage on a property
  notes         TEXT,
  closed_at     TEXT,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS valuations (
  id              INTEGER PRIMARY KEY,
  manual_asset_id INTEGER NOT NULL REFERENCES manual_assets(id),
  as_of           TEXT NOT NULL,
  value           TEXT NOT NULL,
  method          TEXT NOT NULL,       -- e.g. 'user_estimate', 'official_valuation', 'statement', 'index_adjusted'
  source_note     TEXT,
  source_id       INTEGER REFERENCES import_log(id),
  UNIQUE (manual_asset_id, as_of)
);

CREATE TABLE IF NOT EXISTS snapshots (
  as_of          TEXT PRIMARY KEY,
  base_currency  TEXT NOT NULL,
  assets         TEXT NOT NULL,
  liabilities    TEXT NOT NULL,
  net_worth      TEXT NOT NULL,
  breakdown_json TEXT NOT NULL,
  created_at     TEXT NOT NULL
);

-- Structured goals and targets. Tools read these; markdown memory notes are never a data source.
CREATE TABLE IF NOT EXISTS goals (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL UNIQUE,
  target_amount TEXT NOT NULL,
  currency      TEXT NOT NULL,
  target_date   TEXT,
  notes         TEXT,
  created_at    TEXT NOT NULL
);

-- Allocation targets and alert thresholds. dimension/bucket example: ('asset_class','equity') or ('position','*').
-- 'region' buckets come from tools/lib/regions.json. A ledger made before 'region' existed gets this table
-- rebuilt by tools/goals_targets.py the first time a region target is set (CREATE IF NOT EXISTS cannot change it).
CREATE TABLE IF NOT EXISTS targets (
  id         INTEGER PRIMARY KEY,
  dimension  TEXT NOT NULL CHECK (dimension IN ('asset_class','currency','country','region','sector','position','cash_months')),
  bucket     TEXT NOT NULL,
  target     TEXT,                    -- fraction, or months for cash_months
  min_value  TEXT,
  max_value  TEXT,
  UNIQUE (dimension, bucket)
);

-- A Radar is DEFINED by the front matter of workflows/radars/<slug>.md (single source of truth).
-- This table only stores what each run found.
CREATE TABLE IF NOT EXISTS radar_runs (
  id          INTEGER PRIMARY KEY,
  slug        TEXT NOT NULL,
  run_at      TEXT NOT NULL,
  as_of       TEXT NOT NULL,
  result_json TEXT NOT NULL,
  fingerprint TEXT NOT NULL,           -- hash of the findings; equal fingerprint = nothing changed
  triggered   INTEGER NOT NULL,
  alerted     INTEGER NOT NULL DEFAULT 0,
  message     TEXT
);
CREATE INDEX IF NOT EXISTS idx_radar_runs ON radar_runs(slug, run_at);

-- Monthly spending limits per category (tools/budget.py). A limit on a parent covers its sub-categories.
CREATE TABLE IF NOT EXISTS budgets (
  id            INTEGER PRIMARY KEY,
  category_id   INTEGER NOT NULL UNIQUE REFERENCES categories(id),
  monthly_limit TEXT NOT NULL,           -- base currency
  created_at    TEXT NOT NULL
);

-- Dated things to be reminded of (tools/dates.py): a fixed-rate period ending, a tax deadline, a key expiring.
CREATE TABLE IF NOT EXISTS reminders (
  id         INTEGER PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  due_date   TEXT NOT NULL,
  repeat     TEXT NOT NULL DEFAULT 'none' CHECK (repeat IN ('none','yearly')),
  note       TEXT,
  created_at TEXT NOT NULL
);

-- Notes for the "in case of emergency" binder (tools/emergency_binder.py). Never amounts or account numbers.
CREATE TABLE IF NOT EXISTS binder_notes (
  id         INTEGER PRIMARY KEY,
  section    TEXT NOT NULL,
  title      TEXT NOT NULL,
  body       TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (section, title)
);

-- Named plans for tools/plan.py: a monthly saving and dated life events. Assumptions about returns are
-- never stored: they are given on every run.
CREATE TABLE IF NOT EXISTS plans (
  id             INTEGER PRIMARY KEY,
  name           TEXT NOT NULL UNIQUE,
  monthly_saving TEXT NOT NULL,          -- base currency, today's money; negative = a monthly withdrawal
  notes          TEXT,
  created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_events (
  id       INTEGER PRIMARY KEY,
  plan_id  INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
  name     TEXT NOT NULL,
  month    TEXT NOT NULL,                -- YYYY-MM
  kind     TEXT NOT NULL CHECK (kind IN ('one_off','monthly_change')),
  amount   TEXT NOT NULL,                -- signed: + adds to the pot or to the monthly saving
  UNIQUE (plan_id, name)
);

-- What the owner did with a Radar result (app Radars screen; tools/radar_run.py triage). Keyed by the finding
-- set: a run with a new fingerprint is a new item, so a dismissed result comes back when its findings change.
-- No row = new (unread).
CREATE TABLE IF NOT EXISTS radar_triage (
  id          INTEGER PRIMARY KEY,
  slug        TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('kept','dismissed','adviser')),
  noted_at    TEXT NOT NULL,
  UNIQUE (slug, fingerprint)
);

-- The owner's own word on what one transaction was for (tools/txn_note.py): a gift, a loan, a down payment.
-- Typed or confirmed by the owner, never copied from a description. Read by the tax-year pack.
-- purpose is checked against txn_note.PURPOSES in the tool, so the list can grow without a migration.
CREATE TABLE IF NOT EXISTS transaction_notes (
  id             INTEGER PRIMARY KEY,
  transaction_id INTEGER NOT NULL UNIQUE REFERENCES transactions(id) ON DELETE CASCADE,
  purpose        TEXT NOT NULL,
  note           TEXT,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);

-- Published price-index points (tools/house_index.py), e.g. the CBS existing-homes index per region.
-- Used only to move a real valuation forward as a labelled estimate; never a valuation on its own.
CREATE TABLE IF NOT EXISTS price_index (
  id        INTEGER PRIMARY KEY,
  series    TEXT NOT NULL,                -- e.g. 'cbs_existing_homes:NL01' (source:region code)
  period    TEXT NOT NULL,                -- YYYY-MM
  value     TEXT NOT NULL,
  source_id INTEGER REFERENCES import_log(id),
  UNIQUE (series, period)
);

-- What a fund charges each year (tools/fund_costs.py), from its factsheet: it is taken out inside the fund, so it
-- never appears as a transaction. ter is a fraction (0.0020 = 0.20%). The latest row on or before a date counts.
CREATE TABLE IF NOT EXISTS fund_costs (
  id            INTEGER PRIMARY KEY,
  instrument_id INTEGER NOT NULL REFERENCES instruments(id),
  as_of         TEXT NOT NULL,
  ter           TEXT NOT NULL,
  source        TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  UNIQUE (instrument_id, as_of)
);

-- Why a holding is held, in the owner's words, and what would make them look again (tools/holding_note.py).
-- Append-only: what was written at the time is never overwritten; the latest note of a holding counts.
CREATE TABLE IF NOT EXISTS holding_notes (
  id              INTEGER PRIMARY KEY,
  instrument_id   INTEGER NOT NULL REFERENCES instruments(id),
  written_on      TEXT NOT NULL,
  why             TEXT NOT NULL,
  watch_for       TEXT,
  revisit_on      TEXT,
  price_below     TEXT,
  price_above     TEXT,
  weight_above    TEXT,
  price_then      TEXT,
  price_then_date TEXT,
  held_then       INTEGER NOT NULL,
  created_at      TEXT NOT NULL
);
