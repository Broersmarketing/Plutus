"""The Lightyear token may hold read access and nothing else (CLAUDE.md rule 13), at every point of its life:
the sign-in, every refresh, and a token file read back from disk, also one an earlier version stored.

No network, no browser, no socket and never the owner's token file: Lightyear is a stand-in object and every
token file lives in tmp_path (ly.token_path() is None in test mode)."""
import argparse
import fnmatch
import http.server
import io
import json
import sys
import time
import types
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import sync_lightyear as sl  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib import lightyear_mcp as ly  # noqa: E402

CLIENT_ID = "https://example.invalid/c.json"
OLD_ACCESS, OLD_REFRESH = "old-access-0123456789", "old-refresh-0123456789"      # what a token file holds
NEW_ACCESS, NEW_REFRESH = "new-access-9876543210", "new-refresh-9876543210"      # what Lightyear answers with
SECRETS = (OLD_ACCESS, OLD_REFRESH, NEW_ACCESS, NEW_REFRESH)
# Each of these the earlier check let through, because none ends in ":write".
MORE_THAN_READ = ["account:read orders:create", "orders", "account:trade", "trading", "account:read account:read:all",
                  "account:read,orders:create", "account:read+orders", "account:read\torders:create",
                  "account:read\u00a0orders", "Account:Read", "ACCOUNT:READ", "account:read.", "account", "read", "*",
                  # OAuth separates scopes with a space and nothing else: any other separator makes one unknown name
                  "account:read\taccount:read", "account:read\naccount:read", "account:read\u2003account:read",
                  "account:read\n", "\ufeffaccount:read", "account:read\x00"]
NOT_A_LIST_OF_SCOPES = ["", "   ", "\n", ["account:read"], ["account:read", "orders"], {"account:read": True}, 7, True]


class Answer:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body = status, body
        self.headers = headers or {"Content-Type": "application/json"}
        self.text = "" if body is None else json.dumps(body)

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class Lightyear:
    """Stands in for Lightyear's token endpoint and its MCP server, and records every request."""

    def __init__(self, reject_first=False, token_status=200, **token_answer):
        self.calls, self.reject_first, self.token_status = [], reject_first, token_status
        self.token_answer = {"access_token": NEW_ACCESS, "refresh_token": NEW_REFRESH, "expires_in": 3600, **token_answer}

    def post(self, url, json=None, data=None, headers=None, timeout=None):
        self.calls.append((url, json or data, headers or {}))
        if url == ly.TOKEN_URL:
            return Answer(self.token_status, self.token_answer)
        if self.reject_first:
            self.reject_first = False
            return Answer(401, {})
        if json.get("method") == "notifications/initialized":
            return Answer(202)
        result = ({"protocolVersion": ly.PROTOCOL_VERSION} if json["method"] == "initialize"
                  else {"structuredContent": {"items": [{"id": "acc-1"}]}})
        return Answer(body={"jsonrpc": "2.0", "id": json["id"], "result": result})

    def token_requests(self):
        return [body for url, body, _ in self.calls if url == ly.TOKEN_URL]

    def bearers(self):
        return {h.get("Authorization") for url, _, h in self.calls if url == ly.MCP_URL}


def token_file(tmp_path, expires_in=3600, without=(), **change):
    """A token file as this version stores it, with fields changed or left out."""
    token = {"version": ly.TOKEN_FILE_VERSION, "client_id": CLIENT_ID, "access_token": OLD_ACCESS,
             "refresh_token": OLD_REFRESH, "expires_at": int(time.time()) + expires_in, "scope": ly.SCOPE,
             "obtained_at": int(time.time()) - 60, **change}
    f = tmp_path / "lightyear_token.json"
    f.write_text(json.dumps({k: v for k, v in token.items() if k not in without}))
    return f


