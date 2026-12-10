"""The vault's lock: when it counts and when it was left behind, and what the hosted app and the daily job do
around it. Also here: the files tools/cloud_ledger.py writes are the owner's alone before anything is in them.

Folders stand in for the bucket, a stand-in answers for Supabase and a made-up file for .env: no key, no network,
nothing real. The hosted app runs on the synthetic demo ledger, as in tests/test_hosted.py."""
from __future__ import annotations

import calendar
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.test_cloud_ledger import Pair, ledger, value      # a Mac's data folder next to a vault in a folder
from tests.test_hosted import Visitor, preview               # signing in to the hosted front, and the demo ledger behind it
from tools import cloud_ledger as CL
from tools.lib import db, output_delivery as delivery
from tools.lib import vault as V

JOB = "the daily job on the Mac"
T = float(calendar.timegm((2030, 1, 15, 7, 0, 30)))          # 07:00:30 UTC on a day that is not today
DAY = 86400


# ---- when a lock counts (tools/lib/vault.py), in a folder and in Supabase Storage alike

class Reply:
    def __init__(self, status, body=None, content=b""):
        self.status_code, self._body, self.content = status, body, content
        self.text = json.dumps(body) if body is not None else ""

    def json(self):
        return self._body


class Bucket:
    """Answers the way Supabase Storage does to what the lock asks of it: write once, read, delete."""

    def __init__(self):
        self.objects = {}

    def __call__(self, method, url, headers=None, data=None, json=None, timeout=None):
        assert url.startswith("https://p.supabase.co/storage/v1/object/box") and headers["Authorization"] == "Bearer sb_secret_x"
        name = url.split("/object/box", 1)[1].lstrip("/")
        if method == "POST" and name in self.objects:
            return Reply(400, {"statusCode": "409", "error": "Duplicate", "message": "The resource already exists"})
        if method == "POST":
            assert headers["x-upsert"] == "false"
            self.objects[name] = data
            return Reply(200, {"Key": name})
        if method == "GET" and name not in self.objects:
            return Reply(400, {"statusCode": "404", "error": "not_found"})
        if method == "GET":
            return Reply(200, content=self.objects[name])
        assert method == "DELETE"
        for path in json["prefixes"]:
            self.objects.pop(path, None)
        return Reply(200, [])


@pytest.fixture(params=["a folder", "Supabase"])
def vault(request, tmp_path):
    storage = (V.DirStorage(tmp_path / "bucket") if request.param == "a folder"
               else V.Storage("https://p.supabase.co", "sb_secret_x", "box", Bucket()))
    return V.Vault(storage, V.read_key(V.new_key()), "ledger")


def plant(v: V.Vault, raw: bytes) -> None:
    """Put these bytes where the lock is, whatever was there."""
    v.storage.delete([f"{v.prefix}/lock"])
    assert v.storage.put(f"{v.prefix}/lock", raw)


def test_a_lock_counts_from_a_little_before_its_time_until_half_an_hour_after_it(vault):
    assert vault.lock(JOB, now=T)
    assert vault.lock_info(now=T) == {"holder": JOB, "at": T}                       # fresh
    assert vault.lock_info(now=T + V.LOCK_SECONDS - 1)["holder"] == JOB
    assert vault.lock_info(now=T + V.LOCK_SECONDS) is None                          # too old: left behind
    assert vault.lock_info(now=T - 120)["holder"] == JOB                            # the clock that asks is two minutes behind
    assert vault.lock_info(now=T - DAY) is None                                     # the clock that took it was a day ahead
    assert vault.lock_info(now=T - V.LOCK_SKEW)["holder"] == JOB
    assert vault.lock_info(now=T - V.LOCK_SKEW - 1) is None                         # further ahead than two clocks differ
    assert 0 < V.LOCK_SKEW <= 600 < V.LOCK_SECONDS                                  # the allowance is a small one
    # what comes back is who and when, whatever else the object holds
    plant(vault, json.dumps({"at": T, "holder": "j" * 500, "more": ["text"]}).encode())
    assert vault.lock_info(now=T) == {"holder": "j" * 80, "at": T}
    plant(vault, json.dumps({"at": str(T)}).encode())
    assert vault.lock_info(now=T) == {"holder": "someone", "at": T}


