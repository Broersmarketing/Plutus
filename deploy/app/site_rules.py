"""Where a password may be sent, and how the check of a deployment behaves there (deploy/app/set_up.py verify).

`verify` is the one command that sends the password itself somewhere, so it is strict about where. Only an https://
address, without a user name in it, and only a host the owner approved before: the list is a private file next to the
saved password (one host per line; to withdraw a yes, delete its line). An address that is not on it is refused before
the password is read, with the host spelled out; `--trust-host HOST` (the same host, typed by the owner) is the yes for
that host, and it is asked once. No request of the check follows a redirect. Plain http passes for this computer itself
only (deploy/app/preview.py), and the saved password never goes there: it is always asked.
The check is one sign-in try like any other, counted by the door (app/door.py): when this address has to wait (the
right password included) or the door could not keep its count, the answer says so; the password was then not looked at.
"""
from __future__ import annotations

import getpass
import importlib.util
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import door  # noqa: E402


def _load(name: str):
    """A module of this folder, loaded once per run and shared with set_up.py (the same name in sys.modules)."""
    key = f"deploy_app_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, HERE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
    return sys.modules[key]


write_private = _load("vercel_cli").write_private      # the list of approved hosts is as private as the password

LOOPBACK = ("127.0.0.1", "localhost", "::1")       # this Mac itself, where the previews listen: needs no approval
PORTS = {"https": 443, "http": 80}
_HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
_LISTED = re.compile(_HOST.pattern + r"(?::\d{1,5})?")     # a line of the list of approved hosts: a host, or host:port


def address(url: str, plain_here: bool = False) -> tuple[str, str, bool]:
    """Take a typed address apart and put it together again from the parts that were checked: (the site to sign in at,
    its host as the owner approves it, whether that is this Mac itself). ValueError says why no password goes there.
    Refused: anything but https, since the password and the session would travel unprotected; a user name or password
    in the address (in https://my.site@other.site the host is other.site); no host; a host that is not plain letters,
    digits, dots and hyphens (a look-alike letter from another alphabet has to show as the xn-- name it really is).
    `plain_here` lets plain http through to this Mac itself and nowhere else: the hosted app's preview listens that
    way. A path is dropped: the check knows its own pages. No message repeats the address as it was
    typed, because it may hold a password."""
    try:
        parts = urlsplit(url.strip())
        scheme, host, port = parts.scheme, (parts.hostname or "").lower(), parts.port
    except ValueError:
        raise ValueError("that is not an address; type it as https://<host>") from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("the address holds a user name or a password (the part before an @); type only https://<host>")
    if not host:
        raise ValueError("the address has no host; type it as https://<host>")
    local = host in LOOPBACK
    if scheme != "https" and not (plain_here and scheme == "http" and local):
        raise ValueError("the address does not start with https://, so the password would travel unprotected" + (
            f" (plain http is only for this Mac itself: {', '.join(LOOPBACK)})" if plain_here else
            ". This check has no plain http for this Mac itself either: the session it is given does not come back "
            "over plain http, so it could not see the figures. Look at the preview in a browser" if local else ""))
    if not local and not _HOST.fullmatch(host):
        raise ValueError("the host is not a name in plain letters, digits, dots and hyphens")
    tail = "" if port in (None, PORTS[scheme]) else f":{port}"
    return f"{scheme}://{f'[{host}]' if ':' in host else host}{tail}", host + tail, local


def this_mac(url: str) -> bool:
    """Whether an address is this Mac itself, whatever it starts with. False for one that cannot be read: that one
    gets no request at all."""
    try:
        return address(url, plain_here=True)[2]
    except ValueError:
        return False


def approved(hosts: Path) -> list[str]:
    """The hosts on the owner's list: one per line, written the way sign_in_at shows them (a name, or name:port).
    Any other line counts for nothing, so a comment or a stray word typed into the file approves no host. A file that
    is not text is judged the same way, line by line, and ends no command with a traceback."""
    if not hosts.exists():
        return []
    lines = (line.strip() for line in hosts.read_text(encoding="utf-8", errors="replace").split("\n"))
    return [line for line in lines if _LISTED.fullmatch(line)]


