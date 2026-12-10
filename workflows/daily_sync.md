# Daily sync

## Objective

Keep the ledger's market data, net-worth history, Radars and dashboard current every day without
anyone asking, using Python tools only. No model runs in this job, so it cannot spend money on its own and
nothing written in a statement or a transaction description can steer it.

## When to use

- Every day, unattended, from the scheduled job.
- By hand, when the owner wants everything refreshed now ("sync", "refresh the dashboard").
- After the machine was off for some days: one run catches up (Radars that missed their period run once;
  exchange rates for the missed days are loaded).

It does **not** import statements. Export files need the owner to download them:
`workflows/import_statement.md` and `workflows/monthly_close.md`.

## Inputs needed from the owner

- Once: the time of day for the job, and a few commands run in their own Terminal to install it (part B).
- Once, optional: alert channel details in `.env` (email and/or Telegram) and a price-feed key.
- Nothing per run.

## Steps

All commands run from the project root.

### A. Run the daily job (by hand, or what the schedule does)

1. **See what it would do** (prints the steps, runs nothing, writes no heartbeat):
   ```bash
   .venv/bin/python tools/schedule.py run --dry-run
   ```
2. **Run it:**
   ```bash
   .venv/bin/python tools/schedule.py run
   ```
   It runs these steps in order, each as its own process:

   | # | Step | Command it runs | Skipped when |
   |---|---|---|---|
   | 1 | Exchange rates | `tools/fetch_fx.py` | never |
   | 2 | Prices | `tools/fetch_prices.py eodhd` | `EODHD_API_KEY` is not in `.env` (prices then arrive by file at the monthly close) |
   | 3 | Net-worth snapshot | `tools/snapshot_net_worth.py` for today, and for every missed day since the last snapshot (at most 90 days back) | never |
   | 4 | Radars | `tools/radar_run.py run-due --send` | never |
   | 5 | Dashboard workbook | `tools/export_dashboard.py --target local` | never |
   | 6 | Dashboard page | `tools/build_dashboard.py` (writes `outputs/dashboard.html`) | never |

   The daily job also runs, only when `.env` switches them on: `sync_bitvavo` (keys present; the
   step fails until I have confirmed once that the key is view-only: `tools/sync_bitvavo.py --key-is-view-only`),
   `sync_lightyear` (`LIGHTYEAR_CLIENT_ID` set; sign in once with `tools/sync_lightyear.py login`; the step
   fails when the sign-in has expired or is refused: a token with any scope but `account:read`, or a token file
   stored before the scope check was tightened; sign in again),
   `fetch_prices_yahoo` (`DAILY_YAHOO_PRICES=yes`, and no EODHD key), `digest` (`DIGEST=weekly`, `monthly` or
   both) and `backup` (`BACKUP_DIR`, encrypted when `BACKUP_PASSPHRASE` is set). `tools/schedule.py status`
   warns as long as there is no backup step. Before `DIGEST` is switched on, show the owner the text with
   `tools/digest.py show weekly`.

   A failing step does not stop the others. One line per run is appended to `.tmp/heartbeat.jsonl`. When at
   least one step failed, one alert naming all failed steps goes out by email and/or Telegram (whichever is
   configured in `.env`); the same failures are not sent again within 72 hours.
3. **Check how it went:**
   ```bash
   .venv/bin/python tools/schedule.py status
   .venv/bin/python tools/data_quality.py
   ```
4. **Not part of the job; do these yourself when wanted:**
   ```bash
   .venv/bin/python tools/backup_ledger.py create --out "<BACKUP DIR>" --encrypt
   .venv/bin/python tools/export_dashboard.py --target google
   ```
   The job makes the backup itself only when `BACKUP_DIR` is set in `.env`; otherwise run it by hand. The Google Sheet is never updated
   by the job; run it by hand, at the default `totals` level, only if the owner set the sheet up.

Any single step can also be run on its own, for example
`.venv/bin/python tools/radar_run.py run-due --dry-run` to see which Radars would alert without storing or
sending anything.

### B. Install the schedule (once; the owner does this)

1. **Generate the job files.** This writes `scripts/run_scheduled.sh` and
   `scripts/com.plutus.daily.plist` and installs nothing:
   ```bash
   .venv/bin/python tools/schedule.py generate --hour 7 --minute 30
   ```
2. **The owner runs the `install_commands` from the output in their own Terminal** (copy the plist to
   `~/Library/LaunchAgents/`, `launchctl bootstrap`, `launchctl kickstart`). The agent does not install,
   load or remove launchd jobs: show the commands and let the owner run them.
3. **Confirm:**
   ```bash
   .venv/bin/python tools/schedule.py status
   ```
   `job_file_installed: true` and a fresh heartbeat mean it works. To remove the job, the owner runs the
   `uninstall_commands` from the `generate` output.

## How to read the output

