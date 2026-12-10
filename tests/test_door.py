"""The password door of the hosted app (app/door.py, app/hosted.py).

  1. What a stranger sends (a cookie, a header, a form field) is refused when it is wrong and is never an error.
  2. Sign-in tries are counted before a password is looked at, in a place every instance shares, so the password
     cannot be guessed at speed: a few free tries, then a wait that grows; a ceiling for everybody together.

Everything is made up: a folder or a stand-in for the bucket, a clock the test sets, the
synthetic demo ledger behind the hosted front. No key, no network, nothing real."""
from __future__ import annotations

import email
import http.client
import importlib.util
import json
import re
import shutil
import threading
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
from app import hosted                                  # noqa: E402
from tools.lib import vault as V                        # noqa: E402
from app import door                                    # noqa: E402


def load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


app_preview = load("deploy/app/preview.py", "door_app_preview")

T = 1_900_000_000.0                                     # a moment that is not now
RIGHT, WRONG = "the-right-password", "not-the-password"
KEY = "k" * 64
HASH = door.hash_password(RIGHT)
HOME, ELSEWHERE = "203.0.113.7", "198.51.100.9"         # two visitors' addresses, as Vercel would write them into a request
FREE, FIRST_WAIT = 5, 30                                # what the door promises: five free tries, then half a minute


class Clock:
    def __init__(self, at: float = T):
        self.at = at

    def __call__(self) -> float:
        return self.at


class Look:
    """Stands in for the password check, and counts how often a password was looked at."""

    def __init__(self):
        self.n, self._one = 0, threading.Lock()

    def __call__(self, password, stored) -> bool:
        with self._one:
            self.n += 1
        return password == RIGHT


class Shelf:
    """A place for the count that every Throttle given it shares, as the instances of a function share a bucket
    or a row. It counts what is asked of it, and can be made to fail."""

    def __init__(self, stored=None):
        self.stored, self.tag, self.reads, self.writes, self.broken = ({} if stored is None else stored), 0, 0, 0, None
        self._one = threading.Lock()

    def read(self):
        with self._one:
            self.reads += 1
            if self.broken == "read":
                raise RuntimeError("the storage could not be reached")
            return json.loads(json.dumps(self.stored)), self.tag

    def write(self, count, tag) -> bool:
        with self._one:
            self.writes += 1
            if self.broken == "write":
                raise RuntimeError("the storage could not be reached")
            if self.broken == "lost" or tag != self.tag:
                return False
            self.stored, self.tag = json.loads(json.dumps(count, allow_nan=False)), tag + 1      # what is written is plain JSON
            return True


class Reply:
    def __init__(self, status, body=None, content=b""):
        self.status_code, self._body, self.content = status, body, content
        self.text = json.dumps(body) if body is not None else ""

    def json(self):
        return self._body


class Bucket:
    """Answers the way Supabase Storage does to what the door's count asks of it: list, write once, read, delete."""

    def __init__(self):
        self.objects, self._one = {}, threading.Lock()

    def __call__(self, method, url, headers=None, data=None, json=None, timeout=None):
        assert url.startswith("https://p.supabase.co/storage/v1/") and headers["Authorization"] == "Bearer sb_secret_x"
        path = url.split("/storage/v1", 1)[1]
        with self._one:
            if method == "POST" and path == "/object/list/box":
                names = sorted(n.rsplit("/", 1)[1] for n in self.objects if n.rsplit("/", 1)[0] == json["prefix"])
                return Reply(200, [{"name": n, "id": "1"} for n in names][json["offset"]:json["offset"] + json["limit"]])
            name = path.split("/object/box", 1)[1].lstrip("/")
            if method == "POST" and name in self.objects:
                return Reply(400, {"statusCode": "409", "error": "Duplicate", "message": "The resource already exists"})
            if method == "POST":
                assert headers["x-upsert"] == "false"
                self.objects[name] = data
                return Reply(200, {"Key": name})
            if method == "GET":
                return Reply(200, content=self.objects[name]) if name in self.objects else Reply(400, {"statusCode": "404", "error": "not_found"})
            if method == "DELETE":
                for p in json["prefixes"]:
                    self.objects.pop(p, None)
                return Reply(200, [])
        raise AssertionError((method, path))


def throttle(store, look):
    return door.Throttle(store, check=look, pause=lambda s: None)


@pytest.fixture
def looks(monkeypatch):
    """Every password that was looked at (a scrypt run)."""
    seen, real = [], door.check_password
    monkeypatch.setattr(door, "check_password", lambda password, stored: (seen.append(password), real(password, stored))[1])
    return seen


# ---- 1. what a stranger sends is refused, never an error

MADE_UP = ("²0.a.b", "²0.a", "²³¹.a.b", "１２３４５６７８９０.a.b", "٣٣٣٣٣٣٣٣٣٣.a", "9" * 5000 + ".a.b", "9" * 5000 + ".a",
           "9999999999.a.é", "9999999999.é", "9999999999.é.é", "9999999999.\udcff.\udcff", "9999999999.\udcff", "..", ".", "",
           None, "9999999999", "9999999999.", "9999999999..", "-5.a.b", "+5.a.b", " 5.a.b", "5_0.a.b", "1e9.a.b", "x" * 70000)


