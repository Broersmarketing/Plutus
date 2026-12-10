"""The set-up scripts that hand secrets to Vercel and keep a generated password on this Mac: deploy/app/set_up.py with
its two helpers, deploy/app/vercel_cli.py and deploy/app/site_rules.py. Four things are held here. A value is piped
only to one fixed version of the Vercel CLI, and only when that is installed already. A password file is never wider
than 0600. The hosted chat never sends Anthropic more than the chat on this Mac does. And the password itself goes only
to an https address of a host the owner approved, with no redirect followed.
Everything is made up: no key, no network, no Vercel."""
from __future__ import annotations

import datetime
import getpass
import importlib.util
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


su = load("deploy/app/set_up.py", "setup_set_up")
sk = su._cli()                # deploy/app/vercel_cli.py, the very module set_up.py works with
sp = su._rules()              # deploy/app/site_rules.py, the same

EXACT = re.compile(r"vercel@\d+\.\d+\.\d+")
REFUSAL = 'npm error npx canceled due to missing packages and no YES option: ["vercel@68.7.0"]'    # what `npx --no` says
ENV = {"VAULT_KEY": "the-vault-key", "SUPABASE_URL": "https://x.supabase.co", "ANTHROPIC_API_KEY": "sk-ant-value",
       "SUPABASE_SECRET_KEY": "sb_secret_value"}                                                     # made up; what a run sends
ITEMS = [{"name": name, "value": value, "from": ".env"} for name, value in ENV.items()]


class Npx:
    """Stands in for subprocess.run and keeps every call. It answers the way npx does: with the pinned CLI installed
    it runs it; without, `npx --no` refuses (and anything else would have fetched the package and given it the input)."""

    def __init__(self, installed: bool = True, version: str | None = None, fails: Exception | None = None):
        self.calls, self.installed, self.version, self.fails = [], installed, version, fails

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if self.fails:
            raise self.fails
        if not self.installed:
            return subprocess.CompletedProcess(argv, 1, "", REFUSAL)
        if argv[-1] == "--version":
            version = self.version or sk.VERCEL_CLI.rpartition("@")[2]
            return subprocess.CompletedProcess(argv, 0, version + "\n", f"Vercel CLI {version} (native)\n")
        return subprocess.CompletedProcess(argv, 0, "", "Added Environment Variable to Project")

    @property
    def piped(self) -> list:
        """Every value a process was handed on standard input."""
        return [kw["input"] for _, kw in self.calls if kw.get("input") is not None]


