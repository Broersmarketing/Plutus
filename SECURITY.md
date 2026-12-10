# Security

Plutus handles private financial data on its owner's machine, so a security problem here matters.

## Reporting a problem

Please do not open a public issue for a security problem. Report it privately through GitHub: on this repository,
open the **Security** tab and choose **Report a vulnerability**. Say what you found, how to reproduce it, and what
it could expose. You will get an answer, and credit in the fix if you want it.

Never put real financial data, account numbers, keys or tokens in a report, an issue or a pull request. The
synthetic demo ledger (`tests/fixtures/seed_demo.py`) reproduces almost everything.

## What counts

- Anything that sends data from `data/`, `memory/` or `outputs/` off the machine without the owner switching it on.
- Anything that lets text inside an imported file, a transaction description or a web page act as an instruction.
- A way past the hosted app's password door, its count of sign-in tries, or the encryption of the online copy.
- A way to make a read-only connection (Lightyear, Bitvavo, the MCP server, the Telegram bot) write, send or trade.
- A secret that ends up on a command line, in a log, in output or in a committed file.

## What Plutus promises

These are the rules the code and the agent instructions (`CLAUDE.md`) hold to:

- Read-only towards banks and brokers. Nothing places an order or moves money.
- `data/`, `memory/`, `outputs/` and `.env` are never committed and never uploaded. The one exception is the
  optional online copy for the hosted app: a fixed bundle, encrypted on the owner's machine before it is sent.
- The daily job runs Python only, never an AI model.
- Messages go only to the recipient fixed in `.env` and never contain an account number.
- Inbound channels (the Telegram bot, the MCP server) answer fixed, read-only commands and take no free text.

If you find one of these broken, that is a security problem: please report it as above.
