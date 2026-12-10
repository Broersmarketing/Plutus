"""Set the hosted app up on Vercel. Run on the owner's Mac, after `build.py` and `vercel link` in the build folder.

  .venv/bin/python deploy/app/set_up.py keys [--dry-run]       send the server's settings (a secret is never printed)
  .venv/bin/python deploy/app/set_up.py keys --chat-totals     from a Mac that is not on Claude: hosted chat on, totals only
  .venv/bin/python deploy/app/set_up.py keys --chat-off        the same settings with the hosted chat off
  .venv/bin/python deploy/app/set_up.py password --generate    make a random password, saved on this Mac only
  .venv/bin/python deploy/app/set_up.py password               type your own (asked twice, not shown)
  .venv/bin/python deploy/app/set_up.py demo [--remove]        put the made-up demo ledger online and point the app at it
  .venv/bin/python deploy/app/set_up.py verify URL             sign in there and say whether the app answers
  .venv/bin/python deploy/app/set_up.py verify URL --trust-host HOST      the first time for an address

keys      From .env to the Vercel project: SUPABASE_URL and SUPABASE_SECRET_KEY (where the encrypted versions are),
          VAULT_KEY (what opens them; without it in .env nothing real can be sent: `tools/cloud_ledger.py setup`),
          and the chat settings below. A public Supabase key is refused. `--dry-run` sends nothing and shows the same.
chat      The only model a server can use is Claude, and one rule decides its settings: the server never sends
          Anthropic more than this Mac does. What this Mac does is read from .env, as local_cfo/chat.py reads it.
          - This Mac is on Claude (CHAT_BACKEND=claude in .env): the server gets CHAT_BACKEND=claude, the
            CLAUDE_SCOPE of .env (totals when it is empty or not a scope), CLAUDE_MODEL and ANTHROPIC_API_KEY.
          - This Mac answers with a model of its own and sends Anthropic nothing: `keys` refuses and sends none of
            the settings, because the server would then keep whatever chat settings it already had. You say which:
            `--chat-totals` switches the hosted chat on at totals only (CHAT_BACKEND=claude, CLAUDE_SCOPE=totals,
            whatever CLAUDE_SCOPE says in .env); typing that flag is the owner's yes for that switch. `--chat-off`
            sends CHAT_BACKEND=ollama, a model on the machine itself, which a server has not: the hosted chat
            answers nothing and nothing goes to Anthropic (no Anthropic key is sent either).
          On a Mac that is on Claude both flags can only lower what the server gets. Nothing gives the server the
          scope investments or full except those words in the .env of a Mac that is itself on Claude. The answer,
          dry run or real, shows the backend and scope the server gets, one sentence on what that sends to
          Anthropic, and the values of the settings that are no secret (`settings`). The scope is stored before
          the backend, and the chat is not switched on when its scope could not be stored; a run that stored only
          part of the chat settings says so (`chat_not_stored`).
password  Vercel gets a salted hash and a fresh session key, never the password. A generated one is written to
          data/hosted_app/password.txt (only readable by you, never uploaded or committed) and not printed.
demo      Builds the synthetic demo ledger (tests/fixtures/seed_demo.py: nothing real), stores it encrypted as version
          1 of a vault named "demo" with a key made for it, and gives the Vercel project that key and name. The real
          ledger and the real key are not touched. `--remove` deletes the demo versions and the demo's count of
          sign-in tries from the bucket.
          The chat follows the same rule, since its settings stay in the project after the demo: as this Mac when
          it is on Claude; from a Mac that is not, the hosted chat is sent as off (no refusal: nothing here is
          real, and off is what this Mac sends), or on at totals with `--chat-totals`.
verify    The one command here that sends the password itself. Only to an https:// address (plain http only to
          this Mac itself, for preview.py), without a user name in it, and only to a host you approved before: the
          list is data/hosted_app/trusted-hosts.txt (one host per line; to withdraw a yes, delete its line). Another
          host is refused before the password is read, with the host spelled out; `--trust-host HOST` (the same
          host, typed by you) is your yes for it, asked once. No request of the check follows a redirect, so the
          session and the page token stay with that host. The saved password goes only to an approved host: for
          this Mac itself the password is asked (the preview prints its own), and that check uses no proxy.
          The check is one sign-in try like any other, counted by the door: when this address has to wait, or the
          door could not keep its count, the answer says so; the password was then not looked at.
Settings take effect at the next `npx vercel@68.7.0 deploy --prod` in the build folder. Prints one JSON object.

Values go to one fixed version of the Vercel CLI and only when it is installed already (deploy/app/vercel_cli.py:
VERCEL_CLI); when it is not, nothing is sent and the answer names the one command that installs it.
"""
from __future__ import annotations