def refusal(call) -> str:
    """Run `call`, which must be refused, and return the message. No message may show a token."""
    with pytest.raises(ly.LightyearError) as e:
        call()
    said = f"{e.value} {e.value.hint or ''}"
    assert not any(secret in said for secret in SECRETS)
    return said


@pytest.fixture
def sign_in(monkeypatch):
    """ly.login without a browser or a socket: the stand-in server hands the callback straight to login's handler."""
    asked = {}

    class Server:
        def __init__(self, address, handler):
            self.handler = handler

        def handle_request(self):
            h = self.handler.__new__(self.handler)                      # no connection: only do_GET runs
            h.path = "/callback?" + urllib.parse.urlencode({"code": "code-1", "state": asked["state"]})
            h.wfile = io.BytesIO()
            h.send_response = h.send_header = h.end_headers = lambda *a: None
            h.do_GET()

        def server_close(self):
            pass

    monkeypatch.setattr(http.server, "HTTPServer", Server)

    def browser(url):
        asked.update({k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()})

    def login(path, **token_answer):
        fake = Lightyear(**token_answer)
        return ly.login(CLIENT_ID, path, open_browser=browser, timeout=5, session=fake), fake, asked
    return login


# ---------- the check itself ----------

def test_the_allow_list_is_what_sign_in_asks_for_and_nothing_else_passes():
    assert ly.ALLOWED_SCOPES == frozenset(ly.SCOPE.split()) == {"account:read"}
    for granted in MORE_THAN_READ:
        said = refusal(lambda: ly.check_scope(granted))
        assert "more than read access" in said and "Sign in again" in said, granted
    assert "orders:create" in refusal(lambda: ly.check_scope("account:read orders:create"))      # names what is not allowed
    assert "(account:trade, trading)" in refusal(lambda: ly.check_scope("trading account:read account:trade trading"))
    assert "(account:read?orders:create)" in refusal(lambda: ly.check_scope("account:read\torders:create"))
    for fine in ("account:read", " account:read ", "account:read  account:read"):
        ly.check_scope(fine)
    ly.check_scope(None)                                # no scope field in a token answer: what was asked for (OAuth)


def test_an_empty_scope_or_one_that_is_not_text_is_refused():
    for granted in NOT_A_LIST_OF_SCOPES:
        assert "does not say what the token may do" in refusal(lambda: ly.check_scope(granted)), repr(granted)


def test_a_refusal_names_scopes_briefly_and_in_plain_characters():
    odd = ["x" * 500, "esc\x1b[31m", "café:all"] + [f"scope{i}" for i in range(30)]
    said = refusal(lambda: ly.check_scope(" ".join(odd)))
    assert len(said) < 700 and "x" * 41 not in said and "\x1b" not in said and "é" not in said
    assert "esc?[31m" in said and "caf?:all" in said and "more" in said


# ---------- sign-in: the first exchange ----------

def test_sign_in_stores_nothing_when_more_than_read_access_was_granted(tmp_path, sign_in):
    path = tmp_path / "lightyear_token.json"
    for granted in MORE_THAN_READ + NOT_A_LIST_OF_SCOPES:
        said = refusal(lambda: sign_in(path, scope=granted))
        assert "the token was not stored" in said and "Sign in again" in said, repr(granted)
        assert not path.exists(), repr(granted)
    assert "orders:create" in refusal(lambda: sign_in(path, scope="account:read orders:create"))


def test_a_refused_sign_in_leaves_the_stored_token_as_it_was(tmp_path, sign_in):
    path = token_file(tmp_path)
    before = path.read_bytes()
    refusal(lambda: sign_in(path, scope="account:read trading"))
    assert path.read_bytes() == before