def test_a_lock_that_a_wrong_clock_left_behind_is_taken_over(vault):
    """The Mac's clock was a day ahead when the job took the lock, and the job was killed before it gave it back."""
    assert vault.lock(JOB, now=T + DAY)
    assert not vault.lock("someone else", now=T + DAY + 60)                         # by that same clock a lock like any other
    assert vault.lock("the next job", now=T)                                        # by a right clock it was left behind
    assert vault.lock_info(now=T) == {"holder": "the next job", "at": T}
    assert not vault.lock("a third", now=T - 120)                                   # a clock a little behind takes no fresh lock
    assert not vault.lock("a third", now=T + V.LOCK_SECONDS - 1)
    assert vault.lock_info(now=T + 1)["holder"] == "the next job"
    assert vault.lock("a third", now=T + V.LOCK_SECONDS)                            # and an old one goes as it always did
    vault.unlock()
    assert vault.lock_info(now=T + V.LOCK_SECONDS) is None


def test_time_zero_is_a_time_like_any_other(vault):
    assert vault.lock(JOB, now=0.0)
    assert json.loads(vault.storage.get("ledger/lock"))["at"] == 0.0                # and not the real time in its place
    assert vault.lock_info(now=0.0) == {"holder": JOB, "at": 0.0}
    assert not vault.lock("someone else", now=0.0)
    assert vault.lock_info(now=float(V.LOCK_SECONDS)) is None


def test_a_lock_whose_time_is_no_time_holds_nothing(vault):
    odd = ['{"holder": "x", "at": Infinity}', '{"holder": "x", "at": -Infinity}', '{"holder": "x", "at": NaN}',
           '{"holder": "x", "at": 1e999}', '{"holder": "x", "at": 1' + "0" * 400 + "}", '{"holder": "x", "at": "soon"}',
           '{"holder": "x", "at": null}', '{"holder": "x"}', "[1, 2]", '"at"', "7", "not json", "",
           "[" * 100_000, '{"holder": "x", "at": ' + "[" * 100_000 + "]" * 100_000 + "}"]   # nested deeper than can be read
    for raw in [o.encode() for o in odd] + [b"\xff\xfe"]:
        plant(vault, raw)
        assert vault.lock_info(now=T) is None, raw[:40]
        assert vault.lock(JOB, now=T), raw[:40]                                     # so it is taken over, not waited for
        assert vault.lock_info(now=T) == {"holder": JOB, "at": T}


# ---- the hosted app (app/hosted.py): the lock is looked at again at the moment a change would be stored

class Clock:
    """The time the test says it is. Far from the real time: a lock judged by the real clock would not count."""

    def __init__(self, at: float):
        self.at = at

    def __call__(self) -> float:
        return self.at