import argparse
import functools
import getpass
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib import vault as V                                # noqa: E402
from tools.lib.output_delivery import load_settings             # noqa: E402
from app import door                          # noqa: E402

SAVED = ROOT / "data" / "hosted_app" / "password.txt"
HOSTS = SAVED.with_name("trusted-hosts.txt")         # the hosts the owner approved for that password (verify), one per line
PROJECT = Path.home() / "plutus-vercel"
BUCKET, NAME, DEMO = "investeragent", "ledger", "demo"
SCOPES = ("totals", "investments", "full")           # from least to most; what each sends is in SENDS
OFF = "ollama"                                       # CHAT_BACKEND for no hosted chat: a model on the machine, and a server has none
PLAIN = ("VAULT_NAME", "VAULT_BUCKET", "CHAT_BACKEND", "CLAUDE_SCOPE", "CLAUDE_MODEL")     # no secrets: shown with their values
ASKED = "every question asked in the hosted app and the tool results Claude reads for it"
SENDS = {None: "nothing: the hosted chat is off (a server has no model of its own), so no question and no figure goes to Anthropic",
         "totals": f"{ASKED}, as totals only: no name of an account, institution or instrument and no single holding",
         "investments": f"{ASKED}: instruments, positions and weights, but no account or institution names, no counterparties "
                        f"and no transactions",
         "full": f"{ASKED}, complete: account and institution names, counterparties and transactions (account references "
                 f"stay masked)"}
REFUSED_CHAT = ("nothing was sent: this Mac answers with a model of its own and sends Anthropic nothing (.env does not say "
                "CHAT_BACKEND=claude), and the only model a server can use is Claude. The server may not send more than this "
                "Mac does, so say which you want: `keys --chat-totals` switches the hosted chat on at totals only (typing "
                "it is your yes for that switch; CLAUDE_SCOPE in .env is not used), `keys --chat-off` sends it as off")
UNDECIDED = "the hosted chat: this Mac is not on Claude, and neither --chat-totals nor --chat-off was given"      # in one line
NO_KEY = "ANTHROPIC_API_KEY (not in .env: the hosted chat is on, and it answers only if the project already holds a key)"
HALF_CHAT = ("the chat settings were not all stored (see failed), so the project may still hold earlier ones: `chat` and "
             "`settings` here say what this run meant to store, not what is there. Run it again until it is ok, and do "
             "not deploy before that")


@functools.lru_cache(maxsize=None)
def _load(name: str):
    """A module of this folder, loaded once per run (the folder is no package: these are scripts). Shared with
    site_rules.py through sys.modules, so both work with the same vercel_cli.py."""
    key = f"deploy_app_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, HERE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
    return sys.modules[key]


def _cli():
    """vercel_cli.py: the pinned Vercel CLI (it asks once whether it is installed before a value is piped) and the
    writer of the private password file."""
    return _load("vercel_cli")


def _rules():
    """site_rules.py: where a password may be sent (https, an approved host, no redirect)."""
    return _load("site_rules")


def vercel_add(name: str, value: str, folder: Path) -> tuple[int, str]:
    return _cli().vercel_add(name, value, folder)