def test_a_made_up_session_is_no_session_whatever_is_in_it():
    for made_up in MADE_UP:
        assert not hosted.valid_session(made_up, KEY, 1000.0), repr(made_up)[:30]
    assert hosted.valid_session(hosted.new_session(KEY, 1000.0), KEY, 1000.0)          # and a real one still is
    assert door.same("é²\udcff", "é²\udcff") and not door.same("é", "e") and not door.same("", "x")
    assert door.whole_number("0123456789") and not any(door.whole_number(t) for t in ("²", "１", "", "9" * 13, "-1", "1.0", " 1"))


def test_a_stored_hash_that_is_no_hash_opens_for_nothing():
    for stored in ("scrypt$00$é", "scrypt$é$00", "scrypt$00$zz", "scrypt$$", "scrypt$00$00$00", "é", "", None):
        assert not door.check_password(RIGHT, stored), stored
    assert not door.check_password("\udcff" * 12, HASH) and not door.check_password("x" * (door.MAX_LENGTH + 1), HASH)
    assert door.check_password(RIGHT, HASH) and not door.check_password(WRONG, HASH)


# ---- 2. the count itself (app/door.py)

def test_five_free_tries_then_a_wait_that_doubles_up_to_an_hour():
    assert (door.FREE_TRIES, door.FIRST_WAIT, door.LONGEST_WAIT, door.CEILING, door.QUIET_SECONDS) == (FREE, FIRST_WAIT, 3600, 30, 86400)
    look, clock = Look(), Clock()
    t = throttle(Shelf(), look)
    for _ in range(door.FREE_TRIES - 1):
        assert t.sign_in("a", WRONG, HASH, clock()) == (door.WRONG, 0)
    waits = []
    for _ in range(11):
        verdict, wait = t.sign_in("a", WRONG, HASH, clock())               # the fifth try, then one after every wait
        assert verdict == door.WRONG
        waits.append(wait)
        looked = look.n
        assert t.sign_in("a", WRONG, HASH, clock()) == (door.WAIT, wait)   # at once: refused
        clock.at += wait - 1
        assert t.sign_in("a", RIGHT, HASH, clock()) == (door.WAIT, 1)      # a second too early the right password is refused too
        assert look.n == looked                                            # and neither was looked at
        clock.at += 1
    assert waits == [30, 60, 120, 240, 480, 960, 1920, 3600, 3600, 3600, 3600] and look.n == door.FREE_TRIES - 1 + 11
    assert t.sign_in("a", RIGHT, HASH, clock()) == (door.OPEN, 0)          # the wait is over: the right password opens


def test_a_right_password_ends_the_count_and_each_client_has_its_own():
    look, clock = Look(), Clock()
    t = throttle(Shelf(), look)
    for _ in range(door.FREE_TRIES - 1):
        assert t.sign_in("a", WRONG, HASH, clock()) == (door.WRONG, 0)
    assert t.sign_in("a", RIGHT, HASH, clock()) == (door.OPEN, 0)
    for _ in range(door.FREE_TRIES - 1):                                   # counted from one again: eight wrong ones and no wait yet
        assert t.sign_in("a", WRONG, HASH, clock()) == (door.WRONG, 0)
    assert t.sign_in("a", WRONG, HASH, clock()) == (door.WRONG, door.FIRST_WAIT)
    assert t.sign_in("a", RIGHT, HASH, clock()) == (door.WAIT, door.FIRST_WAIT)
    assert t.sign_in("b", WRONG, HASH, clock()) == (door.WRONG, 0)         # somebody else is not held up by that
    assert t.sign_in("b", RIGHT, HASH, clock()) == (door.OPEN, 0)


def test_a_count_is_forgotten_after_a_quiet_day():
    look, clock, shelf = Look(), Clock(), Shelf()
    t = throttle(shelf, look)
    for who in ("a", "b"):
        for _ in range(door.FREE_TRIES - 1):
            assert t.sign_in(who, WRONG, HASH, clock()) == (door.WRONG, 0)
    clock.at += door.QUIET_SECONDS - 1
    assert t.sign_in("a", WRONG, HASH, clock()) == (door.WRONG, door.FIRST_WAIT)       # not quite a day: this is its fifth
    clock.at += 1
    assert t.sign_in("b", WRONG, HASH, clock()) == (door.WRONG, 0)                     # a day: this is its first again
    assert shelf.stored["clients"]["b"]["n"] == 1 and shelf.stored["clients"]["a"]["n"] == door.FREE_TRIES
    clock.at += door.QUIET_SECONDS
    assert t.sign_in("a", WRONG, HASH, clock()) == (door.WRONG, 0) and list(shelf.stored["clients"]) == ["a"]


def test_above_the_ceiling_strangers_wait_and_an_address_the_right_password_came_from_does_not():
    look, clock, shelf = Look(), Clock(), Shelf()
    t = throttle(shelf, look)
    assert t.sign_in("home", RIGHT, HASH, clock()) == (door.OPEN, 0)
    for i in range(door.CEILING):                                          # thirty addresses, one wrong try each: nobody's own limit
        clock.at += 10
        assert t.sign_in(f"stranger {i}", WRONG, HASH, clock()) == (door.WRONG, 0)
    looked, asked = look.n, shelf.reads
    left = door.HOUR - 10 * (door.CEILING - 1)                             # until the hour that began with the first of them is over
    assert t.sign_in("one more", RIGHT, HASH, clock()) == (door.WAIT, left)
    for i in range(300):                                                   # a flood from ever new addresses costs no call to the store each
        assert t.sign_in(f"flood {i}", WRONG, HASH, clock()) == (door.WAIT, left)
    assert look.n == looked and shelf.reads == asked + 1
    assert throttle(shelf, look).sign_in("one more", RIGHT, HASH, clock()) == (door.WAIT, left)     # another instance reads the same
    assert t.sign_in("home", WRONG, HASH, clock()) == (door.WRONG, 0)      # the owner at home still has the tries of that address
    assert t.sign_in("home", RIGHT, HASH, clock()) == (door.OPEN, 0) and look.n == looked + 2
    clock.at += left - 1
    assert t.sign_in("one more", RIGHT, HASH, clock()) == (door.WAIT, 1)
    clock.at += 1
    assert t.sign_in("one more", RIGHT, HASH, clock()) == (door.OPEN, 0)   # a new hour