- **`schedule.py run`**: per step its status and, for a failed step, the error. `--dry-run` shows `would_run`
  and `skipped` (with the reason) per step.
- **`schedule.py status`**: `found` (is there a heartbeat), `job_file_installed`, `last_run`, `age_hours`,
  `stale` (older than 36 hours), `warnings[]` (not installed, never ran, last run had a failed step),
  `recent[]`.
- **`schedule.py generate`**: `files`, `runs_at`, `job_log`, `install_commands[]`, `uninstall_commands[]`,
  `try_once_by_hand`, `notes[]`. `installed` is always `false`: the tool never installs.
- **`radar_run.py run-due`**: `ran`, `triggered`, `alerts`, `failed`, `undelivered`, `results[]` (per Radar
  `state`, `alert`, `alert_reason`, `message`, `delivery`), `skipped[]`. Exit code 1 when an alert could not
  be delivered; that run is stored as undelivered and tried again next time.
- **`snapshot_net_worth.py`**: `status` (`stored`, `updated`, `unchanged`), or `ok: false` with `unvalued[]`.
- **`fetch_fx.py`**: `latest_date` (no rate on weekends and holidays), `ledger_currencies_without_rate[]`.
- **`data_quality.py`**: `status` and `issue_counts`.

## Expected deliverable

After a clean run: exchange rates up to the latest ECB date, a net-worth snapshot for today, one stored run
per due Radar (and an alert only where something is new), `outputs/dashboard.html` and `outputs/dashboard.xlsx` rebuilt, and a new line in
the heartbeat file.
When run by hand, tell the owner what each step reported, including every step that was skipped and why.

## Edge cases and failure handling

- **A step fails:** the job does not improvise. The other steps still run with the data that is there, the
  failure is recorded in the heartbeat, and one alert is sent. Nothing in the unattended path may edit a tool,
  a workflow, a Radar, a category rule or a memory note. When the owner asks about a failed run, read
  `schedule.py status`, run the failed step by hand to see its error, and fix the cause with them.
- **"Operation not permitted" in the job log:** macOS protects `~/Desktop`. Either the owner gives `/bin/bash`
  and the venv's python Full Disk Access (System Settings > Privacy & Security), or the project moves to an
  unprotected folder and `schedule.py generate` is run again (the files hold absolute paths).
- **The project folder was moved or renamed:** generate and install again.
- **No network:** `fetch_fx.py` fails. Valuation keeps using the latest stored rate, and `data_quality.py`
  reports `fx_stale` after seven days. Not an emergency; run again later.
- **Snapshot refused:** a missing price, rate or valuation. `data_quality.py` names it with the fix. The job
  never passes `--allow-incomplete`; an understated day in the history is worse than a missing day.
- **Most accounts are file-based,** so between imports the daily snapshot repeats old balances with new
  prices. That is expected. `data_quality.py` and the stale-data Radar say when an account is too old.
- **No alert channel configured:** the Radar step cannot deliver; alerts are stored as undelivered, the step
  counts as failed, and the failure alert cannot be delivered either. Until a channel is set up, read the
  alerts with `.venv/bin/python tools/radar_run.py run-due` (no `--send`: it reports, and the alert counts as
  seen) and check `schedule.py status`.
- **A Radar cannot run** (broken definition, failing check tool): it is reported as an alert of its own. Fix
  the definition with the owner (`workflows/create_radar.md`).
- **The Mac was asleep or off, or the owner was logged out:** nothing ran. The next run catches up: snapshots
  for the missed days (up to 90) and each Radar once for its period. Older gaps can be filled with
  `.venv/bin/python tools/snapshot_net_worth.py --backfill <FROM> <TO> --freq daily`.
- **Email, Telegram, the price feed and the Google upload have never been run against the real services.**
  The first real run of each is a test: use `--dry-run` where the tool has it and check the result with the
  owner.
- **The run log** (`.tmp/run_log.jsonl`) grows with every tool call and contains figures. It is disposable;
  the owner may delete it between sessions.
- **`sync_bitvavo` fails with "not confirmed as view-only" (or "not the key confirmed"):** the key in `.env`
  has no recorded confirmation, or it is a new key. Nothing was asked of Bitvavo. The owner looks at the key at
  Bitvavo (Settings > API: only 'View access' on, trading and withdrawals off) and records it once with
  `.venv/bin/python tools/sync_bitvavo.py --key-is-view-only` (`--dry-run` shows it first; type the flag in
  full). Do not run that command for the owner without their yes for this key: it is their statement, and no
  tool can check it.

## Learned

- **2026-12-08, the vault's lock.** `cloud_in` waits 5 seconds after taking the vault's lock before it looks at
  the online copy (`tools/cloud_ledger.py take_lock`), so a change the hosted app was storing at that moment is
  downloaded instead of ending in a conflict at `cloud_out`.
