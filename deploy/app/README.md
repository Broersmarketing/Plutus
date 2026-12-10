# The Plutus app on Vercel

The same app as `app/server.py` on the Mac, reachable from anywhere behind one password. This folder holds what is
needed to put it there. Read "What leaves the Mac" before sending anything real.

## How it works

```
Mac                                   Supabase Storage (private bucket)          Vercel
data/ledger.db  -- cloud_ledger.py -->  ledger/v/00000001  (encrypted)   <-->   api/app.py
conversations/      sync                ledger/v/00000002  (encrypted)          password door
app_audit.jsonl                         ...                                     app/server.py + tools
```

- **The vault** (`tools/lib/vault.py`). A fixed bundle — `ledger.db`, `app_audit.jsonl`, `conversations/`,
  `imports/app_uploads/`, and `job_heartbeat.jsonl` only with `CLOUD_JOB_LOG=yes` — is packed and encrypted (AES-256-GCM, `VAULT_KEY`) *before* it
  leaves the machine that writes it. Supabase stores bytes it cannot read. Each version is its own object, written
  with "do not overwrite": two writers that both start from version 12 cannot both write 13.
- **The hosted app** (`app/hosted.py`, `api/app.py`). A Vercel function has no disk, so each request works on a copy
  of the newest version in the function's own temporary folder. Looking uses a shared read copy. A request that can
  change something gets a copy of its own; if it changed something, that copy is stored as the next version and only
  then is the answer sent. If another version came in between, the request is done again on the newer one.
- **The door.** One password; Vercel holds a salted scrypt hash, never the password. A session is a signed cookie
  (7 days). Each session has its own page token, so a change must come from the page itself. Nothing but the sign-in
  page is answered without a session. Sign-in tries are counted before a password is looked at, so the password
  cannot be guessed at speed (see "The sign-in count").
- **The Mac** (`tools/cloud_ledger.py`). `status` says what changed where. `sync --confirm` stores the Mac's changes
  as the next version, brings online changes to the Mac (a safety copy of the Mac's ledger first, in
  `data/backups/cloud_ledger/`), and puts the two together when they changed different things. If **both changed the
  ledger** it stops: `--take-mac` or `--take-cloud` is the owner's decision.
- **The daily job.** With `VAULT_KEY` in `.env` it gets two steps: `cloud_in` first (takes the vault's lock: the
  hosted app then only shows and lets no change to the ledger in; an answer Claude was already writing keeps its
  conversation, and signing in still counts its tries, which is no part of the ledger) and `cloud_out` after the backup (stores the run's result, gives
  the lock back). Without the key the steps do not exist.

## What leaves the Mac, and to whom

| What | Where | Who can read it |
|---|---|---|
| The bundle (ledger, conversations, change log, files uploaded through the app) | Supabase Storage, encrypted | Nobody without `VAULT_KEY` |
| `VAULT_KEY`, the Supabase secret key, the Anthropic key, the password hash | Vercel, as sensitive settings | Vercel's systems; not shown again after they are set |
| The bundle, decrypted | The Vercel function's memory and temporary folder while it runs | Vercel's systems, while it runs |
| The sign-in count: numbers, times and keyed hashes of the addresses that tried to sign in. Made on Vercel, never on the Mac; nothing of the ledger is in it (see "The sign-in count") | Supabase Storage, beside the versions, not encrypted | Supabase's systems; the hashes say nothing without the key on Vercel |
| Questions and tool results, at the scope `set_up.py keys` shows: never above this Mac's `CLAUDE_SCOPE`, and nothing when the hosted chat is off (see "What the hosted chat may send") | Anthropic, as on the Mac with `CHAT_BACKEND=claude` | Anthropic |

Not sent, ever, by anything here: the other statement files in `data/imports/`, `memory/`, `outputs/`, `.env`, the
token files, backups. `build.py` works the file list out from the code and refuses a tool
that may not go (the send tools, the bank/broker/exchange sync, the inbox, backups, the vault tool itself).

In plain words: after the real upload, Vercel is able to read the ledger (it holds the key and runs the code).
Supabase is not. That is what "full move" costs, and it is why the upload waits for an explicit yes.

## What the hosted app can and cannot do

Works as on the Mac: every screen, the dashboard, questions to Claude when the hosted chat is on (conversations are
kept), goals, targets, budgets, reminders, category rules, linking transfers, Radar triage, adding accounts and
assets, importing a statement file up to about 4 MB.

