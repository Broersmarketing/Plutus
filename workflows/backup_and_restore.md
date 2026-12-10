# Back up and restore

## Objective

Keep a verified copy of the ledger somewhere that survives the loss of this laptop, and be able to put it back
without guessing.

## When to use

- Before the first import of real data, and before any large import.
- At the end of every `workflows/monthly_close.md`.
- Before moving the project folder or changing machines.
- Restore: the ledger is damaged, deleted, or a bad import must be undone.

## Inputs needed from the owner

- **Where backups go:** a folder outside the project (an external disk, or a synced folder if the backup is
  encrypted). The tool refuses a folder inside the project, because a copy next to the original is lost with it.
- **Encrypted or not.** For `--encrypt` the owner puts `BACKUP_PASSPHRASE=<at least 12 characters>` in `.env`
  themselves. The agent never reads `.env` and never sees the passphrase. A lost passphrase means a lost
  backup: it belongs in a password manager, not only on this machine.
- For a restore: which backup, and an explicit yes before the live ledger is replaced.

## Steps: back up

All commands run from the project root.

1. **Create the backup:**
   ```bash
   .venv/bin/python tools/backup_ledger.py create --out "<BACKUP DIR>" --encrypt
   ```
   Leave `--encrypt` out only for a folder that is itself private and encrypted. `--keep 14` (default) keeps
   the newest 14 files and deletes older ones.
2. **Verify it** (unpacks to a private temp file, runs the integrity checks, removes the temp file):
   ```bash
   .venv/bin/python tools/backup_ledger.py verify "<BACKUP FILE>"
   ```
   Use the `backup` path from step 1.
3. **List what exists:**
   ```bash
   .venv/bin/python tools/backup_ledger.py list --out "<BACKUP DIR>"
   ```
4. **What this tool does not cover.** It backs up `data/ledger.db` only. The owner copies these by hand, to the
   same safe place:
   - `data/imports/` (the original statements: with them the ledger can be rebuilt),
   - `memory/` (notes cannot be regenerated),
   - `.env`, `credentials.json`, `token.json` (or accept re-creating them).
   Remind the owner; do not copy these yourself into `.tmp/` or any synced or cloud location.

## Steps: restore

Restoring is deliberate and manual. No tool overwrites the live ledger.

1. **Stop everything that writes** to the ledger (a scheduled job, another session).
2. **Verify the backup you intend to use:**
   ```bash
   .venv/bin/python tools/backup_ledger.py verify "<BACKUP FILE>"
   ```
   `valid` must be `true`. Read `last_transaction_date` and `row_counts` to the owner so they know how far back
   this copy goes.
3. **Unpack it next to, not over, the live ledger.** Unencrypted:
   ```bash
   gunzip -c "<BACKUP FILE>" > data/ledger.restored.db
   ```
   Encrypted (ends in `.enc`): the **owner** runs this in their own terminal, because it asks for the
   passphrase:
   ```bash
   openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "<BACKUP FILE>" -out data/ledger.restored.db.gz
   gunzip data/ledger.restored.db.gz
   ```
4. **Check the unpacked copy with the normal tools** (read-only, pointed at the copy):
   ```bash
   .venv/bin/python tools/reconcile.py --db data/ledger.restored.db
   .venv/bin/python tools/net_worth.py --db data/ledger.restored.db
   ```
5. **Swap, only after the owner's explicit yes.** Keep the old file until the restored one has been used
   successfully:
   ```bash
   mv data/ledger.db "data/ledger.before-restore.db"
   mv data/ledger.restored.db data/ledger.db
   chmod 600 data/ledger.db
   ```
   On a first restore to a new machine there is no `data/ledger.db` to move aside; skip the first line.
6. **Bring it up to date:** re-import every statement newer than the backup's `last_transaction_date`
   (`workflows/import_statement.md`; files already in the restored ledger are recognised and skipped), then:
   ```bash
   .venv/bin/python tools/data_quality.py
   ```
7. When the owner is satisfied, they delete `data/ledger.before-restore.db` themselves.

## How to read the output

- `create`: `backup` (full path), `encrypted`, `sha256` (of the backup file), `integrity_ok`, `is_ledger`,
  `row_counts`, `last_transaction_date`, `last_snapshot_date`, `kept`, `removed[]` (pruned files),
  `warnings[]` (for example: not encrypted).
- `verify`: `valid: true` means the file unpacks, passes SQLite's integrity and foreign-key checks, and is a
  ledger. Exit code 1 with `ok: false` means damaged, not a ledger, or the wrong passphrase.
- `list`: `backups[]` newest first with size, `encrypted` and timestamp (UTC).

## Expected deliverable

Backup: the path of a backup that passed `verify`, its timestamp and `last_transaction_date`, and a reminder of
what is not in it. Restore: a live ledger that passes `reconcile.py`, plus a list of the statements that were
re-imported.

## Edge cases and failure handling

- **`BACKUP_PASSPHRASE` missing or shorter than 12 characters:** `--encrypt` fails. The owner adds it to `.env`
  (the key is not listed in `.env.example` yet).
- **Backup folder inside the project:** refused. `--allow-local` exists for testing only; a local-only backup
  protects against a bad import, not against losing the laptop.
- **`verify` fails:** try the next older backup from `list`. Never restore a file that did not verify.
- **Encryption is AES-256-CBC through the system `openssl`.** It is not authenticated encryption: damage is
  caught indirectly by the gzip and SQLite checks in `verify`. That is why `verify` is step 2, always.
- **A project folder on the Desktop or in Documents** may sync to iCloud on a Mac. A live SQLite file in a
  synced folder can be corrupted, and the unencrypted ledger is then also in iCloud. Where the project lives is
  the owner's decision; raise it once, do not move anything yourself.
- **The age of the last backup is not checked by `tools/data_quality.py`.** Run `list` at the monthly close.
- **Undoing one bad import:** there is no "undo import" tool. Restore the backup taken before it.

## Learned

