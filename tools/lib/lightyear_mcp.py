"""Read-only client for Lightyear's MCP server (https://mcp.lightyear.com), used by tools/sync_lightyear.py.

Two locks keep it read-only, and both are in code, not in a setting:
  1. Sign-in asks Lightyear for the scope account:read and nothing else. A token that was granted any other
     scope, whatever it is called, is refused and not stored, at sign-in and at every refresh. A token file
     that records one, or that an earlier version of this program stored, is not used and not refreshed.
     With account:read Lightyear itself refuses orders, plans, price alerts and watchlist changes, whatever
     the server offers.
  2. Only the tools in READ_TOOLS can be called. Anything else is refused before a request is made.

Sign-in is OAuth 2.1 with PKCE in the browser. Lightyear has no client registration endpoint: a client is
known by the address of a small public JSON document (an OAuth "client ID metadata document"). That
address goes in .env as LIGHTYEAR_CLIENT_ID; `sync_lightyear.py client-metadata --url ADDRESS` prints the
document to publish there. The token is kept in lightyear_token.json in the project root (gitignored,
readable by this user only), like Google's token.json. It is never printed.
Endpoints were read from Lightyear's published metadata on 2026-12-07.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
import urllib.parse
from pathlib import Path

MCP_URL = "https://mcp.lightyear.com/"
ISSUER = "https://api.lightyear.com"
AUTHORIZE_URL = ISSUER + "/api/v1/public/oauth/authorize"
TOKEN_URL = ISSUER + "/api/v1/public/oauth/token"
SCOPE = "account:read"
ALLOWED_SCOPES = frozenset(SCOPE.split())    # all a token may hold is what sign-in asks for: one list, kept in SCOPE
REDIRECT_PORT = 8767
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
READ_TOOLS = frozenset({"listAccounts", "getBalances", "getBalanceHistory", "listActivity"})
PROTOCOL_VERSION = "2025-06-18"
USER_AGENT = "Plutus/1.0 (personal use)"
TIMEOUT = 30
# Written into every token file. A file without it comes from the first version of this program, which let a
# scope through unless it ended in ":write" and, at a refresh whose answer named no scope, wrote "account:read"
# over what the file recorded. What such a file says about its token proves nothing, so it is not used.
TOKEN_FILE_VERSION = 2
# The daily job keeps a failed step's message and drops the hint (tools/schedule.py), so a refusal says what to
# do, and with which command, in the message itself.
SIGN_IN_AGAIN = "Sign in again (tools/sync_lightyear.py login) and approve read access only."
SIGN_IN_AGAIN_HINT = ("sign in again: .venv/bin/python tools/sync_lightyear.py login (if more than read access was "
                      "approved before, first revoke this program under connected apps in the Lightyear app: it is listed under the "
                      "client_name of your client document)")


class LightyearError(Exception):
    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


def token_path() -> Path | None:
    """The token file, or None in test mode (PLUTUS_NO_ENV): no test can use the owner's sign-in."""
    from .db import ROOT
    return None if os.environ.get("PLUTUS_NO_ENV") else ROOT / "lightyear_token.json"


