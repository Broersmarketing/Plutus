"""Where a request finds its ledger: handed on as an argument, never through the program's environment.

The hosted app answers several requests at the same time in one process, each on a copy of the ledger of its own
(app/hosted.py). These tests run two of them at once on two ledgers that cannot be mistaken for each other and look
at every tool process that is started: the ledger it was given (--db) and the record of the daily job its own
environment names (PLUTUS_HEARTBEAT). They hold as well that answering a request leaves os.environ as it was,
and that a program with one ledger (the command-line chat, the MCP server) still finds it through PLUTUS_DB.
Synthetic demo ledgers and a stand-in for the model only: no key, no network, nothing real."""
from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import server                                  # noqa: E402
from local_cfo import chat, conversation as cv          # noqa: E402
from tests.fixtures import seed_demo                    # noqa: E402
from tests.test_hosted import Site                      # noqa: E402  (the hosted front on the demo ledger, as built there)
from tools import mcp_server                            # noqa: E402
from tools.lib import vault as V                        # noqa: E402

AS_OF = "2026-09-30"
QUESTION = "Look this up for me."                       # no wording a route knows: the stand-in model picks the tools
RUNWAY = ("cashflow_runway", {"as_of": AS_OF})
NET_WORTH = ("net_worth", {"as_of": AS_OF})


# ---- two ledgers, a stand-in for the model, and a look at every tool process that is started

@pytest.fixture
def ledgers(tmp_path) -> dict[str, Path]:
    """Two ledgers no tool result can mix up: the demo one, and one with another bank name and another savings
    balance. Each lies in a folder of its own, as the copy of a request does."""
    out = {"A": tmp_path / "a" / "ledger.db", "B": tmp_path / "b" / "ledger.db"}
    for path in out.values():
        path.parent.mkdir()
        seed_demo.build(str(path))
    c = sqlite3.connect(out["B"])
    c.execute("UPDATE balances SET amount = '50000.00' WHERE account_id = (SELECT id FROM accounts WHERE name = 'Savings')")
    c.execute("UPDATE institutions SET name = 'Zebrabank' WHERE name = 'DemoBank'")
    c.execute("UPDATE goals SET name = 'Zebrabank buffer' WHERE id = (SELECT MIN(id) FROM goals)")
    c.commit()
    c.close()
    return out