def test_an_address_stays_known_longer_than_a_session_lasts_and_not_for_ever():
    """The day a session runs out is the day its owner has to sign in again. If the address were forgotten that same
    day, a flood that keeps the ceiling full would keep the owner out with the right password in hand."""
    assert hosted.SESSION_SECONDS == 7 * 86400 and door.KNOWN_SECONDS == 90 * 86400
    look, clock, shelf = Look(), Clock(), Shelf()
    t = throttle(shelf, look)

    def flood(name):                                                       # thirty new addresses, one wrong try each
        for i in range(door.CEILING):
            assert t.sign_in(f"{name} {i}", WRONG, HASH, clock()) == (door.WRONG, 0)

    for who in ("home", "office"):
        assert t.sign_in(who, RIGHT, HASH, clock()) == (door.OPEN, 0)
    clock.at += hosted.SESSION_SECONDS + 1                                 # the session is over
    flood("stranger")
    assert t.sign_in("one more", RIGHT, HASH, clock()) == (door.WAIT, door.HOUR)       # a stranger waits
    assert t.sign_in("home", RIGHT, HASH, clock()) == (door.OPEN, 0)       # the owner at home does not
    clock.at = T + door.KNOWN_SECONDS - 1
    flood("later")
    assert t.sign_in("office", WRONG, HASH, clock()) == (door.WRONG, 0)    # a second before its time is up: still looked at
    clock.at += 1
    assert t.sign_in("office", RIGHT, HASH, clock()) == (door.WAIT, door.HOUR - 1)     # not for ever: now it is a stranger
    assert t.sign_in("home", RIGHT, HASH, clock()) == (door.OPEN, 0)       # counted from the last right password, not the first
    assert list(shelf.stored["known"]) == ["home"]


KINDS = ["a shelf", "a folder"]


def a_store(kind: str, tmp_path: Path):
    """A place for the count: the stand-in, or the hosted app's (objects in a folder)."""
    return {"a shelf": Shelf, "a folder": lambda: hosted.DoorStore(V.DirStorage(tmp_path / "bucket"), "ledger")}[kind]()


def crowd(knock, size: int = 200) -> None:
    """`size` tries that all start at the same moment: knock(i) for each."""
    go = threading.Barrier(size)

    def one(i):
        go.wait()
        knock(i)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(size)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()


@pytest.mark.parametrize("kind", KINDS)
def test_of_two_hundred_tries_at_once_only_the_free_ones_get_a_look(kind, tmp_path):
    store = a_store(kind, tmp_path)
    look, clock, out = Look(), Clock(), []
    warm = [throttle(store, look) for _ in range(8)]                       # eight instances of the function, one count
    crowd(lambda i: out.append(warm[i % 8].sign_in("one address", WRONG, HASH, clock())))
    assert len(out) == 200 and {v for v, _ in out} <= {door.WRONG, door.WAIT}
    assert 1 <= look.n <= door.FREE_TRIES and sum(v == door.WRONG for v, _ in out) == look.n
    # whatever of the free tries the crowd left is used up one by one, and then nobody gets a look, on any instance
    after = [throttle(store, look).sign_in("one address", RIGHT if i > door.FREE_TRIES else WRONG, HASH, clock()) for i in range(door.FREE_TRIES + 3)]
    assert look.n == door.FREE_TRIES and after[-1] == (door.WAIT, door.FIRST_WAIT)


@pytest.mark.parametrize("kind", KINDS)
def test_of_two_hundred_addresses_at_once_no_more_than_the_ceiling_get_a_look(kind, tmp_path):
    store = a_store(kind, tmp_path)
    look, clock, out = Look(), Clock(), []
    warm = [throttle(store, look) for _ in range(8)]
    crowd(lambda i: out.append(warm[i % 8].sign_in(f"address {i}", WRONG, HASH, clock())))      # nobody near a limit of its own
    assert len(out) == 200 and {v for v, _ in out} <= {door.WRONG, door.WAIT}
    assert 1 <= look.n <= door.CEILING and sum(v == door.WRONG for v, _ in out) == look.n
    assert store.read()[0]["all"]["n"] == look.n                           # every look has its line, and no line is lost
    # whatever the crowd left below the ceiling is used up one by one, and then no new address gets a look, on any instance
    for i in range(door.CEILING):
        throttle(store, look).sign_in(f"later {i}", WRONG, HASH, clock())
    assert look.n == door.CEILING and throttle(store, look).sign_in("one more", RIGHT, HASH, clock()) == (door.WAIT, door.HOUR)


