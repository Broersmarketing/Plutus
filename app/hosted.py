"""The app on a server instead of on this Mac: a password door in front, the ledger from the vault behind.

The screens, the checks on what the page sends and the tools are the ones of app/server.py; this module adds the
three things a server needs that a Mac does not:

  1. A door. One password (only its salted scrypt hash is on the server) and a signed session cookie. Without a
     session nothing but the sign-in page is answered. Each session gets its own page token, so a request that
     changes something must come from the page itself, on this site. Sign-in tries are counted before a password
     is looked at (door.Throttle; the count is kept beside the vault's versions, see DoorStore), so the password
     cannot be guessed at speed: after a few wrong tries a client waits, longer each time.
  2. The ledger. A server keeps no files, so each request works on a copy of the newest version in the vault
     (tools/lib/vault.py: encrypted before it is stored). Looking uses a shared read copy, which is kept for as
     long as a request reads it (Working.reading). A request that can change something works on a copy of its
     own; when it did change something, that copy becomes the next version, and the answer is only sent once
     that is stored. If someone else stored a version in between, the request is done again on the newer one.
     While the Mac's daily job holds the vault's lock no change is let in, and one that was let in just before
     is refused at the moment it would be stored. One thing is still stored then: what a question that was
     already being answered added to the conversation files, and only that, because the job puts it together
     with its own without anyone choosing (Hosted._streamed).
  3. Honest limits. What cannot work on a server (a research run, making a Radar file) is refused with the
     reason, not half done.

Nothing here computes a figure, and no request gets a tool the Mac's app does not have.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import secrets
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import server                              # noqa: E402
from tools.lib import vault as vaultlib             # noqa: E402
from app import door                               # noqa: E402  (password hashing and the count of tries; it knows no ledger)

COOKIE = "ia_door"
SESSION_SECONDS = 7 * 86400
RECHECK_SECONDS = 2.0            # several requests of one page load ask the vault for its newest version once
MAX_BODY = 4_400_000             # what the host lets through in one request
TRIES = 3
BUFFERED = ("/api/action", "/api/import", "/api/conversation/delete", "/api/understand")
STREAMED = ("/api/ask",)
NOT_HERE = {"/api/research": "A research run takes longer than this server allows. Start it in the app on the Mac."}
NOT_HERE_ACTIONS = {"radar_create": "A new Radar is a file in the project on the Mac. Make it in the app there."}
HEADERS = (("Strict-Transport-Security", "max-age=63072000"),
           ("Content-Security-Policy", "default-src 'self' 'unsafe-inline' data: blob:; connect-src 'self'; object-src 'none'; "
                                       "form-action 'self'; base-uri 'none'; frame-ancestors 'self'"),
           ("X-Robots-Tag", "noindex, nofollow"))
IN_USE = ("The daily job on the Mac is updating the ledger right now (since {since} UTC). Looking works; changes and "
          "questions are possible again when it is done, usually within a few minutes.")
NOT_SAVED = "This answer was not saved, so the conversation does not hold it. "

LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow"><title>Plutus</title><style>
:root { color-scheme: light dark; --ground: #eef2f7; --panel: #fff; --ink: #14243a; --ink-3: #56697e; --rule: #a7b6c7; --lint: #154273; --warn-bg: #fff4d6; --warn-ink: #2b2100; }
@media (prefers-color-scheme: dark) { :root { --ground: #0b1624; --panel: #12223a; --ink: #edf2f8; --ink-3: #93a6bc; --rule: #3a5573; --warn-bg: #3a2f10; --warn-ink: #ffe9b0; } }
* { box-sizing: border-box; } body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 1rem; background: var(--ground); color: var(--ink);
  font: 400 0.9375rem/1.5 -apple-system, BlinkMacSystemFont, "Helvetica Neue", "Segoe UI", Arial, sans-serif; }
main { background: var(--panel); border-radius: 4px; padding: 2rem; width: min(24rem, 100%); } h1 { margin: 0 0 0.25rem; font-size: 1.5rem; letter-spacing: -0.01em; }
p { margin: 0; color: var(--ink-3); } form { display: grid; gap: 0.5rem; margin-top: 1.25rem; } label { font-size: 0.75rem; font-weight: 600; color: var(--ink-3); }
input { font: inherit; padding: 0.6rem 0.7rem; border: 1px solid var(--rule); border-radius: 4px; background: var(--panel); color: var(--ink); }
button { font: inherit; font-weight: 600; margin-top: 0.5rem; padding: 0.65rem 1rem; border: 0; border-radius: 4px; background: var(--lint); color: #fff; cursor: pointer; }
:focus-visible { outline: 2px solid #01689b; outline-offset: 2px; } .notice { background: var(--warn-bg); color: var(--warn-ink); padding: 0.6rem 0.8rem; border-radius: 4px; margin-top: 1rem; }
</style></head><body><main><h1>Plutus</h1><p>Private. Sign in to go on.</p>__NOTICE__
<form method="post" action="/login"><label for="p">Password</label>
<input id="p" name="password" type="password" autocomplete="current-password" required autofocus><button type="submit">Sign in</button></form></main></body></html>"""


