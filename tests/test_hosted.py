"""The hosted app: the vault (encrypted versions), the password door, and one working copy per change.
Everything runs on the synthetic demo ledger with a folder as storage; no key, no network, nothing real."""
from __future__ import annotations

import importlib.util
import io
import json
import re
import tarfile
import threading
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
from app import hosted                                  # noqa: E402
from tools.lib import vault as V                        # noqa: E402


def load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


preview = load("deploy/app/preview.py", "app_preview")


# ---- the vault

@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    """One demo vault for the read-only tests: (vault, the folder its storage is in)."""
    tmp = tmp_path_factory.mktemp("vault")
    return preview.demo_vault(tmp), tmp


def test_bundle_holds_only_the_fixed_list(tmp_path):
    data = tmp_path / "data"
    (data / "conversations").mkdir(parents=True)
    (data / "imports" / "app_uploads").mkdir(parents=True)
    (data / "imports" / "bank").mkdir()
    (data / "hosted_app").mkdir()
    (data / "backups").mkdir()
    import sqlite3
    c = sqlite3.connect(data / "ledger.db")
    c.execute("create table t(x)")
    c.execute("insert into t values (7)")
    c.commit()
    c.close()
    (data / "app_audit.jsonl").write_text('{"a": 1}\n')
    (data / "conversations" / "c1.json").write_text("{}")
    (data / "imports" / "app_uploads" / "up.csv").write_text("a;b")
    (data / "imports" / "bank" / "statement.csv").write_text("never packed")
    (data / "hosted_app" / "password.txt").write_text("never packed")
    (data / "backups" / "old.db").write_text("never packed")
    (data / "paper_account.json").write_text("never packed")
    assert V.members(data) == ["app_audit.jsonl", "conversations/c1.json", "imports/app_uploads/up.csv", "ledger.db"]
    plain = V.pack(data)
    assert b"never packed" not in __import__("gzip").decompress(plain)
    out = tmp_path / "out"
    assert sorted(V.unpack(plain, out)) == V.members(data)
    assert sqlite3.connect(out / "ledger.db").execute("select x from t").fetchone() == (7,)
    assert (out / "ledger.db").stat().st_mode & 0o077 == 0            # private from the first byte


def test_unpack_refuses_what_does_not_belong(tmp_path):
    def bundle(name, kind=tarfile.REGTYPE, link=""):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.size = kind, link, 0 if kind != tarfile.REGTYPE else 1
            tar.addfile(info, io.BytesIO(b"x") if kind == tarfile.REGTYPE else None)
        return buf.getvalue()
    for bad in (bundle("../escape"), bundle("/etc/passwd"), bundle("conversations/../../x"), bundle(".env"),
                bundle("tools/evil.py"), bundle("conversations/l", tarfile.SYMTYPE, "/etc/passwd")):
        with pytest.raises(V.VaultError):
            V.unpack(bad, tmp_path / "o")
    with pytest.raises(V.VaultError):                                   # no ledger in it
        V.unpack(bundle("conversations/a.json"), tmp_path / "o2")
    assert not (tmp_path / "escape").exists()


def test_sealed_bytes_open_only_with_the_key_under_their_own_name():
    key, other = V.read_key(V.new_key()), V.read_key(V.new_key())
    blob = V.seal(key, "ledger", 12, b"the figures")
    assert b"the figures" not in blob
    assert V.unseal(key, "ledger", 12, blob) == b"the figures"
    for k, name, version, data in ((other, "ledger", 12, blob), (key, "ledger", 13, blob), (key, "demo", 12, blob),
                                   (key, "ledger", 12, blob[:-1] + bytes([blob[-1] ^ 1])), (key, "ledger", 12, b"junk")):
        with pytest.raises(V.VaultError):
            V.unseal(k, name, version, data)
    for bad in (None, "", "short", "not base64 !!"):
        with pytest.raises(V.VaultError):
            V.read_key(bad)