def test_when_the_count_cannot_be_kept_nobody_is_signed_in_and_nothing_is_looked_at():
    look, clock, shelf = Look(), Clock(), Shelf()
    t = throttle(shelf, look)
    for broken in ("read", "write"):
        shelf.broken = broken
        assert t.sign_in("a", RIGHT, HASH, clock()) == (door.CLOSED, 0) and look.n == 0
        assert t.problem == "RuntimeError: the storage could not be reached"
    shelf.broken, asked = "lost", shelf.reads                              # others keep writing first: no line of its own, no look
    assert t.sign_in("a", RIGHT, HASH, clock()) == (door.WAIT, door.BUSY_SECONDS) and look.n == 0
    assert shelf.reads == asked + door.WRITE_TRIES
    shelf.broken = None
    assert t.sign_in("a", RIGHT, HASH, clock()) == (door.OPEN, 0) and look.n == 1 and shelf.stored["clients"] == {}

    def right_and_then_the_store_goes(password, stored):
        shelf.broken = "read"
        return True

    late = door.Throttle(shelf, check=right_and_then_the_store_goes, pause=lambda s: None)
    assert late.sign_in("a", RIGHT, HASH, clock()) == (door.OPEN, 0)       # counted and right: the door opens; the count runs out by itself


def test_what_cannot_be_the_password_is_neither_counted_nor_looked_at():
    look, shelf = Look(), Shelf()
    t = throttle(shelf, look)
    for password in ("", "x" * (door.MAX_LENGTH + 1)):
        assert t.sign_in("a", password, HASH, T) == (door.WRONG, 0)
    assert (shelf.reads, shelf.writes, look.n) == (0, 0, 0)


def test_a_warm_instance_does_not_ask_the_store_again_for_a_wait_it_has_seen():
    look, clock, shelf = Look(), Clock(), Shelf()
    t = throttle(shelf, look)
    for _ in range(door.FREE_TRIES):
        t.sign_in("a", WRONG, HASH, clock())
    asked = (shelf.reads, shelf.writes)
    for _ in range(500):                                                   # a flood of tries that are refused anyway
        assert t.sign_in("a", WRONG, HASH, clock()) == (door.WAIT, door.FIRST_WAIT)
    assert (shelf.reads, shelf.writes) == asked and look.n == door.FREE_TRIES
    cold = throttle(shelf, look)                                           # an instance that has seen nothing yet reads once
    for _ in range(500):
        assert cold.sign_in("a", WRONG, HASH, clock()) == (door.WAIT, door.FIRST_WAIT)
    assert (shelf.reads, shelf.writes) == (asked[0] + 1, asked[1]) and look.n == door.FREE_TRIES


def test_the_owner_can_clear_a_wait_by_hand_and_an_instance_believes_its_own_memory_a_minute_at_most():
    held = {"v": 1, "clients": {"a": {"n": 12, "at": T, "until": T + 3000}}, "all": {"n": 12, "since": T}, "known": {}}
    look, clock, shelf = Look(), Clock(), Shelf(held)
    t = throttle(shelf, look)
    assert t.sign_in("a", RIGHT, HASH, clock()) == (door.WAIT, 3000)
    shelf.stored = {}                                                      # the row or the objects deleted in Supabase
    assert throttle(shelf, look).sign_in("b", RIGHT, HASH, clock()) == (door.OPEN, 0)
    clock.at += door.TRUST_SECONDS - 1
    assert t.sign_in("a", RIGHT, HASH, clock())[0] == door.WAIT            # this instance saw the wait less than a minute ago
    clock.at += 1
    assert t.sign_in("a", RIGHT, HASH, clock()) == (door.OPEN, 0)          # now it reads again


@pytest.mark.parametrize("stored", [
    {}, [], "text", 7, {"v": 2, "clients": {"a": {"n": 99, "at": T, "until": T + 3000}}},
    {"v": 1, "clients": "x", "all": [], "known": 7},
    {"v": 1, "clients": {"a": {"n": "many"}, "b": None, "c": {"n": 3, "at": "then", "until": 0}, "d": {"n": 9, "at": T, "until": float("nan")}},
     "all": {"n": float("nan"), "since": T}, "known": {"a": None, "b": float("inf")}},
    {"v": 1, "clients": {"a": {"n": 900, "at": T + 10 ** 9, "until": T + 10 ** 9}}, "all": {"n": 10 ** 9, "since": T + 10 ** 9}, "known": {}},
])
def test_a_count_this_code_did_not_write_is_no_count_and_the_door_still_works(stored):
    """Nothing stored yet (the first sign-in after a deployment), another version's layout, a row edited by hand,
    times from a clock that was years ahead."""
    shelf = Shelf(stored)
    assert throttle(shelf, Look()).sign_in("a", RIGHT, HASH, T) == (door.OPEN, 0)
    assert shelf.stored["v"] == door.VERSION and shelf.stored["clients"] == {} and list(shelf.stored["known"]) == ["a"]


def test_no_stored_time_keeps_anybody_out_longer_than_the_longest_wait():
    far = T + 10 ** 9
    stored = {"v": 1, "clients": {"a": {"n": 900, "at": T, "until": far}}, "all": {"n": 10 ** 9, "since": T}, "known": {}}
    look, shelf = Look(), Shelf(stored)
    assert throttle(shelf, look).sign_in("a", RIGHT, HASH, T) == (door.WAIT, door.LONGEST_WAIT)
    assert throttle(shelf, look).sign_in("b", RIGHT, HASH, T) == (door.WAIT, door.HOUR) and look.n == 0
    for who in ("a", "b"):
        assert throttle(shelf, look).sign_in(who, RIGHT, HASH, T + door.LONGEST_WAIT) == (door.OPEN, 0)