Refused there, with the reason on the page:
- **A research run** — it takes longer than a function may run. Start it on the Mac.
- **Making a new Radar** — that is a file in the project.
- **Any change while the daily job holds the lock** — a few minutes a day (an answer that was already being written
  is still shown, and its conversation is kept).
- **A question when the hosted chat is off** — a server has no model of its own; the page says so and names the
  command that switches it on.

Still on the Mac only: the daily job itself (prices, rates, Bitvavo, Lightyear, snapshots, Radar alerts, backups), the
import inbox, everything that sends a message. The hosted copy is as fresh as the Mac's last sync; the app's own
"data up to date" check says so when it is not.

## Set-up

```sh
.venv/bin/python deploy/app/build.py --check          # the project for Vercel, in ~/plutus-vercel
cd ~/plutus-vercel && npx vercel@68.7.0 link --yes --project <your-project> && cd -
.venv/bin/python deploy/app/set_up.py demo            # the made-up ledger, with its own key
.venv/bin/python deploy/app/set_up.py password --generate
(cd ~/plutus-vercel && npx vercel@68.7.0 deploy --prod --yes)
.venv/bin/python deploy/app/set_up.py verify https://<your-project>.vercel.app
```

The generated password is in `data/hosted_app/password.txt` (readable by you only). Put it in your password manager.

`verify` is the one step that sends the password itself, so it is strict about where it goes: only to an `https://`
address, and only to a host you approved before. The first time it refuses and spells the host out. Read the name,
then run it once more with `--trust-host <your-project>.vercel.app` (the host, typed by you). That yes is kept in
`data/hosted_app/trusted-hosts.txt` (readable by you only) and is not asked again. The check follows no redirect, so
the session and the page token stay with that host. Plain `http://` works only for this Mac itself (`preview.py`).
The saved password goes only to an approved host: for this Mac itself `verify` asks for the password (the preview
prints its own) and uses no proxy from the shell, so the request stays on this Mac. The check is one sign-in try like
any other and the door counts it: when this address has to wait (after too many wrong tries; the right password is
not looked at either) or the door could not keep its count, `verify` says which, and for how long.