def test_sign_in_with_read_access_stores_the_scope_and_the_token_is_used(tmp_path, sign_in):
    path = tmp_path / "lightyear_token.json"
    facts, fake, asked = sign_in(path, scope="account:read")
    assert asked["scope"] == ly.SCOPE and fake.token_requests()[0]["grant_type"] == "authorization_code"
    stored = json.loads(path.read_text())
    assert (stored["scope"], stored["version"], stored["access_token"]) == ("account:read", ly.TOKEN_FILE_VERSION, NEW_ACCESS)
    assert facts["scope"] == "account:read" and path.stat().st_mode & 0o777 == 0o600
    mcp = Lightyear()
    assert ly.Client(path, CLIENT_ID, session=mcp).call("listAccounts") == {"items": [{"id": "acc-1"}]}
    assert mcp.bearers() == {f"Bearer {NEW_ACCESS}"}
    path.unlink()
    sign_in(path)                                       # an answer without a scope field: what was asked for
    assert json.loads(path.read_text())["scope"] == ly.SCOPE


# ---------- refresh ----------

@pytest.mark.parametrize("expires_in, reject_first", [(-10, False), (3600, True)])   # expired; or Lightyear answers 401
def test_a_refresh_that_comes_back_with_more_is_not_stored_and_its_token_is_never_sent(tmp_path, expires_in, reject_first):
    for granted in MORE_THAN_READ + NOT_A_LIST_OF_SCOPES:
        path = token_file(tmp_path, expires_in=expires_in)
        before = path.read_bytes()
        fake = Lightyear(reject_first=reject_first, scope=granted)
        c = ly.Client(path, CLIENT_ID, session=fake)
        said = refusal(lambda: c.call("listAccounts"))
        assert "the token was not stored" in said and "Sign in again" in said, repr(granted)
        assert path.read_bytes() == before and c.token["access_token"] == OLD_ACCESS, repr(granted)
        assert len(fake.token_requests()) == 1 and f"Bearer {NEW_ACCESS}" not in fake.bearers(), repr(granted)


def test_a_refresh_with_read_access_is_stored_and_used(tmp_path):
    path = token_file(tmp_path, expires_in=-10)
    fake = Lightyear(scope="account:read")
    assert ly.Client(path, CLIENT_ID, session=fake).call("listAccounts") == {"items": [{"id": "acc-1"}]}
    stored = json.loads(path.read_text())
    assert (stored["access_token"], stored["scope"], stored["version"]) == (NEW_ACCESS, "account:read", ly.TOKEN_FILE_VERSION)
    assert fake.bearers() == {f"Bearer {NEW_ACCESS}"} and path.stat().st_mode & 0o777 == 0o600


def test_a_refresh_that_names_no_scope_keeps_the_scope_on_record(tmp_path, monkeypatch):
    """OAuth: a refresh answer without a scope field means the scope first granted, not the scope asked for.
    Two scopes are allowed here only to tell those apart; the earlier version wrote "account:read" over the record."""
    monkeypatch.setattr(ly, "ALLOWED_SCOPES", frozenset({"account:read", "history:read"}), raising=False)
    path = token_file(tmp_path, expires_in=-10, scope="account:read history:read")
    ly.Client(path, CLIENT_ID, session=Lightyear()).call("listAccounts")
    stored = json.loads(path.read_text())
    assert stored["access_token"] == NEW_ACCESS and stored["scope"] == "account:read history:read"


# ---------- a token file read back from disk ----------

@pytest.mark.parametrize("expires_in", [3600, -10])                       # still valid; or due for a refresh
def test_a_stored_token_with_more_than_read_access_is_not_used_and_not_refreshed(tmp_path, expires_in):
    for recorded in MORE_THAN_READ + NOT_A_LIST_OF_SCOPES + [None]:
        path = token_file(tmp_path, expires_in=expires_in, scope=recorded)
        before = path.read_bytes()
        fake = Lightyear()
        said = refusal(lambda: ly.Client(path, CLIENT_ID, session=fake))
        assert "not used and not refreshed" in said and "Sign in again" in said, repr(recorded)
        assert "tools/sync_lightyear.py login" in said, repr(recorded)
        assert fake.calls == [] and path.read_bytes() == before, repr(recorded)
    path = token_file(tmp_path, scope="account:read orders:create")
    assert "orders:create" in refusal(lambda: ly.Client(path, CLIENT_ID, session=Lightyear()))