def mac_scope(env: dict) -> str | None:
    """The scope at which the chat on this Mac sends to Anthropic, or None when it sends nothing because the model runs
    on this Mac. The same reading as backend() and scope() in local_cfo/chat.py (a test holds the two together), but of
    .env alone: the yes for these switches is a line there, and a value exported in a terminal does not count."""
    name = (env.get("CHAT_BACKEND") or env.get("LOCAL_BACKEND") or "ollama").strip().lower()
    if name != "claude":
        return None
    value = (env.get("CLAUDE_SCOPE") or "totals").strip().lower()
    return value if value in SCOPES else "totals"


def chat_plan(env: dict, choice: str | None = None, must_choose: bool = True) -> dict:
    """What the server gets for the chat, by one rule: it never sends Anthropic more than this Mac does. `choice` is the
    owner's flag: "totals" (--chat-totals, the yes for a hosted chat at totals only) or "off" (--chat-off). Without one
    the server follows this Mac, and for a Mac that is not on Claude that means no hosted chat. With `must_choose`
    (keys) that case is refused, so that the owner says which and no run leaves older chat settings standing; without
    it (demo) the chat is sent as off. Gives this_mac, hosted_chat, backend, scope, why and sends_to_anthropic; a
    refusal gives this_mac and error."""
    if choice not in (None, "totals", "off"):
        raise ValueError(f"not a choice for the hosted chat: {choice!r}")
    mac = mac_scope(env)
    out = {"this_mac": f"Claude at scope {mac} (.env)" if mac else
                       "a model on this Mac: it sends Anthropic nothing (.env does not say CHAT_BACKEND=claude)"}
    if choice is None and mac is None and must_choose:
        return {**out, "error": REFUSED_CHAT}
    # the only scope a flag can name is the lowest one; investments and full reach the server from mac_scope alone
    scope = SCOPES[0] if choice == "totals" else None if choice == "off" else mac
    why = f"--chat-{choice}" if choice else "as this Mac (.env)" if mac else "this Mac is not on Claude"
    return {**out, "hosted_chat": "on" if scope else "off", "backend": "claude" if scope else OFF, "scope": scope, "why": why,
            "sends_to_anthropic": SENDS[scope]}


def plain(items: list[dict]) -> dict:
    """The settings among the items that are no secret, with their values, for the owner to read before and after."""
    return {i["name"]: i["value"] for i in items if i["name"] in PLAIN}


def plan(env: dict, vault_key: str | None = None, vault_name: str = NAME,
         chat: dict | None = None) -> tuple[list[dict], list[str], list[str]]:
    """(what to send, what is missing, what is refused). Values stay inside the items; only plain() shows any. `chat` is
    chat_plan's answer (worked out here, without a flag, when not given). A refused chat is in `refused` and leaves
    the chat settings out. With the chat off the server still gets CLAUDE_SCOPE=totals, so that no higher scope from
    an earlier run waits there, and it gets no Anthropic key. With the chat on and no Anthropic key in .env, that is
    said in `missing`; it does not stop the run."""
    items, missing, refused = [], [], []
    chat = chat or chat_plan(env)
    url = env.get("SUPABASE_URL")
    secret = env.get("SUPABASE_SECRET_KEY") or env.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url:
        missing.append("SUPABASE_URL")
    if not secret:
        missing.append("SUPABASE_SECRET_KEY")
    elif secret.startswith("sb_publishable_"):
        refused.append("SUPABASE_SECRET_KEY holds the public key; the server needs the secret one")
    key = vault_key or env.get("VAULT_KEY")
    if not key:
        missing.append("VAULT_KEY (made by `tools/cloud_ledger.py setup --confirm`, after the owner's yes)")
    else:
        try:
            V.read_key(key)
        except V.VaultError:
            refused.append("VAULT_KEY is not a key this program made")
    rows = [("SUPABASE_URL", url, ".env"), ("SUPABASE_SECRET_KEY", secret, ".env"),
            ("VAULT_KEY", key, "made for the demo" if vault_key else ".env"), ("VAULT_NAME", vault_name, "fixed"),
            ("VAULT_BUCKET", env.get("VAULT_BUCKET") or BUCKET, "fixed")]
    if "error" in chat:
        refused.append(UNDECIDED)
    else:
        on = chat["scope"] is not None
        if on and not env.get("ANTHROPIC_API_KEY"):
            missing.append(NO_KEY)
        # the scope goes before the backend: send() does not switch the chat on over a scope that was not stored
        rows += [("ANTHROPIC_API_KEY", env.get("ANTHROPIC_API_KEY") if on else None, ".env"),
                 ("CLAUDE_SCOPE", chat["scope"] or SCOPES[0], chat["why"]), ("CHAT_BACKEND", chat["backend"], chat["why"]),
                 ("CLAUDE_MODEL", env.get("CLAUDE_MODEL") if on else None, "as in .env")]
    for name, value, source in rows:
        if value:
            items.append({"name": name, "value": value, "from": source})
    return items, missing, refused