def test_the_count_stays_small_the_longest_quiet_go_first():
    many = {f"c{i:03d}": {"n": 1, "at": T - 1000 + i, "until": 0} for i in range(door.MAX_CLIENTS + 100)}
    look, shelf = Look(), Shelf({"v": 1, "clients": many, "all": {"n": 3, "since": T - 1000}, "known": {}})
    t = throttle(shelf, look)
    assert t.sign_in("new", WRONG, HASH, T) == (door.WRONG, 0)
    kept = shelf.stored["clients"]
    assert len(kept) == door.MAX_CLIENTS + 1 and "new" in kept and min(k for k in kept if k != "new") == "c100"
    for i in range(door.KNOWN + 2):                                        # the right password from ever new addresses
        assert t.sign_in(f"home {i}", RIGHT, HASH, T + i) == (door.OPEN, 0)
    assert sorted(shelf.stored["known"]) == [f"home {i}" for i in range(2, door.KNOWN + 2)]      # the few it last came from


def test_a_client_is_the_address_vercel_saw_and_only_its_keyed_hash_is_kept():
    def c(value, key=KEY, name="x-forwarded-for"):
        return door.client({name: value}, key)

    a = c(HOME)
    assert re.fullmatch(r"[0-9a-f]{16}", a) and a == c(f" {HOME} ") == c(f"{ELSEWHERE}, {HOME}")     # of a list, what the nearest machine added
    assert a != c(ELSEWHERE) and a != c(HOME, "other" * 13)                                          # keyed: another key, another name
    assert c("2001:db8:1:2:aaaa::1") == c("2001:db8:1:2:bbbb::2") != c("2001:db8:1:3::1")            # one visitor has a whole /64
    assert c("::ffff:" + HOME) == a
    assert door.client({"x-real-ip": HOME}, KEY) == a == door.client({"x-vercel-forwarded-for": HOME}, KEY)
    assert door.client({}, KEY) == c("") == c(None) != a                                             # no such header: everybody is one client
    message = email.message_from_string(f"X-Forwarded-For: {HOME}\nX-Real-Ip: {ELSEWHERE}\n\n", _class=http.client.HTTPMessage)
    assert door.client(message, KEY) == a                                                            # as a request really carries it
    twice = email.message_from_string(f"X-Forwarded-For: {ELSEWHERE}\nX-Forwarded-For: {HOME}\n\n", _class=http.client.HTTPMessage)
    assert door.client(twice, KEY) == a == c(f"{ELSEWHERE}, {HOME}, ,")                              # the name twice: still the last one said
    # a port is the sender's and changes with every request, brackets are spelling: neither makes another client
    assert c(f"{HOME}:4711") == c(f"{HOME}:52100") == c(f"[{HOME}]") == c(f"[::ffff:{HOME}]:443") == a
    assert c("[2001:db8:1:2::9]:443") == c("[2001:db8:1:2::9]") == c("2001:db8:1:2:aaaa::1") != c("[2001:db8:1:3::9]:443")
    assert c(f"{ELSEWHERE}:4711") == c(ELSEWHERE) != a
    for text in (f"{HOME}:x", f"{HOME}:", f"[{HOME}", f"[{HOME}]x", f"{HOME}:1:2"):               # what only looks like it stays what it says
        assert c(text) != a, text
    assert c("a.example:80") != c("a.example:81")                                                    # no address inside: nothing is cut off
    for odd in ("é" * 40, "9" * 5000, "\udcff", ",,,", "not an address", "[::1]"):                   # counted under what it says, never an error
        assert re.fullmatch(r"[0-9a-f]{16}", c(odd))


def test_a_wait_is_said_in_words():
    said = [door.how_long(s) for s in (1, 3, 30, 89, 90, 120, 121, 3540, 3541, 3600)]
    assert said == ["1 second", "3 seconds", "30 seconds", "89 seconds", "2 minutes", "2 minutes", "3 minutes", "59 minutes", "an hour", "an hour"]


# ---- where the door keeps its count

@pytest.fixture(params=["a folder", "Supabase Storage"])
def storage(request, tmp_path):
    if request.param == "a folder":
        return V.DirStorage(tmp_path / "bucket")
    return V.Storage("https://p.supabase.co", "sb_secret_x", "box", Bucket())


def test_the_hosted_count_is_kept_beside_the_versions_and_each_number_is_written_by_one_writer(storage):
    one, two = hosted.DoorStore(storage, "ledger"), hosted.DoorStore(storage, "ledger")
    assert one.read() == ({}, 0) and two.read() == ({}, 0)                 # the first sign-in after the deployment: nothing is there yet
    assert one.write({"v": 1, "by": "one"}, 0) and not two.write({"v": 1, "by": "two"}, 0)      # both read "nothing": one writes
    assert two.read() == ({"v": 1, "by": "one"}, 1) and storage.names("ledger/door") == ["00000001"]
    assert storage.get("ledger/door/00000001") == b'{"v":1,"by":"one"}'    # plain and small: there is nothing of the ledger to hide in it
    for n in range(1, 40):
        assert one.write({"v": 1, "n": n}, n)
    names = storage.names("ledger/door")
    assert names[-1] == "00000040" and len(names) <= one.KEEP + one.SWEEP and one.read() == ({"v": 1, "n": 39}, 40)   # old ones are cleared away
    # A sign-in that read number 2 long ago: the number after it was cleared away and is free again, but it is not the
    # next count. It is not taken as written (no look at a password for it), and nothing of it stays.
    assert not two.write({"v": 1, "by": "late"}, 2) and storage.names("ledger/door") == names
    assert storage.put("ledger/door/00000002", b"{}")                      # nor when its own number is still lying there, far behind the newest
    assert not two.write({"v": 1, "by": "late"}, 2) and storage.names("ledger/door") == ["00000002"] + names
    assert storage.names("ledger/v") == [] and storage.get("ledger/lock") is None      # the versions and the lock are not touched