def test_a_token_file_without_a_scope_is_not_used(tmp_path):
    fake = Lightyear()
    said = refusal(lambda: ly.Client(token_file(tmp_path, without=("scope",)), CLIENT_ID, session=fake))
    assert "no scope at all" in said and "Sign in again" in said and fake.calls == []


@pytest.mark.parametrize("expires_in", [3600, -10])
def test_a_token_file_of_the_earlier_version_is_not_used_whatever_scope_it_records(tmp_path, expires_in):
    """The earlier version let a scope through unless it ended in ":write", and at a refresh that named no scope
    it wrote "account:read" over the record. So "account:read" in such a file proves nothing."""
    for change in ({"without": ("version",)}, {"version": 1}, {"version": None}, {"version": "2"}, {"version": 3}):
        path = token_file(tmp_path, expires_in=expires_in, **change)
        before = path.read_bytes()
        fake = Lightyear()
        said = refusal(lambda: ly.Client(path, CLIENT_ID, session=fake))
        assert "not written by this version" in said and "not used and not refreshed" in said, change
        assert "Sign in again (tools/sync_lightyear.py login)" in said, change
        assert fake.calls == [] and path.read_bytes() == before, change


def test_a_token_file_that_is_not_a_json_object_counts_as_not_signed_in(tmp_path):
    f = tmp_path / "lightyear_token.json"
    f.write_text(json.dumps([{"access_token": OLD_ACCESS, "scope": "account:read"}]))
    assert ly.load_token(f) is None
    assert "not signed in" in refusal(lambda: ly.Client(f, CLIENT_ID, session=Lightyear()))


def test_signing_in_again_replaces_a_refused_token_file(tmp_path, sign_in):
    """What every refusal tells the owner to do, done: the new sign-in takes the place of the refused file and
    inherits nothing from it, also not its refresh token when Lightyear sends none."""
    for change in ({"scope": "account:read orders:create"}, {"without": ("version",)}):
        path = token_file(tmp_path, **change)
        refusal(lambda: ly.Client(path, CLIENT_ID, session=Lightyear()))
        sign_in(path, scope="account:read", refresh_token=None)
        stored = json.loads(path.read_text())
        assert (stored["scope"], stored["version"], stored["refresh_token"]) == ("account:read", ly.TOKEN_FILE_VERSION, None)
        assert OLD_ACCESS not in path.read_text() and OLD_REFRESH not in path.read_text(), change
        mcp = Lightyear()
        assert ly.Client(path, CLIENT_ID, session=mcp).call("listAccounts") == {"items": [{"id": "acc-1"}]}
        assert mcp.bearers() == {f"Bearer {NEW_ACCESS}"}, change


def test_a_token_file_that_does_not_say_when_its_token_runs_out_is_not_used(tmp_path):
    """The client compares that time with the clock before every request. A file without one (damaged, or changed
    by hand: this program always writes it) ended in a Python traceback, or was used as if it said something."""
    for change in ({"without": ("expires_at",)}, {"expires_at": None}, {"expires_at": "soon"}, {"expires_at": 1e30},
                   {"expires_at": True}, {"expires_at": [1]}):
        path = token_file(tmp_path, **change)
        before = path.read_bytes()
        fake = Lightyear()
        said = refusal(lambda: ly.Client(path, CLIENT_ID, session=fake).call("listAccounts"))
        assert "does not say when its token runs out" in said and "not used and not refreshed" in said, change
        assert "Sign in again (tools/sync_lightyear.py login)" in said, change
        assert fake.calls == [] and path.read_bytes() == before, change


# ---------- the token file is written whole, or not at all ----------