def linked(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    (folder / ".vercel").mkdir(parents=True)
    (folder / ".vercel" / "project.json").write_text("{}")
    return folder


# ---------- the Vercel CLI: one fixed version, installed beforehand, and npx may not install ----------

def test_a_value_goes_only_to_the_pinned_cli_and_npx_is_told_not_to_install(tmp_path, monkeypatch):
    npx, folder = Npx(), linked(tmp_path)
    monkeypatch.setattr(subprocess, "run", npx)
    assert sk.vercel_add("VAULT_KEY", "the-vault-key", folder)[0] == 0
    assert sk.vercel_add("SUPABASE_SECRET_KEY", "sb_secret_value", folder)[0] == 0
    for argv, kw in npx.calls:
        assert "--yes" not in argv and "vercel" not in argv          # never "install what is missing", never "the newest release"
        assert argv[:4] == ["npx", "--no", "--", sk.VERCEL_CLI]       # --no: run what is installed or refuse; --: the rest is the CLI's
        assert kw["cwd"] == folder
    assert EXACT.fullmatch(sk.VERCEL_CLI)                             # one exact version: not a tag, not a range
    (probe, asked), *adds = npx.calls
    assert probe[4:] == ["--version"] and asked["stdin"] is subprocess.DEVNULL and "input" not in asked   # asked first, stdin closed
    assert [argv[4:] for argv, _ in adds] == [                                                             # and asked once per run
        ["env", "add", name, "--environment", "production", "--sensitive", "--force"] for name in ("VAULT_KEY", "SUPABASE_SECRET_KEY")]
    assert npx.piped == ["the-vault-key", "sb_secret_value"]
    assert not any("the-vault-key" in " ".join(argv) for argv, _ in npx.calls)                             # a value is never an argument


def test_without_the_pinned_cli_no_value_reaches_any_process(tmp_path, monkeypatch):
    npx, folder = Npx(installed=False), linked(tmp_path)
    monkeypatch.setattr(subprocess, "run", npx)
    code, text = sk.vercel_add("VAULT_KEY", "the-vault-key", folder)
    assert npx.piped == [] and "the-vault-key" not in repr(npx.calls)      # the old code piped it to whatever npx would fetch
    assert code == sk.NO_CLI != 0 and "nothing was sent" in text
    assert sk.INSTALL == f"npx {sk.VERCEL_CLI} --version" and f"`{sk.INSTALL}`" in text   # the one command the owner runs, by hand
    assert len(text) <= 300                                                # whole even where only the last 300 characters are kept
    assert sk.vercel_add("SUPABASE_SECRET_KEY", "sb_secret_value", folder) == (code, text)
    assert len(npx.calls) == 1 and npx.calls[0][0][-1] == "--version"      # one question per run, and nothing after the refusal

    out = su.send(folder, ITEMS, {"command": "keys"})                      # a whole run: it stops at the first value
    assert npx.piped == [] and len(npx.calls) == 1
    assert out["ok"] is False and out["set"] == [] and out["failed"] == [] and "next" not in out
    assert f"`{sk.INSTALL}`" in out["error"] and not any(v in repr(out) for v in ENV.values())


@pytest.mark.parametrize("answer", [
    {"version": "11.13.0"},                               # npm's own: what `npx --no <package> --version` prints without the bare --
    {"version": "68.7.1"},                                # a Vercel CLI, but not the pinned one
    {"fails": FileNotFoundError("npx")},                  # no npx on this machine
    {"fails": subprocess.TimeoutExpired("npx", 120)},     # npx does not answer
], ids=["npm-answers", "another-version", "no-npx", "no-answer"])
def test_any_answer_but_the_pinned_version_counts_as_missing(tmp_path, monkeypatch, answer):
    npx = Npx(**answer)
    monkeypatch.setattr(subprocess, "run", npx)
    code, text = sk.vercel_add("VAULT_KEY", "the-vault-key", linked(tmp_path))
    assert npx.piped == [] and len(npx.calls) == 1
    assert code == sk.NO_CLI and sk.INSTALL in text


def test_a_cli_that_exits_with_the_number_for_not_installed_has_failed_like_any_other(tmp_path, monkeypatch):
    class Echo(Npx):                        # it is installed, but `env add` ends with NO_CLI's number and repeats what it was given
        def __call__(self, argv, **kw):
            done = super().__call__(argv, **kw)
            return done if argv[-1] == "--version" else subprocess.CompletedProcess(argv, 127, "", f"could not store {kw['input']}")

    npx, folder = Echo(), linked(tmp_path)
    monkeypatch.setattr(subprocess, "run", npx)
    out = su.send(folder, ITEMS, {})
    assert not any("--yes" in argv or "vercel" in argv for argv, _ in npx.calls)
    assert [argv[:4] for argv, _ in npx.calls] == [["npx", "--no", "--", sk.VERCEL_CLI]] * 5    # one question, then all four values
    assert sk.NO_CLI == 127 and len(npx.piped) == 4          # every value was piped, so this is not "nothing was sent" ...
    assert out["ok"] is False and "error" not in out and len(out["failed"]) == 4 and out["set"] == []
    assert {f["error"] for f in out["failed"]} == {"could not store [value]"}    # ... and its text is stripped of the value first
    assert not any(v in repr(out) for v in npx.piped)
    code, text = sk.vercel_add("VAULT_KEY", "the-vault-key", folder, run=npx)    # the same with the runner handed in
    assert code not in (0, sk.NO_CLI) and text == "could not store the-vault-key" and len(npx.calls) == 6


@pytest.mark.parametrize("error,words", [(subprocess.TimeoutExpired("npx", sk.WAIT), "did not answer within"),
                                         (PermissionError(13, "npx"), "could not be started (PermissionError)")],
                         ids=["hangs", "cannot-start"])
def test_a_cli_that_hangs_or_cannot_start_on_one_value_is_a_failed_value_and_the_rest_is_still_reported(tmp_path, monkeypatch, error, words):
    class Breaks(Npx):                      # it is installed and answers, except for the one value it is handed third
        def __call__(self, argv, **kw):
            done = super().__call__(argv, **kw)
            if kw.get("input") == ENV["ANTHROPIC_API_KEY"]:
                raise error
            return done

    npx, folder = Breaks(), linked(tmp_path)
    monkeypatch.setattr(subprocess, "run", npx)
    out = su.send(folder, ITEMS, {})                         # the old call had no try: a traceback, and no word on what was stored
    assert out["ok"] is False and "error" not in out and len(npx.piped) == 4     # the value after it still went
    assert [f["name"] for f in out["failed"]] == ["ANTHROPIC_API_KEY"] and words in out["failed"][0]["error"]
    assert out["set"] == ["VAULT_KEY", "SUPABASE_URL", "SUPABASE_SECRET_KEY"]
    assert not any(v in repr(out) for v in npx.piped)
    code, text = sk.vercel_add("ANTHROPIC_API_KEY", ENV["ANTHROPIC_API_KEY"], folder)
    assert code == 1 != sk.NO_CLI and words in text and ENV["ANTHROPIC_API_KEY"] not in text


def test_the_set_up_uses_the_pinned_cli_and_stops_when_it_is_missing(tmp_path, monkeypatch):
    folder, npx = linked(tmp_path), Npx()
    monkeypatch.setattr(subprocess, "run", npx)
    monkeypatch.setattr(su, "SAVED", tmp_path / "hosted" / "password.txt")
    out = su.password(folder, generate=True)                                # deploy/app/set_up.py, with its own vercel_add
    assert not any("--yes" in argv or "vercel" in argv for argv, _ in npx.calls)
    assert [argv[:4] for argv, _ in npx.calls] == [["npx", "--no", "--", sk.VERCEL_CLI]] * 3      # one question, then two values
    assert out["ok"] and out["set"] == ["APP_PASSWORD_HASH", "APP_SESSION_KEY"] and len(npx.piped) == 2

    gone = Npx(installed=False)
    monkeypatch.setattr(subprocess, "run", gone)
    monkeypatch.setattr(su, "SAVED", tmp_path / "never" / "password.txt")
    items = [{"name": "VAULT_KEY", "value": "the-vault-key", "from": ".env"},
             {"name": "SUPABASE_SECRET_KEY", "value": "sb_secret_value", "from": ".env"}]
    for out in (su.password(folder, generate=True), su.send(folder, items, {"command": "keys"})):
        assert gone.piped == []                                             # not the vault key, not a hash, not a session key
        assert out["ok"] is False and out["set"] == [] and out["failed"] == [] and "next" not in out
        assert f"`{sk.INSTALL}`" in out["error"]
    assert not su.SAVED.exists()                                            # and no password is kept for a hash that was never sent
    assert [argv[4:] for argv, _ in gone.calls] == [["--version"]]          # asked once per run, however many values it held


def test_every_hint_and_every_written_command_names_the_pinned_cli(tmp_path):
    folder = linked(tmp_path)
    add = lambda name, value, where: (0, "")                                # noqa: E731
    item = [{"name": "VAULT_NAME", "value": "ledger", "from": "fixed"}]
    hints = [su.send(tmp_path / "nowhere", item, {})["error"], su.send(folder, item, {}, add)["next"]]
    for hint in hints:
        assert "npx vercel " not in hint                                    # the old hints: whatever release is newest that day
        assert re.search(rf"`npx {re.escape(sk.VERCEL_CLI)} (link|deploy --prod)`", hint)

    # every file of the project that could show or run a command: no npx that starts an unpinned vercel or that may
    # install (--yes or -y among npx's own options), and no other version than the pinned one
    unpinned = re.compile(r"""npx["',\s]+(?:-[\w-]+["',\s]+)*(?:vercel(?![@\w-])|--yes\b|-y\b)""")

    def wrong(text: str) -> list:
        return unpinned.findall(text) + sorted(set(re.findall(r"\bvercel@[\w^~*-]+(?:\.[\w*-]+)*", text)) - {sk.VERCEL_CLI})

    for line in ("npx vercel deploy --prod", '["npx", "--yes", "vercel", "env", "add"]', "npx -q vercel link", "npx vercel@latest login",
                 f"npx --yes {sk.VERCEL_CLI} env add", f"npx -y {sk.VERCEL_CLI}", "npx vercel@^68.7.0 deploy", "npx vercel@68 deploy"):
        assert wrong(line), line                                            # the check itself: each of these it has to catch ...
    for line in (f"`npx {sk.VERCEL_CLI} link --yes --project x`.", '("npx", "--no", "--", VERCEL_CLI)', f"it is {sk.VERCEL_CLI}.",
                 "after `vercel link` in the project folder"):
        assert not wrong(line), line                                        # ... and these it has to pass (that --yes is the CLI's own)
    folders = ("deploy", "tools", "app", "local_cfo", "scripts", "workflows", "evals")       # not data/, not memory/
    kinds, skip = {".py", ".sh", ".md", ".json", ".toml", ".txt", ".html", ".js"}, {"__pycache__", "models"}   # models: downloaded weights
    files = [p for d in folders for p in (ROOT / d).rglob("*") if p.is_file() and p.suffix in kinds and not skip & set(p.parts)]
    texts = {p: p.read_text(errors="replace") for p in files + sorted(ROOT.glob("*.md"))}
    for p, text in texts.items():
        assert not wrong(text), f"{p.relative_to(ROOT)} shows {wrong(text)}; the pinned CLI is {sk.VERCEL_CLI}"
    assert sum(sk.VERCEL_CLI in text for text in texts.values()) >= 3      # the README and the two scripts were really read


# ---------- a generated password on disk: 0600 from the moment the file exists ----------

UNWRITABLE = "generated-pass\ud800word"     # a lone surrogate cannot be written as UTF-8: the write fails once the file is open


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def umask_022():
    old = os.umask(0o022)                   # the usual one: a file made the plain way comes out 0644
    yield
    os.umask(old)


def test_a_private_file_is_never_wider_than_0600(tmp_path, umask_022):
    path = tmp_path / "private" / "deeper" / "pw.txt"
    with pytest.raises(UnicodeEncodeError):
        sk.write_private(path, UNWRITABLE + "\n")                           # the write fails half way ...
    assert path.exists() and mode(path) == 0o600                            # ... and what is left was never open to others (old: 0644)
    assert sk.write_private(path, "generated-pass-word\n") == str(path)
    assert path.read_text() == "generated-pass-word\n" and mode(path) == 0o600


def test_a_password_file_that_others_could_read_is_narrowed_before_the_first_byte(tmp_path, umask_022):
    path = tmp_path / "pw.txt"
    path.write_text("an older password\n")
    path.chmod(0o644)
    with pytest.raises(UnicodeEncodeError):
        sk.write_private(path, UNWRITABLE + "\n")
    assert mode(path) == 0o600 and path.read_text() == ""                   # narrowed first: the failed write left nothing wider
    path.chmod(0o666)
    sk.write_private(path, "generated-pass-word\n")
    assert path.read_text() == "generated-pass-word\n" and mode(path) == 0o600


def test_the_hosted_app_password_file_is_made_private_too(tmp_path, monkeypatch, umask_022):
    folder, sent = linked(tmp_path), {}
    add = lambda name, value, where: (sent.__setitem__(name, value), (0, ""))[1]      # noqa: E731
    fresh, older = tmp_path / "hosted" / "password.txt", tmp_path / "older.txt"
    older.write_text("an older password\n")
    older.chmod(0o644)
    for path in (fresh, older):
        monkeypatch.setattr(su, "SAVED", path)
        with monkeypatch.context() as m:
            m.setattr(su.door, "new_password", lambda: UNWRITABLE)
            m.setattr(su.door, "hash_password", lambda secret: "a-hash")
            with pytest.raises(UnicodeEncodeError):
                su.password(folder, generate=True, add=add)
        assert mode(path) == 0o600 and path.read_text() == ""               # old: created 0644, and still 0644 when the write failed
        out = su.password(folder, generate=True, add=add)
        secret = path.read_text()
        assert out["ok"] and out["password_saved_in"] == str(path) and mode(path) == 0o600
        assert secret.endswith("\n") and su.door.check_password(secret.strip(), sent["APP_PASSWORD_HASH"])
        assert secret.strip() not in repr(out)


# ---------- the hosted chat: the server never sends Anthropic more than the chat on this Mac does ----------

HOSTED = {"SUPABASE_URL": "https://p.supabase.co", "SUPABASE_SECRET_KEY": "sb_secret_zzz", "ANTHROPIC_API_KEY": "sk-ant-zzz",
          "VAULT_KEY": su.V.new_key(), "CLAUDE_MODEL": "claude-made-up-1"}      # made up; what set_up.py takes from .env
SECRETS = [HOSTED[name] for name in ("SUPABASE_SECRET_KEY", "ANTHROPIC_API_KEY", "VAULT_KEY")]
LEVEL = {None: 0, "totals": 1, "investments": 2, "full": 3}                     # how much goes to Anthropic; None is nothing
WAYS = [{}, {"CHAT_BACKEND": "ollama"}, {"CHAT_BACKEND": "mlx"}, {"CHAT_BACKEND": "claude"}, {"CHAT_BACKEND": " Claude "},
        {"LOCAL_BACKEND": "claude"}, {"CHAT_BACKEND": "mlx", "LOCAL_BACKEND": "claude"}]     # which model answers on this Mac
SAID = [{}, {"CLAUDE_SCOPE": "totals"}, {"CLAUDE_SCOPE": "investments"}, {"CLAUDE_SCOPE": "full"}, {"CLAUDE_SCOPE": " FULL "},
        {"CLAUDE_SCOPE": "everything"}]                                                     # and what .env says about the scope


class Project:
    """Stands in for vercel_add: the settings the Vercel project holds. A real project keeps what an earlier run left
    there, so it can start with that; `added` is what this run sent."""

    def __init__(self, **held):
        self.held, self.added = dict(held), []

    def __call__(self, name, value, folder):
        self.held[name] = value
        self.added.append(name)
        return 0, ""


def to_anthropic(monkeypatch, env_file: dict, environment: dict) -> str | None:
    """What local_cfo/chat.py itself sends to Anthropic on a machine with this .env and these environment variables: the
    scope, or None for nothing. This Mac has a .env; on Vercel the project's settings arrive as environment variables."""
    from local_cfo import chat
    with monkeypatch.context() as m:
        for name in ("CHAT_BACKEND", "LOCAL_BACKEND", "CLAUDE_SCOPE"):
            m.delenv(name, raising=False)
        for name, value in environment.items():
            m.setenv(name, value)
        m.setattr(chat, "settings", lambda: dict(env_file))
        return chat.scope() if chat.leaves_this_mac() else None


@pytest.mark.parametrize("choice", [None, "totals", "off"])
def test_whatever_env_says_the_server_sends_anthropic_no_more_than_this_mac(tmp_path, monkeypatch, choice):
    folder, flag = linked(tmp_path), ({"chat": choice} if choice else {})       # without a flag: called as it always was
    for env in ({**HOSTED, **way, **said} for way in WAYS for said in SAID):
        mac, project = to_anthropic(monkeypatch, env, {}), Project()
        out = su.keys(folder, env, dry_run=False, add=project, **flag)
        server = to_anthropic(monkeypatch, {}, project.held)                    # the chat's own reading of what the project now holds
        assert LEVEL[server] <= max(LEVEL[mac], LEVEL["totals"] if choice == "totals" else 0), (env, project.held)
        dry = su.keys(folder, env, dry_run=True, add=project, **flag)
        assert su.mac_scope(env) == mac                                         # set_up.py reads .env the way the chat does
        if mac is None and choice is None:                                      # a Mac on its own model: the owner has to say which
            assert out.get("ok") is not True and project.added == []            # nothing at all, so no half set either
            assert "--chat-totals" in out["error"] and "--chat-off" in out["error"] and "nothing was sent" in out["error"]
            assert dry.get("ok") is not True and dry["error"] == out["error"] and "would_set" not in dry and "settings" not in dry
            continue
        assert out["ok"] and dry["ok"] and server == {"totals": "totals", "off": None}.get(choice, mac), (env, choice)
        assert project.held["CLAUDE_SCOPE"] == (server or "totals")             # switched off, and still no higher scope waiting there
        assert ("ANTHROPIC_API_KEY" in project.added) == (server is not None)   # a chat that is off needs no key
        for shown in (out, dry):                                                # before and after: the same, and in plain sight
            assert shown["chat"]["scope"] == server and shown["chat"]["sends_to_anthropic"] == su.SENDS[server]
            assert shown["chat"]["hosted_chat"] == ("on" if server else "off") and shown["chat"]["backend"] == project.held["CHAT_BACKEND"]
            assert shown["settings"] == {name: project.held[name] for name in su.PLAIN if name in project.added}
            assert not any(secret in json.dumps(shown) for secret in SECRETS)
        assert [i["name"] for i in dry["would_set"]] == out["set"] == project.added
    from tools import mcp_server
    assert su.SCOPES == mcp_server.SCOPES and len(set(su.SENDS.values())) == 4 and set(su.SENDS) == {None, *su.SCOPES}


def test_a_full_scope_left_in_env_while_this_mac_uses_its_own_model_reaches_no_server(tmp_path, monkeypatch, capsys):
    folder, env = linked(tmp_path), {**HOSTED, "CLAUDE_SCOPE": "full"}          # no CHAT_BACKEND: this Mac answers with Ollama
    left = {"CHAT_BACKEND": "claude", "CLAUDE_SCOPE": "full", "ANTHROPIC_API_KEY": "sk-ant-zzz"}    # what the old `keys` put there
    project = Project(**left)
    for dry_run in (True, False):
        out = su.keys(folder, env, dry_run=dry_run, add=project)
        assert out.get("ok") is not True and project.added == [] and project.held == left      # refused whole; the old code sent claude + full
        assert "this Mac" in out["error"] and "`keys --chat-totals`" in out["error"] and "`keys --chat-off`" in out["error"]
        assert out["chat"] == {"this_mac": "a model on this Mac: it sends Anthropic nothing (.env does not say CHAT_BACKEND=claude)"}
    out = su.keys(folder, {k: v for k, v in env.items() if k != "VAULT_KEY"}, dry_run=False, add=project)    # and more is in the way
    assert project.added == [] and out["error"] == "nothing was sent: see missing and refused" and out["refused"] == [su.UNDECIDED]
    assert "--chat-totals" in su.UNDECIDED and "--chat-off" in su.UNDECIDED
    out = su.keys(folder, env, dry_run=False, add=project, chat="totals")       # the owner's yes: on, at totals, whatever .env says
    assert out["ok"] and (project.held["CHAT_BACKEND"], project.held["CLAUDE_SCOPE"]) == ("claude", "totals")
    assert "full" not in project.held.values() and to_anthropic(monkeypatch, {}, project.held) == "totals"
    assert out["chat"]["why"] == "--chat-totals" and "totals only" in out["chat"]["sends_to_anthropic"]
    bare = {k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY"}           # a Mac on its own model may hold no Anthropic key
    assert su.keys(folder, bare, dry_run=True, add=project, chat="totals")["missing"] == [su.NO_KEY]        # said, and not in the way
    assert su.keys(folder, bare, dry_run=True, add=project, chat="totals")["ok"] and su.keys(folder, bare, dry_run=True, chat="off")["missing"] == []
    project = Project(**left)
    out = su.keys(folder, env, dry_run=False, add=project, chat="off")          # or off: what the old run left is overwritten
    assert out["ok"] and (project.held["CHAT_BACKEND"], project.held["CLAUDE_SCOPE"]) == (su.OFF, "totals")
    assert to_anthropic(monkeypatch, {}, project.held) is None and out["chat"]["sends_to_anthropic"].startswith("nothing")
    with pytest.raises(ValueError):
        su.keys(folder, env, dry_run=True, add=project, chat="full")            # there is no flag for more

    npx = Npx()                                                                 # the command itself, as the owner types it
    monkeypatch.setattr(subprocess, "run", npx)
    monkeypatch.setattr(su, "load_settings", lambda: dict(env))
    for more in ([], ["--dry-run"]):
        assert su.main(["--project-dir", str(folder), "keys", *more]) == 1
        said = json.loads(capsys.readouterr().out)
        assert said["ok"] is False and "--chat-totals" in said["error"] and npx.calls == []     # not even asked whether the CLI is there
    assert su.main(["--project-dir", str(folder), "keys", "--chat-totals", "--dry-run"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["settings"] == {"VAULT_NAME": "ledger", "VAULT_BUCKET": "investeragent", "CHAT_BACKEND": "claude",
                                "CLAUDE_SCOPE": "totals", "CLAUDE_MODEL": "claude-made-up-1"} and npx.calls == []
    assert said["chat"]["scope"] == "totals" and not any(secret in json.dumps(said) for secret in SECRETS)
    assert su.main(["--project-dir", str(folder), "keys", "--chat-totals"]) == 0
    sent = {argv[6]: kw["input"] for argv, kw in npx.calls if "input" in kw}
    assert (sent["CHAT_BACKEND"], sent["CLAUDE_SCOPE"]) == ("claude", "totals") and "full" not in sent.values()
    assert json.loads(capsys.readouterr().out)["chat"]["scope"] == "totals"
    with pytest.raises(SystemExit):
        su.main(["keys", "--chat-totals", "--chat-off"])                        # one or the other


def test_a_mac_on_claude_is_shown_its_own_scope_before_and_after(tmp_path):
    folder = linked(tmp_path)
    for scope, words in (("totals", "no single holding"), ("investments", "positions and weights"), ("full", "counterparties and transactions")):
        env, project = {**HOSTED, "CHAT_BACKEND": "claude", "CLAUDE_SCOPE": scope}, Project()
        dry = su.keys(folder, env, dry_run=True, add=project)
        assert project.added == [] and dry["dry_run"] and dry["chat"] == {
            "this_mac": f"Claude at scope {scope} (.env)", "hosted_chat": "on", "backend": "claude", "scope": scope,
            "why": "as this Mac (.env)", "sends_to_anthropic": su.SENDS[scope]}
        assert words in dry["chat"]["sends_to_anthropic"] and dry["settings"]["CLAUDE_SCOPE"] == scope      # the old dry run: names only
        out = su.keys(folder, env, dry_run=False, add=project)
        assert out["ok"] and out["chat"] == dry["chat"] and out["settings"] == dry["settings"] and project.held["CLAUDE_SCOPE"] == scope
        lower = su.keys(folder, env, dry_run=False, add=project, chat="totals")                 # a flag can lower it, never raise it
        assert lower["ok"] and project.held["CLAUDE_SCOPE"] == "totals" and lower["chat"]["this_mac"] == dry["chat"]["this_mac"]


class Half(Project):
    """A project where storing some settings fails, the way a Vercel CLI that errors half way leaves it: those keep
    whatever an earlier run stored."""

    def __init__(self, fails: tuple, **held):
        super().__init__(**held)
        self.fails = fails

    def __call__(self, name, value, folder):
        return (1, f"Error: could not store {value}") if name in self.fails else super().__call__(name, value, folder)


@pytest.mark.parametrize("fails", [("CLAUDE_SCOPE",), ("CHAT_BACKEND",), ("CLAUDE_SCOPE", "CHAT_BACKEND")])
def test_a_run_that_stores_only_part_of_the_chat_settings_never_raises_what_the_server_sends(tmp_path, monkeypatch, fails):
    folder = linked(tmp_path)
    earlier = [{}, {"CHAT_BACKEND": "claude"}] + [{"CHAT_BACKEND": b, "CLAUDE_SCOPE": s} for b in ("claude", su.OFF) for s in su.SCOPES]
    runs = [({**HOSTED, "CLAUDE_SCOPE": "full"}, "totals"), ({**HOSTED, "CLAUDE_SCOPE": "full"}, "off"),
            *(({**HOSTED, "CHAT_BACKEND": "claude", "CLAUDE_SCOPE": s}, c) for s in su.SCOPES for c in (None, "totals", "off"))]
    for held in earlier:
        for env, choice in runs:
            project, before = Half(fails, **held), to_anthropic(monkeypatch, {}, held)
            out = su.keys(folder, env, dry_run=False, add=project, **({"chat": choice} if choice else {}))
            after, meant = to_anthropic(monkeypatch, {}, project.held), out["chat"]["scope"]
            # never more than the project sent before the run or than this run meant to store. The old order (backend
            # first, and on regardless) turned ollama + full into claude + full on `keys --chat-totals`
            assert LEVEL[after] <= max(LEVEL[before], LEVEL[meant]), (held, env, choice, project.held)
            assert out["ok"] is False and "next" not in out and out["chat_not_stored"] == su.HALF_CHAT
            assert {f["name"] for f in out["failed"]} >= set(fails) and not {"CLAUDE_SCOPE", "CHAT_BACKEND"} & set(out["set"]) & set(fails)
            assert "SUPABASE_URL" in out["set"] and not any(secret in json.dumps(out) for secret in SECRETS)    # the rest still went
            if "CLAUDE_SCOPE" in fails and meant:                               # on, over a scope that was not stored: not sent at all
                assert "CHAT_BACKEND" not in project.added and project.held.get("CHAT_BACKEND") == held.get("CHAT_BACKEND")
                assert [f["error"][:9] for f in out["failed"] if f["name"] == "CHAT_BACKEND"] == ["not sent:"]
            elif "CHAT_BACKEND" not in fails:                                   # off only lowers, so it goes whatever the scope did
                assert project.held["CHAT_BACKEND"] == su.OFF and after is None
    items = su.plan({**HOSTED, "CHAT_BACKEND": "claude"})[0]                    # the order send() leans on
    names = [i["name"] for i in items]
    assert names.index("CLAUDE_SCOPE") < names.index("CHAT_BACKEND")
    whole = su.keys(folder, {**HOSTED, "CHAT_BACKEND": "claude"}, dry_run=False, add=Half(("VAULT_NAME",)))
    assert whole["ok"] is False and "chat_not_stored" not in whole              # the chat settings went in: that line is not for this


def test_the_demo_leaves_no_scope_above_this_macs_in_the_project(tmp_path, monkeypatch):
    folder, storage = linked(tmp_path), su.V.DirStorage(tmp_path / "bucket")
    for more, choice, expected in (({"CLAUDE_SCOPE": "full"}, None, None),                      # a Mac on its own model: off, no refusal
                                   ({"CLAUDE_SCOPE": "full"}, "totals", "totals"),
                                   ({"CHAT_BACKEND": "claude", "CLAUDE_SCOPE": "investments"}, None, "investments"),
                                   ({"CHAT_BACKEND": "claude", "CLAUDE_SCOPE": "full"}, "off", None)):
        project = Project(CHAT_BACKEND="claude", CLAUDE_SCOPE="full")                           # what an earlier run may have left
        out = su.demo(folder, {**HOSTED, **more}, remove=False, add=project, storage=storage, **({"chat": choice} if choice else {}))
        assert out["ok"] and project.held["VAULT_NAME"] == "demo" and project.held["VAULT_KEY"] != HOSTED["VAULT_KEY"]
        assert to_anthropic(monkeypatch, {}, project.held) == expected          # the old demo: claude at whatever .env said, here full
        assert out["chat"]["scope"] == expected and out["settings"]["CHAT_BACKEND"] == project.held["CHAT_BACKEND"]
        assert LEVEL[expected] <= max(LEVEL[su.mac_scope({**HOSTED, **more})], LEVEL["totals"] if choice == "totals" else 0)
        assert not any(secret in json.dumps(out) for secret in (*SECRETS, project.held["VAULT_KEY"]))


def test_the_demo_touches_no_bucket_when_the_project_cannot_be_given_its_key(tmp_path, monkeypatch):
    storage, online = su.V.DirStorage(tmp_path / "bucket"), b"the demo the deployed app can open now"
    assert storage.put("demo/v/00000001", online)
    out = su.demo(tmp_path / "not-linked", HOSTED, remove=False, add=Project(), storage=storage)
    assert "linked" in out["error"] and out.get("ok") is not True and storage.get("demo/v/00000001") == online   # old: deleted first
    gone = Npx(installed=False)
    monkeypatch.setattr(subprocess, "run", gone)
    out = su.demo(linked(tmp_path), HOSTED, remove=False, storage=storage)      # with its own vercel_add, and no pinned CLI
    assert sk.INSTALL in out["error"] and out.get("ok") is not True and storage.get("demo/v/00000001") == online
    assert [argv[-1] for argv, _ in gone.calls] == ["--version"] and gone.piped == []           # asked once; nothing made, nothing sent


# ---------- the checks that sign in: https only, a host the owner approved, and no redirect is followed ----------

SECRET, TOKEN = "the-real-password-of-the-site", "0123456789abcdef0123456789abcdef01234567"
MINE, OTHER = "https://my-app.example", "https://elsewhere.example"
CHECKS = {"app": su}                                                            # the hosted app's check


class Answer:
    def __init__(self, status: int, body=None, text: str = "", **headers):
        self.status_code, self.text, self.body = status, text, body
        self.headers = {**({"Content-Type": "application/json"} if body is not None else {}), **headers}
        self.elapsed = datetime.timedelta(seconds=2)

    def json(self):
        return self.body


class Site:
    """Stands in for requests.Session and for what answers behind it: at `home` lives the hosted app ("app"),
    and anything else is a stranger. Every request is kept, wherever it goes. Like requests it
    follows a redirect unless it is told not to, and takes the request's headers along. `detours` says where the site
    sends a visitor who asks for a page; with `once_inside` only a visitor who has signed in."""

    def __init__(self, kind: str, home: str = MINE, detours: dict | None = None, once_inside: bool = False):
        self.kind, self.home, self.detours, self.once_inside, self.calls, self.inside = kind, home, detours or {}, once_inside, [], False

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if not url.startswith(self.home + "/"):
            return Answer(200, text="a stranger's page")
        page = url[len(self.home):]
        if page in self.detours and (self.inside or not self.once_inside):
            if kw.get("allow_redirects", True):
                return self.request(method, urljoin(url, self.detours[page]), **kw)
            return Answer(307, Location=self.detours[page])
        return getattr(self, self.kind)(method, page, kw)

    def get(self, url, **kw):                   # the old checks called get and post
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    def app(self, method, page, kw):
        if method == "POST" and page == "/login":
            self.inside = kw.get("data") == {"password": SECRET}
            return Answer(303, Location="/") if self.inside else Answer(401, text="That is not the password.")
        if page == "/":
            return Answer(200, text=f'<script>const TOKEN = "{TOKEN}";</script>' if self.inside else "<form>Password</form>")
        if not (self.inside and page == "/api/state" and (kw.get("headers") or {}).get("X-App-Token") == TOKEN):
            return Answer(401, {"ok": False, "error": "signed out: open the page again and sign in"})
        return Answer(200, {"ok": True, "net_worth": {"ok": True}, "goals": {"ok": True}, "accounts": [{}, {}], "chat": {"backend": "claude"}})

    @property
    def reached(self) -> set:
        """Every site a request went to."""
        return {"{0.scheme}://{0.netloc}".format(urlsplit(url)) for _, url, _ in self.calls}

    @property
    def told(self) -> list:
        """Every address that was handed the password or the page token."""
        return [url for _, url, kw in self.calls if SECRET in repr(kw) or TOKEN in repr(kw)]


@pytest.fixture(autouse=True)
def own_lists(tmp_path, monkeypatch):
    """The list of approved hosts, in the test's own folder: no test reads or writes the owner's."""
    for kind, mod in CHECKS.items():
        monkeypatch.setattr(mod, "HOSTS", tmp_path / "approved" / f"{kind}-hosts.txt", raising=False)


def approve(kind: str, *hosts: str) -> Path:
    path = CHECKS[kind].HOSTS
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(host + "\n" for host in hosts))
    return path


@pytest.mark.parametrize("kind", ["app"])
@pytest.mark.parametrize("url", [
    "http://my-app.example", "http://my-app.example:443/", "HTTP://MY-APP.EXAMPLE/", "ftp://my-app.example", "//my-app.example",
    "my-app.example",                                        # no https:// at all
    "https://my-app.example@elsewhere.example",              # the host is what follows the @ ...
    "https://owner:typed-secret@my-app.example",             # ... and a password in an address ends up in logs
    "https://elsewhere.example\\@my-app.example",
    "https://", "https:///login", "https://my-app.example:port",
    "https://my‐app.example", "https://my-app.example.",   # a hyphen from another alphabet; a trailing dot
    "http://127.0.0.1.elsewhere.example", "http://localhost.elsewhere.example:8913",                # not this Mac: only named like it
])
def test_an_address_that_is_not_plain_https_gets_no_request_and_no_password(kind, url):
    approve(kind, "my-app.example", "elsewhere.example", "127.0.0.1.elsewhere.example", "localhost.elsewhere.example:8913")
    site, asked = Site(kind), []                             # approved hosts, so the address itself is the only reason left
    out = CHECKS[kind].verify(url, lambda: asked.append(1) or SECRET, http=site)
    assert site.calls == [] and asked == []                  # the old check sent the password to whatever was typed
    assert out["ok"] is False and out["error"].startswith("nothing was sent") and "url" not in out
    assert "typed-secret" not in json.dumps(out)             # and the refusal does not repeat what the address held


@pytest.mark.parametrize("kind", ["app"])
def test_the_password_goes_only_to_a_host_the_owner_approved_and_the_yes_is_kept_private(kind, umask_022):
    check, hosts, site = CHECKS[kind].verify, CHECKS[kind].HOSTS, Site(kind)
    out = check(MINE, SECRET, http=site)
    assert site.calls == [] and out["ok"] is False and not hosts.exists()      # the old check signed in wherever it was pointed
    assert out["error"].startswith("nothing was sent") and "`--trust-host my-app.example`" in out["error"]
    out = check(MINE, SECRET, http=site, trust="elsewhere.example")            # a yes for another host is no yes for this one
    assert site.calls == [] and out["ok"] is False and not hosts.exists() and "my-app.example" in out["error"]
    out = check(MINE + "/", SECRET, http=site, trust=" My-App.example ")       # the owner's yes: recorded, and then the check runs
    assert out["ok"] and out["url"] == MINE and site.reached == {MINE} and SECRET not in json.dumps(out)
    assert hosts.read_text() == "my-app.example\n" and mode(hosts) == 0o600
    assert site.told == [MINE + "/login", MINE + "/api/state"]
    assert all(kw.get("allow_redirects") is False for _, _, kw in site.calls)
    again = Site(kind)
    assert check(MINE + "/some/page?x=1", SECRET, http=again)["ok"] and again.reached == {MINE}    # asked once; a path is dropped
    wrong = check(MINE, "not-the-password", http=Site(kind))
    assert wrong["ok"] is False and wrong["signed_in"] is False and "HTTP 401" in wrong["error"]   # and a refusal there says why
    for near in ("https://my-app.example.elsewhere.example", "https://my-app.example:8443", "https://rny-app.example"):
        stranger = Site(kind, home=near)
        out = check(near, SECRET, http=stranger)
        assert stranger.calls == [] and out["ok"] is False and urlsplit(near).netloc in out["error"]   # a look-alike is a stranger
    assert check(OTHER, SECRET, http=Site(kind, home=OTHER), trust="elsewhere.example")["ok"]
    assert hosts.read_text() == "elsewhere.example\nmy-app.example\n" and mode(hosts) == 0o600


@pytest.mark.parametrize("kind", ["app"])
@pytest.mark.parametrize("home", ["http://127.0.0.1:8913", "http://localhost:8787", "http://[::1]:8913", "https://localhost"])
def test_this_mac_itself_needs_no_approval_and_gets_the_same_care(kind, home):
    site = Site(kind, home=home)                             # where preview.py listens, in plain http
    out = CHECKS[kind].verify(home + "/", SECRET, http=site)
    assert out["ok"] and out["url"] == home and site.reached == {home} and not CHECKS[kind].HOSTS.exists()
    assert all(kw.get("allow_redirects") is False for _, _, kw in site.calls)                       # the old GETs followed
    assert site.trust_env is False                           # this Mac itself: nothing from the environment, so no proxy


@pytest.mark.parametrize("kind,page,once_inside", [("app", "/api/state", False), ("app", "/", True), ("app", "/api/state", True)])
@pytest.mark.parametrize("to", [OTHER + "/collect", "//elsewhere.example/collect", "http://my-app.example/in-the-clear", "/another/page"])
def test_no_request_of_the_check_follows_a_redirect(kind, page, once_inside, to):
    approve(kind, "my-app.example")
    site = Site(kind, detours={page: to}, once_inside=once_inside)
    out = CHECKS[kind].verify(MINE, SECRET, http=site)
    assert site.reached == {MINE}                            # the old check went along, page token in hand
    assert [url for _, url, _ in site.calls if url.startswith(MINE + "/another")] == []             # not within the site either
    assert out["ok"] is False and "redirect" in out["error"] and "not follow" in out["error"]
    assert ("another page of the same site" if to.startswith("/a") else urlsplit(urljoin(MINE, to)).hostname) in out["error"]
    assert all(kw.get("allow_redirects") is False for _, _, kw in site.calls)
    if not once_inside:                                      # a door that sends a stranger elsewhere is not given the password
        assert site.told == [] and "the password was not sent" in out["error"] and len(site.calls) == 1
    assert SECRET not in json.dumps(out) and TOKEN not in json.dumps(out)


def test_the_commands_judge_the_address_before_the_password_is_read_or_asked(tmp_path, monkeypatch, capsys):
    import requests
    sites, saved = [], tmp_path / "saved-password.txt"
    saved.write_text(SECRET + "\n")
    monkeypatch.setattr(getpass, "getpass", lambda *a, **kw: pytest.fail("the password was asked for"))
    for kind, mod in CHECKS.items():
        sites.clear()
        monkeypatch.setattr(mod, "SAVED", saved)
        monkeypatch.setattr(requests, "Session", lambda kind=kind: sites.append(Site(kind)) or sites[-1])   # never the network
        command = ["verify"]
        for url, more in (("http://my-app.example", []), (MINE, []), (MINE, ["--trust-host", "elsewhere.example"])):
            assert mod.main([*command, url, *more]) == 1
            out = json.loads(capsys.readouterr().out)
            assert out["ok"] is False and out["error"].startswith("nothing was sent") and not any(s.calls for s in sites)
        assert mod.main([*command, MINE, "--trust-host", "my-app.example"]) == 0                    # the owner's yes, typed
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] and SECRET not in json.dumps(out) and sites[-1].reached == {MINE} and mode(mod.HOSTS) == 0o600
        assert mod.main([*command, MINE]) == 0 and json.loads(capsys.readouterr().out)["ok"]        # and remembered
        saved.unlink()                                       # no saved password: a refused address still asks for nothing
        assert mod.main([*command, "https://my-app.example@elsewhere.example"]) == 1
        assert json.loads(capsys.readouterr().out)["error"].startswith("nothing was sent")
        saved.write_text(SECRET + "\n")
    with pytest.raises(SystemExit):
        su.main(["password", "--trust-host", "my-app.example"])     # a yes for a host belongs to a check


@pytest.mark.parametrize("kind", ["app"])
def test_only_a_line_that_is_a_host_approves_a_host(kind, umask_022):
    check, hosts = CHECKS[kind].verify, approve(kind)
    hosts.write_text("# my hosted app, at vercel\n  my-app.example\r\n\nlocal host:8443\nother.example:8443\nhttps://typed.example\n"
                     "one.example\x0btwo.example\n")
    assert sp.approved(hosts) == ["my-app.example", "other.example:8443"]      # the old list was read word by word
    for word in ("#", "my", "hosted", "app", "at", "vercel", "local", "host:8443", "typed.example", "one.example", "two.example"):
        site = Site(kind, home=f"https://{word}")
        out = check(f"https://{word}", SECRET, http=site)                       # a comment or a stray word is no yes
        assert site.calls == [] and out["ok"] is False and out["error"].startswith("nothing was sent"), word
    assert check(MINE, SECRET, http=Site(kind))["ok"] and check("https://other.example:8443", SECRET, http=Site(kind, home="https://other.example:8443"))["ok"]
    assert check(OTHER, SECRET, http=Site(kind, home=OTHER), trust="elsewhere.example")["ok"]
    assert hosts.read_text() == "elsewhere.example\nmy-app.example\nother.example:8443\n"       # an approval keeps the hosts, not the words
    hosts.write_bytes("my-app.example\n".encode("utf-16") + b"\xff\xfe\xfa")    # not text this program wrote (old: a traceback)
    site = Site(kind)
    out = check(MINE, SECRET, http=site)
    assert sp.approved(hosts) == [] and site.calls == [] and out["error"].startswith("nothing was sent")


def test_the_saved_password_never_goes_to_this_mac_itself(tmp_path, monkeypatch, capsys):
    import requests
    sites, asked, saved, kept = [], [], tmp_path / "saved-password.txt", "the-saved-production-password-0001"
    saved.write_text(kept + "\n")
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": asked.append(prompt) or SECRET)      # the preview's own, typed
    for kind, command, home in (("app", ["verify"], "http://localhost:8913"), ("app", ["verify"], "http://127.0.0.1:8913"),
                                ("app", ["verify"], "http://[::1]:8913"), ("app", ["verify"], "https://localhost")):
        monkeypatch.setattr(CHECKS[kind], "SAVED", saved)
        monkeypatch.setattr(requests, "Session", lambda kind=kind, home=home: sites.append(Site(kind, home=home)) or sites[-1])
        assert CHECKS[kind].main([*command, home + "/"]) == 0 and json.loads(capsys.readouterr().out)["ok"]
        assert kept not in repr(sites[-1].calls)             # the old check posted the saved password to whatever held the port
        assert len(asked) == len(sites) and "this Mac" in asked[-1] and sites[-1].told and sites[-1].trust_env is False
    assert len(asked) == len(sites) == 4
    for url in ("http://localhost:8913", "https://localhost", "HTTP://LOCALHOST:1", "http://[::1]"):
        assert sp.this_mac(url) and sp.secret(url, saved, "Password: ")() == SECRET
    for url in (MINE, "https://localhost.elsewhere.example", "https://127.0.0.1.example"):      # a deployment: the saved one, unasked
        assert not sp.this_mac(url) and sp.secret(url, saved, "Password: ")() == kept
    assert len(asked) == 8 and not sp.this_mac("https://") and not sp.this_mac("ftp://localhost")


def test_a_check_of_this_mac_itself_takes_no_proxy_from_the_shell(monkeypatch):
    # with a proxy named in the shell, requests hands a plain-http request for 127.0.0.1 to that proxy, password and all.
    # A real session here, asked only which proxy it would take: nothing is sent
    import requests
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.elsewhere.example:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.elsewhere.example:3128")
    as_before = requests.Session().merge_environment_settings("http://127.0.0.1:8913/login", {}, None, None, None)
    assert as_before["proxies"].get("http") == "http://proxy.elsewhere.example:3128"            # where the old check's POST went
    for home in ("http://127.0.0.1:8913", "http://localhost:8913", "http://[::1]:8913", "https://localhost"):
        s = sp.session(home)
        assert s.trust_env is False and not s.merge_environment_settings(home + "/login", {}, None, None, None)["proxies"]
    assert sp.session(MINE).trust_env is True                # a deployment, over https: the environment counts as always


# ---------- the check is a counted sign-in try: a door that makes it wait says so, and not "wrong password" ----------

class Counting(Site):
    """A site whose door answers the sign-in try as the real door does when the answer is not about the password
    (app/hosted.py _sign_in): 429 with Retry-After, or 503. With `set_up` False
    it is a door without a password setting, which answers 503 to everything."""

    def __init__(self, kind: str, status: int, set_up: bool = True, **headers):
        super().__init__(kind)
        self.status, self.set_up, self.says = status, set_up, headers

    def request(self, method, url, **kw):
        if method == "POST" or not self.set_up:
            self.calls.append((method, url, kw))
            return Answer(self.status if method == "POST" else 503, text="Too many sign-in tries, or none can be counted.", **self.says)
        return super().request(method, url, **kw)


@pytest.mark.parametrize("kind", ["app"])
@pytest.mark.parametrize("status,headers,words", [
    (429, {"Retry-After": "30"}, ["this address has to wait 30 seconds", "HTTP 429", "not looked at", "Try again after that"]),
    (429, {"Retry-After": "1800"}, ["has to wait 30 minutes", "not looked at"]),
    (429, {}, ["has to wait a while", "not looked at"]),                           # no number came with it: none is made up
    (429, {"Retry-After": "soon; run this²"}, ["has to wait a while"]),            # and what is no number is not repeated
    (503, {}, ["could not keep its count of sign-in tries", "nobody is signed in", "HTTP 503", "function's log"]),
])
def test_a_door_that_makes_the_check_wait_or_cannot_count_says_so_and_not_wrong_password(kind, status, headers, words):
    approve(kind, "my-app.example")
    site = Counting(kind, status, **headers)
    out = CHECKS[kind].verify(MINE, SECRET, http=site)       # the right password: it is the door that says no, not the password
    assert out["ok"] is False and out["signed_in"] is False and out["closed_without_password"] is True
    for word in words:
        assert word in out["error"], (word, out["error"])
    assert "the sign-in was not accepted" not in out["error"]                      # old: the words for a wrong password, both times
    assert "soon" not in out["error"] and SECRET not in json.dumps(out) and len(site.calls) == 2    # asked once; no second try


@pytest.mark.parametrize("kind", ["app"])
def test_a_refusal_that_is_about_the_password_or_about_the_set_up_keeps_its_own_words(kind):
    approve(kind, "my-app.example")
    wrong = CHECKS[kind].verify(MINE, "not-the-password", http=Site(kind))
    assert wrong["error"] == "the sign-in was not accepted: HTTP 401"              # a wrong password is still a wrong password
    bare = CHECKS[kind].verify(MINE, SECRET, http=Counting(kind, 503, set_up=False))
    assert bare["closed_without_password"] is False and bare["ok"] is False        # a door with no password answers 503 to all:
    assert bare["error"] == "the sign-in was not accepted: HTTP 503"               # that is not the count, and is not called so
    other = CHECKS[kind].verify(MINE, SECRET, http=Counting(kind, 500))
    assert other["error"] == "the sign-in was not accepted: HTTP 500"


def test_removing_the_demo_takes_the_count_of_sign_in_tries_with_it_and_nothing_of_the_real_vault(tmp_path):
    from app import hosted
    folder, storage = linked(tmp_path), su.V.DirStorage(tmp_path / "bucket")
    demo_door, real_door = hosted.DoorStore(storage, su.DEMO), hosted.DoorStore(storage, su.NAME)   # where the hosted door writes
    count = {"v": 1, "clients": {"0123456789abcdef": {"n": 3, "at": 1_900_000_000}}}
    assert storage.put("ledger/v/00000001", b"the real one")
    assert real_door.write(count, 0) and all(demo_door.write(count, n) for n in range(3))
    assert storage.put("demo/door/left-by-hand", b"x")       # anything in the demo's door folder goes, not only what reads as a count
    assert storage.names("demo/door") == ["00000001", "00000002", "00000003", "left-by-hand"]
    out = su.demo(folder, HOSTED, remove=False, add=Project(), storage=storage)
    assert out["ok"] and "removed_sign_in_counts" not in out
    assert len(storage.names("demo/door")) == 4              # a demo put there anew keeps its door's count: waits stay waits
    out = su.demo(folder, HOSTED, remove=True, add=Project(), storage=storage)
    assert out["ok"] and out["removed_old_versions"] == 1 and out["removed_sign_in_counts"] == 4
    assert storage.names("demo/v") == [] and storage.names("demo/door") == []      # old: the counts stayed in the bucket for good
    assert storage.get("ledger/v/00000001") == b"the real one" and storage.names("ledger/door") == ["00000001"]
    assert real_door.read() == (count, 1)
    again = su.demo(folder, HOSTED, remove=True, add=Project(), storage=storage)   # nothing left to remove is no error
    assert again["ok"] and again["removed_sign_in_counts"] == 0
