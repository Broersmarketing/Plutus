# Tool conventions

Every file in `tools/` is one deterministic Python script. None of them calls a language model.

- **Run with the project venv:** `.venv/bin/python tools/<name>.py ...` from the project root.
- **Bootstrap line** at the top of every tool, so it runs from any directory:
  `sys.path.insert(0, str(Path(__file__).resolve().parents[1]))` then `from tools.lib import db`.
- **Arguments:** build the parser with `db.base_parser(__doc__)`; it adds `--db`. Use `--as-of YYYY-MM-DD`
  for any valuation date (default `db.today()`), so results are reproducible and testable.
- **Output:** exactly one JSON object on stdout through `db.emit({...})`. Errors go through `db.fail("...")`
  (JSON with `ok: false`, non-zero exit). No other prints.
- **Numbers:** `decimal.Decimal` for money, quantities, prices and rates. Stored as TEXT. Money in output is
  rounded to cents with `valuation.q2`. Floats are allowed only inside statistics (returns, volatility,
  simulations), and those outputs are rounded and labelled.
- **Provenance:** every row written to the ledger gets a `source_id` from `db.start_source(...)`, closed with
  `db.finish_source(...)`. Every number in output carries the date of the data behind it.
- **Valuation:** never re-implement "what is held and what is it worth". Call `valuation.holdings(conn, as_of)`
  and `valuation.summarize(...)`.
- **Idempotent:** running a tool twice must not duplicate rows. Files are tracked by sha256 in `import_log`;
  transactions by `dedupe_key`.
- **Privacy in output:** account references are masked with `db.mask_ref`. No tool prints a full IBAN.
- **Secrets:** read from `.env` (python-dotenv) only. No tool accepts a secret or a message recipient as an
  argument, and no tool prints a secret.
- **Read-only towards the outside world:** no tool may place an order, move money or change anything at a
  bank, broker or exchange.
- **Tests:** `tests/test_<area>.py`, run with `.venv/bin/python -m pytest`. Tests build their own small
  ledger in a temp directory or use `tests/fixtures/seed_demo.py` (synthetic data, as-of 2026-09-30).
  Expected values in tests are worked out by hand in a comment, not copied from the tool's own output.
- **Regions:** `tools/lib/regions.json` (editable; MSCI developed/emerging as known in 2025) maps country codes to
  six regions for `allocation.py` (`by.region`), `goals_targets.py target set --dimension region` and `drift.py`;
  a country it does not list is region `unmapped` and is named, never guessed.
- **New money:** `drift.py --new-money AMOUNT [--dimension asset_class]` splits a deposit toward the point targets
  of one dimension; amounts toward targets, never orders, never a sale, and the parts add up exactly to AMOUNT.
- **Mix:** `stress_test.py --mix asset_class:equity=0.7,bond=0.3 [--mix-basis financial|portfolio]` applies a
  scenario to a hypothetical mix worth today's basis value, next to the same scenario on the actual holdings.