def while_writing(monkeypatch, dump):
    """Put `dump` in the place of json.dump in the client: it runs at the moment the token is written to disk."""
    monkeypatch.setattr(ly, "json", types.SimpleNamespace(dump=dump, loads=json.loads, dumps=json.dumps))


def test_a_write_that_is_cut_off_leaves_the_stored_sign_in_as_it_was(tmp_path, monkeypatch):
    path = token_file(tmp_path, expires_in=-10)
    before, beside = path.read_bytes(), {}

    def cut_off(token, f):
        f.write('{"access_token": "')
        f.flush()
        beside.update({p.name: p.stat().st_mode & 0o777 for p in tmp_path.iterdir() if p != path})
        raise OSError(28, "No space left on device")

    while_writing(monkeypatch, cut_off)
    with pytest.raises(OSError):
        ly.Client(path, CLIENT_ID, session=Lightyear(scope="account:read")).call("listAccounts")
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]      # nothing lost, nothing left behind
    # Until it is whole the new token sits in a file of its own: for this user only, and under a name that git
    # ignores like the token file itself, should a kill ever leave one behind.
    (name, mode), = beside.items()
    ignored = [line.strip() for line in (ROOT / ".gitignore").read_text().splitlines() if line.strip()[:1] not in ("", "#")]
    assert mode == 0o600 and any(fnmatch.fnmatch(name, pattern) for pattern in ignored if "/" not in pattern), name


def test_two_refreshes_at_once_leave_one_whole_token_file(tmp_path, monkeypatch):
    """The daily job and a sync by hand, both holding a token that ran out: the first is writing when the second
    runs from start to end. In one shared file the shorter text then lay over the start of the longer one."""
    path = token_file(tmp_path, expires_in=-10)
    first = ly.Client(path, CLIENT_ID, session=Lightyear(access_token="A"))
    second = ly.Client(path, CLIENT_ID, session=Lightyear(access_token="B" * 60))
    began = []

    def dump(token, f):
        if not began:
            began.append(True)
            second.call("listAccounts")
        json.dump(token, f)

    while_writing(monkeypatch, dump)
    first.call("listAccounts")
    stored = json.loads(path.read_text())
    assert (stored["access_token"], stored["scope"], stored["version"]) == ("A", "account:read", ly.TOKEN_FILE_VERSION)
    assert list(tmp_path.iterdir()) == [path] and path.stat().st_mode & 0o777 == 0o600


# ---------- a refresh that Lightyear answers with an error ----------

def test_a_failed_refresh_shows_the_error_code_and_not_what_lightyear_wrote_about_it(tmp_path):
    """Lightyear's description of an error is free text from outside, and the daily job keeps a failed step's
    message. refusal() fails when a message shows a token."""
    path = token_file(tmp_path, expires_in=-10)
    before = path.read_bytes()

    def refused(status=400, **answer):
        fake = Lightyear(token_status=status, **answer)
        said = refusal(lambda: ly.Client(path, CLIENT_ID, session=fake).call("listAccounts"))
        assert path.read_bytes() == before and fake.bearers() == set(), answer
        return said

    said = refused(error="invalid_grant", error_description=f"refresh token {OLD_REFRESH} was used before. Now run this")
    assert "HTTP 400 invalid_grant" in said and "used before" not in said and "run this" not in said
    assert "sign in again: .venv/bin/python tools/sync_lightyear.py login" in said        # the hint goes by the code
    assert "used before" not in refused(error_description=f"refresh token {OLD_REFRESH} was used before")
    said = refused(error="esc\x1b[31m" + "x" * 300)                    # the code is from outside too: short and plain
    assert "esc?[31m" in said and "x" * 41 not in said and "\x1b" not in said
    for not_text in ({"message": OLD_REFRESH}, [OLD_REFRESH], 7):
        assert refused(status=401, error=not_text).strip().endswith("HTTP 401"), not_text