def net_worth(db_file: Path) -> str:
    """The figure as the tool itself gives it for this ledger, asked directly."""
    done = subprocess.run([sys.executable, str(ROOT / "tools" / "net_worth.py"), "--as-of", AS_OF, "--db", str(db_file)],
                          capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    return json.loads(done.stdout)["net_worth"]


def job_record(path: Path, day: str) -> Path:
    """A record of one run of the daily job, on `day`: what tools/schedule.py status and the today tool read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"start": f"{day}T06:30:00Z", "end": f"{day}T06:31:00Z", "as_of": day, "ok": True, "steps": [],
                                "alert": {"needed": False, "sent": False}, "optional_steps_off": []}) + "\n")
    return path


def job_day(today_result: dict) -> str:
    """The day of the daily job's last run, as the today tool reports it (every run here is long ago)."""
    return next(line["date"] for line in today_result["system"] if line["code"] == "job_not_running")


class Started(list):
    def by(self, thread: str) -> list[dict]:
        return [s for s in self if s["by"] == thread]


@pytest.fixture
def started(monkeypatch) -> Started:
    """Every process started while the test runs: the thread that started it, the script, the ledger it was given,
    and the record of the daily job that its own environment names."""
    real, seen = subprocess.run, Started()

    def run(argv, *args, **kw):
        words = [str(a) for a in argv]
        given = ([w.split("=", 1)[1] for w in words if w.startswith("--db=")]
                 + [b for a, b in zip(words, words[1:]) if a == "--db"])
        env = os.environ if kw.get("env") is None else kw["env"]
        seen.append({"by": threading.current_thread().name, "tool": Path(words[1]).name, "db": given[-1] if given else None,
                     "heartbeat": env.get("PLUTUS_HEARTBEAT")})
        return real(argv, *args, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    return seen


class Model:
    """The model both turns talk to. A turn asks for the tools of `plan`, one in each step, and then answers. Before
    every step it waits until the other turn stands at the same step, so the tool calls of the two turns are sure to
    alternate: both first calls, then both second calls. It keeps what each turn (by its thread) was shown."""

    def __init__(self, plan: list[tuple[str, dict]], claude: bool = False, turns: int = 2):
        self.plan, self.claude, self.shown = plan, claude, {}
        self.step = threading.Barrier(turns, timeout=60)
        if claude:                                      # what chat.ask looks at to hold a conversation
            self.fixed_tools, self.limits = True, chat.CLAUDE_LIMITS

    def __call__(self, model, messages, tools, **kw):
        results = [m["content"] for m in messages if m["role"] == "tool"]
        self.shown[threading.current_thread().name] = results
        self.step.wait()
        calls = [(f"toolu_{len(results)}", *self.plan[len(results)])] if len(results) < len(self.plan) else []
        text = "" if calls else "Done."
        out = {"content": text, "tool_calls": [{"id": i, "function": {"name": n, "arguments": a}} for i, n, a in calls]}
        if self.claude:                                 # Claude's own blocks, which a kept turn sends back unchanged
            out["raw"] = [{"type": "tool_use", "id": i, "name": n, "input": a} for i, n, a in calls] + (
                [{"type": "text", "text": text}] if text else [])
        return out


def at_once(jobs: dict) -> dict:
    """Run every job on a thread that carries its name, all at the same time. What each gave back, or raised."""
    out = {}

    def run(name, job):
        try:
            out[name] = job()
        except BaseException as e:  # noqa: BLE001 - shown by the assertion that reads it
            out[name] = e
    threads = [threading.Thread(target=run, args=item, name=item[0], daemon=True) for item in jobs.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(180)
    assert not any(t.is_alive() for t in threads)
    return out


def stand_in(monkeypatch, model, name: str = "stand-in") -> None:
    """Let `model` answer in place of a real one. What the environment names as the ledger is a file that is not
    there: a tool call that was not given its request's ledger then fails, and can never read a real one."""
    monkeypatch.setattr(chat, "backend", lambda: (name, model))
    monkeypatch.setattr(chat, "check", lambda m: {"ok": True})
    monkeypatch.setenv("CLAUDE_SCOPE", "totals")
    monkeypatch.setenv("PLUTUS_DB", str(Path(os.environ["PLUTUS_HEARTBEAT"]).with_name("no-such-ledger.db")))


# ---- two questions at the same time

@pytest.mark.parametrize("road", ["the model on this Mac", "a conversation with Claude"])
def test_two_questions_at_the_same_time_each_stay_on_their_own_ledger(road, ledgers, started, monkeypatch):
    claude = road.endswith("Claude")
    model = Model([NET_WORTH, RUNWAY], claude)
    stand_in(monkeypatch, model, "claude" if claude else "stand-in")
    worth = {name: net_worth(path) for name, path in ledgers.items()}
    assert worth["A"] != worth["B"] and chat.route(QUESTION, AS_OF) is None
    before = dict(os.environ)

    def ask(path: Path):
        return server.answer_question(server.Context(db_file=str(path), audit=path.parent / "app_audit.jsonl"), QUESTION)
    out = at_once({name: (lambda p=path: ask(p)) for name, path in ledgers.items()})

    for name, path in ledgers.items():
        other = "B" if name == "A" else "A"
        assert isinstance(out[name], dict) and out[name]["ok"], out[name]
        assert out[name]["tools"] == ["data_quality", "net_worth", "cashflow_runway"]
        mine = started.by(name)
        assert [s["tool"] for s in mine if s["tool"] != "goals_targets.py"] == ["data_quality.py", "net_worth.py", "cashflow.py"]
        assert {s["db"] for s in mine} == {str(path)}, mine             # every tool of this turn read this turn's ledger
        shown = model.shown[name]
        assert f'"net_worth":"{worth[name]}"' in shown[0] and worth[other] not in "".join(shown)
        if claude:                                                      # and the turn was saved next to that ledger
            assert [p.stem for p in cv.folder(path).glob("*.json")] == [out[name]["conversation"]]
    assert dict(os.environ) == before                                   # and nothing was left behind for a later request


@pytest.mark.parametrize("road", ["the model on this Mac", "a conversation with Claude"])
def test_two_questions_at_the_same_time_each_read_the_job_record_that_came_with_their_ledger(road, ledgers, started,
                                                                                             monkeypatch):
    claude = road.endswith("Claude")                    # the hosted app's only road: the turn has to hand the record on too
    model = Model([("today", {})], claude)
    stand_in(monkeypatch, model, "claude" if claude else "stand-in")
    days = {"A": "2001-01-01", "B": "2002-02-02"}
    records = {name: job_record(path.parent / "job_heartbeat.jsonl", days[name]) for name, path in ledgers.items()}
    job_record(Path(os.environ["PLUTUS_HEARTBEAT"]), "2003-03-03")    # what the environment names: neither turn's
    before = dict(os.environ)

    def ask(name: str):
        path = ledgers[name]
        ctx = server.Context(db_file=str(path), audit=path.parent / "app_audit.jsonl", heartbeat=records[name])
        return server.answer_question(ctx, QUESTION)
    out = at_once({name: (lambda n=name: ask(n)) for name in ledgers})

    for name, path in ledgers.items():
        assert isinstance(out[name], dict) and out[name]["ok"] and out[name]["tools"] == ["data_quality", "today"], out[name]
        mine = started.by(name)
        assert {(s["db"], s["heartbeat"]) for s in mine} == {(str(path), str(records[name]))}, mine
        told = "".join(model.shown[name])
        assert f"last finished on {days[name]}" in told and not any(day in told for day in ("2003-03-03", *days.values())
                                                                    if day != days[name])
    assert dict(os.environ) == before


def test_the_turn_that_reads_a_finished_research_memo_stays_on_the_ledger_of_its_request(ledgers, started, monkeypatch,
                                                                                        tmp_path):
    from local_cfo import research
    model = Model([NET_WORTH], claude=True, turns=1)
    stand_in(monkeypatch, model, "claude")
    monkeypatch.setenv("PLUTUS_DB", str(ledgers["A"]))               # the environment names the other ledger
    worth, path = {name: net_worth(p) for name, p in ledgers.items()}, ledgers["B"]
    conv = cv.new(chat.model_name("claude"), "totals")
    conv["proposals"]["r1"] = {"kind": "research", "question": "Compare two world ETFs", "names": [], "instruments": [],
                               "topic": "fund_compare", "status": "open"}
    cv.save(cv.folder(path), conv)

    def run(question, names, kind, on_event=None, **kw):                # the research session itself: tests/test_research_step.py
        folder = tmp_path / "outputs" / "research" / "20261028T100000-compare-abcdef"
        folder.mkdir(parents=True)
        return {"ok": True, "run": folder.name, "folder": str(folder), "quotes": 0, "unquoted": 0, "problems": [], "usage": {},
                "searches": 0}
    monkeypatch.setattr(research, "run", run)
    before = dict(os.environ)
    del started[:]
    out = server.research_turn(server.Context(db_file=str(path), audit=path.parent / "app_audit.jsonl"),
                               {"conversation": conv["id"], "proposal": "r1"})
    assert out["ok"] and out["tools"] == ["data_quality", "net_worth"], out
    assert [s["tool"] for s in started] == ["data_quality.py", "net_worth.py"] and {s["db"] for s in started} == {str(path)}
    assert f'"net_worth":"{worth["B"]}"' in model.shown["MainThread"][0]
    assert dict(os.environ) == before


def test_where_the_research_step_is_not_there_asking_for_a_memo_is_answered_and_the_turn_goes_on(ledgers, monkeypatch):
    """The hosted app is built without local_cfo/research.py (deploy/app/build.py), and a conversation that came
    over from the Mac can hold a finished run. When Claude asks for its memo there, it is told that the memo
    cannot be read and goes on to answer: the turn is not lost to an ImportError."""
    import local_cfo
    monkeypatch.delattr(local_cfo, "research", raising=False)
    monkeypatch.setitem(sys.modules, "local_cfo.research", None)       # importing it fails from here on, as it does there
    with pytest.raises(ImportError):
        from local_cfo import research  # noqa: F401
    model = Model([("read_research", {"id": "r1"})], claude=True, turns=1)
    stand_in(monkeypatch, model, "claude")
    path = ledgers["A"]
    conv = cv.new(chat.model_name("claude"), "totals")
    conv["proposals"]["r1"] = {"kind": "research", "question": "Compare two world ETFs", "names": [], "instruments": [],
                               "topic": "fund_compare", "status": "done", "run": "20261028T100000-compare-abcdef"}
    cv.save(cv.folder(path), conv)
    out = server.answer_question(server.Context(db_file=str(path), audit=path.parent / "app_audit.jsonl"), QUESTION,
                                 conversation_id=conv["id"])
    assert out["ok"] and out["answer"] == "Done." and out["conversation"] == conv["id"], out
    assert json.loads(model.shown["MainThread"][-1]) == {"ok": False, "error": "that research memo could not be read"}


# ---- the app's own tools (the page), and a program with one ledger

def test_the_page_shows_the_job_record_its_ledger_was_given_and_this_macs_own_when_none_was(ledgers, started):
    own = job_record(Path(os.environ["PLUTUS_HEARTBEAT"]), "2003-03-03")
    days = {"A": "2001-01-01", "B": "2002-02-02"}
    before, ctx = dict(os.environ), {}
    for name, path in ledgers.items():
        record = job_record(path.parent / "job_heartbeat.jsonl", days[name])
        ctx[name] = server.Context(db_file=str(path), audit=path.parent / "app_audit.jsonl", heartbeat=record)
        status = server.run_tool(ctx[name], "schedule.py", ["status"])
        assert status["heartbeat"] == str(record) and status["last_run"]["as_of"] == days[name]
    assert server.radars(ctx["B"])["daily_job"]["last_run"] == "2002-02-02T06:31:00Z"       # the Radars screen
    assert {s["heartbeat"] for s in started} == {str(c.heartbeat) for c in ctx.values()}    # every tool it started, not one
    mac = server.Context(db_file=str(ledgers["A"]), audit=ledgers["A"].parent / "app_audit.jsonl")
    assert server.run_tool(mac, "schedule.py", ["status"])["heartbeat"] == str(own)         # none given: as always
    assert server.radars(mac)["daily_job"]["last_run"] == "2003-03-03T06:31:00Z"
    assert dict(os.environ) == before


def test_a_program_with_one_ledger_still_finds_it_through_the_environment(ledgers, monkeypatch, tmp_path):
    worth = {name: net_worth(path) for name, path in ledgers.items()}
    monkeypatch.setenv("PLUTUS_DB", str(ledgers["A"]))               # as the command-line chat and the MCP server run
    job_record(Path(os.environ["PLUTUS_HEARTBEAT"]), "2003-03-03")
    other = job_record(tmp_path / "b" / "job_heartbeat.jsonl", "2002-02-02")
    before = dict(os.environ)

    def scripted():
        seen = []

        def model(name, messages, tools):
            seen.append([m["content"] for m in messages if m["role"] == "tool"])
            return {"content": "Done."} if seen[-1] else {"content": "", "tool_calls": [{"function": {
                "name": "net_worth", "arguments": {"as_of": AS_OF}}}]}
        model.seen = seen
        return model

    # no path given: PLUTUS_DB and PLUTUS_HEARTBEAT decide, as they always did
    result, failed = mcp_server.call_tool("net_worth", {"as_of": AS_OF}, "full")
    assert not failed and result["net_worth"] == worth["A"] and "DemoBank / Savings" in result["by_account"]
    model = scripted()
    out = chat.ask(QUESTION, "m", model, today=AS_OF)
    assert out["verified"] and f'"net_worth":"{worth["A"]}"' in model.seen[-1][0]
    talk, model = cv.new("m", "full"), scripted()
    turn = cv.take_turn(talk, QUESTION, model, today=AS_OF)
    assert turn["tools"] == ["data_quality", "net_worth"] and f'"net_worth":"{worth["A"]}"' in model.seen[-1][0]
    assert job_day(mcp_server.call_tool("today", {}, "full")[0]) == "2003-03-03"

    # a path given wins over the environment, for that call only, and changes nothing in it
    result, failed = mcp_server.call_tool("net_worth", {"as_of": AS_OF}, "full", db_file=ledgers["B"])
    assert not failed and result["net_worth"] == worth["B"] and "Zebrabank / Savings" in result["by_account"]
    model = scripted()
    out = chat.ask(QUESTION, "m", model, today=AS_OF, db_file=str(ledgers["B"]))
    assert out["verified"] and f'"net_worth":"{worth["B"]}"' in model.seen[-1][0]
    model = scripted()                                                  # the fast road: code looks it up, from the wording
    out = chat.ask("What is my net worth?", "m", model, today=AS_OF, use_routes=True, db_file=str(ledgers["B"]))
    assert [c.get("by", "")[:4] for c in out["tool_calls"]] == ["code", "code"]
    assert f'"net_worth":"{worth["B"]}"' in model.seen[-1][0]
    talk, model = cv.new("m", "full"), scripted()
    cv.take_turn(talk, QUESTION, model, today=AS_OF, db_file=ledgers["B"])
    assert f'"net_worth":"{worth["B"]}"' in model.seen[-1][0]
    assert job_day(mcp_server.call_tool("today", {}, "full", heartbeat=other)[0]) == "2002-02-02"
    assert mcp_server.call_tool("net_worth", {"as_of": AS_OF}, "full")[0]["net_worth"] == worth["A"]
    assert dict(os.environ) == before


def test_at_scope_investments_the_names_taken_out_are_those_of_the_ledger_that_was_read(ledgers, monkeypatch):
    """The names of accounts and institutions are replaced in whatever text a result still holds. Which names those
    are is read from the ledger, and it has to be the ledger the tool itself read."""
    monkeypatch.setenv("PLUTUS_DB", str(ledgers["A"]))               # the environment names the other one
    full, _ = mcp_server.call_tool("goal_progress", {"as_of": AS_OF}, "full", db_file=ledgers["B"])
    assert "Zebrabank buffer" in json.dumps(full)                       # a goal the owner named after their bank
    result, failed = mcp_server.call_tool("goal_progress", {"as_of": AS_OF}, "investments", db_file=ledgers["B"])
    text = json.dumps(result)
    assert not failed and "Zebrabank" not in text and mcp_server.HIDDEN_NAME + " buffer" in text


# ---- the hosted app: requests of one warm instance, each on its own copy

@pytest.fixture(scope="module")
def site(tmp_path_factory):
    s = Site(tmp_path_factory.mktemp("paths-site"))
    yield s
    s.close()


def copies(site: Site, wanted: list[str] | None = None) -> list[str]:
    """The copies requests are working on at this moment. A request's answer goes out a moment before its copy is
    removed, so with `wanted` this first gives that moment the time it needs."""
    until = time.monotonic() + 10
    while True:
        now = sorted(p.name for p in site.front.working.root.glob("w-*"))
        if wanted is None or now == wanted or time.monotonic() > until:
            return now
        time.sleep(0.02)


def test_a_turn_still_running_keeps_its_own_copy_while_another_request_comes_and_goes(site, monkeypatch):
    """A turn on the phone is still running tools when a question from the laptop arrives on the same instance, is
    answered, and has its copy of the ledger removed. The phone's next tool has to read the phone's copy."""
    under_way, gone = threading.Event(), threading.Event()

    def model(name, messages, tools, **kw):
        asked = next(m["content"] for m in messages if m["role"] == "user")
        results = [m["content"] for m in messages if m["role"] == "tool"]
        if not results:
            if "phone" in asked:
                under_way.set()                         # its copy is made and its data check has run on it
                assert gone.wait(60)                    # it goes on when the laptop's request is over
            return {"content": "", "tool_calls": [{"function": {"name": "net_worth", "arguments": {"as_of": AS_OF}}}]}
        found = re.search(r'"net_worth":"(-?[0-9.]+)"', results[0])
        return {"content": f"Your net worth is {found.group(1)}." if found else "The tool gave no figure."}

    stand_in(monkeypatch, model)
    questions = {"phone": "From the phone: look this up.", "laptop": "From the laptop: look this up."}
    assert all(chat.route(q, AS_OF) is None for q in questions.values())
    phone, laptop = site.visitor(), site.visitor()
    before, answers = dict(os.environ), {}

    def on_the_phone():
        answers["phone"] = phone.post("/api/ask", {"question": questions["phone"]}).json()
    turn = threading.Thread(target=on_the_phone, daemon=True)
    turn.start()
    try:
        assert under_way.wait(60)
        mine = copies(site)
        assert len(mine) == 1                                               # the phone's copy
        answers["laptop"] = laptop.post("/api/ask", {"question": questions["laptop"]}).json()
        assert copies(site, mine) == mine                                   # the laptop's is gone again, the phone's is there
        during = dict(os.environ)
    finally:
        gone.set()
        turn.join(120)
    for who in ("laptop", "phone"):
        a = answers[who]
        assert a["ok"] and a["verified"] and a["tools"] == ["data_quality", "net_worth"], (who, a)
    assert answers["phone"]["answer"] == answers["laptop"]["answer"] != "The tool gave no figure."
    assert before == during == dict(os.environ) and copies(site, []) == []  # no request wrote where the next one reads


def test_the_page_shows_the_job_record_of_its_own_copy_while_another_request_passes(site, monkeypatch):
    """The Radars screen says when the Mac's daily job last ran, from the record that came with the ledger. A second
    request, on a copy of its own that is removed when it is done, passes while the first is being answered."""
    latest = site.vault.latest()                        # a next version that holds the record, as CLOUD_JOB_LOG=yes sends it
    folder = site.front.working.root.parent / "with-job-record"
    V.unpack(site.vault.fetch(latest), folder)
    job_record(folder / "job_heartbeat.jsonl", "2030-01-14")
    assert site.vault.store(latest + 1, V.pack(folder)) and site.front.working.current(fresh=True)[0] == latest + 1
    job_record(Path(os.environ["PLUTUS_HEARTBEAT"]), "2003-03-03")        # what this program's environment names
    v, real = site.visitor(), server.radars
    category = v.get("/api/state").json()["expense_categories"][0]
    handed_over, passed, seen = threading.Event(), threading.Event(), {}

    def radars(ctx, status="new"):
        if not handed_over.is_set():                    # the first request for the screen: handed to the app, not yet answered
            handed_over.set()
            assert passed.wait(60)
        return real(ctx, status)

    monkeypatch.setattr(server, "radars", radars)
    before = dict(os.environ)
    page = threading.Thread(target=lambda: seen.update(radars=v.get("/api/radars").json()), daemon=True)
    page.start()
    try:
        assert handed_over.wait(60)
        r = v.post("/api/action", {"action": "budget_set", "preview": True, "args": {"category": category, "monthly": "321"}})
        assert r.status_code == 200 and r.json()["preview"] and copies(site, []) == []      # its copy is gone again
        during = dict(os.environ)
    finally:
        passed.set()
        page.join(120)
    job = seen["radars"]["daily_job"]
    assert job["last_run"] == "2030-01-14T06:31:00Z" and not any("no heartbeat" in w for w in job["warnings"]), job
    assert before == during == dict(os.environ)


def test_a_screen_that_is_still_being_answered_keeps_its_folder_while_two_changes_are_stored(site, monkeypatch):
    """Looking uses the shared copy of a version, and of those copies only the newest two are kept. A screen whose
    tools are still running when two changes come in must keep the copy it reads: without it the tools find no
    ledger and no Radars, and the screen comes back empty with HTTP 200, as if there were nothing to show."""
    v, real, working = site.visitor(), server.radars, site.front.working
    category = v.get("/api/state").json()["expense_categories"][0]
    whole = v.get("/api/radars").json()
    assert whole["ok"] and whole["radars"] and whole["templates"]
    began = working.current(fresh=True)[0]
    handed_over, passed, seen = threading.Event(), threading.Event(), {}

    def radars(ctx, status="new"):
        if not handed_over.is_set():                    # the screen has its folder; none of its tools has run yet
            handed_over.set()
            assert passed.wait(60)
        return real(ctx, status)

    def folders() -> list[int]:
        return sorted(int(p.name[1:]) for p in working.root.glob("v*"))

    def store(monthly: str) -> None:
        r = v.post("/api/action", {"action": "budget_set", "args": {"category": category, "monthly": monthly}})
        assert r.status_code == 200 and r.json()["ok"], r.text

    monkeypatch.setattr(server, "radars", radars)
    page = threading.Thread(target=lambda: seen.update(v.get("/api/radars").json()), daemon=True)
    page.start()
    try:
        assert handed_over.wait(60)
        store("411")
        store("412")
        assert site.vault.latest() == began + 2
    finally:
        passed.set()
        page.join(120)
    assert seen["ok"] and seen["radars"] == whole["radars"] and seen["templates"] == whole["templates"], seen
    assert seen["daily_job"]["last_run"] == whole["daily_job"]["last_run"]
    assert folders() == [began, began + 1, began + 2]
    store("413")                                        # nobody reads it any more: it goes with the next sweep
    assert folders() == [began + 2, began + 3]


# ---- and nothing that answers a request writes to what the whole program shares

SHARED_BY_ALL = {"update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__"}
AT_START_ONLY = {"app/hosted.py": {"prepare"},          # once, when the server starts: the same for every request
                 "deploy/app/api/app.py": {"<module>"},  # when the function is loaded
                 "local_cfo/chat.py": {"main"}}         # the command-line program: one ledger for the whole run


def writes_to_the_environment(source: str) -> set[str]:
    """The functions in this source that change os.environ or the working folder, each named by its outermost def."""
    found = set()

    def environ(node) -> bool:
        return (isinstance(node, ast.Attribute) and node.attr == "environ" and isinstance(node.value, ast.Name)
                and node.value.id == "os")

    def walk(node, where):
        for child in ast.iter_child_nodes(node):
            inner = child.name if where is None and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else where
            targets = (child.targets if isinstance(child, (ast.Assign, ast.Delete))
                       else [child.target] if isinstance(child, (ast.AugAssign, ast.AnnAssign)) else [])
            if any(isinstance(t, ast.Subscript) and environ(t.value) for target in targets for t in ast.walk(target)):
                found.add(inner or "<module>")
            f = child.func if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) else None
            if f is not None and ((environ(f.value) and f.attr in SHARED_BY_ALL) or (
                    isinstance(f.value, ast.Name) and f.value.id == "os" and f.attr in ("putenv", "unsetenv", "chdir", "fchdir"))):
                found.add(inner or "<module>")
            walk(child, inner)

    walk(ast.parse(source), None)
    return found


def test_no_code_that_answers_a_request_writes_to_the_programs_environment():
    probe = ("import os\nos.environ.pop('X', None)\ndef a():\n    os.environ['X'] = '1'\ndef b():\n    def c():\n"
             "        os.environ.setdefault('X', '1')\ndef d():\n    os.chdir('/')\ndef e():\n    return os.environ.get('X')\n"
             "class K:\n    def m(self):\n        del os.environ['X']\n")
    assert writes_to_the_environment(probe) == {"<module>", "a", "b", "d", "m"}      # the look itself sees what it should
    for rel in ("app/server.py", "app/hosted.py", "deploy/app/api/app.py", "local_cfo/chat.py", "local_cfo/conversation.py",
                "local_cfo/research.py", "tools/mcp_server.py"):
        assert writes_to_the_environment((ROOT / rel).read_text(encoding="utf-8")) == AT_START_ONLY.get(rel, set()), rel