def test_the_hosted_count_survives_what_it_did_not_write_and_being_emptied_by_hand(storage):
    s = hosted.DoorStore(storage, "ledger")
    assert s.write({"v": 1}, 0) and storage.put("ledger/door/00000002", b"not a count") and storage.put("ledger/door/notes.txt", b"x")
    assert s.read() == ({}, 2)                                             # the newest is no count: a new one starts after it
    assert s.write({"v": 1, "n": 3}, 2) and s.read() == ({"v": 1, "n": 3}, 3)
    assert storage.put("ledger/door/12", b"{}") and storage.put("ledger/door/000000000099", b"{}")       # numbers, not written the door's way
    assert s.read() == ({"v": 1, "n": 3}, 3)                               # so they are not the door's, and do not jam the count
    assert storage.put("ledger/door/00000004", b"") and s.read() == ({}, 4)             # nor is an empty one, and it does not jam the door
    assert throttle(s, Look()).sign_in("a", RIGHT, HASH, T) == (door.OPEN, 0)
    storage.delete([f"ledger/door/{n}" for n in storage.names("ledger/door")])          # the owner empties the folder to clear a wait
    assert s.read() == ({}, 0) and throttle(s, Look()).sign_in("a", RIGHT, HASH, T) == (door.OPEN, 0)
    assert storage.names("ledger/door") == ["00000001", "00000002"]        # the try, and the end of its count


def test_the_door_keeps_its_count_beside_the_vault_and_knows_nothing_of_the_ledger(tmp_path):
    front = hosted.from_env(tmp_path, {"SUPABASE_URL": "https://p.supabase.co", "SUPABASE_SECRET_KEY": "sb_secret_x", "VAULT_KEY": V.new_key()})
    store = front.throttle.store                                           # on the server: the vault's own bucket, beside its versions
    assert isinstance(store, hosted.DoorStore) and store.storage is front.working.vault.storage and store.folder == "ledger/door"
    assert "door" not in " ".join(V.FILES + V.FOLDERS)                     # and no part of the bundle
    build = load("deploy/app/build.py", "door_app_build")
    assert "app/door.py" in build.files()
    code = (ROOT / "app" / "door.py").read_text()                          # the count itself knows no ledger and no storage
    assert not re.search(r"^\s*(from|import) (tools|app|local_cfo|\.)", code, re.M) and "requests" not in code


# ---- the hosted app's door, end to end

@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    """The hosted app's preview, made once for this file: the synthetic demo ledger in a vault in a folder."""
    return app_preview.make(tmp_path_factory.mktemp("door"))