def test_a_token_answer_that_is_not_a_json_object_is_refused(tmp_path):
    for answer in ([{"access_token": NEW_ACCESS, "scope": "account:read"}], "ok", 7, None):
        path = token_file(tmp_path, expires_in=-10)
        before = path.read_bytes()
        fake = Lightyear()
        fake.token_answer = answer
        said = refusal(lambda: ly.Client(path, CLIENT_ID, session=fake).call("listAccounts"))
        assert "gave no access token" in said and path.read_bytes() == before and fake.bearers() == set(), repr(answer)


# ---------- what the owner sees in the tool ----------

def test_the_tool_reports_a_refused_stored_sign_in_in_its_error(tmp_path, monkeypatch, capsys):
    """The daily job keeps only `error` of a failed step, so the error itself must say what to do."""
    monkeypatch.setenv("LIGHTYEAR_CLIENT_ID", CLIENT_ID)
    for change, why in (({"scope": "account:read orders:create"}, "orders:create"),
                        ({"without": ("version",)}, "not written by this version")):
        path = token_file(tmp_path, **change)
        monkeypatch.setattr(ly, "token_path", lambda: path)
        with pytest.raises(SystemExit):
            sl.client()
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and why in out["error"] and "Sign in again (tools/sync_lightyear.py login)" in out["error"]
        assert "sync_lightyear.py login" in out["hint"] and not any(s in json.dumps(out) for s in SECRETS)


@pytest.fixture
def status(tmp_path, monkeypatch, capsys):
    """What `sync_lightyear.py status` prints for a token file with these changes. It may never show a token."""
    monkeypatch.setenv("LIGHTYEAR_CLIENT_ID", CLIENT_ID)
    ledger = str(tmp_path / "ledger.db")
    db.init_schema(db.connect(ledger, must_exist=False))

    def run(**change):
        path = token_file(tmp_path, **change)
        monkeypatch.setattr(ly, "token_path", lambda: path)
        sl.cmd_status(argparse.Namespace(db=ledger, live=False))
        text = capsys.readouterr().out
        assert not any(secret in text for secret in SECRETS)
        return json.loads(text)
    return run


def test_status_does_not_call_a_refused_sign_in_signed_in(status):
    wide = status(scope="account:read orders:create")
    assert (wide["signed_in"], wide["can_refresh"]) == (False, False)
    assert "orders:create" in wide["sign_in_refused"] and "Sign in again" in wide["sign_in_refused"]
    old = status(without=("version",))
    assert old["signed_in"] is False and "not written by this version" in old["sign_in_refused"]
    fine = status()
    assert (fine["signed_in"], fine["can_refresh"], fine["sign_in_refused"], fine["scope"]) == (True, True, None, "account:read")
    assert fine["access_expires_at"].startswith("20") and fine["access_expires_at"].endswith("+00:00")
    # `scope` is the scope of a sign-in in use. What a refused file records is shown in the refusal only, where
    # the names are cut short and in plain characters.
    assert wide["scope"] is None and old["scope"] is None
    odd = status(scope="account:read \x1b[31mred <script>")
    assert odd["scope"] is None and "?[31mred" in odd["sign_in_refused"]


def test_status_answers_for_a_token_file_with_no_time_in_it(status):
    """This was a Python traceback: status turned whatever the file held as expires_at into a date."""
    for change in ({"without": ("expires_at",)}, {"expires_at": None}, {"expires_at": "soon"}, {"expires_at": 1e30},
                   {"expires_at": True}):
        out = status(**change)
        assert (out["signed_in"], out["can_refresh"], out["access_expires_at"]) == (False, False, None), change
        assert "does not say when its token runs out" in out["sign_in_refused"], change
        assert "Sign in again (tools/sync_lightyear.py login)" in out["sign_in_refused"], change
    far = status(expires_at=10 ** 30)           # a whole number no calendar has: sync uses the token, status shows no date
    assert (far["signed_in"], far["sign_in_refused"], far["access_expires_at"]) == (True, None, None)