# ---- sessions

def _sign(key: str, what: str) -> str:
    return hmac.new(key.encode(), what.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def new_session(key: str, now: float) -> str:
    """`<expires>.<random>.<signature>`: every sign-in is its own session, with its own page token."""
    expires, nonce = int(now) + SESSION_SECONDS, secrets.token_hex(8)
    return f"{expires}.{nonce}.{_sign(key, f'app-session|{expires}|{nonce}')}"


def valid_session(session: str | None, key: str, now: float) -> bool:
    """Whether this cookie is a session this key signed that has not run out. The cookie is whatever a stranger
    sent: anything that is not one is refused, never an error (door.whole_number, door.same)."""
    parts = (session or "").split(".")
    if len(parts) != 3 or not door.whole_number(parts[0]) or int(parts[0]) < now:
        return False
    return door.same(parts[2], _sign(key, f"app-session|{int(parts[0])}|{parts[1]}"))


def page_token(key: str, session: str) -> str:
    """The token the page of this session sends with every request; another site cannot know or send it."""
    return _sign(key, f"app-token|{session}")[:40]


def cookie(header: str | None) -> str | None:
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return None


class Gate:
    """What app/server.py asks the hosted front: is this request from our own page, and which headers to add."""

    def __init__(self, secure: bool = True):
        self.secure = secure
        self.headers = HEADERS if secure else HEADERS[1:]

    def own_request(self, h) -> bool:
        host, origin = h.headers.get("Host") or "", h.headers.get("Origin")
        if origin is not None and origin != ("https://" if self.secure else "http://") + host:
            return False
        site = h.headers.get("Sec-Fetch-Site")           # sent by every current browser; a foreign page cannot fake it
        return h.path.partition("?")[0] == "/" or site in (None, "same-origin")


# ---- where the door keeps its count of sign-in tries

class DoorStore:
    """The count of sign-in tries (door.Throttle), kept beside the vault's versions: `<vault name>/door/<8 digits>`.

    Every instance of the function has to see the same count, and the vault's storage is the one place they share.
    Each object is the whole count: numbers, times and keyed hashes of addresses. Nothing of the ledger is in it,
    so it is no part of the bundle and is not encrypted. It is written like a version, with "do not overwrite": of
    two sign-ins that both read number 12 only one can write 13, and the other has to read again."""

    KEEP, SWEEP = 8, 10            # the newest few stay; once ten older ones lie around they are cleared away

    def __init__(self, storage, prefix: str):
        self.storage, self.folder = storage, f"{prefix}/door"

    def _path(self, number: int) -> str:
        return f"{self.folder}/{number:08d}"

    def _numbers(self) -> list[int]:
        """The numbers that are there, lowest first. A name this code would not have written (no number, or one
        written another way, such as `12`) is not the door's: it is left alone, and it cannot jam the count."""
        return sorted(int(n) for n in self.storage.names(self.folder) if door.whole_number(n) and n == f"{int(n):08d}")

    def read(self) -> tuple[dict | None, int]:
        numbers = self._numbers()
        if not numbers:
            return {}, 0                               # the first sign-in ever, or the owner emptied the folder
        newest = numbers[-1]
        raw = self.storage.get(self._path(newest))
        for _ in range(3):
            if raw != b"":
                break
            time.sleep(0.01)                           # a folder as storage shows a file a moment before what is in it
            raw = self.storage.get(self._path(newest))
        if raw is None:
            return None, newest                        # cleared away since it was listed: read again
        try:
            return json.loads(raw), newest
        except (ValueError, RecursionError):
            return {}, newest                          # not a count: a new one is started after it (door.fresh)

    def write(self, count: dict, tag: int) -> bool:
        mine = tag + 1
        if not self.storage.put(self._path(mine), json.dumps(count, separators=(",", ":")).encode()):
            return False
        # Being written is not yet being the next count. Old numbers are cleared away (below, and the owner may
        # empty the folder by hand), so a number is free again for a sign-in that read long ago. This one is the
        # next count only if the one it was read from is still there and it is among the newest that are kept.
        numbers = self._numbers()
        if not numbers or (tag and tag not in numbers) or numbers[-1] - mine >= self.KEEP:
            self.storage.delete([self._path(mine)])    # take it back; the try reads again
            return False
        old = [n for n in numbers if n <= numbers[-1] - self.KEEP]
        if len(old) >= self.SWEEP:
            try:
                self.storage.delete([self._path(n) for n in old])
            except (vaultlib.VaultError, OSError):
                pass                                   # old ones left lying cost nothing; the next sweep takes them
        return True


# ---- the working copies, and the lock the Mac's daily job holds over them

def in_use(held: dict, now: float) -> str:
    """IN_USE for this lock. Its time was set by the Mac's clock, which may be a little ahead of this server's
    (vaultlib.LOCK_SKEW; lock_info lets nothing odder through), so the text never names a time that is still to come."""
    return IN_USE.format(since=time.strftime("%H:%M", time.gmtime(min(float(held["at"]), now))))


def changed(base: dict, after: dict) -> list[str]:
    """The paths on which two manifests differ."""
    return sorted(rel for rel in set(base) | set(after) if base.get(rel) != after.get(rel))


class InUse(Exception):
    """The daily job took the vault's lock while a request was at work; what the request changed was not stored."""

    def __init__(self, held: dict):
        super().__init__("the vault is locked")
        self.held = held


class Working:
    """Copies of vault versions under one temp folder: `v<version>` to look at, `w-<random>` for one change."""

    def __init__(self, vault, root: Path, clock=time.time):
        self.vault, self.root, self.clock = vault, Path(root), clock
        self._lock = threading.Lock()
        self._seen: tuple[float, int | None] = (0.0, None)
        self._manifests: dict[int, dict] = {}
        self._readers: dict[int, int] = {}             # version -> the requests reading its folder right now (reading)

    def _dir(self, version: int) -> Path:
        return self.root / f"v{version:08d}"

    def _place(self, version: int, plain: bytes) -> Path:
        folder, tmp = self._dir(version), self.root / f"in-{secrets.token_hex(4)}"
        vaultlib.unpack(plain, tmp)
        if folder.exists():
            shutil.rmtree(folder)
        tmp.rename(folder)
        self._manifests[version] = vaultlib.manifest(folder)
        for old in sorted(self.root.glob("v*"))[:-2]:              # keep the newest two, and any a request still reads:
            number = int(old.name[1:]) if old.name[1:].isdigit() else None
            if self._readers.get(number):                          # without its folder that request would show an
                continue                                           # empty screen, not an error; a later sweep takes it
            shutil.rmtree(old, ignore_errors=True)
            self._manifests.pop(number, None)
        for stray in list(self.root.glob("in-*")) + list(self.root.glob("w-*")):
            if time.time() - stray.stat().st_mtime > 3600:
                shutil.rmtree(stray, ignore_errors=True)
        return folder

    def _current(self, fresh: bool) -> tuple[int, Path]:
        """current(), for a caller that holds self._lock."""
        now = time.monotonic()
        if fresh or self._seen[1] is None or now - self._seen[0] > RECHECK_SECONDS:
            latest = self.vault.latest()
            if latest is None:
                raise vaultlib.VaultError("the vault is empty: nothing was put in it yet")
            self._seen = (now, latest)
        version = self._seen[1]
        if version in self._manifests and (self._dir(version) / "ledger.db").is_file():
            return version, self._dir(version)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        return version, self._place(version, self.vault.fetch(version))

    def current(self, fresh: bool = False) -> tuple[int, Path]:
        """(version, folder) of the newest version, fetched when this machine does not have it yet."""
        with self._lock:
            return self._current(fresh)

    @contextmanager
    def reading(self, fresh: bool = False):
        """current(), for a request that goes on reading the folder: it is counted as a reader for as long as the
        block lasts, and _place leaves a folder with a reader where it is, however many versions are stored
        meanwhile. A request that only copies the folder (scratch) is done with it in a moment and uses current()."""
        with self._lock:
            version, folder = self._current(fresh)
            self._readers[version] = self._readers.get(version, 0) + 1
        try:
            yield version, folder
        finally:
            with self._lock:
                self._readers[version] -= 1
                if not self._readers[version]:
                    del self._readers[version]

    def base(self, version: int) -> dict | None:
        """What that version held when it was fetched; None when this machine has let go of it since."""
        return self._manifests.get(version)

    def scratch(self, folder: Path) -> Path:
        out = self.root / f"w-{secrets.token_hex(6)}"
        shutil.copytree(folder, out)
        return out

    def commit(self, scratch: Path, base_version: int, also_locked: bool = False) -> int | None:
        """Store `scratch` as the version after `base_version`. None when that version was written by someone else.

        A request can take long (an import, a model's answer), and the daily job may have taken the vault's lock
        since the request was let in. So the lock is looked at once more here, at the last moment: the bundle is
        packed and only the upload is left. When it is held, nothing is stored and InUse is raised. `also_locked`
        skips that look, for the one kind of change the job puts together with its own (Hosted._streamed)."""
        plain, new = vaultlib.pack(scratch), base_version + 1
        held = None if also_locked else self.vault.lock_info(self.clock())
        if held is not None:
            raise InUse(held)
        if not self.vault.store(new, plain):
            return None
        with self._lock:
            self._place(new, plain)
            self._seen = (time.monotonic(), new)
        if new % 5 == 0:
            try:
                self.vault.prune()
            except vaultlib.VaultError:
                pass
        return new


# ---- one request

class Hosted:
    def __init__(self, working: Working, password_hash: str | None, session_key: str | None, secure: bool = True,
                 clock=time.time, pause=time.sleep, throttle: door.Throttle | None = None):
        self.working, self.hash, self.key = working, password_hash, session_key
        self.gate, self.clock = Gate(secure), clock
        working.clock = clock                          # one clock: the lock is judged by the one the sessions are judged by
        if throttle is None and working.vault is not None:
            # every front counts its sign-in tries, beside the versions of the vault it works on; `pause` is the
            # short wait between two attempts to write a try down when several arrive at once
            throttle = door.Throttle(DoorStore(working.vault.storage, working.vault.prefix), pause=pause)
        self.throttle = throttle

    # plain answers of the door itself
    def _answer(self, h, code: int, body: bytes, kind: str, extra: tuple = ()) -> None:
        h.send_response(code)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY"),
                            *self.gate.headers, *extra):
            h.send_header(name, value)
        h.end_headers()
        h.wfile.write(body)

    def _json(self, h, code: int, obj: dict) -> None:
        self._answer(h, code, json.dumps(obj).encode(), "application/json; charset=utf-8")

    def _login(self, h, code: int = 200, notice: str = "", extra: tuple = ()) -> None:
        page = LOGIN.replace("__NOTICE__", f'<p class="notice" role="alert">{notice}</p>' if notice else "")
        self._answer(h, code, page.encode(), "text/html; charset=utf-8", extra)

    def _sign_in(self, h) -> None:
        """The sign-in form's password. Each try is counted before it is looked at (door.Throttle): a client that
        has to wait gets no look at all, and neither does anybody when the count cannot be kept."""
        body = self._body(h, 2000)
        # The time is taken now, not when the headers came: a body can be sent minutes after them, and a try judged
        # by a time that lies behind the count's own times (door.SKEW) would not believe that count and write an
        # emptied one over it.
        now = self.clock()
        home = (("Location", "/"),)
        if valid_session(cookie(h.headers.get("Cookie")), self.key, now):
            return self._answer(h, 303, b"", "text/plain; charset=utf-8", home)    # signed in already: nothing to look at or count
        # No Origin check: a browser sends "Origin: null" with this form (the page asks for no referrer). But a try
        # costs the client it comes from one of its few, so another site may not make a visitor's browser send
        # them: current browsers say where a request came from, and one that came from another site is not taken.
        if h.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            return self._login(h, 403, "Sign in from this page itself.")
        given = (parse_qs((body or b"").decode("utf-8", "replace")).get("password") or [""])[0]
        if self.throttle is None:
            verdict, seconds = door.CLOSED, 0
        else:
            verdict, seconds = self.throttle.sign_in(door.client(h.headers, self.key), given, self.hash, now)
        if verdict == door.OPEN:
            return self._answer(h, 303, b"", "text/plain; charset=utf-8",
                                (*home, *self._set_cookie(new_session(self.key, now), SESSION_SECONDS)))
        if verdict == door.WAIT:
            return self._login(h, 429, f"Too many sign-in tries. The next one is possible in {door.how_long(seconds)}.",
                               (("Retry-After", str(seconds)),))
        if verdict == door.CLOSED:
            print(f"hosted: the count of sign-in tries could not be kept ({self.throttle.problem if self.throttle else 'no vault'})",
                  file=sys.stderr)
            return self._login(h, 503, "Signing in is not possible right now: the count of tries could not be kept. Try again later.")
        more = f" The next try is possible in {door.how_long(seconds)}." if seconds else ""
        return self._login(h, 401, "That is not the password." + more)

    def _set_cookie(self, value: str, age: int) -> tuple:
        return (("Set-Cookie", f"{COOKIE}={value}; Max-Age={age}; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if self.gate.secure else "")),)

    def _body(self, h, limit: int = MAX_BODY) -> bytes | None:
        try:
            length = int(h.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        return h.rfile.read(length) if 0 <= length <= limit else None

    def _hand_over(self, h, method: str, folder: Path, token: str, body: bytes | None = None, out=None) -> None:
        """Let the app answer this request on the copy in `folder`. Several requests are answered at the same time,
        each on its own copy, so where this one's ledger and files are goes into its Context and nowhere else:
        nothing is written into os.environ here, where another request's tools would read it."""
        ctx = server.Context(db_file=str(folder / "ledger.db"), audit=folder / "app_audit.jsonl",
                             heartbeat=folder / "job_heartbeat.jsonl")             # the Mac's daily job, as last synced
        cls = server.make_handler(ctx, token, 0, gate=self.gate)
        inner = cls.__new__(cls)                       # the same request, answered by the app's own handler
        inner.__dict__.update(h.__dict__)
        if body is not None:
            inner.rfile = io.BytesIO(body)
        if out is not None:
            inner.wfile = out
        getattr(inner, "do_" + method)()

    def handle(self, h, method: str) -> None:
        try:
            self._handle(h, method)
        except vaultlib.VaultError as e:
            self._json(h, 503, {"ok": False, "error": f"the private copy of the ledger could not be used: {e}"})
        except Exception as e:  # noqa: BLE001 - an odd moment (a copy swept away mid-request) is an answer, not a crash page
            print(f"hosted: {type(e).__name__} while answering {method} {h.path.partition('?')[0]}", file=sys.stderr)
            self._json(h, 500, {"ok": False, "error": f"the app could not answer ({type(e).__name__}); try again"})

    def _handle(self, h, method: str) -> None:
        if not door.configured(self.hash, self.key):
            return self._answer(h, 503, b"Closed: no password has been set for this app.", "text/plain; charset=utf-8")
        path, _, _query = h.path.partition("?")
        now = self.clock()
        if method == "POST" and path == "/login":
            return self._sign_in(h)
        if method == "GET" and path == "/logout":
            return self._answer(h, 303, b"", "text/plain; charset=utf-8", (("Location", "/"), *self._set_cookie("", 0)))
        session = cookie(h.headers.get("Cookie"))
        if not valid_session(session, self.key, now):
            if method == "GET" and path == "/":
                return self._login(h)
            return self._json(h, 401, {"ok": False, "error": "signed out: open the page again and sign in"})
        token = page_token(self.key, session)

        if method == "GET":
            with self.working.reading() as (_, folder):    # a screen can take seconds; its folder is kept that long
                return self._hand_over(h, "GET", folder, token)
        if method != "POST":
            return self._json(h, 405, {"ok": False, "error": "not possible"})
        if path in NOT_HERE:
            return self._json(h, 400, {"ok": False, "error": NOT_HERE[path]})
        if path not in BUFFERED and path not in STREAMED:
            return self._json(h, 404, {"ok": False, "error": "not found"})
        # the page token is checked by the app's handler too; checking it here keeps a stranger's request from costing work
        if not (self.gate.own_request(h) and door.same(h.headers.get("X-App-Token") or "", token)):
            return self._json(h, 403, {"ok": False, "error": "missing or wrong app token"})
        body = self._body(h)
        if body is None:
            return self._json(h, 413, {"ok": False, "error": "the request is larger than this server takes (about 4 MB)"})
        if path == "/api/action":
            try:
                action = json.loads(body).get("action")
            except (ValueError, AttributeError):
                action = None
            if action in NOT_HERE_ACTIONS:
                return self._json(h, 400, {"ok": False, "error": NOT_HERE_ACTIONS[action]})
        held = self.working.vault.lock_info(now)       # the first look; Working.commit looks again before it stores
        if held is not None:
            return self._json(h, 409, {"ok": False, "error": in_use(held, now)})
        if path in STREAMED:
            return self._streamed(h, token, body)
        return self._buffered(h, token, body)

    def _buffered(self, h, token: str, body: bytes) -> None:
        """Do the request on a copy; send its answer only when what it changed is stored as the next version."""
        for attempt in range(TRIES):
            version, folder = self.working.current(fresh=attempt > 0)
            mine, out = self.working.scratch(folder), io.BytesIO()
            try:
                base = self.working.base(version) or vaultlib.manifest(mine)
                self._hand_over(h, "POST", mine, token, body, out)
                if vaultlib.manifest(mine) == base or self.working.commit(mine, version) is not None:
                    h.wfile.write(out.getvalue())
                    return None
            except InUse as e:                         # the daily job began meanwhile: nothing is stored, nothing tried again
                return self._json(h, 409, {"ok": False, "error": in_use(e.held, self.clock())})
            finally:
                shutil.rmtree(mine, ignore_errors=True)
        return self._json(h, 503, {"ok": False, "error": "the ledger kept changing while this was stored; nothing was changed. Try again."})

    def _streamed(self, h, token: str, body: bytes) -> None:
        """A question: answered as it comes. It only adds to the conversation files, which are stored afterwards.

        The lock does not stop that store. When the daily job took the lock while the model was answering, the answer
        is on the page already, and a version that differs in conversations/ only is one the job puts together with
        its own without asking anyone: vaultlib.merge takes a file that only one side changed from that side, and the
        job itself never writes a conversation. A turn that changed anything else is held to the lock like every
        other change. When a turn is not stored (the lock, a clash with what was stored meanwhile, a vault that
        cannot be reached), the page is told so: the answer it shows is not in the conversation."""
        version, folder = self.working.current()
        mine = self.working.scratch(folder)
        try:
            base = self.working.base(version) or vaultlib.manifest(mine)
            self._hand_over(h, "POST", mine, token, body)
            diff = changed(base, vaultlib.manifest(mine))
            if not diff:
                return None
            talk = all(rel.startswith("conversations/") for rel in diff)
            try:
                if self.working.commit(mine, version, also_locked=talk) is not None:
                    return None
                for _ in range(TRIES):                 # a newer version came in while the model was answering
                    newer, newer_folder = self.working.current(fresh=True)
                    onto = self.working.scratch(newer_folder)
                    try:
                        if vaultlib.merge(base, onto, mine):   # both changed the same thing: that cannot be carried over
                            break
                        if self.working.commit(onto, newer, also_locked=talk) is not None:
                            return None
                    finally:
                        shutil.rmtree(onto, ignore_errors=True)
                why = "Something else was stored at the same moment and the two could not be put together. Ask it again."
            except InUse as e:
                why = in_use(e.held, self.clock())
            except vaultlib.VaultError as e:           # the answer has gone out: no 503 can be sent in its place now
                why = f"The private copy of the ledger could not be used: {e}. Ask it again."
        finally:
            shutil.rmtree(mine, ignore_errors=True)
        return self._not_saved(h, body, why)

    def _not_saved(self, h, body: bytes, why: str) -> None:
        """Tell the page that the turn it has just shown is not in the conversation.

        A streamed answer is lines of events, the last one "done" with the result, and the page keeps the last "done"
        it gets: one more such line replaces the result with this notice. An answer that went out as one object
        cannot be added to; that is only noted here."""
        print("hosted: a conversation turn could not be stored", file=sys.stderr)
        try:
            streaming = bool(json.loads(body).get("stream"))
        except (ValueError, AttributeError, RecursionError):
            streaming = False
        if streaming:                                  # no proposal cards either: what they point to was not stored
            last = {"event": "done", "value": {"ok": False, "error": NOT_SAVED + why, "proposals": []}}
            try:
                h.wfile.write((json.dumps(last) + "\n").encode())
                h.wfile.flush()
            except OSError:
                pass
        return None


def prepare(tmp: Path) -> None:
    """Point the tools at folders a server may write to, and let the tools the app starts find the libraries."""
    tmp.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("PLUTUS_RUN_LOG", str(tmp / "run_log.jsonl"))
    os.environ.setdefault("PLUTUS_OUTPUT_DIR", str(tmp / "outputs"))
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)


def from_env(tmp: Path, env=os.environ) -> Hosted:
    """The hosted app as the server's settings describe it. A missing setting keeps the door shut, with its name.
    The count of sign-in tries goes to the same bucket as the vault's versions (Hosted makes its DoorStore)."""
    prepare(tmp)
    v = vaultlib.from_settings(dict(env))
    return Hosted(Working(v, tmp / "ledger"), env.get("APP_PASSWORD_HASH"), env.get("APP_SESSION_KEY"))