class App:
    """The hosted front on the demo ledger, on a clock the test sets, answering on a port of this machine."""

    def __init__(self, vault, tmp: Path):
        shutil.rmtree(vault.storage.folder / vault.prefix / "door", ignore_errors=True)        # every test starts without a count
        self.vault, self.clock, self.door = vault, Clock(), f"{vault.prefix}/door"
        self.front = hosted.Hosted(hosted.Working(vault, tmp / "work"), HASH, KEY, secure=False, clock=self.clock, pause=lambda s: None)
        self.httpd = app_preview.serve(self.front, 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def sign_in(self, password, address=HOME, session=None, **headers):
        return (session or requests).post(self.base + "/login", data={"password": password}, allow_redirects=False,
                                          headers={"X-Forwarded-For": address, **headers})

    def counted(self) -> list[str]:
        return self.vault.storage.names(self.door)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def app(demo, tmp_path):
    a = App(demo.working.vault, tmp_path)
    yield a
    a.close()


def test_a_made_up_cookie_or_token_is_refused_by_the_hosted_app_never_an_error(app):
    for made_up in ("²0.a.b", "²³¹.a.b", "9999999999.abcd.é", "9999999999.é.abcd", "9" * 5000 + ".a.b", "..", "9999999999..", ".a.", "x"):
        cookie = {"Cookie": f"{hosted.COOKIE}={made_up}"}
        r = requests.get(app.base + "/api/state", headers=cookie)
        assert r.status_code == 401 and r.json()["error"].startswith("signed out"), made_up[:20]
        r = requests.get(app.base + "/", headers=cookie)
        assert r.status_code == 200 and 'name="password"' in r.text and "TOKEN" not in r.text, made_up[:20]
        assert requests.post(app.base + "/api/action", data="{}", headers=cookie).status_code == 401, made_up[:20]
    owner = requests.Session()
    assert app.sign_in(RIGHT, session=owner).status_code == 303
    goal = json.dumps({"action": "goal_set", "preview": True, "args": {"name": "Buffer", "amount": "1000", "date": "2030-01-01"}})
    for token in ("é" * 40, "²" * 40, "\xff", "", "0" * 40, "x" * 5000):   # signed in, with a page token that is none
        r = owner.post(app.base + "/api/action", data=goal, headers={"X-App-Token": token, "Content-Type": "application/json"})
        assert r.status_code == 403 and "token" in r.json()["error"], token[:10]
    for address in ("é" * 60, "9" * 5000, ",,,", "[::1"):                  # an address that is none: a wrong try like any other
        assert app.sign_in(WRONG, address=address).status_code == 401, address[:10]
    r = requests.post(app.base + "/login", data=b"password=%ff%fe%00%ED%B3%BF&password=\xff", allow_redirects=False,
                      headers={"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": "192.0.2.1"})
    assert r.status_code == 401 and "not the password" in r.text           # and so is a password that is no text


def test_the_hosted_app_makes_a_client_wait_after_five_wrong_tries_whatever_it_sends_then(app, looks):
    for _ in range(FREE - 1):
        r = app.sign_in(WRONG)
        assert r.status_code == 401 and "not the password" in r.text and "possible in" not in r.text and "Set-Cookie" not in r.headers
    r = app.sign_in(WRONG)
    assert r.status_code == 401 and "The next try is possible in 30 seconds." in r.text
    r = app.sign_in(WRONG)
    assert r.status_code == 429 and r.headers["Retry-After"] == "30" and "possible in 30 seconds" in r.text and 'name="password"' in r.text
    r = app.sign_in(RIGHT)                                                 # the right password does not help while the wait lasts
    assert r.status_code == 429 and "Set-Cookie" not in r.headers and len(looks) == FREE
    assert app.sign_in(WRONG, address=ELSEWHERE).status_code == 401        # another address has its own count
    app.clock.at += FIRST_WAIT - 1
    assert app.sign_in(RIGHT).headers["Retry-After"] == "1"
    app.clock.at += 1
    r = app.sign_in(RIGHT)
    assert r.status_code == 303 and hosted.COOKIE in r.headers["Set-Cookie"] and len(looks) == FREE + 2
    for _ in range(FREE - 1):                                   # its count is over: four more wrong tries and no wait
        r = app.sign_in(WRONG)
        assert r.status_code == 401 and "possible in" not in r.text
    # what was written down: beside the versions, numbers and hashes only
    names = app.counted()
    assert names and all(re.fullmatch(r"\d{8}", n) for n in names)
    text = b"".join(app.vault.storage.get(f"{app.door}/{n}") for n in names).decode()
    assert not any(word in text for word in (HOME, ELSEWHERE, RIGHT, WRONG, KEY))
    last = json.loads(app.vault.storage.get(f"{app.door}/{names[-1]}"))
    assert last["clients"][door.client({"x-forwarded-for": HOME}, KEY)]["n"] == FREE - 1 and len(last["known"]) == 1
    assert app.vault.versions() == [1]                                     # no version of the ledger was made of any of it


def test_of_forty_guesses_sent_to_the_hosted_app_at_once_only_the_free_ones_are_looked_at(app, looks):
    """The scenario itself: a word list sent in parallel. Each look is a scrypt run; there are five, not forty."""
    app.httpd.socket.listen(128)                                           # room for all of them to knock at the same moment
    answers = []
    crowd(lambda i: answers.append(app.sign_in(f"a guess from a word list {i}").status_code), 40)
    assert len(answers) == 40 and set(answers) <= {401, 429}
    assert 1 <= len(looks) <= FREE and answers.count(401) == len(looks)    # a refusal without a look is a 429, never a 401
    for _ in range(FREE):                                                  # whatever the crowd left of the free tries
        app.sign_in(WRONG)
    r = app.sign_in(RIGHT)
    assert r.status_code == 429 and "Set-Cookie" not in r.headers and len(looks) == FREE


def test_a_visitor_who_is_signed_in_never_meets_the_count(app, looks):
    owner, here = requests.Session(), {"X-Forwarded-For": HOME}
    assert app.sign_in(RIGHT, session=owner).status_code == 303
    for _ in range(FREE):                                       # somebody at the same address guesses until it has to wait
        assert app.sign_in(WRONG).status_code == 401
    assert app.sign_in(RIGHT).status_code == 429
    looked, counted = len(looks), app.counted()
    page = owner.get(app.base + "/", headers=here)
    token = re.search(r'const TOKEN = "([0-9a-f]{40})";', page.text).group(1)
    r = owner.get(app.base + "/api/state", headers={"X-App-Token": token, **here})
    assert page.status_code == 200 and r.status_code == 200 and r.json()["ok"]
    r = app.sign_in("whatever an old tab still held", session=owner)       # the sign-in form sent again while signed in
    assert r.status_code == 303 and r.headers["Location"] == "/" and "Set-Cookie" not in r.headers
    assert len(looks) == looked and app.counted() == counted               # nothing looked at, nothing counted


def test_the_hosted_app_signs_nobody_in_when_the_count_cannot_be_kept(app, looks, monkeypatch, tmp_path):
    def down(*args, **kwargs):
        raise V.VaultError("the storage could not be reached (ConnectionError)")

    for broken in ("names", "put"):                                        # the count cannot be read; it cannot be written
        with monkeypatch.context() as m:
            m.setattr(app.vault.storage, broken, down)
            r = app.sign_in(RIGHT)
            assert r.status_code == 503 and "Try again later" in r.text and 'name="password"' in r.text, broken
            assert "Set-Cookie" not in r.headers and looks == [], broken
    r = app.sign_in(RIGHT)
    assert r.status_code == 303 and looks == [RIGHT]                       # the storage is back
    bare = hosted.Hosted(hosted.Working(None, tmp_path / "none"), HASH, KEY, secure=False)      # a front with no place for a count at all
    httpd = app_preview.serve(bare, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        r = requests.post(f"http://127.0.0.1:{httpd.server_address[1]}/login", data={"password": RIGHT}, allow_redirects=False)
        assert r.status_code == 503 and "Set-Cookie" not in r.headers and looks == [RIGHT]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_owners_own_check_is_a_counted_try_and_is_told_what_the_door_said(app, looks, monkeypatch, tmp_path):
    """`deploy/app/set_up.py verify` signs in like anybody else, so the door counts it. When the door makes it wait or
    cannot count, the check has to say that, not the words for a wrong password. The real check against the real door."""
    set_up = load("deploy/app/set_up.py", "door_set_up")

    def check(password):
        return set_up.verify(app.base, password, hosts=tmp_path / "no-list-needed.txt")
    for _ in range(FREE):
        out = check(WRONG)
        assert out["closed_without_password"] and out["signed_in"] is False and out["error"] == "the sign-in was not accepted: HTTP 401"
    out = check(RIGHT)                                                     # the right password, while the address waits
    assert out["ok"] is False and out["signed_in"] is False and len(looks) == FREE
    assert "this address has to wait 30 seconds (HTTP 429)" in out["error"] and "not looked at" in out["error"]
    app.clock.at += FIRST_WAIT - 1
    assert "has to wait 1 second (HTTP 429)" in check(RIGHT)["error"]
    app.clock.at += 1

    def down(*args, **kwargs):
        raise V.VaultError("the storage could not be reached (ConnectionError)")
    with monkeypatch.context() as m:
        m.setattr(app.vault.storage, "put", down)
        out = check(RIGHT)
        assert out["closed_without_password"] and out["signed_in"] is False and len(looks) == FREE
        assert "could not keep its count of sign-in tries" in out["error"] and "HTTP 503" in out["error"]
    out = check(RIGHT)
    assert out["signed_in"] and out["page"] and "error" not in out and len(looks) == FREE + 1 and RIGHT not in json.dumps(out)


def test_another_site_cannot_spend_a_visitors_tries_at_the_hosted_app(app, looks):
    for site in ("cross-site", "same-site"):                               # a form on somebody else's page, sent by the visitor's browser
        r = app.sign_in(RIGHT, **{"Sec-Fetch-Site": site})
        assert r.status_code == 403 and 'name="password"' in r.text and "Set-Cookie" not in r.headers, site
    assert looks == [] and app.counted() == []                             # nothing looked at, nothing counted
    for site in ("same-origin", "none"):                                   # the page's own form; the visitor's own doing
        assert app.sign_in(RIGHT, **{"Sec-Fetch-Site": site}).status_code == 303, site


def test_a_password_sent_long_after_its_headers_is_judged_by_the_time_it_came(app, looks):
    """The headers of a request and its body can lie minutes apart. Judged by the time of the headers, such a try
    lies behind the count's own times: it would not believe the count (door.SKEW), get a look although its address
    has to wait, and write an emptied count over everybody's."""
    asked, real = threading.Event(), app.front.clock
    app.front.clock = lambda: (asked.set(), real())[1]
    form = ("password=" + RIGHT).encode()
    conn = http.client.HTTPConnection("127.0.0.1", app.httpd.server_address[1], timeout=20)
    conn.putrequest("POST", "/login")
    for name, value in (("X-Forwarded-For", HOME), ("Content-Type", "application/x-www-form-urlencoded"), ("Content-Length", str(len(form)))):
        conn.putheader(name, value)
    conn.endheaders()                                                      # the headers are there, the password is not
    asked.wait(5)                                                          # the front has looked at the clock, if it does so this early
    app.clock.at += door.SKEW + 1
    home, elsewhere = (door.client({"x-forwarded-for": address}, KEY) for address in (HOME, ELSEWHERE))
    other = door.Throttle(hosted.DoorStore(app.vault.storage, app.vault.prefix), pause=lambda s: None)     # another instance, meanwhile
    assert other.sign_in(elsewhere, WRONG, HASH, app.clock()) == (door.WRONG, 0)
    for _ in range(FREE - 1):
        assert other.sign_in(home, WRONG, HASH, app.clock()) == (door.WRONG, 0)
    assert other.sign_in(home, WRONG, HASH, app.clock()) == (door.WRONG, FIRST_WAIT)   # this address has to wait now
    conn.send(form)
    r = conn.getresponse()
    r.read()
    conn.close()
    assert r.status == 429 and r.getheader("Retry-After") == str(FIRST_WAIT) and r.getheader("Set-Cookie") is None
    assert looks == [WRONG] * (FREE + 1)                                   # the right password that came late was not looked at
    last = json.loads(app.vault.storage.get(f"{app.door}/{app.counted()[-1]}"))
    assert last["clients"][home]["n"] == FREE and last["clients"][elsewhere]["n"] == 1 and last["all"]["n"] == FREE + 1


def test_the_preview_counts_its_tries_without_anything_real(demo):
    """The preview on the Mac keeps the count in a folder, as preview.py makes it."""
    store = demo.throttle.store
    assert isinstance(store, hosted.DoorStore) and isinstance(store.storage, V.DirStorage) and store.folder == "demo/door"
