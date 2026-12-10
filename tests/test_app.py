"""app/server.py: the local app answers only its own page, checks every field, and stores through the tools."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import server  # noqa: E402
from tests.fixtures import seed_demo  # noqa: E402

TOKEN, KEY = "test-token-not-secret", "start-key"


@pytest.fixture
def app(tmp_path):
    ledger = tmp_path / "demo.db"
    seed_demo.build(str(ledger))
    radars = tmp_path / "radars"                  # a copy: a Radar made in a test never lands in workflows/radars
    shutil.copytree(ROOT / "workflows" / "radars", radars)
    httpd, _, _ = server.serve(0, str(ledger), audit=tmp_path / "audit.jsonl", token=TOKEN, launch_key=KEY,
                               radars_dir=str(radars))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {"port": httpd.server_address[1], "ledger": ledger, "audit": tmp_path / "audit.jsonl", "radars": radars}
    httpd.shutdown()


def call(app, path, body=None, token=TOKEN, host=None, origin=None, cookie=None, raw=False):
    req = urllib.request.Request(f"http://127.0.0.1:{app['port']}{path}", data=json.dumps(body).encode() if body else None)
    for name, value in (("X-App-Token", token), ("Host", host), ("Origin", origin), ("Cookie", cookie)):
        if value:
            req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
            if raw:
                return r.status, data.decode(), r.headers
            return r.status, (json.loads(data) if r.headers.get_content_type() == "application/json" else data.decode())
    except urllib.error.HTTPError as e:
        data = e.read()
        return (e.code, data.decode(), e.headers) if raw else (e.code, json.loads(data) if data[:1] == b"{" else data.decode())


def act(app, action, args, preview=False):
    return call(app, "/api/action", {"action": action, "args": args, "preview": preview})


def test_the_page_needs_the_start_key_and_the_dashboard_the_session_it_gives(app):
    assert call(app, "/", token=None)[0] == 403                    # any other program on this Mac: no page, no token
    assert call(app, "/?key=wrong", token=None)[0] == 403
    assert call(app, "/dashboard", token=None)[0] == 403           # and no figures
    status, page, headers = call(app, f"/?key={KEY}", token=None, raw=True)
    assert status == 200 and TOKEN in page and "__APP_TOKEN__" not in page
    cookie = headers["Set-Cookie"].split(";")[0]
    assert "HttpOnly" in headers["Set-Cookie"] and "SameSite=Strict" in headers["Set-Cookie"]
    status, dash = call(app, "/dashboard", token=None, cookie=cookie)
    assert status == 200 and "const DATA = {" in dash
    assert call(app, "/", token=None, cookie=cookie)[0] == 200     # a reload works without the key
    status, st = call(app, "/api/state")
    assert st["goals"]["goals"][0]["name"] == "Financial independence"
    assert [s["key"] for s in st["steps"]] == ["accounts", "fresh", "categories", "goals", "targets", "budgets"]
    assert set(st["profile"]["profile"]) == set(server.PROFILE_SHOWN) and st["first_run"] is False


def test_only_this_page_on_this_mac_gets_an_answer(app):
    assert call(app, "/api/state", token=None)[0] == 403
    assert call(app, "/api/state", token="wrong")[0] == 403
    assert call(app, "/api/state", token="té")[0] in (400, 403)               # odd bytes in the token: refused, no crash
    assert call(app, "/api/state", host="evil.example:80")[0] == 403              # DNS rebinding: wrong Host
    assert call(app, "/api/state", origin="https://evil.example")[0] == 403       # another website's script
    body = {"action": "goal_set", "args": {"name": "X", "amount": "100"}}
    assert call(app, "/api/action", body, token=None)[0] == 403
    assert call(app, "/api/action", body, origin="https://evil.example")[0] == 403
    assert len(call(app, "/api/state")[1]["goals"]["goals"]) == 1                 # nothing was stored
    # a connection that never finishes its request does not stop the app from answering others
    s = socket.create_connection(("127.0.0.1", app["port"]))
    s.sendall(b"GET / HTTP/1.1\r\n")
    assert call(app, "/api/state")[0] == 200
    s.close()


def test_a_change_is_previewed_then_stored_through_the_tool_and_logged(app):
    args = {"name": "House deposit", "amount": "60000", "date": "2030-06-30"}
    status, pv = act(app, "goal_set", args, preview=True)
    assert status == 200 and pv["summary"] == "goal 'House deposit': 60000 by 2030-06-30"
    assert len(call(app, "/api/state")[1]["goals"]["goals"]) == 1 and not app["audit"].exists()     # preview wrote nothing
    assert act(app, "goal_set", args)[1]["ok"] is True
    goals = {g["name"]: g for g in call(app, "/api/state")[1]["goals"]["goals"]}
    assert goals["House deposit"]["target_amount"] == "60000.00" and goals["House deposit"]["target_date"] == "2030-06-30"
    act(app, "reminder_add", {"name": "Fixed rate ends", "date": "2031-05-01"})
    act(app, "saving_set", {"amount": "500"})
    st = call(app, "/api/state")[1]
    assert st["profile"]["profile"]["monthly_saving_target"] == "500"
    log = [json.loads(line) for line in app["audit"].read_text().splitlines()]
    # two lines per change: asked (before anything is stored) and done
    assert [(e["action"], e["stage"]) for e in log] == [("goal_set", "asked"), ("goal_set", "done"), ("reminder_add", "asked"),
                                                         ("reminder_add", "done"), ("saving_set", "asked"), ("saving_set", "done")]
    assert all(e["ok"] for e in log if e["stage"] == "done")


def test_the_preview_says_what_is_replaced_and_empty_target_fields_keep_their_value(app):
    act(app, "goal_set", {"name": "House deposit", "amount": "60000", "date": "2030-06-30"})
    pv = act(app, "goal_set", {"name": "house DEPOSIT", "amount": "100", "date": ""}, preview=True)[1]["summary"]
    assert pv == "goal 'House deposit': 100, no date. This REPLACES the existing goal (60000.00 by 2030-06-30)"
    # the demo ledger has asset class etf at min 0.50, target 0.60, max 0.70: only the maximum is sent, as a percentage
    status, pv = act(app, "target_set", {"dimension": "asset_class", "bucket": "ETF", "max": "75"}, preview=True)
    assert "min 0.50" in pv["summary"] and "target 0.60" in pv["summary"] and "max 0.75" in pv["summary"]
    assert "min, target stay as they are" in pv["summary"] or "target, min stay as they are" in pv["summary"]
    act(app, "target_set", {"dimension": "asset_class", "bucket": "ETF", "max": "75"})
    etf = next(t for t in call(app, "/api/state")[1]["targets"]["targets"] if t["bucket"] == "etf")
    assert (etf["min"], etf["target"], etf["max"]) == ("0.50", "0.60", "0.75")
    # the "every one" bucket of the single-holding and cash forms is accepted
    assert "position / *: max 0.08" in act(app, "target_set", {"dimension": "position", "bucket": "*", "max": "8"}, preview=True)[1]["summary"]
    # percentages are converted exactly: 33.3 becomes 0.333, not 0.33299999999999996
    assert "max 0.333 " in act(app, "target_set", {"dimension": "currency", "bucket": "usd", "max": "33.3"}, preview=True)[1]["summary"]
    act(app, "reminder_add", {"name": "Tax return", "date": "2027-05-01", "repeat": "yearly"})
    pv = act(app, "reminder_add", {"name": "tax RETURN", "date": "2028-01-01"}, preview=True)[1]["summary"]
    assert "REPLACES the existing reminder (was 2027-05-01, every year)" in pv
    # deleting something that is not there is reported as nothing changed, not as stored
    status, out = act(app, "goal_delete", {"name": "Never existed"})
    assert status == 400 and out["ok"] is False


def test_fields_cannot_smuggle_options_or_odd_values_and_no_log_means_no_change(app, tmp_path):
    bad = [("goal_set", {"name": "X", "amount": "-5"}), ("goal_set", {"name": "X", "amount": "1e9"}),
           ("goal_set", {"name": "", "amount": "5"}), ("goal_set", {"name": "X", "amount": "5", "date": "2030-02-31"}),
           ("goal_set", {"name": "a\nb", "amount": "5"}), ("goal_set", {"name": "a b", "amount": "5"}),
           ("goal_set", {"name": "​", "amount": "5"}), ("goal_set", {"name": "\ud800", "amount": "5"}),
           ("target_set", {"dimension": "asset_class", "bucket": "etf", "max": "170"}),
           ("target_set", {"dimension": "asset_class", "bucket": "etf", "max": "1e1"}),
           ("target_set", {"dimension": "nope", "bucket": "etf", "max": "70"}), ("target_set", {"dimension": "sector", "bucket": "Tech"}),
           ("budget_set", {"category": "Groceries", "monthly": "abc"}), ("import_file", {"path": "/etc/passwd"}),
           ("goal_set", ["--db", "/tmp/x"])]
    for action, args in bad:
        status, out = act(app, action, args)
        assert status == 400 and out["ok"] is False, (action, args)
    assert call(app, "/api/action", {"action": "goal_set", "args": "[" * 19000})[0] == 400
    # a name that looks like an option is stored as a name, not read as one
    assert act(app, "goal_set", {"name": "--db=/tmp/other.db", "amount": "5"})[0] == 200
    assert any(g["name"] == "--db=/tmp/other.db" for g in call(app, "/api/state")[1]["goals"]["goals"])
    assert not Path("/tmp/other.db").exists()
    # the change log cannot be written: the change is refused, not stored silently
    app["audit"].unlink()
    app["audit"].mkdir()
    status, out = act(app, "goal_set", {"name": "Unlogged", "amount": "5"})
    assert status == 500 and "nothing was stored" in out["error"]
    assert not any(g["name"] == "Unlogged" for g in call(app, "/api/state")[1]["goals"]["goals"])


def test_a_rule_is_previewed_with_what_it_touches_then_applied(app):
    status, clean = call(app, "/api/cleanup")
    groups = {g["key"]: g for g in clean["uncategorised"]["groups"]}
    assert groups["supermarkt demo"]["count"] == 9 and "transaction_ids" not in groups["supermarkt demo"]
    assert clean["transfers"]["matched_count"] == 24 and any(a["label"] == "DemoBank / Checking" for a in clean["accounts"])
    rule = {"field": "counterparty", "match_type": "contains", "pattern": "supermarkt demo", "category": "Groceries"}
    assert {**groups["supermarkt demo"]["rule"], "category": "Groceries"} == rule     # what the page sends
    pv = act(app, "rule_add", rule, preview=True)[1]["summary"]
    # the nine grocery payments of seed_demo.py add up to 1646.00
    assert "-> Groceries. It will categorise 9 transaction(s), -1646.00 in total" in pv
    assert call(app, "/api/cleanup")[1]["rule_count"] == 0                      # the preview stored nothing
    assert act(app, "rule_add", rule)[1]["ok"] is True
    after = call(app, "/api/cleanup")[1]
    assert after["rule_count"] == 1 and "supermarkt demo" not in {g["key"] for g in after["uncategorised"]["groups"]}
    # a rule that would touch nothing, an unknown category and a broken pattern are refused before anything runs
    for bad in ({**rule, "pattern": "no such shop"}, {**rule, "category": "Nope"}, {**rule, "match_type": "regex", "pattern": "("},
                {**rule, "field": "counterparty_iban"}, {**rule, "pattern": "x"}):
        assert act(app, "rule_add", bad)[0] == 400
    assert "link 24 transfer(s)" in act(app, "match_transfers", {}, preview=True)[1]["summary"]
    assert act(app, "match_transfers", {})[1]["ok"] is True
    assert act(app, "match_transfers", {})[0] == 400                            # nothing left to link
    assert act(app, "category_add", {"name": "Insurance", "kind": "expense"})[1]["ok"] is True
    assert act(app, "category_add", {"name": "X", "kind": "nonsense"})[0] == 400


def upload(app, body: bytes, stage="check", **headers):
    req = urllib.request.Request(f"http://127.0.0.1:{app['port']}/api/import", data=body, method="POST")
    for k, v in {"X-App-Token": TOKEN, "X-Stage": stage, **headers}.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_a_statement_is_checked_first_and_only_loaded_on_the_second_step(app):
    # two payments after the demo data ends; the closing balance column makes the file add up: 14106.64 - 35.50 = 14071.14
    csv = b"date,amount,description,counterparty,balance\n2026-10-01,-25.00,Coffee beans,Roastery,14081.64\n2026-10-02,-10.50,Lunch,Cafe Demo,14071.14\n"
    bank = {"X-Import-Kind": "bank", "X-Account": "1", "X-Profile": "generic", "X-File-Name": "../../evil name.csv"}
    before = app["ledger"].read_bytes()
    status, chk = upload(app, csv, **bank)
    assert status == 200 and (chk["rows_read"], chk["rows_new"], chk["file_adds_up"]) == (2, 2, True)
    assert chk["date_range"] == {"from": "2026-10-01", "to": "2026-10-02"} and app["ledger"].read_bytes() == before
    kept = list((app["ledger"].parent / "imports" / "app_uploads").iterdir())
    assert len(kept) == 1 and "/" not in kept[0].name and ".." not in kept[0].name and oct(kept[0].stat().st_mode)[-3:] == "600"
    status, done = upload(app, b"{}", stage="store", **{**bank, "X-Upload-Id": chk["upload_id"]})
    assert status == 200 and done["rows_new"] == 2 and app["ledger"].read_bytes() != before
    status, again = upload(app, csv, **bank)                                   # the same file again: nothing new
    assert again.get("already_imported") is True or again.get("rows_new") == 0
    # a file that is not a statement is refused and not kept; odd ids, accounts and kinds are refused
    status, bad = upload(app, b"this is not a statement", **bank)
    assert status == 400 and "cannot" in json.dumps(bad) or bad["ok"] is False
    assert len(list((app["ledger"].parent / "imports" / "app_uploads").iterdir())) <= 2
    assert upload(app, b"{}", stage="store", **{**bank, "X-Upload-Id": "../../etc/passwd"})[0] == 400
    assert upload(app, csv, **{**bank, "X-Account": "1 --allow-unreconciled"})[0] == 400
    assert upload(app, csv, **{**bank, "X-Import-Kind": "shell"})[0] == 400
    assert upload(app, b"", **bank)[0] == 400
    log = [json.loads(line) for line in app["audit"].read_text().splitlines()]
    assert [(e["action"], e["stage"]) for e in log] == [("import", "asked"), ("import", "done")] and log[1]["rows_new"] == 2


def test_first_run_questions_store_only_what_was_answered_as_one_confirmed_batch(tmp_path):
    from tools.lib import db as dblib
    ledger = tmp_path / "new.db"
    conn = dblib.connect(str(ledger), must_exist=False)
    dblib.init_schema(conn)
    conn.close()
    httpd, _, _ = server.serve(0, str(ledger), audit=tmp_path / "audit.jsonl", token=TOKEN, launch_key=KEY)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    app = {"port": httpd.server_address[1], "audit": tmp_path / "audit.jsonl"}
    try:
        assert call(app, "/api/state")[1]["first_run"] is True                 # an empty ledger starts with the questions
        answers = {"main_reason": "home", "goal_name": "House deposit", "goal_amount": "60000", "goal_date": "2030-06-30",
                   "saving": "500", "cash_months": "6", "max_position": "10", "max_crypto": "5",
                   "investing_experience": "some", "reaction_to_a_fall": "hold", "explanations": "explain_terms", "tax_country": "NL"}
        pv = act(app, "interview", answers, preview=True)[1]["summaries"]
        assert "goal 'House deposit': 60000 by 2030-06-30" in pv and "planned saving per month: 500" in pv
        assert any("position / *: max 0.1 " in x for x in pv) and any("crypto: max 0.05 " in x for x in pv)
        assert not any("etf" in x for x in pv)                                   # a skipped question stores nothing
        assert call(app, "/api/state")[1]["goals"]["goals"] == [] and not app["audit"].exists()
        done = act(app, "interview", answers)[1]
        assert done["ok"] is True and len(done["stored"]) == len(pv)
        st = call(app, "/api/state")[1]
        assert st["first_run"] is False and st["goals"]["goals"][0]["name"] == "House deposit"
        targets = {(t["dimension"], t["bucket"]): t for t in st["targets"]["targets"]}
        assert targets[("cash_months", "*")]["min"] == "6" and targets[("position", "*")]["max"] == "0.1"
        prof = st["profile"]["profile"]
        assert (prof["investing_experience"], prof["reaction_to_a_fall"], prof["tax_country"]) == ("some", "hold", "NL")
        assert prof["interview_done"] and prof["monthly_saving_target"] == "500"
        # answers outside the offered choices are refused as a whole, before anything is stored
        assert act(app, "interview", {"investing_experience": "guru"})[0] == 400
        assert act(app, "interview", {"max_position": "250"})[0] == 400
    finally:
        httpd.shutdown()


def test_typed_answers_numbers_are_read_by_code_and_never_supplied_by_the_model():
    liar = lambda q, words: {"goal_name": "House", "goal_amount": "999999", "goal_date": "2041-01-01", "saving": "750",
                             "max_crypto": "10", "answer": "hold"}
    # one amount and one year written: those are used, whatever the model says
    r = server.understand("goal", "around 60k for a house, hopefully by the end of 2030", model=liar)
    assert r["fields"] == {"goal_name": "House", "goal_amount": "60000", "goal_date": "2030-12-31"}
    # "a tenth" holds no number: the model's 10 is refused and the page asks for the number
    r = server.understand("max_crypto", "not too much, let's say a tenth", model=liar)
    assert r["fields"] == {} and r["dropped"] == ["max_crypto"]
    # two amounts written: the model may point at one of them, not at a third
    assert server.understand("saving", "between 300 and 500", model=liar)["dropped"] == ["saving"]
    assert server.understand("saving", "between 300 and 750, usually the higher", model=liar)["fields"] == {"saving": "750"}
    assert server.understand("saving", "2,5 thousand in a good month? no: 400", model=lambda q, w: {"saving": "400"})["fields"] == {"saving": "400"}
    # a choice comes from the model, but only one of the offered answers counts
    assert server.understand("reaction_to_a_fall", "I'd be stressed but leave it", model=liar)["fields"] == {"reaction_to_a_fall": "hold"}
    assert server.understand("investing_experience", "long story", model=lambda q, w: {"answer": "guru"})["fields"] == {}
    # no model running: numbers are still read, a choice is left for the buttons
    off = server.understand("cash_months", "half a year, so 6", model=lambda q, w: None)
    assert off["model"] is False and off["fields"] == {"cash_months": "6"}
    assert server.stated_numbers("60k, €60.000, 1.5 million, 2,5 and 75 000") == [60000, 60000, 1500000, server.Decimal("2.5"), 75000]
    with pytest.raises(server.Refused):
        server.understand("no_such_question", "x")
    with pytest.raises(server.Refused):
        server.understand("goal", "x" * 601)


def test_your_own_words_are_stored_next_to_the_values(tmp_path):
    from tools.lib import db as dblib
    ledger = tmp_path / "new.db"
    conn = dblib.connect(str(ledger), must_exist=False)
    dblib.init_schema(conn)
    conn.close()
    ctx = server.Context(str(ledger), tmp_path / "audit.jsonl")
    changes = server.interview_changes(ctx, {"saving": "400", "words": {"saving": "usually   about 400,\nmore in good months"}})
    assert [c[2] for c in changes][:2] == ["planned saving per month: 400",
                                           'in your own words (saving): "usually about 400, more in good months"']
    assert changes[1][1] == ["profile", "set", "--key=words.saving", "--value=usually about 400, more in good months"]
    with pytest.raises(server.Refused):
        server.interview_changes(ctx, {"words": {"not_a_question": "x"}})


def test_the_question_box_uses_the_local_model_over_read_only_tools(app, monkeypatch):
    from local_cfo import chat
    replies = iter([{"content": "", "tool_calls": [{"function": {"name": "net_worth", "arguments": {}}}]},
                    {"content": "Your net worth is EUR 228,607.98."}])
    seen = []

    def fake(model, messages, tools):
        seen.append(messages)
        return next(replies)
    monkeypatch.setattr(chat, "backend", lambda: ("fake", fake))
    monkeypatch.setattr(chat, "check", lambda model: {"ok": True})
    act(app, "interview", {"investing_experience": "new", "explanations": "explain_terms"})
    status, out = call(app, "/api/ask", {"question": "What is my net worth?"})
    assert status == 200 and out["ok"] is True and out["verified"] is True and "228,607.98" in out["answer"]
    assert out["tools"] == ["data_quality", "net_worth"] and out["follow_ups"] == server.FOLLOW_UPS["net_worth"]
    # the model said nothing about the demo's data being months old; the page gets that from code, with the answer
    assert out["data_notice"].startswith("Data check on ") and "prices out of date: 4 (oldest data from 2026-09-30)" in out["data_notice"]
    assert "accounts out of date: 5 (oldest data from 2026-09-30)" in out["data_notice"]
    assert "new to investing; wants financial terms explained" in seen[0][0]["content"]      # the first-run answers set the tone
    monkeypatch.setattr(chat, "check", lambda model: {"ok": False, "error": "not answering"})
    status, off = call(app, "/api/ask", {"question": "What is my net worth?"})
    assert off["ok"] is False and "not running" in off["error"]
    assert call(app, "/api/ask", {"question": ""})[0] == 400
    assert call(app, "/api/ask", {"question": "x"}, token=None)[0] == 403


def test_radars_and_accounts_screens_are_read_only_views(app):
    before = app["ledger"].read_bytes()
    status, r = call(app, "/api/radars")
    assert status == 200 and r["ok"] is True and len(r["radars"]) == 12 and r["inbox"]["items"] == []
    assert r["inbox"]["counts"] == {"new": 0, "kept": 0, "dismissed": 0, "adviser": 0}
    assert {t["slug"] for t in r["templates"]} == {x["slug"] for x in r["radars"]}
    assert {x["slug"] for x in r["radars"]} >= {"idle-cash", "concentration"} and all(x["valid"] for x in r["radars"])
    assert call(app, "/api/radars", token=None)[0] == 403
    accounts = call(app, "/api/state")[1]["accounts"]
    assert {a["account"] for a in accounts} >= {"DemoBank / Checking", "DemoBroker / Brokerage"}
    assert all("ref" not in k for a in accounts for k in a)          # no account reference on this screen
    assert app["ledger"].read_bytes() == before


def run_radar(app, slug, as_of="2026-09-30"):
    proc = subprocess.run([sys.executable, str(ROOT / "tools" / "radar_run.py"), "run", slug, f"--as-of={as_of}",
                           f"--radars-dir={app['radars']}", f"--db={app['ledger']}"], capture_output=True, text=True)
    return json.loads(proc.stdout)


def test_radar_results_are_an_inbox_whose_marks_go_through_the_preview_and_the_log(app):
    # demo portfolio 28432.00 with look-through; above the 10% position limit: Rest of US 8834.56 (31.1%), Bitcoin 7400.00
    # (26.0%), Acme 2500.00 + 1523.20 = 4023.20 (14.2%), NL Company 3300.00 + 304.64 = 3604.64 (12.7%), Rest of Europe
    # 3046.40 (10.7%): five findings, one inbox item
    assert run_radar(app, "concentration")["finding_count"] == 5
    run_radar(app, "concentration")                       # the same findings again: still one item, found twice
    box = call(app, "/api/radars")[1]["inbox"]
    assert box["counts"] == {"new": 1, "kept": 0, "dismissed": 0, "adviser": 0} and len(box["items"]) == 1
    item = box["items"][0]
    assert (item["radar"], item["status"], item["finding_count"], item["runs"]) == ("concentration", "new", 5, 2)
    assert item["findings"][0] == "Rest of US is 31.1% of the portfolio (8,834.56 EUR); the limit is 10.0%"
    mark = {"slug": "concentration", "fingerprint": item["fingerprint"]}
    before = app["ledger"].read_bytes()
    status, pv = act(app, "radar_triage", {**mark, "status": "dismissed"}, preview=True)
    assert status == 200 and pv["summary"] == (f"the 'Concentration' Radar result (concentration {item['fingerprint'][:8]}) "
                                               "found 2026-09-30: dismiss it (it was new)")
    assert app["ledger"].read_bytes() == before and not app["audit"].exists()          # the preview wrote nothing
    assert act(app, "radar_triage", {**mark, "status": "dismissed"})[1]["ok"] is True
    box = call(app, "/api/radars?status=dismissed")[1]["inbox"]
    assert box["counts"]["dismissed"] == 1 and box["counts"]["new"] == 0 and box["items"][0]["status"] == "dismissed"
    assert act(app, "radar_triage", {**mark, "status": "dismissed"})[0] == 400              # already so: nothing to store
    assert act(app, "radar_triage", {**mark, "status": "adviser"})[1]["ok"] is True
    assert act(app, "radar_triage", {**mark, "status": "new"})[1]["ok"] is True             # back in the inbox
    assert call(app, "/api/radars")[1]["inbox"]["counts"]["new"] == 1
    for bad in ({**mark, "status": "deleted"}, {**mark, "fingerprint": "0" * 32, "status": "kept"},
                {**mark, "fingerprint": "x; rm", "status": "kept"}, {**mark, "slug": "../concentration", "status": "kept"}):
        assert act(app, "radar_triage", bad)[0] == 400, bad
    log = [json.loads(line) for line in app["audit"].read_text().splitlines()]
    assert [(e["action"], e["stage"]) for e in log] == [("radar_triage", "asked"), ("radar_triage", "done")] * 3


def test_follow_up_questions_are_chosen_by_code_from_the_tools_that_answered():
    from local_cfo import chat
    nw = server.FOLLOW_UPS["net_worth"]
    assert server.follow_ups(["data_quality", "net_worth"], "What is my net worth?") == nw
    # the question just asked is never offered again
    assert server.follow_ups(["data_quality", "net_worth"], "why did my  net worth change in the last month") == nw[1:]
    # the tool that answered last leads; the data check only counts when nothing else answered
    assert server.follow_ups(["data_quality", "allocation", "concentration"], "x") == server.FOLLOW_UPS["concentration"]
    assert server.follow_ups(["data_quality"], "x") == server.FOLLOW_UPS["data_quality"]
    assert server.follow_ups([], "x") == [] and server.follow_ups(["no_such_tool"], "x") == []
    # every follow-up is worded so the question box routes it straight to a tool, and never to the one that just answered
    for tool, questions in server.FOLLOW_UPS.items():
        assert 2 <= len(questions) <= 3, tool
        for q in questions:
            routed = chat.route(q, "2026-09-30")
            assert routed is not None and routed[0] != tool, (tool, q)


def test_a_radar_is_made_from_a_template_only_from_the_exact_file_that_was_shown(app):
    args = {"template": "idle-cash", "slug": "idle-cash-6", "params": {"find.0.limit": "6", "name": "Idle cash, 6 months"}}
    status, pv = act(app, "radar_create", args, preview=True)
    assert status == 200 and "find.0.limit 12 -> 6; name Idle cash -> Idle cash, 6 months" in pv["summary"]
    assert "    limit: 6\n" in pv["text"] and 'name: "Idle cash, 6 months"\n' in pv["text"] and "check: cashflow.py\n" in pv["text"]
    target = app["radars"] / "idle-cash-6.md"
    assert not target.exists() and not app["audit"].exists()                               # the preview wrote nothing
    assert "show the file first" in act(app, "radar_create", args)[1]["error"]             # no text seen, no file
    assert act(app, "radar_create", {**args, "expect": "0" * 64})[0] == 400 and not target.exists()
    status, out = act(app, "radar_create", {**args, "expect": pv["sha256"]})
    assert status == 200 and out["ok"] is True and target.read_text(encoding="utf-8") == pv["text"]
    radars = {x["slug"]: x for x in call(app, "/api/radars")[1]["radars"]}
    assert radars["idle-cash-6"]["valid"] is True and radars["idle-cash-6"]["name"] == "Idle cash, 6 months"
    assert act(app, "radar_create", {**args, "expect": pv["sha256"]})[0] == 400              # never overwritten
    for bad in ({**args, "slug": "idle-cash-7", "params": {"check": "net_worth.py"}}, {**args, "slug": "Bad Slug"},
                {**args, "slug": "idle-cash-7", "params": {"find.0.path": "liquid_cash"}}, {**args, "slug": "idle-cash-7", "params": []}):
        assert act(app, "radar_create", bad, preview=True)[0] == 400, bad
    log = [json.loads(line) for line in app["audit"].read_text().splitlines()]
    # the try with a text that was never shown reached the tool, which refused it: logged as not done
    assert [(e["action"], e["stage"], e.get("ok")) for e in log] == [("radar_create", "asked", None), ("radar_create", "done", False),
                                                                     ("radar_create", "asked", None), ("radar_create", "done", True)]


def test_an_account_is_added_with_its_institution_and_its_reference_is_only_ever_shown_masked(app):
    iban = "NL91 ABNA 0417 1643 00"
    new = {"institution": "NewBank", "institution_kind": "bank", "country": "nl", "name": "Savings", "kind": "savings",
           "currency": "eur", "reference": iban}
    before = app["ledger"].read_bytes()
    status, pv = act(app, "account_add", new, preview=True)
    assert status == 200 and pv["summary"] == ("new institution 'NewBank' (bank, NL); then new savings account 'Savings' at "
                                               "NewBank, in EUR, reference **************4300, data from statement files")
    assert app["ledger"].read_bytes() == before and not app["audit"].exists()
    status, out = act(app, "account_add", new)
    assert status == 200 and out["ok"] is True
    assert "NewBank / Savings" in {a["account"] for a in call(app, "/api/state")[1]["accounts"]}
    log = app["audit"].read_text()
    assert "0417" not in log and "NL91" not in log and "ABNA" not in log                  # only the last four, masked
    assert [(json.loads(x)["stage"]) for x in log.splitlines()] == ["asked", "done", "asked", "done"]
    # an existing institution is found whatever the case, so only the account is added
    pv = act(app, "account_add", {"institution": "demobank", "name": "Card", "kind": "credit_card", "sync_method": "manual"}, preview=True)[1]
    assert pv["summary"] == ("new credit card account 'Card' at DemoBank, in EUR, no account reference, a debt (its balances are "
                             "the amount owed), balances typed in by hand")
    for bad in ({**new}, {**new, "name": "Other", "currency": "EURO"}, {**new, "name": "Other", "reference": "NL91-ABNA-0417"},
                {**new, "name": "Other", "kind": "shares"}, {**new, "institution": "Brand new", "institution_kind": ""},
                {**new, "name": "Other", "reference": "--db=/tmp/x"}, {**new, "institution": "Brand new", "country": "NLD"}):
        assert act(app, "account_add", bad, preview=True)[0] == 400, bad                     # the first: already there


def test_a_manual_asset_and_a_loan_are_added_with_a_dated_value_and_its_source(app):
    car = {"name": "Car", "kind": "vehicle", "value": "12000", "currency": "EUR", "as_of": "2026-09-30", "method": "market_listing",
           "note": "listing site estimate", "acquired_date": "2023-01-05", "acquired_cost": "21000"}
    before = app["ledger"].read_bytes()
    pv = act(app, "asset_add", car, preview=True)[1]["summary"]
    assert pv == "new vehicle 'Car', worth 12000 EUR on 2026-09-30 (market listing: \"listing site estimate\"), bought on 2023-01-05 for 21000 EUR"
    assert app["ledger"].read_bytes() == before
    assert act(app, "asset_add", car)[1]["ok"] is True
    loan = {"name": "Car loan", "kind": "loan", "value": "8000", "as_of": "2026-09-30", "note": "lender statement Sep 2026",
            "interest_rate": "6.9", "monthly_payment": "250", "end_date": "2029-12-01", "linked_to": "car", "repayment": "annuity"}
    pv = act(app, "liability_add", loan, preview=True)[1]["summary"]
    # 6.9 percent a year is stored as the fraction 0.069
    assert pv == ("new loan 'Car loan': 8000 EUR owed on 2026-09-30 (statement: \"lender statement Sep 2026\"), interest 6.9% a year "
                  "(stored as 0.069), 250 EUR a month, ends 2029-12-01, secured on 'Car', repaid as annuity (kept in its notes)")
    assert act(app, "liability_add", loan)[1]["ok"] is True
    items = {i["name"]: i for i in call(app, "/api/state")[1]["manual"]["items"]}
    assert (items["Car"]["value"], items["Car"]["valued_on"], items["Car"]["method"]) == ("12000.00", "2026-09-30", "market_listing")
    assert items["Car loan"]["is_liability"] is True and items["Car loan"]["linked_to"] == "Car"
    assert (items["Car loan"]["value"], items["Car loan"]["interest_rate"], items["Car loan"]["end_date"]) == ("8000.00", "0.069", "2029-12-01")
    for action, bad in (("asset_add", {**car, "name": "home"}), ("asset_add", {**car, "name": "Boat", "as_of": "2999-01-01"}),
                        ("asset_add", {**car, "name": "Boat", "kind": "mortgage"}), ("asset_add", {**car, "name": "Boat", "value": "-5"}),
                        ("asset_add", {**car, "name": "Boat", "method": "guess"}), ("asset_add", {**car, "name": "Boat", "note": ""}),
                        ("liability_add", {**loan, "name": "Loan 2", "interest_rate": "100"}),
                        ("liability_add", {**loan, "name": "Loan 2", "end_date": "2026-01-01"}),
                        ("liability_add", {**loan, "name": "Loan 2", "linked_to": "Car loan"}),
                        ("liability_add", {**loan, "name": "Loan 2", "monthly_payment": ""}),
                        ("liability_add", {**loan, "name": "Loan 2", "kind": "vehicle"})):
        assert act(app, action, bad, preview=True)[0] == 400, (action, bad)


def test_review_fixes_for_the_add_forms(app):
    before = app["ledger"].read_bytes()
    # a new institution with an IBAN the ledger already has: refused in the preview, before the institution is stored
    clash = {"institution": "OtherBank", "institution_kind": "bank", "name": "Old", "kind": "checking",
             "reference": "nl00 demo 0000 0000 01"}                       # DemoBank / Checking, seed_demo.py
    status, out = act(app, "account_add", clash, preview=True)
    assert status == 400 and out["error"] == "an account with the reference **************0001 is already in the ledger"
    assert act(app, "account_add", clash)[0] == 400 and app["ledger"].read_bytes() == before
    assert "OtherBank" not in {i["name"] for i in call(app, "/api/state")[1]["institutions"]}
    # an account number typed into a free-text field is refused, wherever it is: names, notes, typed answers
    iban = "NL91ABNA0417164300"
    for action, args in (("asset_add", {"name": iban, "kind": "vehicle", "value": "1", "as_of": "2026-09-30", "note": "x"}),
                         ("asset_add", {"name": "Boat", "kind": "vehicle", "value": "1", "as_of": "2026-09-30", "note": f"paid from {iban}"}),
                         ("account_add", {"institution": "DemoBank", "name": "NL91 ABNA 0417 1643 00", "kind": "savings"}),
                         ("goal_set", {"name": "123456789012", "amount": "5"}),
                         ("interview", {"words": {"saving": f"from {iban}"}})):
        status, out = act(app, action, args, preview=True)
        assert status == 400 and "account number" in out["error"], (action, args)
    # a reference must be long enough that its masked form hides something
    assert act(app, "account_add", {"institution": "DemoBank", "name": "Short", "kind": "savings", "reference": "1234"}, preview=True)[0] == 400
    assert "*" in act(app, "account_add", {"institution": "DemoBank", "name": "Short", "kind": "savings", "reference": "12345678"},
                      preview=True)[1]["summary"]
    # only currencies the ledger can convert: EUR and the USD rates of seed_demo.py
    assert call(app, "/api/state")[1]["currencies"] == ["EUR", "USD"]
    car = {"name": "Car", "kind": "vehicle", "value": "12000", "as_of": "2026-09-30", "note": "listing", "currency": "USD"}
    assert act(app, "asset_add", car, preview=True)[0] == 200
    status, out = act(app, "asset_add", {**car, "currency": "QQQ"}, preview=True)
    assert status == 400 and "no exchange rate for QQQ" in out["error"]
    assert act(app, "account_add", {"institution": "DemoBank", "name": "Q", "kind": "savings", "currency": "QQQ"}, preview=True)[0] == 400
    # a purchase after the value date, a rate outside 0 to 25 percent, a loan with interest and no payment
    assert "purchase date" in act(app, "asset_add", {**car, "acquired_date": "2026-09-29", "as_of": "2026-09-28"}, preview=True)[1]["error"]
    loan = {"name": "Loan", "kind": "loan", "value": "8000", "as_of": "2026-09-30", "note": "statement", "interest_rate": "6.9",
            "monthly_payment": "250", "end_date": "2029-12-01"}
    assert act(app, "liability_add", loan, preview=True)[0] == 200
    assert act(app, "liability_add", {**loan, "interest_rate": "25"}, preview=True)[0] == 200
    for bad in ({**loan, "interest_rate": "25.01"}, {**loan, "interest_rate": "60"}, {**loan, "monthly_payment": "0"}):
        assert act(app, "liability_add", bad, preview=True)[0] == 400, bad
    assert act(app, "liability_add", {**loan, "interest_rate": "0", "monthly_payment": "0"}, preview=True)[0] == 200
    assert app["ledger"].read_bytes() == before and not app["audit"].exists()


def test_the_inbox_filter_is_applied_by_the_server(app):
    run_radar(app, "concentration")
    run_radar(app, "idle-cash")
    items = call(app, "/api/radars?status=new")[1]["inbox"]["items"]
    assert sorted(i["radar"] for i in items) == ["concentration", "idle-cash"]
    act(app, "radar_triage", {"slug": "idle-cash", "fingerprint": next(i["fingerprint"] for i in items if i["radar"] == "idle-cash"),
                              "status": "kept"})
    kept = call(app, "/api/radars?status=kept")[1]["inbox"]
    assert kept["status"] == "kept" and [i["radar"] for i in kept["items"]] == ["idle-cash"]
    assert [i["radar"] for i in call(app, "/api/radars")[1]["inbox"]["items"]] == ["concentration"]     # default: new
    assert call(app, "/api/radars?status=--limit=5")[1]["inbox"]["status"] == "new"                    # odd value: new
    assert kept["counts"] == {"new": 1, "kept": 1, "dismissed": 0, "adviser": 0}


def test_a_band_that_is_upside_down_is_refused_at_the_preview_not_after_the_yes(app):
    # the demo ledger has asset class etf at min 0.50, target 0.60, max 0.70
    status, out = act(app, "target_set", {"dimension": "asset_class", "bucket": "etf", "min": "80", "max": "70"}, preview=True)
    assert status == 400 and out["error"] == "the minimum is above the maximum"
    # only a minimum is typed: the stored maximum (0.70) is kept, and 0.80 is above it
    status, out = act(app, "target_set", {"dimension": "asset_class", "bucket": "etf", "min": "80"}, preview=True)
    assert status == 400 and out["error"] == "the minimum is above the maximum (the stored max is 0.70)"
    # a maximum below the stored target (0.60)
    status, out = act(app, "target_set", {"dimension": "asset_class", "bucket": "etf", "min": "10", "max": "55"}, preview=True)
    assert status == 400 and out["error"] == "the target must lie between the minimum and the maximum (the stored target is 0.60)"
    assert not app["audit"].exists()                               # nothing was asked of a tool, nothing was logged
    # one kept field reads as one
    status, out = act(app, "target_set", {"dimension": "asset_class", "bucket": "etf", "min": "55", "max": "65"}, preview=True)
    assert status == 200 and out["summary"].endswith("This changes the existing target; target stays as it is")


def test_the_change_log_sits_next_to_the_ledger_it_is_about(tmp_path):
    ledger = tmp_path / "elsewhere" / "demo.db"
    ledger.parent.mkdir()
    seed_demo.build(str(ledger))
    httpd, token, _ = server.serve(0, str(ledger))                 # no audit path given, as when the app is started
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        here = {"port": httpd.server_address[1]}
        status, out = call(here, "/api/action", {"action": "saving_set", "args": {"amount": "500"}}, token=token)
        assert status == 200 and out["ok"] is True
    finally:
        httpd.shutdown()
    lines = (ledger.parent / "app_audit.jsonl").read_text().splitlines()
    assert [json.loads(x)["stage"] for x in lines] == ["asked", "done"]