**From demo to the real ledger** (only after the owner's yes; see CLAUDE.md):

```sh
.venv/bin/python tools/cloud_ledger.py setup --confirm    # makes VAULT_KEY in .env and the private bucket
.venv/bin/python tools/cloud_ledger.py sync               # shows exactly what would be sent; sends nothing
.venv/bin/python tools/cloud_ledger.py sync --confirm     # version 1 of the real vault
.venv/bin/python deploy/app/set_up.py keys --dry-run      # what the server would get, the chat scope included; sends nothing
.venv/bin/python deploy/app/set_up.py keys                # points the Vercel project at the real vault
(cd ~/plutus-vercel && npx vercel@68.7.0 deploy --prod --yes)
.venv/bin/python deploy/app/set_up.py demo --remove       # the demo versions and the demo's sign-in count are no longer needed
```

**What the hosted chat may send.** The only model a server can use is Claude, and `set_up.py` holds one rule: the
server never sends Anthropic more than this Mac does. What this Mac does is read from `.env`.

- `.env` says `CHAT_BACKEND=claude`: the server gets Claude at the `CLAUDE_SCOPE` of `.env` (totals when that is
  empty or not a scope).
- This Mac answers with a model of its own, so it sends Anthropic nothing: `keys` refuses and sends none of the
  settings. You say which you want. `keys --chat-totals` switches the hosted chat on at totals only, whatever
  `CLAUDE_SCOPE` says in `.env`; typing that flag is your yes for that switch. `keys --chat-off` sends the hosted
  chat as off: the server then sends Anthropic nothing and gets no Anthropic key.
- `demo` follows the same rule, because its chat settings stay in the project afterwards. From a Mac that is not on
  Claude it sends the chat as off; add `--chat-totals` to try the chat on the made-up ledger.

Both flags can lower what a Mac on Claude would send, never raise it. Every run, `--dry-run` included, prints the
backend and scope the server gets, one sentence on what that sends to Anthropic, and the settings that are no secret
with their values. That is what the run means to store: the scope goes before the backend, the chat is not switched
on when its scope could not be stored, and a run that stored only part of the chat settings says so
(`chat_not_stored`). Run it again until it is ok, and do not deploy before that.

`VAULT_KEY` exists in two places: `.env` on the Mac and the Vercel project. Lose both and the online copy cannot be
opened; the Mac's own files are not affected. Keep a copy of the key in your password manager.

**Back to the Mac only:** `npx vercel@68.7.0 env rm VAULT_KEY production` and redeploy closes the app; deleting the bucket
(`VAULT_BUCKET`) in Supabase removes every version; removing `VAULT_KEY` from `.env` switches the sync off.

## The sign-in count

Every sign-in try is written down *before* its password is looked at, and only a try whose line went through gets a
look (`Throttle` in `app/door.py`).

- **Per address:** five wrong tries are free. After that the address waits 30 seconds, then twice as long after
  every further wrong try, an hour at most. The right password ends the count, and a day without tries wipes it.
  While an address has to wait nothing is looked at, the right password included; the page says how long (and the
  answer is a 429 with `Retry-After`).
- **Everybody together:** after 30 tries in one hour that were not right, every address waits until that hour is
  over. The exception is the few addresses (at most eight) the right password came from in the last 90 days: those
  keep their own five tries, so a flood from many addresses does not shut you out at home. 90 days is much longer
  than a sign-in lasts (7 days here), so the day you have to sign in again your address is still one of them.
- **Signed in, you never meet it.** The count stands at the sign-in form only.
- **Where it is kept:** small objects beside the versions, `ledger/door/<8 digits>` in the same private bucket,
  each written with "do not overwrite" like a version. Of many tries at the same moment only one at a time can
  write its line; the others read again, and are refused if they keep losing. The objects hold numbers, times and
  keyed hashes of addresses (the address is the one Vercel saw the request come from; the key stays on Vercel).
  Nothing of the ledger is in them, they are no part of the bundle, they are not encrypted and they never come to
  the Mac. When the count cannot be read or written, nobody is signed in ("try again later").
- **Clearing it by hand:** Supabase > Storage > your bucket > `ledger` > delete the folder `door`. The count
  starts anew; a running instance may believe a wait it saw for one more minute.

What it does not do: stop a flood. Every refused try is still one short function call (no password check; a running
instance remembers a wait it saw and looks the count up again at most once a minute), and Vercel counts those. The
layer for that is a rate-limit rule in Vercel's firewall, which you can add yourself: the project > Firewall >
Configure > New Rule, "Request Path equals `/login`", then Rate Limit (for example 10 in 60 seconds per IP), Save
Rule, Review Changes, Publish. The Hobby plan allows one such rule per project; the first time, Vercel shows what
rate limiting costs (Vercel's page "WAF Rate Limiting" has the numbers), and it counts per region. And somebody with
many addresses can keep the ceiling full: a sign-in from a new address then waits, while an open session and the
addresses you signed in from before keep working. While a first try from a new address already says "Too many
sign-in tries", do not set a new password (`set_up.py password`): it ends every session and makes a new key, and
under a new key the count no longer knows the addresses you signed in from, so you would wait with everybody else
until the flood stops (clearing the count by hand does not help: it fills again). Block the flood in Vercel's
firewall first.

## Try it without sending anything

`.venv/bin/python deploy/app/preview.py` runs the real hosted front on this Mac with the demo ledger and a folder as
storage. The tests (`tests/test_hosted.py`, `tests/test_cloud_ledger.py`) use the same set-up.

## What to check after your first deployment

Try it with the demo ledger first: signing in, and being refused without the password; every screen; the dashboard;
storing a budget (it becomes the next version and is still there after a redeploy); one question to Claude when the
hosted chat is on.

Then look once at the sign-in count, because it rests on the address Vercel hands the function and cannot be tried
on the Mac. The first sign-in after a deployment makes `ledger/door/00000001`. Signed out (a private window), make
one wrong try from Wi-Fi and one from mobile data, then open the newest object in `ledger/door`. It must show two
entries under `clients`. One entry means both came in under the same address, so everybody shares five tries; more
than two means an address does not stay the same from one request to the next, so only the ceiling holds. Either
way, do not rely on the count before that is sorted out.

Without `CLOUD_JOB_LOG=yes` the hosted app has no record of the daily job's runs, so its "what matters today" says
the job has not run. That is about the record, not the job.

## Limits worth knowing

- Two requests that change the ledger at the same moment: one is done again on top of the other. A question that is
  being answered while the ledger changes keeps its conversation; if that fails three times the turn is not stored.
- The sign-in count (above) holds guessing down to about 30 tries an hour from everywhere together. That makes a
  password of your own much harder to find, not impossible: keep the generated one (about 99 bits). It does not stop
  a flood of requests from costing function calls; a rate-limit rule in Vercel's firewall does.
- The Supabase secret key on Vercel can read the whole Supabase project. Use a Supabase project that holds nothing
  but this vault; a key that only reaches Storage would be tighter still, and needs setting up in Supabase.