def send(folder: Path, items: list[dict], out: dict, add=vercel_add) -> dict:
    """Hand the items to Vercel one by one, in their order; a value that fails is listed and the rest still go. One
    value waits on another: when CLAUDE_SCOPE could not be stored, a CHAT_BACKEND that switches the chat on is not
    sent, because the scope the project then still holds may be a higher one from an earlier run (off is still sent:
    it only lowers). So a run that half fails never leaves the server sending Anthropic more than it did before the
    run or than this run meant it to."""
    out.update(project_dir=str(folder), environment="production", set=[], failed=[])
    if not (folder / ".vercel" / "project.json").exists():
        out["error"] = (f"{folder} is not linked to a Vercel project: run deploy/app/build.py and "
                        f"`{_cli().SHOWN} link` there first")
        return out
    for it in items:
        if it["name"] == "CHAT_BACKEND" and it["value"] != OFF and any(f["name"] == "CLAUDE_SCOPE" for f in out["failed"]):
            out["failed"].append({"name": it["name"], "error": "not sent: CLAUDE_SCOPE was not stored, and the chat is not "
                                                               "switched on over whatever scope the project still holds"})
            continue
        code, text = add(it["name"], it["value"], folder)
        if code == _cli().NO_CLI:         # the pinned Vercel CLI is not installed: nothing was piped, and it says what to do
            out["error"] = text
            break
        if code == 0:
            out["set"].append(it["name"])
        else:
            out["failed"].append({"name": it["name"], "error": text.replace(it["value"], "[value]")[-300:]})
    if any(f["name"] in ("CLAUDE_SCOPE", "CHAT_BACKEND") for f in out["failed"]):
        out["chat_not_stored"] = HALF_CHAT     # `chat` and `settings` were written before anything was sent
    out["ok"] = not out["failed"] and "error" not in out
    if out["ok"]:
        out["next"] = f"it takes effect at the next deployment: `{_cli().SHOWN} deploy --prod` in the project folder"
    return out


def keys(folder: Path, env: dict, dry_run: bool, add=vercel_add, chat: str | None = None) -> dict:
    """Send the server's settings, or with dry_run say what would be sent. `chat` is the owner's flag for the hosted
    chat ("totals" or "off", see chat_plan). All or nothing: with anything missing or refused, no setting is sent."""
    said = chat_plan(env, chat)
    items, missing, refused = plan(env, chat=said)
    out = {"command": "keys", "chat": {k: v for k, v in said.items() if k != "error"}, "missing": missing, "refused": refused}
    needed = [m for m in missing if m.startswith(("SUPABASE", "VAULT"))]
    if refused or needed:                      # the chat's refusal is spelled out when it is the only thing in the way
        out["error"] = said["error"] if refused == [UNDECIDED] and not needed else "nothing was sent: see missing and refused"
        return out
    out["settings"] = plain(items)
    if dry_run:
        out.update(dry_run=True, would_set=[{"name": i["name"], "from": i["from"]} for i in items], ok=True)
        return out
    return send(folder, items, out, add)