def sign_in_at(url: str, hosts: Path, trust: str | None = None, plain_here: bool = False) -> tuple[str | None, str | None]:
    """(the site the password may be sent to, None), or (None, why it is not sent). Decided before any request and
    before the password is read. This Mac itself needs no approval. Any other host has to be on the owner's list;
    `trust` (--trust-host HOST) is the owner's yes for one host: it has to name the host of the address, typed a
    second time so that a slip in the address does not approve itself, and it is written to the private list.
    `plain_here` as in address()."""
    try:
        site, host, local = address(url, plain_here)
    except ValueError as e:
        return None, f"nothing was sent: {e}"
    if local:
        return site, None
    known = approved(hosts)
    if trust is not None and trust.strip().lower() != host:
        return None, (f"nothing was sent: --trust-host names {trust.strip()[:80]!r} and the address is at {host}; "
                      f"they have to be the same host")
    if host not in known:
        if trust is None:
            return None, (f"nothing was sent: the password has not been sent to {host} before. Read that name letter by "
                          f"letter. If it is your own deployment, approve it once: run this again with `--trust-host {host}`")
        write_private(hosts, "".join(h + "\n" for h in sorted({*known, host})))    # 0600, like the password
    return site, None


def secret(url: str, saved: Path, prompt: str):
    """A function that gives the password for a check; verify calls it only once the address has passed. For a
    deployment that is the saved password, or the one typed when none is saved. For this Mac itself it is always
    typed and the saved file is not opened: what listens there is a preview with a password of its own (it prints
    it), so the saved one could only be refused, after going in plain http to whatever holds that port."""
    def give() -> str:
        if this_mac(url):
            return getpass.getpass("Password of what listens on this Mac (a preview prints its own): ")
        return saved.read_text().strip() if saved.exists() else getpass.getpass(prompt)
    return give


def session(site: str, http=None):
    """The http session of one check; `http` stands in for it in tests. For this Mac itself it takes nothing from the
    environment: with HTTP_PROXY set in the shell, requests hands a plain-http request for 127.0.0.1 to that proxy,
    password included, and so it would leave this Mac after all. A deployment is reached over https, where a proxy
    only passes on what it cannot read, so there the environment counts as always."""
    import requests
    s = http or requests.Session()
    if this_mac(site):
        s.trust_env = False
    return s


def fetch(s, method: str, site: str, path: str, **kw):
    """One request of the check: to the site that passed sign_in_at and no further. A redirect is never followed:
    requests would take the page token along to wherever it points, and the session cookie to any other address of
    the same host, plain http included."""
    return s.request(method, site + path, allow_redirects=False, **kw)


def moved(r, site: str) -> str | None:
    """None, or where an answer wants to send the check: another site (its scheme, host and port), or another page of
    the same site. Either way the check does not go."""
    if r.status_code not in (301, 302, 303, 307, 308):
        return None
    try:
        to = urlsplit(urljoin(site + "/", r.headers.get("Location") or ""))
        there = (to.scheme, to.hostname, to.port or PORTS.get(to.scheme))
    except ValueError:
        return "an address that cannot be read"
    here = urlsplit(site)
    if there == (here.scheme, here.hostname, here.port or PORTS[here.scheme]):
        return "another page of the same site"
    if not to.hostname:
        return "an address that cannot be read"
    return f"{to.scheme}://{to.hostname}{f':{to.port}' if to.port else ''}"[:80]


def not_followed(site: str, to: str) -> str:
    return f"{site} answered with a redirect to {to}; the check does not follow one, so nothing of the sign-in went there"


def not_signed_in(r, shut: bool) -> str:
    """Why the door did not let the check in, in words the owner can act on. The check is one counted sign-in try
    (door.Throttle), and the door has two answers that say nothing about the password: 429, this address has to wait
    and no password is looked at, the right one neither; and 503 from a door that is set up (`shut`: the request
    before this one got the 401 of a door with a password), where the count could not be kept and nobody gets in.
    The same words as for a wrong password would send the owner looking for a typing mistake."""
    if r.status_code == 429:
        wait = r.headers.get("Retry-After")                # the door's own number of seconds; anything else is not repeated
        wait = door.how_long(int(wait)) if isinstance(wait, str) and door.whole_number(wait) else "a while"
        return (f"the door is counting sign-in tries and this address has to wait {wait} (HTTP 429); the password was "
                "not looked at, right or wrong. Try again after that")
    if r.status_code == 503 and shut:
        return ("the door could not keep its count of sign-in tries, so nobody is signed in (HTTP 503); the password "
                "was not looked at. The function's log says why")
    return f"the sign-in was not accepted: HTTP {r.status_code}"