def client_metadata(url: str) -> dict:
    """The client ID metadata document to publish at `url` (which then is LIGHTYEAR_CLIENT_ID)."""
    if not url.startswith("https://") or urllib.parse.urlparse(url).path in ("", "/"):
        raise LightyearError("the address must start with https:// and have a path, e.g. "
                             "https://raw.githubusercontent.com/<you>/<repo>/main/lightyear-client.json")
    return {"client_id": url, "client_name": "Plutus (personal, read-only)",
            "redirect_uris": [REDIRECT_URI], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": SCOPE}


def _names(scopes: list[str]) -> str:
    """Scope names for a message. They come from outside this program: a few, cut short, plain characters only."""
    shown = ["".join(c if c.isascii() and c.isprintable() else "?" for c in s[:40]) + ("..." if len(s) > 40 else "")
             for s in scopes[:5]]
    return ", ".join(shown) + (f" and {len(scopes) - 5} more" if len(scopes) > 5 else "")


def _scopes(granted: str) -> list[str]:
    """The scopes a scope value lists. OAuth separates them with a space and with nothing else (RFC 6749 section
    3.3), so a tab, a newline, a comma or any other character stays part of a name, and that name is then not on
    the allow list. More spaces than one are no name."""
    return [s for s in granted.split(" ") if s]


def scope_problem(granted: object, stored: bool = False) -> str | None:
    """What a token's scope holds that it may not, in words; None when it is read access and nothing else.

    An allow list, not a deny list: every scope must be one this program asked for (SCOPE). "orders",
    "account:trade", a scope in another spelling or a list with another separator is not on it, so it is
    refused without this code having to know what it would permit. Three values are no list of scopes:
      None      the field is absent (or null). In a token answer that means "what was asked for" (OAuth 2,
                RFC 6749 section 5.1), which is fine. In our own token file (`stored`) it is not fine: _store
                always writes the scope, so a file without one was not written by this code.
      ""        a scope was named and it holds nothing (or blanks only). Not what a sign-in for account:read answers.
      not text  a list, a number, an object: not the form OAuth gives a scope.
    In those cases nothing says what the token may do, so it is refused as well."""
    unknown = ", which does not say what the token may do"
    if granted is None:
        return "no scope at all" + unknown if stored else None
    if not isinstance(granted, str):
        return f"a scope that is not text ({type(granted).__name__})" + unknown
    if not granted.strip():
        return "an empty scope" + unknown
    extra = sorted({s for s in _scopes(granted) if s not in ALLOWED_SCOPES})
    return f"more than read access ({_names(extra)})" if extra else None


def check_scope(granted: object) -> None:
    """Refuse a token answer that was granted anything but read access (scope_problem says what counts).

    The message names the scopes that are not allowed and nothing else from the answer."""
    problem = scope_problem(granted)
    if problem:
        raise LightyearError(f"Lightyear granted {problem}; the token was not stored. {SIGN_IN_AGAIN}", SIGN_IN_AGAIN_HINT)


def stored_problem(token: dict) -> str | None:
    """Why a token file may not be used, as one clause; None when it may.

    The scope the file records goes through the same allow list as a fresh answer. A file that this version
    did not write is refused whatever it records (see TOKEN_FILE_VERSION): signing in once more replaces it.
    So is a file without the time at which its token runs out. _store always writes that as a whole number and
    the client compares it with the clock before every request, so without it the file is damaged or was
    changed by hand, and using it would end in a Python error instead of this refusal."""
    problem = scope_problem(token.get("scope"), stored=True)
    if problem:
        return f"the stored Lightyear sign-in holds {problem}"
    if token.get("version") != TOKEN_FILE_VERSION:
        return ("the stored Lightyear sign-in was not written by this version of the program (the earlier one did "
                "not check every scope), so what its token may do is not known")
    expires = token.get("expires_at")
    if not isinstance(expires, int) or isinstance(expires, bool):
        return ("the stored Lightyear sign-in does not say when its token runs out (its file is damaged or was "
                "changed by hand)")
    return None


def check_stored(token: dict) -> None:
    """Refuse a token file that may not be used, before its token is sent anywhere or refreshed."""
    problem = stored_problem(token)
    if problem:
        raise LightyearError(f"{problem}; it is not used and not refreshed. {SIGN_IN_AGAIN}", SIGN_IN_AGAIN_HINT)


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def authorize_url(client_id: str, state: str, challenge: str) -> str:
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT_URI, "scope": SCOPE,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "resource": MCP_URL})


def _session():
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def _post_form(session, url: str, data: dict) -> dict:
    import requests
    try:
        r = session.post(url, data=data, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise LightyearError(f"could not reach Lightyear: {type(e).__name__}")
    try:
        body = r.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}                                   # not the JSON object OAuth answers with: nothing to read from it
    if r.status_code != 200:
        # Only the error code, a short fixed word such as invalid_grant. What Lightyear writes about the error
        # (error_description) is free text from outside that may quote what was sent, a token included, and the
        # daily job keeps this message.
        code = body.get("error")
        reason = _names([code]) if isinstance(code, str) else ""
        hint = ("sign in again: .venv/bin/python tools/sync_lightyear.py login"
                if code in ("invalid_grant", "invalid_token") else None)
        raise LightyearError(f"Lightyear's sign-in answered HTTP {r.status_code} {reason}".strip(), hint)
    if not body.get("access_token"):
        raise LightyearError("Lightyear's sign-in gave no access token")
    return body