class Site:
    """The hosted front on the demo ledger, built as tests/test_hosted.py builds it, on a clock the test sets."""

    def __init__(self, tmp: Path):
        self.tmp, self.clock = tmp, Clock(T)
        self.front = preview.make(tmp, pause=lambda s: None, clock=self.clock)
        self.vault = self.front.working.vault
        self.httpd = preview.serve(self.front, 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    @contextmanager
    def posts(self, work):
        """While this holds, `work(app, h, folder)` stands where a request that may change something is handed to
        the app; `app()` is the app doing that request. Whatever lock `work` took is given back at the end."""
        real = self.front._hand_over

        def hand_over(h, method, folder, token, body=None, out=None):
            if method != "POST":
                return real(h, method, folder, token, body, out)
            return work(lambda: real(h, method, folder, token, body, out), h, folder)

        self.front._hand_over = hand_over
        try:
            yield
        finally:
            del self.front._hand_over
            self.vault.unlock()

    def job_begins(self) -> None:
        """The Mac's daily job takes the lock, by a clock that agrees with the server's."""
        assert self.vault.lock(JOB, now=self.clock())

    def newest(self) -> Path:
        out = self.tmp / f"look-{self.vault.latest()}-{len(list(self.tmp.iterdir()))}"
        V.unpack(self.vault.fetch(self.vault.latest()), out)
        return out

    def elsewhere(self, change) -> None:
        """Someone else stores the next version: the newest one with `change(folder)` done to it."""
        latest, other = self.vault.latest(), self.newest()
        change(other)
        assert self.vault.store(latest + 1, V.pack(other))

    @contextmanager
    def when_a_store_loses(self, then):
        """While this holds, `then()` is called right after a store that lost to a version someone else wrote first."""
        real = self.vault.store

        def store(version, plain):
            won = real(version, plain)
            if not won:
                then()
            return won

        self.vault.store = store
        try:
            yield
        finally:
            del self.vault.store


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    s = Site(tmp_path_factory.mktemp("lock-site"))
    yield s
    s.close()


TURN = "20300115T070030-0a1b2c3d.json"
ANSWER = [{"event": "text", "value": "Hello"}, {"event": "done", "value": {"ok": True, "answer": "Hello"}}]


def answer(h, folder: Path, text: str = '{"turns": 1}') -> None:
    """What a turn with the model leaves behind: its conversation file, and an answer that went out as events."""
    (folder / "conversations").mkdir(exist_ok=True)
    (folder / "conversations" / TURN).write_text(text)
    h.send_response(200)
    h.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    h.end_headers()
    h.wfile.write("".join(json.dumps(e) + "\n" for e in ANSWER).encode())


def new_table(folder: Path, name: str) -> None:
    """A change to the ledger in `folder`: one more table, with nothing in it."""
    c = sqlite3.connect(folder / "ledger.db")
    c.execute(f"create table {name}(x)")
    c.commit()
    c.close()


def tables(folder: Path) -> set[str]:
    c = sqlite3.connect(folder / "ledger.db")
    try:
        return {row[0] for row in c.execute("select name from sqlite_master where type = 'table'")}
    finally:
        c.close()


def ask(v: Visitor, stream: bool = True) -> list[dict]:
    r = v.post("/api/ask", {"question": "How am I doing?", "stream": stream})
    assert r.status_code == 200, r.text
    return [json.loads(line) for line in r.text.splitlines() if line.strip()]


def budget(v: Visitor, monthly: str) -> dict:
    return {"action": "budget_set", "args": {"category": v.get("/api/state").json()["expense_categories"][0], "monthly": monthly}}


def test_a_change_is_not_stored_when_the_job_took_the_lock_while_it_was_being_done(site):
    """An import on the phone is let in at 06:59:58, the job takes the lock at 07:00:00, the import is done at 07:00:20."""
    v = Visitor(site, True)
    change, before, done = budget(v, "432"), site.vault.versions(), []

    def work(app, h, folder):
        app()                                                                       # the app does it, on its own copy
        done.append(V.manifest(folder) != site.front.working.base(before[-1]))      # and that copy holds the change
        site.job_begins()                                                           # only now is the lock there

    with site.posts(work):
        r = v.post("/api/action", change)
        assert r.status_code == 409 and r.json()["ok"] is False
        assert "daily job" in r.json()["error"] and "since 07:00 UTC" in r.json()["error"]
        assert site.vault.versions() == before                                      # nothing was stored
        assert done == [True]                                                       # it was done once, and not tried again
    assert site.front.working.current(fresh=True)[0] == before[-1]
    r = v.post("/api/action", change)                                               # the job is done: now it goes through
    assert r.status_code == 200 and r.json()["ok"] and site.vault.versions() == before + [before[-1] + 1]


def test_a_turn_is_stored_under_the_lock_only_when_it_added_to_the_conversations_alone(site):
    """The answer is on the page already. The job puts a new conversation together with its own without asking
    (tests/test_cloud_ledger.py: an import here and a question online); a changed ledger it cannot."""
    v = Visitor(site, True)
    before = site.vault.versions()

    def a_turn(app, h, folder):
        answer(h, folder)
        site.job_begins()                                                           # while the model was answering

    with site.posts(a_turn):
        assert ask(v) == ANSWER                                                     # nothing is added to the answer
        assert site.vault.lock_info(now=site.clock())["holder"] == JOB              # the lock was there, and still
        assert site.vault.versions() == before + [before[-1] + 1]                   # the turn is not lost
        assert (site.newest() / "conversations" / TURN).read_text() == '{"turns": 1}'
    stored = site.vault.versions()

    def a_turn_that_wrote_to_the_ledger(app, h, folder):
        answer(h, folder, '{"turns": 2}')
        new_table(folder, "lock_test")
        site.job_begins()

    with site.posts(a_turn_that_wrote_to_the_ledger):
        events = ask(v)
        assert events[:2] == ANSWER and len(events) == 3                            # the page keeps the last "done" it gets
        last = events[2]["value"]
        assert events[2]["event"] == "done" and last["ok"] is False and last["proposals"] == []
        assert "not saved" in last["error"] and "daily job" in last["error"] and "since 07:00 UTC" in last["error"]
        assert site.vault.versions() == stored                                      # held to the lock like any other change
    with site.posts(a_turn_that_wrote_to_the_ledger):
        assert ask(v, stream=False) == ANSWER                                       # one object went out: nothing can follow it
        assert site.vault.versions() == stored
    assert (site.newest() / "conversations" / TURN).read_text() == '{"turns": 1}'


def test_a_turn_that_is_stored_a_second_time_meets_the_lock_as_it_did_the_first_time(site):
    """Another version came in while the model was answering, so the turn is put on top of it and stored once more
    (Hosted._streamed). That second store is held to the lock, or let past it, exactly as the first one is."""
    v = Visitor(site, True)
    before = site.vault.versions()

    def another_conversation(d):
        (d / "conversations").mkdir(exist_ok=True)
        (d / "conversations" / "elsewhere.json").write_text('{"turns": 1}')

    def a_turn_that_wrote_to_the_ledger(app, h, folder):
        answer(h, folder, '{"turns": "and a table"}')
        new_table(folder, "lock_test")
        site.elsewhere(another_conversation)                                        # no lock yet: the first store only loses

    with site.posts(a_turn_that_wrote_to_the_ledger), site.when_a_store_loses(site.job_begins):
        events = ask(v)                                                             # the job began before the second store
        assert events[:2] == ANSWER and len(events) == 3
        last = events[2]["value"]
        assert events[2]["event"] == "done" and last["ok"] is False and last["proposals"] == []
        assert "not saved" in last["error"] and "daily job" in last["error"] and "since 07:00 UTC" in last["error"]
        assert site.vault.lock_info(now=site.clock())["holder"] == JOB
        assert site.vault.versions() == before + [before[-1] + 1]                   # what came in, and nothing on top of it
    assert "lock_test" not in tables(site.newest())
    stored = site.vault.versions()

    def a_turn(app, h, folder):
        answer(h, folder, '{"turns": "under the lock"}')
        site.job_begins()                                                           # while the model was answering,
        site.elsewhere(lambda d: new_table(d, "the_jobs_work"))                     # and the job stored what the Mac had

    with site.posts(a_turn):
        assert ask(v) == ANSWER                                                     # nothing is added: the turn is kept
        assert site.vault.lock_info(now=site.clock())["holder"] == JOB
        assert site.vault.versions() == stored + [stored[-1] + 1, stored[-1] + 2]   # on top of the job's version
    kept = site.newest()
    assert (kept / "conversations" / TURN).read_text() == '{"turns": "under the lock"}' and "the_jobs_work" in tables(kept)


def test_the_page_is_told_when_a_turn_could_not_be_put_together_with_what_was_stored_meanwhile(site):
    v = Visitor(site, True)

    def a_turn_while_the_same_conversation_changed_elsewhere(app, h, folder):
        answer(h, folder, '{"turns": "here"}')
        latest, other = site.vault.latest(), site.newest()
        (other / "conversations").mkdir(exist_ok=True)
        (other / "conversations" / TURN).write_text('{"turns": "elsewhere"}')
        assert site.vault.store(latest + 1, V.pack(other))

    with site.posts(a_turn_while_the_same_conversation_changed_elsewhere):
        events = ask(v)
    assert events[:2] == ANSWER and len(events) == 3
    last = events[2]["value"]
    assert events[2]["event"] == "done" and last["ok"] is False and last["proposals"] == []
    assert "not saved" in last["error"] and "daily job" not in last["error"]
    assert (site.newest() / "conversations" / TURN).read_text() == '{"turns": "elsewhere"}'


def test_the_page_is_told_when_the_storage_fails_after_the_answer_went_out(site):
    v = Visitor(site, True)
    before = site.vault.versions()

    def refuse(path, data):
        raise V.VaultError("the storage refused the upload (HTTP 500)")

    def a_turn_and_then_the_bucket_takes_nothing(app, h, folder):
        answer(h, folder, '{"turns": 3}')
        site.vault.storage.put = refuse

    try:
        with site.posts(a_turn_and_then_the_bucket_takes_nothing):
            events = ask(v)                                                         # every line of it can still be read
    finally:
        site.vault.storage.__dict__.pop("put", None)
    assert events[:2] == ANSWER and len(events) == 3 and site.vault.versions() == before
    last = events[2]["value"]
    assert events[2]["event"] == "done" and last["ok"] is False and "not saved" in last["error"] and "HTTP 500" in last["error"]


def test_the_notice_names_no_time_to_come_and_a_lock_from_a_far_future_stops_nothing(site):
    v = Visitor(site, True)
    change, before = budget(v, "433"), site.vault.versions()
    assert site.vault.lock(JOB, now=site.clock() + 240)                             # the Mac's clock is four minutes ahead
    try:
        r = v.post("/api/action", change)
        assert r.status_code == 409 and "since 07:00 UTC" in r.json()["error"]      # not "since 07:04", which is still to come
        assert site.vault.versions() == before
    finally:
        site.vault.unlock()
    assert site.vault.lock(JOB, now=site.clock() + DAY)                             # a day ahead, and the job died
    try:
        r = v.post("/api/action", change)
        assert r.status_code == 200 and r.json()["ok"], r.text                      # the app is not shut for a day
        assert site.vault.versions() == before + [before[-1] + 1]
    finally:
        site.vault.unlock()


# ---- the daily job (tools/cloud_ledger.py)

@pytest.fixture
def pair(tmp_path):
    return Pair(tmp_path)


def test_the_daily_job_takes_over_a_lock_that_a_wrong_clock_left_behind(pair):
    pair.run("sync", "--confirm")
    plant(pair.vault, json.dumps({"holder": JOB, "at": time.time() + DAY}).encode())
    assert pair.run("status")["locked_by"] is None
    out = pair.run("sync", "--confirm", "--lock")                                   # cloud_in does not fail for a day
    assert out["done"] and out["locked_by"] == JOB
    assert abs(json.loads(pair.vault.storage.get("ledger/lock"))["at"] - time.time()) < 120
    assert "locked" in pair.run("sync", "--confirm", "--lock", ok=False)["error"]   # the fresh one holds
    # what app/hosted.py leans on when it stores a turn under the lock: a conversation arrives online while the job
    # changes the ledger here, and cloud_out puts the two together without asking anyone to choose
    pair.online(lambda d: (d / "conversations" / "phone.json").write_text('{"q": 1}'))
    ledger(pair.data / "ledger.db", 2)
    out = pair.run("sync", "--confirm", "--unlock")
    assert out["would"].startswith("put together") and "conflict" not in out and out["locked_by"] is None
    assert value(pair.newest() / "ledger.db") == 2 and (pair.data / "conversations" / "phone.json").exists()


class Far:
    """A bucket the tool cannot take for a folder, with one store on its way to it. That store arrives while the
    job waits, or else just after the job's first look at the versions: too late to be seen by that look."""

    def __init__(self, folder: Path):
        self.inner, self.on_its_way = V.DirStorage(folder), None

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def arrive(self) -> None:
        if self.on_its_way:
            (path, blob), self.on_its_way = self.on_its_way, None
            assert self.inner.put(path, blob)

    def names(self, folder: str) -> list[str]:
        out = self.inner.names(folder)
        self.arrive()
        return out


def test_the_job_waits_after_taking_the_lock_and_so_sees_a_store_that_was_on_its_way(pair, tmp_path, monkeypatch, capsys):
    """The hosted app looked at the lock a moment before the job took it, and its version lands a moment after."""
    far = Far(tmp_path / "far")
    v = V.Vault(far, V.read_key(V.new_key()), "ledger")
    assert CL.sync(pair.data, v, True)["version"] == 1
    online = tmp_path / "online"
    V.unpack(v.fetch(1), online)
    ledger(online / "ledger.db", 2)                                                 # a change made on the phone
    far.on_its_way = (v._name(2), V.seal(v.key, v.prefix, 2, V.pack(online)))
    waits = []

    def wait(seconds):
        assert v.lock_info()["holder"] == CL.HOLDER                                 # first the lock, then the wait
        far.arrive()
        waits.append(seconds)

    def job(step: str) -> dict:
        monkeypatch.setattr(sys, "argv", ["cloud_ledger.py", "sync", "--confirm", step, f"--db={pair.data / 'ledger.db'}"])
        try:
            CL.main()
        except SystemExit:                                                          # a refusal: the JSON says which
            pass
        return json.loads(capsys.readouterr().out)

    monkeypatch.setattr(time, "sleep", wait)
    monkeypatch.setattr(CL, "open_vault", lambda s: v)
    monkeypatch.setenv("PLUTUS_VAULT_DIR", str(tmp_path / "far"))                 # only says: there is an online copy
    out = job("--lock")                                                             # cloud_in
    assert out["would"].startswith("download") and out["version"] == 2 and value(pair.data / "ledger.db") == 2
    assert waits == [CL.SETTLE_SECONDS] and 0 < CL.SETTLE_SECONDS <= 30
    ledger(pair.data / "ledger.db", 3)                                              # the run's own work, on top of it
    out = job("--unlock")                                                           # cloud_out
    assert out["ok"] and "conflict" not in out and out["version"] == 3              # nobody has to choose a side
    assert v.lock_info() is None and waits == [CL.SETTLE_SECONDS]
    # a lock that is refused waits for nothing; neither does a folder, which has nothing on its way
    assert v.lock("someone else") and not CL.take_lock(v, pause=waits.append)
    assert CL.take_lock(pair.vault, pause=waits.append) and waits == [CL.SETTLE_SECONDS]


# ---- private before the first byte

def watch(monkeypatch, path: Path, marker: bytes) -> list:
    """Each time permissions are set, note whether `marker` was in `path` by then and what others could do with it."""
    seen = []
    for name in ("chmod", "fchmod"):
        def spy(target, mode, _real=getattr(os, name), **kw):
            if path.exists():
                seen.append((marker in path.read_bytes(), path.stat().st_mode & 0o077))
            return _real(target, mode, **kw)
        monkeypatch.setattr(os, name, spy)
    return seen


def exposed(seen: list) -> bool:
    return any(there and others for there, others in seen)


@pytest.fixture
def usual_umask():
    old = os.umask(0o022)                      # a new file is readable by others unless the program says otherwise
    yield
    os.umask(old)


def test_setup_makes_env_the_owners_alone_before_the_key_is_in_it(tmp_path, monkeypatch, usual_umask):
    env = tmp_path / "made-up.env"                                                  # never the real one
    before = "SUPABASE_URL=https://p.supabase.co\nSUPABASE_SECRET_KEY=sb_secret_zzz\nA_NOTE=the last line has no line end"
    env.write_text(before)
    os.chmod(env, 0o644)
    made = []

    def a_folder(s, http=None):                                                     # no Supabase: the bucket is a folder
        made.append(s["VAULT_KEY"])
        return V.Vault(V.DirStorage(tmp_path / "bucket"), V.read_key(s["VAULT_KEY"]), s["VAULT_NAME"])

    monkeypatch.setattr(db, "env_file", lambda: env)                                # where setup writes
    monkeypatch.setattr(delivery, "env_file", lambda: env)                          # and where the settings are read
    monkeypatch.setattr(V, "from_settings", a_folder)
    monkeypatch.setattr("requests.request", lambda *a, **k: pytest.fail("this test must not reach the network"))
    seen = watch(monkeypatch, env, b"VAULT_KEY=")
    out = CL.setup(True)
    assert out["done"] and out["key_made"] and len(made) == 1 and made[0] not in json.dumps(out)
    assert seen and not exposed(seen)                                               # at no moment in a file others could read
    assert env.stat().st_mode & 0o777 == 0o600
    assert env.read_text() == before + f"\nVAULT_KEY={made[0]}\n"                   # the rest is as it was
    out = CL.setup(True)                                                            # a second run makes no second key
    assert out["done"] and "key_made" not in out and env.read_text().count("VAULT_KEY=") == 1


def test_the_state_file_and_the_job_log_are_the_owners_alone_before_anything_is_in_them(pair, monkeypatch, usual_umask):
    with monkeypatch.context() as m:
        seen = watch(m, pair.data / (CL.STATE + ".tmp"), b"manifest")
        CL.write_state(pair.data, 4)
    assert seen and not exposed(seen)
    assert (pair.data / CL.STATE).stat().st_mode & 0o777 == 0o600 and CL.read_state(pair.data)["version"] == 4
    log = pair.data / "job_heartbeat.jsonl"
    log.write_text('{"start": "an older run"}\n')
    os.chmod(log, 0o644)
    Path(os.environ["PLUTUS_HEARTBEAT"]).write_text('{"start": "this run"}\n')
    with monkeypatch.context() as m:
        seen = watch(m, log, b"this run")
        CL.note_job_runs(pair.data)
    assert seen and not exposed(seen)
    assert log.stat().st_mode & 0o777 == 0o600 and log.read_text() == '{"start": "this run"}\n'
