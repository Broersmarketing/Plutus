"""The door of the hosted app (app/hosted.py): one password, and a count of sign-in tries that keeps the password
from being guessed.

The password itself is stored nowhere on the server: only a salted scrypt hash of it (APP_PASSWORD_HASH). Without it
and a session key the door stays shut.

The count (Throttle, below) is why guessing does not work. Every try is written down before its password is looked
at, in a place every instance of the program shares, and only a try whose line went through gets a look. A client
that keeps getting it wrong has to wait, longer each time; above a ceiling for everybody together, strangers wait.
This module knows no ledger and imports nothing of the project: where the count is kept is handed to it (DoorStore in
app/hosted.py), and the session cookie is made there too.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import random
import secrets
import threading
import time

MIN_LENGTH, MAX_LENGTH = 12, 200
_N, _R, _P = 2 ** 14, 8, 1
ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"      # no look-alikes (0 o 1 l i)


# ---- text that came from a stranger

def same(a: str, b: str) -> bool:
    """Whether two texts are equal, compared in constant time. As bytes: hmac.compare_digest raises on text that is
    not plain ASCII, and a cookie or a header from a stranger can hold anything."""
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


def whole_number(text: str) -> bool:
    """Whether int(text) is safe: plain digits, and no more of them than a time or a counter has. isdigit() alone
    also says yes to characters such as a superscript two, which int() refuses, and int() refuses a number of
    thousands of digits too. Either would turn a made-up cookie into a server error where a refusal belongs."""
    return text.isascii() and text.isdigit() and len(text) <= 12


# ---- the password and the session

def new_password() -> str:
    """A random password that can be typed on a phone: four groups of five, about 99 bits."""
    return "-".join("".join(secrets.choice(ALPHABET) for _ in range(5)) for _ in range(4))


def new_key() -> str:
    return secrets.token_hex(32)


def hash_password(password: str, salt: bytes | None = None) -> str:
    if len(password) < MIN_LENGTH:
        raise ValueError(f"the password must be at least {MIN_LENGTH} characters")
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    try:
        kind, salt, want = (stored or "").split("$")
        if kind != "scrypt" or not password or len(password) > MAX_LENGTH:
            return False
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=_N, r=_R, p=_P, dklen=32)
        return hmac.compare_digest(got, bytes.fromhex(want))      # bytes: a stored hash that is not hex is wrong, not an error
    except ValueError:
        return False


def configured(stored: str | None, key: str | None) -> bool:
    return bool(stored) and stored.startswith("scrypt$") and bool(key) and len(key) >= 32


# ---- who is knocking

ADDRESS_HEADERS = ("x-forwarded-for", "x-real-ip", "x-vercel-forwarded-for")


def _said(headers, name: str) -> str:
    """Everything a request says under one header name, as one list. A name can come more than once, and .get()
    would give the first of them only, which is the one a visitor could have put there."""
    values = headers.get_all(name) if hasattr(headers, "get_all") else [headers.get(name)]
    return ",".join(v for v in values or () if v)


def _bare(address: str) -> str:
    """An address without what a machine may write around it: "203.0.113.7:4711", "[2001:db8::1]:443", "[::1]".
    The port is the sender's and changes from one request to the next: left on, every try would be a new client
    with free tries of its own."""
    if address.startswith("["):
        inside, bracket, port = address[1:].partition("]")
        return inside if bracket and (not port or port[0] == ":" and port[1:].isdigit()) else address
    host, colon, port = address.partition(":")
    return host if colon and "." in host and port.isdigit() else address


def client(headers, key: str) -> str:
    """The name a count is kept under for whoever sent this request: a keyed hash of the address it came from.

    The address is the one Vercel writes into the request. It overwrites `x-forwarded-for` with the public address
    it saw itself and passes on nothing a visitor put there, so a visitor cannot choose it (Vercel's documentation,
    "Request headers"; the other two names hold the same and are only read where the first is missing). Should the
    header ever hold a list, or come twice, the last entry is the one the nearest machine added; should the address
    come with a port or in brackets, it counts without them (_bare). An IPv6 address counts as its /64: one visitor
    has all of those. Where no such header exists (the preview on the Mac) everybody is the same client. Only the
    hash is stored anywhere; without the key, which stays on the server, it says nothing."""
    raw = next((said for said in (_said(headers, name) for name in ADDRESS_HEADERS) if said), "")
    address = ([part.strip() for part in raw.split(",") if part.strip()] or [""])[-1].lower()[:64]
    try:
        ip = ipaddress.ip_address(_bare(address))
        ip = getattr(ip, "ipv4_mapped", None) or ip
        address = f"{int(ip) >> 64:x}::/64" if ip.version == 6 else str(ip)
    except ValueError:
        pass                                           # not an address: counted under the text as it came
    return hmac.new(key.encode(), b"door|" + address.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:16]


# ---- the count of sign-in tries

FREE_TRIES = 5                          # wrong tries in a row a client gets before it has to wait
FIRST_WAIT, LONGEST_WAIT = 30, 3600     # then half a minute, twice as long after every further try, an hour at most
QUIET_SECONDS = 86400                   # a client's count is forgotten a day after its last try
CEILING, HOUR = 30, 3600                # tries by everybody together in one hour that were not right; above it strangers wait
KNOWN = 8                               # the addresses the right password last came from: the ceiling does not hold those
KNOWN_SECONDS = 90 * 86400              # for this long. Clearly longer than a session lasts: the day a
                                        # session runs out is the day its owner has to get past the ceiling
MAX_CLIENTS = 300                       # counts kept at once; beyond that the longest-quiet ones are let go
WRITE_TRIES = 4                         # a try that keeps losing the write to others gives up and is refused
BUSY_SECONDS = 3                        # what it is told to wait then
TRUST_SECONDS = 60                      # a warm instance believes a wait it has seen this long, then reads the count again
SKEW = 300                              # two instances' clocks may differ this much; a time further ahead was not written by this code
VERSION = 1                             # of the count's layout

OPEN, WRONG, WAIT, CLOSED = "open", "wrong", "wait", "closed"
_ODD = (TypeError, ValueError, KeyError, OverflowError)


def how_long(seconds: int) -> str:
    """A wait in words for the sign-in page."""
    if seconds < 90:
        return f"{seconds} seconds" if seconds != 1 else "1 second"
    minutes = -(-seconds // 60)
    return f"{minutes} minutes" if minutes < 60 else "an hour"


def _time(x, now: float) -> int:
    """A stored time in whole seconds. Raises when it is none, or lies further ahead of `now` than two clocks
    differ: this code only ever writes the time it is, so such a time came from a wrong clock or from somewhere else."""
    x = float(x)
    if not 0 <= x <= now + SKEW:                       # also not for a time that is no number (nan)
        raise ValueError("not a time this code wrote")
    return int(x)


def fresh(stored, now: float) -> dict:
    """The count as it stands at `now`, made from whatever was stored.

    What has run out is dropped: a client's count a day after its last try, the ceiling's hour, an address the
    right password last came from three months ago. What does not read as a count (nothing stored yet, the layout of
    another version of this code, a row edited by hand) is no count: the door starts counting anew, it does not
    break. A time that lies ahead of `now` is not believed either (_time), and a wait never ends later than the
    longest wait after the try it came from. So neither a wrong clock nor an edited count keeps anybody out for
    good."""
    count = {"v": VERSION, "clients": {}, "all": {"n": 0, "since": int(now)}, "known": {}}
    if not isinstance(stored, dict) or stored.get("v") != VERSION:
        return count
    clients, known = stored.get("clients"), stored.get("known")
    for who, c in (clients.items() if isinstance(clients, dict) else ()):
        try:
            n, at = min(int(c["n"]), 1000), _time(c["at"], now)
            until = int(min(max(float(c["until"]), 0.0), at + LONGEST_WAIT))
        except _ODD:
            continue
        if n > 0 and (until > now or now - at < QUIET_SECONDS):
            count["clients"][str(who)[:64]] = {"n": n, "at": at, "until": until}
    for who in sorted(count["clients"], key=lambda w: count["clients"][w]["at"])[:max(0, len(count["clients"]) - MAX_CLIENTS)]:
        del count["clients"][who]
    try:
        n, since = min(int(stored["all"]["n"]), 10 ** 6), _time(stored["all"]["since"], now)
        if n > 0 and now - since < HOUR:
            count["all"] = {"n": n, "since": since}
    except _ODD:
        pass
    for who, at in (known.items() if isinstance(known, dict) else ()):
        try:
            at = _time(at, now)
        except _ODD:
            continue
        if now - at < KNOWN_SECONDS:
            count["known"][str(who)[:64]] = at
    return count


def own_wait(count: dict, who: str, now: float) -> int:
    """The seconds this client still has to wait because of its own wrong tries; 0 when it may try."""
    until = count["clients"].get(who, {}).get("until", 0)
    return math.ceil(until - now) if until > now else 0


def ceiling_wait(count: dict, who: str, now: float) -> int:
    """The seconds a stranger has to wait because everybody together reached the ceiling; 0 below it, and 0 for an
    address the right password came from not long ago (so a flood from many addresses does not shut the owner out
    at home; that address still has its own count)."""
    full = count["all"]["n"] >= CEILING and who not in count["known"]
    return max(1, math.ceil(count["all"]["since"] + HOUR - now)) if full else 0


def add_try(count: dict, who: str, now: float) -> int:
    """Write one try by `who` into a fresh count, as if it were wrong (end_count takes that back for a right one).
    Returns the seconds the client waits from now on: 0 while it has free tries left."""
    n = count["clients"].get(who, {}).get("n", 0) + 1
    wait = min(FIRST_WAIT * 2 ** min(n - FREE_TRIES, 20), LONGEST_WAIT) if n >= FREE_TRIES else 0
    count["clients"][who] = {"n": n, "at": int(now), "until": int(now) + wait}
    count["all"]["n"] += 1
    return wait


def end_count(count: dict, who: str, now: float) -> None:
    """The right password came from `who`: its count is over, its last try was not a wrong one after all, and its
    address is one of the few the ceiling does not hold."""
    if count["clients"].pop(who, None) is not None:
        count["all"]["n"] = max(0, count["all"]["n"] - 1)
    count["known"][who] = int(now)
    for old in sorted(count["known"], key=count["known"].get)[:max(0, len(count["known"]) - KNOWN)]:
        del count["known"][old]


class Throttle:
    """The count of sign-in tries, and the only way to have a password looked at.

    store: where the count is kept for every instance of the program to see. read() gives (the count, a tag), or
    (None, tag) when it should be read again; write(count, tag) stores the count only if nobody stored one since
    that read, and says whether it did. Whatever either raises means the count cannot be kept, and then nobody is
    signed in. A wait that was seen is remembered here for a while, so that a flood of tries which are refused
    anyway costs no call to the store each. `check` stands in for check_password in a test; `pause` is the short
    wait before a try that lost the write to another reads again."""

    def __init__(self, store, check=None, pause=time.sleep):
        self.store, self.check, self.pause = store, check, pause
        self.problem = ""                              # why the count could not be kept, the last time it could not
        self._seen: dict[str, tuple[float, float]] = {}                 # client: (it waits until, this is believed until)
        self._strangers: tuple[float, float, frozenset] = (0.0, 0.0, frozenset())    # the same for the ceiling, and who is not held by it
        self._lock = threading.Lock()

    def sign_in(self, who: str, password: str, stored: str | None, now: float) -> tuple[str, int]:
        """One try by the client `who` (see client()). Returns what the door does, and a number of seconds:

          OPEN    the password is right; the client's count is over
          WRONG   it is not; the seconds this client now has to wait before its next try (0: none yet)
          WAIT    nothing was looked at: this client, or every stranger, has to wait this long first
          CLOSED  nothing was looked at: the count could not be read or written
        """
        if not password or len(password) > MAX_LENGTH:
            return WRONG, 0                            # cannot be the password: nothing is looked at, so nothing to count
        try:
            go, seconds = self._count(who, now)
        except Exception as e:  # noqa: BLE001 - whatever is wrong with the count: a try that is not counted gets no look
            self.problem = f"{type(e).__name__}: {str(e)[:200]}"
            return CLOSED, 0
        if not go:
            return WAIT, seconds
        if not (self.check or check_password)(password, stored):
            return WRONG, seconds
        try:
            self._end(who, now)
        except Exception as e:  # noqa: BLE001 - the try was counted and is right, so the door opens; a count left standing runs out by itself
            self.problem = f"{type(e).__name__}: {str(e)[:200]}"
        return OPEN, 0

    def _count(self, who: str, now: float) -> tuple[bool, int]:
        """Write this try down, before anything is looked at. (True, the wait the client is in for if the try turns
        out wrong) once it is written; (False, the seconds to wait) when it has to wait instead."""
        wait = self._remembered(who, now)
        if wait:
            return False, wait
        for attempt in range(WRITE_TRIES):
            if attempt:
                self.pause(random.uniform(0.02, 0.08) * attempt)       # not all of them again at the same moment
            stored, tag = self.store.read()
            if stored is None:
                continue
            count = fresh(stored, now)
            wait = own_wait(count, who, now)
            if wait:
                self._remember(who, now + wait, now)
                return False, wait
            wait = ceiling_wait(count, who, now)
            if wait:
                self._strangers = (now + wait, now + TRUST_SECONDS, frozenset(count["known"]))
                return False, wait
            after = add_try(count, who, now)
            if self.store.write(count, tag):
                if after:
                    self._remember(who, now + after, now)
                return True, after
        return False, BUSY_SECONDS                     # others kept writing first: no line of its own, so no look

    def _end(self, who: str, now: float) -> None:
        with self._lock:
            self._seen.pop(who, None)
        for attempt in range(WRITE_TRIES):
            if attempt:
                self.pause(random.uniform(0.02, 0.08) * attempt)
            stored, tag = self.store.read()
            if stored is None:
                continue
            count = fresh(stored, now)
            end_count(count, who, now)
            if self.store.write(count, tag):
                return

    def _remembered(self, who: str, now: float) -> int:
        until, believed = self._seen.get(who, (0.0, 0.0))
        if until > now and believed > now:
            return math.ceil(until - now)
        until, believed, known = self._strangers
        return math.ceil(until - now) if until > now and believed > now and who not in known else 0

    def _remember(self, who: str, until: float, now: float) -> None:
        with self._lock:
            if len(self._seen) > 5000:                 # a flood from very many addresses: keep what still holds, or nothing
                self._seen = {w: s for w, s in self._seen.items() if s[0] > now and s[1] > now}
                if len(self._seen) > 5000:
                    self._seen = {}
            self._seen[who] = (until, now + TRUST_SECONDS)