def password(folder: Path, generate: bool, add=vercel_add, ask=getpass.getpass) -> dict:
    out = {"command": "password"}
    if generate:
        secret = door.new_password()
    else:
        secret = ask(f"New password for the hosted app (at least {door.MIN_LENGTH} characters): ")
        if ask("Once more: ") != secret:
            return {**out, "error": "the two entries are not the same; nothing was changed"}
    try:
        items = [{"name": "APP_PASSWORD_HASH", "value": door.hash_password(secret), "from": "made"},
                 {"name": "APP_SESSION_KEY", "value": door.new_key(), "from": "made"}]
    except ValueError as e:
        return {**out, "error": str(e)}
    out = send(folder, items, out, add)
    if out.get("ok") and generate:
        out["password_saved_in"] = _cli().write_private(SAVED, secret + "\n")   # 0600 from the moment it exists
    return out


def demo(folder: Path, env: dict, remove: bool, add=vercel_add, storage=None, chat: str | None = None) -> dict:
    """The made-up ledger online, and the project pointed at it. The ledger is not real, but the chat settings stay in
    the project after the demo, so they follow the same rule as keys: never above this Mac. A Mac that is not on Claude
    gets no refusal here but the hosted chat as off, which is what that Mac sends; `chat` ("totals", "off") as in keys."""
    out = {"command": "demo", "vault": DEMO, "bucket": env.get("VAULT_BUCKET") or BUCKET}
    said = chat_plan(env, chat, must_choose=False)
    items, missing, refused = plan(env, vault_key=V.new_key(), vault_name=DEMO, chat=said)
    if refused or any(m.startswith("SUPABASE") for m in missing):
        return {**out, "missing": missing, "refused": refused, "error": "nothing was sent: see missing and refused"}
    if not remove:
        # asked before the bucket is touched: a demo version sealed with a key that Vercel never got opens for nobody
        if not (folder / ".vercel" / "project.json").exists():
            return send(folder, [], out, add)
        if add is vercel_add and (problem := _cli().cli_missing(folder)):
            return {**out, "error": problem}
        out.update(chat=said, settings=plain(items), **({"missing": missing} if missing else {}))
    key = next(i["value"] for i in items if i["name"] == "VAULT_KEY")
    try:
        storage = storage or V.Storage(env["SUPABASE_URL"], env.get("SUPABASE_SECRET_KEY") or env.get("SUPABASE_SERVICE_ROLE_KEY"), out["bucket"])
        storage.ensure()
        old = [f"{DEMO}/v/{n}" for n in storage.names(f"{DEMO}/v")] + [f"{DEMO}/lock"]
        storage.delete(old)                            # an earlier demo was sealed with a key nobody has any more
        out["removed_old_versions"] = len(old) - 1
        if remove:
            # What the door wrote beside the versions goes too (app/hosted.py DoorStore): once the demo is gone nothing
            # would ever clear its counts of sign-in tries, with their keyed hashes of addresses, out of the bucket.
            # Only here: a demo that is put there anew keeps its door's count, so a wait stays a wait.
            tries = [f"{DEMO}/door/{n}" for n in storage.names(f"{DEMO}/door")]
            storage.delete(tries)
            return {**out, "removed_sign_in_counts": len(tries), "ok": True}
        with tempfile.TemporaryDirectory(prefix="ia-demo-") as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            done = subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "seed_demo.py"), f"--db={data / 'ledger.db'}"],
                                  capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
            if done.returncode != 0:
                return {**out, "error": "the demo ledger could not be made"}
            packed = V.pack(data)
            if not V.Vault(storage, V.read_key(key), DEMO).store(1, packed):
                return {**out, "error": "version 1 of the demo could not be stored"}
            out["stored"] = {"version": 1, "bytes": len(packed) + 32, "what": "the synthetic demo ledger (seed_demo.py); nothing real"}
    except V.VaultError as e:
        return {**out, "error": str(e)}
    return send(folder, items, out, add)