def _store(path: Path, client_id: str, answer: dict, old: dict | None = None) -> dict:
    """Write a token answer to the token file, unless it was granted anything but read access.

    `old` is the stored token this answer refreshes (None at sign-in). It gives the refresh token when
    Lightyear sends no new one, and the scope when the answer names none: a refresh that names no scope
    keeps the scope first granted (RFC 6749 section 6), which is not always the scope that was asked for.
    The file records the scope the token holds, because that record is what is checked when the file is
    loaded again."""
    granted = answer.get("scope")
    check_scope(granted)
    if old is not None:
        check_stored(old)    # Client did this when it loaded the file; here it guards what gets written
    if granted is None:
        granted = SCOPE if old is None else old["scope"]
    token = {"version": TOKEN_FILE_VERSION, "client_id": client_id, "access_token": answer["access_token"],
             "refresh_token": answer.get("refresh_token") or (old or {}).get("refresh_token"),
             "expires_at": int(time.time()) + int(answer.get("expires_in") or 3600),
             "scope": " ".join(_scopes(granted)), "obtained_at": int(time.time())}
    # Into a new file beside the token file, then one rename: a write that fails or is cut off leaves the stored
    # sign-in as it was, and two refreshes at once (the daily job and a sync by hand) leave one whole file, not a
    # mix of two. mkstemp makes the file for this user only. Its name ends in .key, which .gitignore covers like
    # the token file itself, should a kill ever leave one behind.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-lightyear-", suffix=".key")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(token, f)
            f.flush()
            os.fsync(f.fileno())                    # on disk before the rename: a power cut must not leave it empty
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return token


def load_token(path: Path | None) -> dict | None:
    if path is None or not path.exists():
        return None
    try:
        token = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return token if isinstance(token, dict) else None


