# Contributing

Thanks for wanting to help. Plutus is a small project with strict habits, because it works with people's money.

## Before you start

- For anything bigger than a small fix, open an issue first and say what you want to change and why.
- Read [`CLAUDE.md`](CLAUDE.md). It holds the rules every change has to keep: figures come from tools, every
  balance has a date and a source, nothing is sent or stored without the owner's yes, and banks and brokers are
  read-only.

## Set-up

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
.venv/bin/python tools/run_evals.py tools
```

## What a change needs

- **Tests, with synthetic data only.** Never commit a real statement, a real account number, a real name or a
  real balance. Build what you need from `tests/fixtures/seed_demo.py` or a made-up file in the test itself.
- **A tool stays deterministic.** No tool in `tools/` calls an AI model. A tool prints one JSON object, has
  `--help`, and follows the conventions in [`tools/README.md`](tools/README.md).
- **A new bank or broker layout** is a profile in `tools/lib/import_profiles.json`, marked `"verified": false`
  until someone has checked it against a real export and the balance reconciles.
- **No new way out.** A change may not add something that writes to a bank or broker, sends to a recipient that is
  not fixed in `.env`, or uploads anything from `data/`, `memory/` or `outputs/`.
- **No trading programs.** `tests/test_standalone.py` keeps them out of this repository on purpose.
- Run the whole test suite and the evals before you open a pull request, and say in it what you tested.

## Reporting a security problem

Not in a public issue. See [`SECURITY.md`](SECURITY.md).