def verify(url: str, secret, http=None, hosts: Path | None = None, trust: str | None = None) -> dict:
    """Sign in the way a browser would and ask for the first screen. Says what worked; shows no figures. The address is
    judged first (site_rules.sign_in_at: https, no user name in it, a host the owner approved; `trust` is
    --trust-host): a refused one gets no request at all. `secret` may be a function that gives the password; it is
    called only for an address that passed. Every request goes to that one site and none follows a redirect. Plain
    http passes for this Mac itself only (preview.py, whose session does come back that way), and such a check takes
    no proxy from the environment (site_rules.session)."""
    door_rules, out = _rules(), {"command": "verify"}
    site, why = door_rules.sign_in_at(url, hosts or HOSTS, trust, plain_here=True)
    if why:
        return {**out, "ok": False, "error": why}
    s = door_rules.session(site, http)

    def go(method: str, path: str, **kw):
        r = door_rules.fetch(s, method, site, path, **kw)
        return r, door_rules.moved(r, site)

    out["url"] = site
    r, away = go("GET", "/api/state", timeout=60)
    out["closed_without_password"] = r.status_code == 401
    if away:                                   # not the app's own door: the password stays here
        return {**out, "ok": False, "error": door_rules.not_followed(site, away) + "; the password was not sent"}
    r, _ = go("POST", "/login", data={"password": secret() if callable(secret) else secret}, timeout=60)
    out["signed_in"] = r.status_code == 303
    if not out["signed_in"]:
        out["error"] = door_rules.not_signed_in(r, out["closed_without_password"])
    else:
        page, away = go("GET", "/", timeout=120)
        token = re.search(r'const TOKEN = "([0-9a-f]{40})";', page.text) if page.status_code == 200 else None
        out["page"] = bool(token)
        if away:
            out["error"] = door_rules.not_followed(site, away)
        if token:
            r, away = go("GET", "/api/state", headers={"X-App-Token": token.group(1)}, timeout=280)
            body = r.json() if r.headers.get("Content-Type", "").startswith("application/json") else {}
            out["state"] = r.status_code == 200 and bool(body.get("ok"))
            out["seconds"] = round(r.elapsed.total_seconds(), 1)
            out["answers"] = sorted(k for k in ("net_worth", "goals", "budgets", "data_quality") if (body.get(k) or {}).get("ok"))
            out["accounts"] = len(body.get("accounts") or [])
            out["chat"] = (body.get("chat") or {}).get("backend")
            if not out["state"]:
                problem = door_rules.not_followed(site, away) if away else body.get("error") or f"HTTP {r.status_code}"
                out["error"] = str(problem)[:300]
    out["ok"] = bool(out["closed_without_password"] and out["signed_in"] and out.get("state"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project-dir", default=str(PROJECT))
    sub = ap.add_subparsers(dest="command", required=True)
    for name, flag, about in (("keys", "--dry-run", "send nothing; show what would be sent"),
                              ("demo", "--remove", "delete the demo versions and the demo's count of sign-in tries from the bucket")):
        cmd = sub.add_parser(name)
        cmd.add_argument(flag, action="store_true", help=about)
        one = cmd.add_mutually_exclusive_group()
        one.add_argument("--chat-totals", dest="chat", action="store_const", const="totals",
                         help="your yes for a hosted chat with Claude at totals only, also when this Mac does not use Claude")
        one.add_argument("--chat-off", dest="chat", action="store_const", const="off",
                         help="no hosted chat: the server sends Anthropic nothing")
    sub.add_parser("password").add_argument("--generate", action="store_true")
    check = sub.add_parser("verify")
    check.add_argument("url", help="the https address of the hosted app")
    check.add_argument("--trust-host", metavar="HOST", help="your yes for sending the password to this host (the host of the "
                                                            "address, typed once more); it is remembered")
    a = ap.parse_args(argv)
    folder = Path(a.project_dir).expanduser()
    if a.command == "keys":
        out = keys(folder, load_settings(), a.dry_run, chat=a.chat)
    elif a.command == "password":
        out = password(folder, a.generate)
    elif a.command == "demo":
        out = demo(folder, load_settings(), a.remove, chat=a.chat)
    else:                                      # the password is read (or asked) only once the address has passed, and
        # the saved one is read only for a deployment: for this Mac itself (the preview) it is asked
        out = verify(a.url, _rules().secret(a.url, SAVED, "Password: "), trust=a.trust_host)
    out.setdefault("ok", False)
    print(json.dumps(out, indent=1))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