def login(client_id: str, path: Path, open_browser=None, timeout: int = 300, session=None) -> dict:
    """Sign in through the browser and store the token. Returns the stored token's public facts."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    if open_browser is None:
        import webbrowser
        open_browser = webbrowser.open
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    got: dict = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            if u.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            got.update({k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<p>Plutus: Lightyear sign-in received. You can close this tab.</p>")

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", REDIRECT_PORT), Callback)
    except OSError:
        raise LightyearError(f"port {REDIRECT_PORT} on this Mac is in use; close what uses it and try again")
    server.timeout = 5
    url = authorize_url(client_id, state, challenge)
    open_browser(url)
    deadline = time.time() + timeout
    try:
        while not got and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if not got:
        raise LightyearError(f"no answer from the browser within {timeout} seconds", "run login again")
    if got.get("error"):
        raise LightyearError(f"Lightyear refused the sign-in: {got.get('error')} {got.get('error_description', '')}"
                             .strip()[:200])
    if got.get("state") != state:
        raise LightyearError("the answer from the browser does not belong to this sign-in (state differs)")
    if got.get("iss") and got["iss"].rstrip("/") != ISSUER:
        raise LightyearError("the answer came from another issuer than Lightyear")
    if not got.get("code"):
        raise LightyearError("the answer from the browser holds no code")
    answer = _post_form(session or _session(), TOKEN_URL, {
        "grant_type": "authorization_code", "code": got["code"], "redirect_uri": REDIRECT_URI,
        "client_id": client_id, "code_verifier": verifier, "resource": MCP_URL})
    token = _store(path, client_id, answer)
    return {"scope": token["scope"], "expires_at": token["expires_at"], "refresh": bool(token["refresh_token"])}


def _rpc_answer(r, want_id: int) -> dict:
    """The JSON-RPC answer with id want_id, from a JSON body or an event stream."""
    kind = r.headers.get("Content-Type", "")
    messages = []
    if kind.startswith("text/event-stream"):
        for line in r.text.splitlines():
            if line.startswith("data:"):
                try:
                    messages.append(json.loads(line[5:].strip()))
                except ValueError:
                    continue
    else:
        try:
            body = r.json()
        except ValueError:
            raise LightyearError("Lightyear's MCP server gave an answer that is not JSON")
        messages = body if isinstance(body, list) else [body]
    for m in messages:
        if isinstance(m, dict) and m.get("id") == want_id:
            if m.get("error"):
                raise LightyearError(f"Lightyear's MCP server refused: {str(m['error'].get('message', ''))[:200]}")
            return m.get("result") or {}
    raise LightyearError("Lightyear's MCP server gave no answer to the request")


class Client:
    """A signed-in, read-only MCP session. `session` may be a stand-in with .post (tests)."""

    def __init__(self, path: Path | None, client_id: str, session=None):
        self.path, self.client_id = path, client_id
        self.session = session or _session()
        self.token = load_token(path)
        if not self.token or not self.token.get("access_token"):
            raise LightyearError("not signed in to Lightyear",
                                 "sign in once: .venv/bin/python tools/sync_lightyear.py login")
        check_stored(self.token)    # before any request: a token that may hold more than read access is never sent
        if self.token.get("client_id") != client_id:
            raise LightyearError("the stored sign-in belongs to another LIGHTYEAR_CLIENT_ID",
                                 "sign in again: .venv/bin/python tools/sync_lightyear.py login")
        self.mcp_session: str | None = None
        self.next_id = 1

    def _refresh(self) -> None:
        if not self.token.get("refresh_token"):
            raise LightyearError("the Lightyear sign-in has expired",
                                 "sign in again: .venv/bin/python tools/sync_lightyear.py login")
        answer = _post_form(self.session, TOKEN_URL, {"grant_type": "refresh_token", "client_id": self.client_id,
                                                      "refresh_token": self.token["refresh_token"],
                                                      "resource": MCP_URL})
        self.token = _store(self.path, self.client_id, answer, self.token)

    def _post(self, message: dict, retry: bool = True):
        import requests
        if self.token["expires_at"] - 60 < time.time():
            self._refresh()
        headers = {"Authorization": f"Bearer {self.token['access_token']}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL_VERSION}
        if self.mcp_session:
            headers["Mcp-Session-Id"] = self.mcp_session
        try:
            r = self.session.post(MCP_URL, json=message, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise LightyearError(f"could not reach Lightyear's MCP server: {type(e).__name__}")
        if r.status_code == 401 and retry:
            self._refresh()
            return self._post(message, retry=False)
        if r.status_code == 401:
            raise LightyearError("Lightyear did not accept the sign-in",
                                 "sign in again: .venv/bin/python tools/sync_lightyear.py login")
        if r.status_code == 403:
            raise LightyearError("Lightyear refused: the sign-in does not allow this (it is read-only)")
        if r.status_code >= 400:
            raise LightyearError(f"Lightyear's MCP server answered HTTP {r.status_code}")
        return r

    def _request(self, method: str, params: dict) -> dict:
        rid, self.next_id = self.next_id, self.next_id + 1
        r = self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if method == "initialize":
            self.mcp_session = r.headers.get("Mcp-Session-Id") or self.mcp_session
        return _rpc_answer(r, rid)

    def _start(self) -> None:
        if self.mcp_session is not None:
            return
        self._request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                     "clientInfo": {"name": "Plutus", "version": "1.0"}})
        self.mcp_session = self.mcp_session or ""
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, name: str, arguments: dict | None = None):
        """Call one read tool and return its result as parsed JSON."""
        if name not in READ_TOOLS:
            raise LightyearError(f"{name} is not one of the read-only Lightyear tools this project may call")
        self._start()
        result = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            text = " ".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))
            raise LightyearError(f"Lightyear's {name} failed: {text[:200]}")
        if isinstance(result.get("structuredContent"), (dict, list)):
            return result["structuredContent"]
        for c in result.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text":
                try:
                    return json.loads(c["text"])
                except ValueError:
                    raise LightyearError(f"Lightyear's {name} gave text that is not JSON")
        raise LightyearError(f"Lightyear's {name} gave no content")