def test_a_version_is_written_once_and_the_lock_is_one_holder(tmp_path):
    v = V.Vault(V.DirStorage(tmp_path / "s"), V.read_key(V.new_key()), "ledger")
    assert v.latest() is None
    assert v.store(1, b"one") and v.store(2, b"two")
    assert v.store(2, b"someone else") is False                        # the second writer of version 2 is refused
    assert v.fetch(2) == b"two" and v.latest() == 2 and v.versions() == [1, 2]
    stored = (tmp_path / "s" / "ledger" / "v" / "00000002").read_bytes()
    assert b"two" not in stored                                         # only encrypted bytes reach the storage
    with pytest.raises(V.VaultError):
        v.fetch(9)
    for n in range(3, 8):
        v.store(n, b"x")
    assert v.prune(keep=3) == 4 and v.versions() == [5, 6, 7]
    assert v.lock("daily job", now=1000.0) and not v.lock("someone else", now=1100.0)
    assert v.lock_info(now=1100.0)["holder"] == "daily job"
    assert v.lock_info(now=1000.0 + V.LOCK_SECONDS + 1) is None         # left behind: does not count
    assert v.lock("next job", now=1000.0 + V.LOCK_SECONDS + 1)
    v.unlock()
    assert v.lock_info() is None
    with pytest.raises(V.VaultError):
        V.Vault(V.DirStorage(tmp_path), b"k" * 32, "../up")


def test_supabase_storage_calls(tmp_path):
    """The requests it sends, against a stand-in that answers like Supabase Storage."""
    calls, objects = [], {}

    class R:
        def __init__(self, status, body=None, content=b""):
            self.status_code, self._body, self.content = status, body, content
            self.text = json.dumps(body) if body is not None else ""

        def json(self):
            return self._body

    def http(method, url, headers=None, data=None, json=None, timeout=None):
        path = url.split("/storage/v1", 1)[1]
        calls.append((method, path, dict(headers or {})))
        assert headers["Authorization"] == "Bearer sb_secret_x" and url.startswith("https://p.supabase.co/")
        if path == "/bucket/box":
            return R(200, {"id": "box", "public": False})
        if method == "POST" and path.startswith("/object/list/"):
            names = sorted((n.rsplit("/", 1)[1] for n in objects if n.startswith(json["prefix"] + "/")),
                           reverse=json["sortBy"]["order"] == "desc")
            return R(200, [{"name": n, "id": "1"} for n in names][:json["limit"]] + ([{"name": "sub", "id": None}] if not names else []))
        if method == "POST":
            name = path.split("/object/box/", 1)[1]
            if name in objects:
                return R(400, {"statusCode": "409", "error": "Duplicate", "message": "The resource already exists"})
            assert headers["x-upsert"] == "false"
            objects[name] = data
            return R(200, {"Key": name})
        if method == "GET":
            name = path.split("/object/box/", 1)[1]
            return R(200, content=objects[name]) if name in objects else R(400, {"statusCode": "404", "error": "not_found"})
        if method == "DELETE":
            for p in json["prefixes"]:
                objects.pop(p, None)
            return R(200, [])
        raise AssertionError(path)

    s = V.Storage("https://p.supabase.co", "sb_secret_x", "box", http)
    s.ensure()
    v = V.Vault(s, V.read_key(V.new_key()), "ledger")
    assert v.latest() is None
    assert v.store(1, b"a") and not v.store(1, b"b") and v.store(2, b"c")
    assert v.latest() == 2 and v.versions() == [1, 2] and v.fetch(1) == b"a"
    assert s.get("ledger/v/00000009") is None
    assert v.lock("job") and not v.lock("other")
    v.unlock()
    assert "ledger/lock" not in objects
    with pytest.raises(V.VaultError):
        V.Storage("http://p.supabase.co", "sb_secret_x", "box")
    with pytest.raises(V.VaultError):
        V.Storage("https://p.supabase.co", "sb_publishable_x", "box")

    def public(method, url, **kw):
        return R(200, {"id": "box", "public": True})
    with pytest.raises(V.VaultError):                                   # a public bucket is never used
        V.Storage("https://p.supabase.co", "sb_secret_x", "box", public).ensure()
    with pytest.raises(V.VaultError) as e:
        V.from_settings({"SUPABASE_URL": "https://p.supabase.co"})
    assert "VAULT_KEY" in str(e.value) and "SUPABASE_SECRET_KEY" in str(e.value)


# ---- the door and the app behind it

class Site:
    def __init__(self, tmp: Path):
        self.front = preview.make(tmp, pause=lambda s: None)
        self.vault = self.front.working.vault
        self.httpd = preview.serve(self.front, 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def visitor(self, signed_in: bool = True) -> "Visitor":
        return Visitor(self, signed_in)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Visitor:
    def __init__(self, site: Site, signed_in: bool):
        self.site, self.s, self.token = site, requests.Session(), ""
        if signed_in:
            r = self.s.post(site.base + "/login", data={"password": preview.PASSWORD}, allow_redirects=False)
            assert r.status_code == 303 and hosted.COOKIE in r.headers["Set-Cookie"]
            page = self.s.get(site.base + "/").text
            self.token = re.search(r'const TOKEN = "([0-9a-f]{40})";', page).group(1)

    def get(self, path, **kw):
        return self.s.get(self.site.base + path, headers={"X-App-Token": self.token}, **kw)

    def post(self, path, body, token=None, headers=None):
        return self.s.post(self.site.base + path, data=json.dumps(body),
                           headers={"X-App-Token": self.token if token is None else token, "Content-Type": "application/json", **(headers or {})})


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    s = Site(tmp_path_factory.mktemp("site"))
    yield s
    s.close()


def test_nothing_is_answered_without_the_password(site):
    v = site.visitor(signed_in=False)
    r = v.s.get(site.base + "/")
    assert r.status_code == 200 and 'name="password"' in r.text and "TOKEN" not in r.text
    for path in ("/api/state", "/api/radars", "/api/conversations", "/api/cleanup", "/dashboard", "/anything"):
        r = v.s.get(site.base + path)
        assert r.status_code == 401 and "net_worth" not in r.text, path
    for path in ("/api/action", "/api/ask", "/api/import", "/api/research"):
        assert v.post(path, {"action": "goal_set", "args": {}}).status_code == 401, path
    r = v.s.post(site.base + "/login", data={"password": "wrong-password-1234"}, allow_redirects=False)
    assert r.status_code == 401 and "Set-Cookie" not in r.headers
    v.s.cookies.set(hosted.COOKIE, "9999999999.abcd.deadbeef")              # a made-up session
    assert v.s.get(site.base + "/api/state").status_code == 401
    old = hosted.new_session(site.front.key, 1000.0)                    # a real one that has run out
    v.s.cookies.set(hosted.COOKIE, old)
    assert v.s.get(site.base + "/api/state").status_code == 401


def test_the_door_stays_shut_without_a_password_setting(tmp_path):
    front = hosted.Hosted(hosted.Working(None, tmp_path), None, None, secure=False)
    httpd = preview.serve(front, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        assert requests.get(base + "/").status_code == 503
        assert requests.post(base + "/login", data={"password": "x" * 20}).status_code == 503
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_signed_in_the_app_shows_the_demo_ledger(site):
    v, before = site.visitor(), site.vault.versions()
    page = v.s.get(site.base + "/")
    assert page.status_code == 200 and 'const HOSTED = "yes" === "yes";' in page.text
    assert "frame-ancestors" in page.headers["Content-Security-Policy"] and page.headers["Cache-Control"] == "no-store"
    state = v.get("/api/state").json()
    assert state["ok"] and state["net_worth"]["ok"] and state["accounts"]
    assert v.s.get(site.base + "/api/state").status_code == 403          # the cookie alone is not enough: the page token too
    assert v.get("/api/radars").status_code == 200 and v.get("/api/cleanup").json()
    assert site.vault.versions() == before                              # looking stores nothing
    dash = v.s.get(site.base + "/dashboard")
    assert dash.status_code == 200 and "<html" in dash.text.lower()
    version, folder = site.front.working.current()
    assert V.manifest(folder) == site.front.working.base(version)       # and leaves the shared read copy as it was
    r = v.s.get(site.base + "/logout", allow_redirects=False)
    assert r.status_code == 303 and "Max-Age=0" in r.headers["Set-Cookie"]


def test_a_request_from_another_site_is_refused(site):
    v = site.visitor()
    goal = {"action": "goal_set", "preview": True, "args": {"name": "Buffer", "amount": "1000", "date": "2030-01-01"}}
    assert v.post("/api/action", goal, headers={"Origin": "https://evil.example"}).status_code == 403
    assert v.post("/api/action", goal, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert v.post("/api/action", goal, token="0" * 40).status_code == 403
    other = site.visitor()                                              # another session's token does not fit this one
    v.s.cookies.clear()
    v.s.cookies.update(other.s.cookies)
    assert (v.token != other.token) and v.post("/api/action", goal).status_code == 403


def change_log(folder: Path) -> list[str]:
    """The lines of the change log in an unpacked version; none when nothing was changed yet."""
    log = folder / "app_audit.jsonl"
    return log.read_text().splitlines() if log.exists() else []


def test_a_change_becomes_the_next_version_and_a_preview_does_not(site):
    v = site.visitor()
    before = site.vault.versions()
    cat = v.get("/api/state").json()["expense_categories"][0]
    r = v.post("/api/action", {"action": "budget_set", "preview": True, "args": {"category": cat, "monthly": "321"}})
    assert r.status_code == 200 and r.json()["preview"] and site.vault.versions() == before
    r = v.post("/api/action", {"action": "budget_set", "args": {"category": cat, "monthly": "321"}})
    assert r.status_code == 200 and r.json()["ok"], r.text
    after = site.vault.versions()
    assert after == before + [before[-1] + 1]
    # the new version holds the change and its line in the change log; the one before does not
    new, old = Path(site.front.working.root.parent / "check-new"), Path(site.front.working.root.parent / "check-old")
    V.unpack(site.vault.fetch(after[-1]), new)
    V.unpack(site.vault.fetch(before[-1]), old)
    was, now = change_log(old), change_log(new)                         # whatever earlier tests left in it, this change comes on top
    assert now[:len(was)] == was and len(now) > len(was) and all("budget" in line for line in now[len(was):])
    assert V.manifest(new)["ledger.db"] != V.manifest(old)["ledger.db"]
    budgets = v.get("/api/state").json()["budgets"]["budgets"]
    assert any(b.get("category") == cat for b in budgets)


def test_what_cannot_work_on_a_server_is_refused_with_the_reason(site):
    v = site.visitor()
    before = site.vault.versions()
    r = v.post("/api/research", {"question": "x"})
    assert r.status_code == 400 and "Mac" in r.json()["error"]
    r = v.post("/api/action", {"action": "radar_create", "args": {}})
    assert r.status_code == 400 and "Radar" in r.json()["error"]
    assert v.post("/api/nothing", {}).status_code == 404
    assert site.vault.versions() == before


def test_a_server_whose_chat_is_off_says_so_and_names_no_model_on_a_mac(site, monkeypatch):
    """`set_up.py keys --chat-off` (and a demo sent from a Mac that is not on Claude) leaves CHAT_BACKEND=ollama on the
    server: a model on the machine itself, which a server has not. The owner reads the answer on a phone."""
    from local_cfo import chat
    server, looked = hosted.server, []
    monkeypatch.setenv("CHAT_BACKEND", "ollama")
    monkeypatch.setattr(chat, "check", lambda model: looked.append(model) or {"ok": False, "error": "nothing listens on 127.0.0.1"})
    v, before = site.visitor(), site.vault.versions()
    here = v.post("/api/ask", {"question": "What is my net worth?"}).json()     # the preview on this Mac is not the server:
    assert "The model on this Mac is not running" in here["error"] and looked   # it may use this Mac's own model, and says so
    assert v.get("/api/state").json()["chat"]["off"] is False
    assert 'os.environ.setdefault("PLUTUS_HOSTED", "1")' in (ROOT / "deploy" / "app" / "api" / "app.py").read_text()
    monkeypatch.setenv("PLUTUS_HOSTED", "1")                                  # as the function on Vercel sets it when it is loaded
    looked.clear()
    plain = v.post("/api/ask", {"question": "What is my net worth?"})
    lines = [json.loads(line) for line in v.post("/api/ask", {"question": "What is my net worth?", "stream": True}).text.splitlines()]
    assert plain.status_code == 200 and plain.json() == {"ok": False, "error": server.CHAT_OFF} == lines[-1]["value"]
    for word in ("Ollama", "this Mac", "Applications"):                         # old: "Open the Ollama app (in your Applications folder ...)"
        assert word not in plain.text, word
    assert "switched off" in server.CHAT_OFF and "nothing goes to Anthropic" in server.CHAT_OFF and "set_up.py keys" in server.CHAT_OFF
    assert looked == []                                                         # and no model is looked for on the server itself
    said = v.get("/api/state").json()["chat"]                                   # old: model qwen2.5:7b, as if one answered there
    assert said == {"backend": "ollama", "model": None, "scope": None, "leaves_this_mac": False, "conversations": False, "off": True}
    assert 'who.off ? "The chat is switched off in the hosted app' in v.s.get(site.base + "/").text    # the page's own line for it
    assert site.vault.versions() == before
    monkeypatch.setenv("CHAT_BACKEND", "claude")                                # a server on Claude has a chat: this is not for it
    assert server.chat_off("claude") is False and server.chat_info()["off"] is False and server.chat_info()["leaves_this_mac"]


def test_while_the_daily_job_holds_the_lock_nothing_changes(site):
    v = site.visitor()
    before = site.vault.versions()
    assert site.vault.lock("daily job on the Mac")
    try:
        cat = v.get("/api/state").json()["expense_categories"][0]      # looking still works
        r = v.post("/api/action", {"action": "budget_set", "args": {"category": cat, "monthly": "999"}})
        assert r.status_code == 409 and "daily job" in r.json()["error"]
        assert site.vault.versions() == before
    finally:
        site.vault.unlock()


def test_a_change_is_done_again_when_someone_else_stored_first(site):
    """Another writer (the Mac) stores the next version between this request's copy and its save."""
    v = site.visitor()
    cat = v.get("/api/state").json()["expense_categories"][1]
    working, real = site.front.working, site.front.working.commit
    stolen, began = [], Path(site.front.working.root.parent / "check-began")
    V.unpack(site.vault.fetch(site.vault.latest()), began)

    def commit(scratch, base_version):
        if not stolen:                                                  # the Mac gets in first, once
            assert site.vault.store(base_version + 1, site.vault.fetch(base_version))
            stolen.append(base_version + 1)
        return real(scratch, base_version)

    working.commit = commit
    try:
        r = v.post("/api/action", {"action": "budget_set", "args": {"category": cat, "monthly": "55"}})
    finally:
        del working.commit
    assert r.status_code == 200 and r.json()["ok"]
    assert site.vault.latest() == stolen[0] + 1                         # stored on top of the Mac's version, not over it
    out = Path(site.front.working.root.parent / "check-retry")
    V.unpack(site.vault.fetch(site.vault.latest()), out)
    done = [sum('"stage": "done"' in line for line in change_log(folder)) for folder in (began, out)]
    assert done[1] == done[0] + 1                                       # done once, on top of what was there: not lost, not twice


def ledger(path: Path, value: int) -> None:
    import sqlite3
    path.unlink(missing_ok=True)
    c = sqlite3.connect(path)
    c.execute("create table t(x)")
    c.execute("insert into t values (?)", (value,))
    c.commit()
    c.close()


def three(tmp_path):
    out = []
    for name in ("base", "mac", "cloud"):
        d = tmp_path / name
        (d / "conversations").mkdir(parents=True)
        ledger(d / "ledger.db", 1)
        (d / "app_audit.jsonl").write_text("one\n")
        (d / "conversations" / "old.json").write_text("{}")
        out.append(d)
    return out


def test_merge_takes_what_one_side_changed_and_both_sides_of_the_change_log(tmp_path):
    base_dir, mac, cloud = three(tmp_path)
    base = V.manifest(base_dir)
    assert V.manifest(mac) == base                                      # the same ledger hashes the same everywhere
    ledger(mac / "ledger.db", 2)                                        # the Mac imported something
    (mac / "app_audit.jsonl").write_text("one\nmac\n")
    (cloud / "conversations" / "new.json").write_text('{"turns": 1}')   # a question was asked online
    (cloud / "conversations" / "old.json").unlink()                     # and a conversation deleted there
    (cloud / "app_audit.jsonl").write_text("one\ncloud\n")
    assert V.merge(base, mac, cloud) == []
    import sqlite3
    assert sqlite3.connect(mac / "ledger.db").execute("select x from t").fetchone() == (2,)
    assert (mac / "conversations" / "new.json").read_text() == '{"turns": 1}' and not (mac / "conversations" / "old.json").exists()
    assert (mac / "app_audit.jsonl").read_text() == "one\nmac\ncloud\n"
    assert V.merge(base, mac, cloud) == []                              # doing it again changes nothing
    assert (mac / "app_audit.jsonl").read_text() == "one\nmac\ncloud\n"


def test_merge_takes_the_other_ledger_when_only_that_side_changed_it(tmp_path):
    base_dir, mac, cloud = three(tmp_path)
    ledger(cloud / "ledger.db", 5)                                      # a budget was set online
    assert V.merge(V.manifest(base_dir), mac, cloud) == []
    assert V.manifest(mac)["ledger.db"] == V.manifest(cloud)["ledger.db"]


def test_merge_refuses_two_different_ledgers_and_writes_nothing(tmp_path):
    base_dir, mac, cloud = three(tmp_path)
    ledger(mac / "ledger.db", 2)
    ledger(cloud / "ledger.db", 3)
    (cloud / "conversations" / "new.json").write_text("{}")
    before = V.manifest(mac)
    assert V.merge(V.manifest(base_dir), mac, cloud) == ["ledger.db"]
    assert V.manifest(mac) == before and not (mac / "conversations" / "new.json").exists()


def test_sessions_and_tokens():
    key = "k" * 64
    s = hosted.new_session(key, 1000.0)
    assert hosted.valid_session(s, key, 1000.0 + hosted.SESSION_SECONDS - 1)
    assert not hosted.valid_session(s, key, 1000.0 + hosted.SESSION_SECONDS + 1)
    assert not hosted.valid_session(s, "other" * 13, 1001.0) and not hosted.valid_session("", key, 1.0)
    exp, nonce, sig = s.split(".")
    assert not hosted.valid_session(f"{int(exp) + 9999}.{nonce}.{sig}", key, 1001.0)   # a later date with the old signature
    assert hosted.page_token(key, s) != hosted.page_token(key, hosted.new_session(key, 2000.0))
    assert hosted.cookie(f"a=b; {hosted.COOKIE}={s}; c=d") == s and hosted.cookie("a=b") is None


# ---- what goes to the server, and what the set-up helper sends

build = load("deploy/app/build.py", "app_build")
set_up = load("deploy/app/set_up.py", "app_set_up")


def test_the_build_holds_the_app_and_its_tools_and_nothing_private(tmp_path):
    listed = build.files()
    for rel in listed:
        top = rel.split("/")[0]
        assert top in ("app", "tools", "local_cfo", "workflows"), rel
        assert not any(word in rel for word in ("send_", "telegram", "sync_", "lightyear_mcp", "cloud_ledger", "backup", ".env",
                                                "token", "credentials", "research.py", "memory/", "data/")), rel
    assert "app/door.py" in listed                                      # the door is the app's own file
    assert [r for r in listed if r.startswith("workflows/")] and all(r.startswith("workflows/radars/") for r in listed if r.startswith("workflows/"))
    names = set(build.tools())
    for src in ("app/server.py", "tools/mcp_server.py"):                # every tool the app or the chat can start is there
        for script in set(re.findall(r'"([a-z_]+\.py)"', (ROOT / src).read_text())):
            assert script in names or not (ROOT / "tools" / script).is_file(), script
    assert not names & build.NEVER
    out = tmp_path / "site"
    (out / ".vercel").mkdir(parents=True)
    (out / ".vercel" / "project.json").write_text("{}")
    (out / ".env.local").write_text("left by vercel link")
    (out / "tools").mkdir()
    (out / "tools" / "send_email.py").write_text("left from an older build")
    res = build.build(out)
    assert res["files"] == len(listed) + 5 and (out / ".vercel" / "project.json").exists() and not (out / ".env.local").exists()
    have = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file() and ".vercel" not in p.parts)
    assert have == sorted(listed + ["api/app.py", "public/robots.txt", "vercel.json", "requirements.txt", ".python-version"])
    config = json.loads((out / "vercel.json").read_text())
    assert config["outputDirectory"] == "public" and config["rewrites"] == [{"source": "/(.*)", "destination": "/api/app"}]
    assert sorted(p.name for p in (out / "public").iterdir()) == ["robots.txt"]      # nothing of the code is served as a file
    assert build.main(["--out", str(ROOT / ".tmp" / "inside")]) == 1 and not (ROOT / ".tmp" / "inside").exists()


def test_the_hosted_code_has_no_way_out_but_the_vault_and_the_model():
    for rel in ("app/hosted.py", "deploy/app/api/app.py"):
        text = (ROOT / rel).read_text()
        for word in ("send_email", "send_telegram", "lightyear", "bitvavo", "subprocess", "requests."):
            assert word not in text, (rel, word)
    text = (ROOT / "tools" / "lib" / "vault.py").read_text()
    assert "x-upsert\": \"false\"" in text and "public" in text and "print(" not in text


def test_set_up_sends_names_and_never_shows_a_value():
    env = {"SUPABASE_URL": "https://p.supabase.co", "SUPABASE_SECRET_KEY": "sb_secret_zzz", "ANTHROPIC_API_KEY": "sk-ant-zzz",
           "CLAUDE_SCOPE": "investments", "CHAT_BACKEND": "claude", "BITVAVO_API_KEY": "never", "TELEGRAM_BOT_TOKEN": "never"}
    out = set_up.keys(Path("/nowhere"), env, dry_run=True)
    assert out.get("ok") is not True and any("VAULT_KEY" in m for m in out["missing"])      # no key, nothing is sent
    key = V.new_key()
    out = set_up.keys(Path("/nowhere"), {**env, "VAULT_KEY": key}, dry_run=True)
    names = [i["name"] for i in out["would_set"]]
    assert names == ["SUPABASE_URL", "SUPABASE_SECRET_KEY", "VAULT_KEY", "VAULT_NAME", "VAULT_BUCKET", "ANTHROPIC_API_KEY",
                     "CLAUDE_SCOPE", "CHAT_BACKEND"]      # the scope first: the chat is not switched on over a scope that was not stored
    text = json.dumps(out)
    assert all(secret not in text for secret in (key, "sb_secret_zzz", "sk-ant-zzz", "never"))
    items, _, _ = set_up.plan({**env, "VAULT_KEY": key})
    sent = {i["name"]: i["value"] for i in items}
    assert sent["CHAT_BACKEND"] == "claude" and sent["CLAUDE_SCOPE"] == "investments" and sent["VAULT_NAME"] == "ledger"
    odd = {i["name"]: i["value"] for i in set_up.plan({**env, "VAULT_KEY": key, "CLAUDE_SCOPE": "everything"})[0]}
    assert odd["CLAUDE_SCOPE"] == "totals" and odd["CHAT_BACKEND"] == "claude"       # a scope that is none is the lowest one
    assert set_up.plan({**env, "VAULT_KEY": "typed-by-hand"})[2] and set_up.plan({**env, "SUPABASE_SECRET_KEY": "sb_publishable_x"})[2]


def test_set_up_demo_and_password(tmp_path, monkeypatch):
    folder = tmp_path / "site"
    (folder / ".vercel").mkdir(parents=True)
    (folder / ".vercel" / "project.json").write_text("{}")
    sent = {}

    def add(name, value, where):
        sent[name] = value
        return 0, ""
    env = {"SUPABASE_URL": "https://p.supabase.co", "SUPABASE_SECRET_KEY": "sb_secret_zzz", "VAULT_KEY": V.new_key()}
    storage = V.DirStorage(tmp_path / "bucket")
    assert storage.put("demo/v/00000001", b"an older demo") and storage.put("ledger/v/00000001", b"the real one")
    out = set_up.demo(folder, env, remove=False, add=add, storage=storage)
    assert out["ok"] and out["stored"]["version"] == 1 and out["removed_old_versions"] == 1
    assert sent["VAULT_NAME"] == "demo" and sent["VAULT_KEY"] != env["VAULT_KEY"]            # its own key, not the real one
    assert sent["VAULT_KEY"] not in json.dumps(out) and storage.get("ledger/v/00000001") == b"the real one"
    got = tmp_path / "got"
    V.unpack(V.Vault(storage, V.read_key(sent["VAULT_KEY"]), "demo").fetch(1), got)
    assert V.members(got) == ["ledger.db"]
    assert set_up.demo(folder, env, remove=True, add=add, storage=storage)["ok"] and storage.names("demo/v") == []

    monkeypatch.setattr(set_up, "SAVED", tmp_path / "private" / "password.txt")
    out = set_up.password(folder, generate=True, add=add)
    secret = (tmp_path / "private" / "password.txt").read_text().strip()
    assert out["ok"] and secret not in json.dumps(out) and secret not in sent.values()
    assert set_up.door.check_password(secret, sent["APP_PASSWORD_HASH"]) and len(sent["APP_SESSION_KEY"]) >= 32
    assert (tmp_path / "private" / "password.txt").stat().st_mode & 0o077 == 0
    answers = iter(["a-typed-password-1", "a-different-one-22"])
    assert "not the same" in set_up.password(folder, generate=False, add=add, ask=lambda q: next(answers))["error"]
    assert "linked" in set_up.keys(tmp_path / "elsewhere", {**env, "CHAT_BACKEND": "claude"}, dry_run=False, add=add)["error"]
