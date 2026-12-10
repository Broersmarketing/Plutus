"""tools/sync_bitvavo.py against synthetic API answers in Bitvavo's layout. No network, no key."""
import hashlib
import hmac
import json
import os
import stat
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
sys.path.insert(0, str(ROOT))
from tools import sync_bitvavo as sb  # noqa: E402
from tools.lib import db  # noqa: E402

BALANCE = [
    {"symbol": "EUR", "available": "120.50", "inOrder": "0"},
    {"symbol": "BTC", "available": "0.01000000", "inOrder": "0.00500000"},
    {"symbol": "ETH", "available": "0.2", "inOrder": "0"},
    {"symbol": "ODD", "available": "5", "inOrder": "0"},        # no EUR market
    {"symbol": "DUST", "available": "0", "inOrder": "0"},       # nothing held
]
TICKER = [{"market": "BTC-EUR", "price": "60000"}, {"market": "ETH-EUR", "price": "2500.5"},
          {"market": "ODD-USDC", "price": "1"}, {"market": "NUL-EUR", "price": None},
          {"market": "XXX-EUR", "price": "34,243"}]     # unreadable, for a coin that is not held: ignored


def run(tool, *args, env=None):
    res = subprocess.run([PY, str(ROOT / "tools" / tool), *args], capture_output=True, text=True, env=env)
    return json.loads(res.stdout)


@pytest.fixture
def conn(tmp_path):
    db_file = str(tmp_path / "b.db")
    run("db_init.py", "--db", db_file)
    return db.connect(db_file)


def test_signature_is_hmac_of_timestamp_method_path_body():
    expected = hmac.new(b"secret", b"1700000000000GET/v2/balance", hashlib.sha256).hexdigest()
    assert sb.signature("secret", 1700000000000, "GET", "/v2/balance") == expected


def test_holdings_add_available_and_in_order_and_price_only_eur_markets():
    cash, coins = sb.read_holdings(BALANCE, TICKER)
    assert cash == Decimal("120.50")
    assert [(c["symbol"], c["quantity"], c["price"], c["price_problem"]) for c in coins] == [
        ("BTC", Decimal("0.015"), Decimal("60000"), None),      # 0.010 available + 0.005 in an open order
        ("ETH", Decimal("0.2"), Decimal("2500.5"), None),
        ("ODD", Decimal("5"), None, "no_market"),               # only a USDC market: held, not priced
    ]
    # fixed staking is not in /balance: 0.2 ETH free + 0.3 staked = 0.5; SOL is held only as staked
    staking = [{"symbol": "ETH", "amount": "0.3"}, {"symbol": "SOL", "amount": "2"}, {"symbol": "NUL", "amount": "1"}]
    _, coins = sb.read_holdings(BALANCE, TICKER + [{"market": "SOL-EUR", "price": "abc"}], staking)
    assert {c["symbol"]: (c["quantity"], c["staked"], c["price_problem"]) for c in coins} == {
        "BTC": (Decimal("0.015"), Decimal("0"), None), "ETH": (Decimal("0.5"), Decimal("0.3"), None),
        "NUL": (Decimal("1"), Decimal("1"), "no_price"), "ODD": (Decimal("5"), Decimal("0"), "no_market"),
        "SOL": (Decimal("2"), Decimal("2"), "unreadable")}
    with pytest.raises(ValueError):
        sb.read_holdings([{"symbol": "BTC", "available": "abc", "inOrder": "0"}], TICKER)
    with pytest.raises(ValueError):
        sb.read_holdings({"errorCode": 309, "error": "bad signature"}, TICKER)


def test_snapshot_is_stored_once_per_day_and_a_sold_coin_becomes_zero(conn):
    cash, coins = sb.read_holdings(BALANCE, TICKER)
    first = sb.store(conn, cash, coins, "2026-10-01")
    sb.store(conn, cash, coins, "2026-10-01")             # same day again: replaced, not doubled
    assert first["account_created"] is True
    acc = conn.execute("SELECT kind, currency, sync_method FROM accounts WHERE name = 'Bitvavo'").fetchone()
    assert tuple(acc) == ("crypto", "EUR", "api")
    assert conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0] == 2
    assert [tuple(r) for r in conn.execute("SELECT as_of, amount FROM balances")] == [("2026-10-01", "120.50")]
    assert conn.execute("SELECT COUNT(*) FROM positions WHERE cost_basis IS NOT NULL").fetchone()[0] == 0

    later_cash, later = sb.read_holdings([b for b in BALANCE if b["symbol"] != "ETH"], TICKER)
    out = sb.store(conn, later_cash, later, "2026-10-02")
    assert out["previous_snapshot"] == "2026-10-01" and out["no_longer_held_since_previous"] == ["ETH"]
    latest = dict(conn.execute("SELECT n.symbol, p.quantity FROM positions p JOIN instruments n "
                               "ON n.id = p.instrument_id WHERE p.as_of = '2026-10-02'"))
    assert latest == {"BTC": "0.01500000", "ODD": "5", "ETH": "0"}


def test_symbol_already_used_by_a_security_is_refused(conn):
    conn.execute("INSERT INTO instruments(symbol, name, asset_class, currency) VALUES ('BTC','A Bitcoin note','other','EUR')")
    cash, coins = sb.read_holdings(BALANCE, TICKER)
    with pytest.raises(ValueError, match="not crypto"):
        sb.store(conn, cash, coins, "2026-10-01")


def test_missing_key_is_reported_by_name_and_nothing_is_fetched(tmp_path):
    db_file = str(tmp_path / "k.db")
    run("db_init.py", "--db", db_file)
    env = {**os.environ, "BITVAVO_API_KEY": "", "BITVAVO_API_SECRET": ""}   # set but empty: .env cannot fill them
    out = run("sync_bitvavo.py", "--db", db_file, "--dry-run", env=env)
    assert out["ok"] is False and "BITVAVO_API_KEY and BITVAVO_API_SECRET not set" in out["error"]


def test_small_numbers_are_stored_as_plain_decimals(conn):
    cash, coins = sb.read_holdings([{"symbol": "PEPE", "available": "0.00000001", "inOrder": "0"}],
                                   [{"market": "PEPE-EUR", "price": "0.0000009"}])
    sb.store(conn, cash, coins, "2026-10-01")
    assert conn.execute("SELECT quantity FROM positions").fetchone()[0] == "0.00000001"
    assert conn.execute("SELECT close FROM prices").fetchone()[0] == "0.0000009"


def test_snapshot_only_account_is_not_reconciled_and_gets_no_return(conn):
    """Day 1: EUR 1000. Day 2: EUR 0 and 0.1 BTC at 60000 after a deposit of 5000 the ledger never saw."""
    db_file = conn.execute("PRAGMA database_list").fetchone()[2]
    sb.store(conn, Decimal("1000.00"), [], "2026-10-01")
    sb.store(conn, Decimal("0.00"), [{"symbol": "BTC", "quantity": Decimal("0.1"), "staked": Decimal("0"),
                                      "price": Decimal("60000"), "price_problem": None}], "2026-10-02")
    conn.commit()
    rec = run("reconcile.py", "--db", db_file)
    assert rec["all_ok"] is True and rec["accounts_snapshot_only_not_checked"] == [rec["accounts"][0]["account"]["id"]]
    assert rec["accounts"][0]["cash"]["status"] == "balance_only_not_checked"
    assert rec["accounts"][0]["positions"]["status"] == "snapshot_only_not_checked"
    perf = run("performance.py", "--db", db_file, "--from", "2026-10-01", "--to", "2026-10-02")
    assert any("known only from balance snapshots" in w for w in perf["warnings"])
    assert perf.get("gain") is None       # the 5000 that came in is not shown as a gain


# ---------- the key check: Bitvavo's API does not say what a key may do, so the owner's confirmation is asked ----------

KEY, SECRET = "key-id-not-real", "secret-not-real"
ANSWERS = {"/v2/balance": BALANCE, "/v2/ticker/price": TICKER, "/v2/stakingBalance": []}


@pytest.fixture
def tool(tmp_path, monkeypatch, capsys):
    """The tool's main() in this process, on 2026-10-01, with Bitvavo replaced by a recorder and the owner's
    confirmation in a file under tmp_path. tool(*args) -> (exit code, the JSON printed, the paths asked of Bitvavo).
    tool.opened says how often the last call opened a ledger; PLUTUS_DB makes that the temporary one even without
    --db, so no version of the tool can reach the owner's ledger from here."""
    db_file = str(tmp_path / "t.db")
    run("db_init.py", "--db", db_file)
    record = tmp_path / "state" / "bitvavo_key_check.json"
    monkeypatch.setenv("PLUTUS_BITVAVO_KEY_CHECK", str(record))
    monkeypatch.setenv("PLUTUS_DB", db_file)
    monkeypatch.setattr(db, "today", lambda: "2026-10-01")
    connect = db.connect

    def call(*args, key=KEY, secret=SECRET):
        asked, call.opened = [], []
        monkeypatch.setattr(sb.db, "connect", lambda *a, **k: call.opened.append(a) or connect(*a, **k))
        monkeypatch.setattr(sb, "http_get", lambda path, key=None, secret=None: asked.append(path) or ANSWERS[path])
        monkeypatch.setenv("BITVAVO_API_KEY", key)
        monkeypatch.setenv("BITVAVO_API_SECRET", secret)
        monkeypatch.setattr(sys, "argv", ["sync_bitvavo.py", *args])
        try:
            sb.main()
            code = 0
        except SystemExit as exc:
            code = exc.code
        finally:
            monkeypatch.setattr(sb.db, "connect", connect)
        return code, json.loads(capsys.readouterr().out), asked
    call.db, call.record = db_file, record
    return call


def accounts_in(db_file):
    return db.connect(db_file).execute("SELECT COUNT(*) FROM accounts").fetchone()[0]


def test_a_key_nobody_confirmed_as_view_only_is_not_used_not_even_for_a_dry_run(tool):
    for args in (("--dry-run",), ()):
        code, out, asked = tool("--db", tool.db, *args)
        assert code == 1 and out["ok"] is False
        # stopped before any request, the public price list too, and before the ledger is opened
        assert asked == [] and tool.opened == []
        assert out["error"].startswith("the Bitvavo API key in .env is not confirmed as view-only; nothing was requested")
        assert "View only, no trading, no withdrawals" in out["error"]              # what to look at, at Bitvavo
        assert out["error"].endswith(".venv/bin/python tools/sync_bitvavo.py --key-is-view-only")  # and how to record it
        check = out["key_check"]
        assert check["confirmed"] is False and check["reason"] == "not_confirmed"
        assert ("only 'View access' may be on; 'Trade digital assets' and 'Withdraw digital assets' must be off"
                in check["check_at_bitvavo"])
        assert "only after the owner's yes" in check["who_records_it"]             # never recorded on a guess
        assert "does not report what a key may do" in check["why"]
        assert KEY not in json.dumps(out) and SECRET not in json.dumps(out)
    assert not tool.record.exists() and accounts_in(tool.db) == 0                   # asking is not confirming


def test_the_owner_confirms_once_and_every_run_says_what_the_key_check_rests_on(tool):
    code, out, asked = tool("--key-is-view-only")
    assert code == 0 and out["stored"] is True and out["sent_to_bitvavo"] == "nothing" and asked == []
    assert tool.opened == [] and out["replaces"] is None     # no request, no ledger, and nothing was confirmed before
    assert out["confirmation"]["confirmed_on"] == "2026-10-01" and "only after the owner's yes" in out["who_records_it"]
    record = json.loads(tool.record.read_text())
    # the mark: the first 16 hex characters of SHA-256 over "bitvavo-key-id:" + the key id. One-way; the secret is not in it
    assert record["key_fingerprint"] == hashlib.sha256(b"bitvavo-key-id:key-id-not-real").hexdigest()[:16]
    assert record["confirmed_on"] == "2026-10-01"
    assert record["statement"] == "The Bitvavo API key in .env has the View right only: it cannot trade and it cannot withdraw."
    assert KEY not in tool.record.read_text() + json.dumps(out) and SECRET not in tool.record.read_text() + json.dumps(out)
    assert record["key_fingerprint"] not in json.dumps(out)  # the mark stays in the file: it is printed nowhere
    assert stat.S_IMODE(tool.record.stat().st_mode) == 0o600

    code, out, asked = tool("--db", tool.db, "--dry-run")
    assert code == 0 and sorted(asked) == ["/v2/balance", "/v2/stakingBalance", "/v2/ticker/price"]
    assert record["key_fingerprint"] not in json.dumps(out)
    check = out["key_check"]
    assert check["confirmed_on"] == "2026-10-01" and check["checked_with_bitvavo"] is False
    assert check["statement"] == record["statement"]
    assert check["rests_on"].startswith("confirmed by the owner on 2026-10-01; Bitvavo's API does not report what a key may do")
    assert accounts_in(tool.db) == 0
    code, out, _ = tool("--db", tool.db)                     # the same confirmation serves every later run
    assert code == 0 and out["key_check"] == check and out["positions_count"] == 3 and accounts_in(tool.db) == 1


def test_a_new_key_needs_a_new_confirmation(tool):
    assert tool("--key-is-view-only")[0] == 0
    code, out, asked = tool("--db", tool.db, "--dry-run", key="newer-key-id-not-real")
    assert code == 1 and asked == [] and out["key_check"]["reason"] == "another_key"
    assert out["error"].startswith("the Bitvavo API key in .env is not the key confirmed as view-only on 2026-10-01;")
    assert "new key needs a new confirmation" in out["key_check"]["note"]
    # the refusal carries neither key's mark: not the one on record, not the one of the key that was refused
    assert not any(sb.key_fingerprint(k) in json.dumps(out) for k in (KEY, "newer-key-id-not-real"))
    assert tool("--db", tool.db, "--dry-run", secret="another-secret-not-real")[0] == 0     # the mark is of the key id alone
    # confirming the new key replaces the record, so the earlier key is unconfirmed again; the preview says so first
    code, out, _ = tool("--key-is-view-only", "--dry-run", key="newer-key-id-not-real")
    assert code == 0 and out["stored"] is False and out["replaces"].startswith("the confirmation of another key of 2026-10-01")
    assert tool("--key-is-view-only")[1]["replaces"] == "the confirmation of this same key of 2026-10-01"
    assert tool("--key-is-view-only", key="newer-key-id-not-real")[0] == 0
    assert tool("--db", tool.db, "--dry-run", key="newer-key-id-not-real")[0] == 0
    code, out, asked = tool("--db", tool.db, "--dry-run")
    assert code == 1 and asked == [] and out["key_check"]["reason"] == "another_key"


def test_a_record_that_is_not_this_confirmation_does_not_count(tool):
    assert tool("--key-is-view-only")[0] == 0
    good = json.loads(tool.record.read_text())
    for bad in ("not json", json.dumps([good]), json.dumps({**good, "statement": "The key may trade."}),
                json.dumps({**good, "confirmed_on": "yesterday"}), json.dumps({**good, "key_fingerprint": None}),
                json.dumps({k: v for k, v in good.items() if k != "confirmed_on"})):
        tool.record.write_text(bad)
        code, out, asked = tool("--db", tool.db, "--dry-run")
        assert (code, asked, out["key_check"]["reason"]) == (1, [], "not_confirmed"), bad
    tool.record.write_text(json.dumps(good))
    assert tool("--db", tool.db, "--dry-run")[0] == 0


def test_previewing_the_confirmation_records_nothing_and_a_missing_key_cannot_be_confirmed(tool):
    code, out, asked = tool("--key-is-view-only", "--dry-run")
    assert code == 0 and out["stored"] is False and out["dry_run"] is True and asked == []
    assert not tool.record.exists() and tool("--db", tool.db, "--dry-run")[0] == 1
    code, out, asked = tool("--key-is-view-only", key="")
    assert code == 1 and "BITVAVO_API_KEY not set" in out["error"] and asked == [] and not tool.record.exists()
    assert out["error"].endswith("which the owner then confirms once: .venv/bin/python tools/sync_bitvavo.py --key-is-view-only")


def test_the_statement_is_recorded_only_for_the_flag_written_out_in_full(tool):
    """argparse takes any unique start of a flag for the flag: "--key" recorded the owner's statement, while the run
    log and a search for the flag's name showed something else."""
    for short in ("--key", "--k", "--key-is-view-onl"):
        code, out, asked = tool(short)
        assert (code, out["ok"], asked) == (2, False, []) and "wrong arguments" in out["error"], short
        assert not tool.record.exists(), short
    assert tool("--db", tool.db, "--dry")[0] == 2            # the same for the tool's other flags
    assert tool("--key-is-view-only")[0] == 0 and tool.record.exists()


def test_a_key_the_shell_holds_that_is_not_the_one_in_env_cannot_be_confirmed(tool, tmp_path, monkeypatch):
    """.env does not replace a BITVAVO_API_KEY the shell already holds, and the daily job reads .env alone. The owner
    looked up the key in .env, so a statement recorded for the shell's key would vouch for a key nobody looked at."""
    env = tmp_path / "synthetic.env"                         # stands in for .env: test mode has none
    env.write_text(f"BITVAVO_API_KEY={KEY}\nBITVAVO_API_SECRET={SECRET}\n")
    monkeypatch.setattr(db, "env_file", lambda: env)
    for args in (("--key-is-view-only",), ("--key-is-view-only", "--dry-run")):     # the preview names the key too
        code, out, asked = tool(*args, key="shell-key-id-not-real")
        assert code == 1 and asked == [] and not tool.record.exists()
        assert "not the key in .env" in out["error"] and "unset BITVAVO_API_KEY" in out["error"]
        assert "shell-key-id-not-real" not in json.dumps(out) and KEY not in json.dumps(out)
    env.write_text(f"BITVAVO_API_SECRET={SECRET}\n")         # no key in .env at all: a statement about nothing
    assert tool("--key-is-view-only")[0] == 1 and not tool.record.exists()
    env.write_text(f'BITVAVO_API_KEY=" {KEY} "\nBITVAVO_API_SECRET={SECRET}\n')
    code, out, _ = tool("--key-is-view-only")                # the key of .env, spaces aside: recorded
    assert code == 0 and out["stored"] is True and tool("--db", tool.db, "--dry-run")[0] == 0
    code, out, asked = tool("--db", tool.db, "--dry-run", key="shell-key-id-not-real")
    assert code == 1 and asked == [] and out["key_check"]["reason"] == "another_key"    # the shell's key is not used


def test_the_record_is_written_whole_or_not_at_all_private_from_the_start_and_never_through_a_link(tool, tmp_path, monkeypatch):
    assert tool("--key-is-view-only")[0] == 0
    earlier = tool.record.read_bytes()

    def no_rename(src, dst):
        raise OSError("the rename fails")
    with monkeypatch.context() as m:
        m.setattr(os, "replace", no_rename)
        code, out, asked = tool("--key-is-view-only", key="newer-key-id-not-real")
    assert code == 1 and "could not be recorded" in out["error"] and asked == []
    assert tool.record.read_bytes() == earlier               # the earlier confirmation stands, untouched
    assert [p.name for p in tool.record.parent.iterdir()] == [tool.record.name]     # and nothing half-made stays behind
    # a link at the name the temporary file once had is not written through and does not become the record
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    tool.record.with_name(tool.record.name + ".part").symlink_to(victim)
    widest = os.umask(0)                                     # nothing but the tool itself keeps the file private
    try:
        with monkeypatch.context() as m:
            m.setattr(os, "chmod", lambda *a, **k: None)     # made private, not made wide and narrowed afterwards
            assert tool("--key-is-view-only", key="newer-key-id-not-real")[0] == 0
    finally:
        os.umask(widest)
    assert victim.read_text() == "precious" and not tool.record.is_symlink()
    assert stat.S_IMODE(tool.record.stat().st_mode) == 0o600
    assert tool("--db", tool.db, "--dry-run", key="newer-key-id-not-real")[0] == 0


def test_in_test_mode_there_is_no_record_unless_a_file_is_named(tool, monkeypatch):
    assert sb.key_check_path() == tool.record
    monkeypatch.delenv("PLUTUS_BITVAVO_KEY_CHECK")
    assert os.environ.get("PLUTUS_NO_ENV") and sb.key_check_path() is None       # conftest: never the owner's record
    code, out, asked = tool("--key-is-view-only")
    assert code == 1 and "test mode" in out["error"] and asked == []
    code, out, asked = tool("--db", tool.db, "--dry-run")
    assert code == 1 and asked == [] and out["key_check"]["reason"] == "not_confirmed"


def test_the_record_stays_on_this_mac_outside_the_ledger_and_the_online_copy(tmp_path):
    from tools.lib import vault
    assert sb.KEY_CHECK_FILE == ROOT / "data" / "bitvavo_key_check.json"           # data/ is private and never committed
    folder = tmp_path / "data"
    folder.mkdir()
    for name in ("ledger.db", sb.KEY_CHECK_FILE.name):
        (folder / name).write_text("x")
    assert vault.members(folder) == ["ledger.db"]            # the list of what is sent does not take it along


def test_the_daily_job_reports_the_refusal_with_the_command_to_run(tool):
    """schedule.py keeps the first 300 characters of a step's error for the heartbeat and the alert, and the alert
    goes through the mask for account numbers: the command must survive both."""
    from tools import schedule
    from tools.lib import output_delivery as delivery
    code, out, _ = tool("--db", tool.db)
    status, error, _ = schedule.judge("sync_bitvavo", code, out, "")
    assert status == "failed" and "not confirmed as view-only" in error and error.endswith("--key-is-view-only")
    assert "View only, no trading, no withdrawals" in error and delivery.mask_account_numbers(error) == error
    assert tool("--key-is-view-only")[0] == 0
    code, out, _ = tool("--db", tool.db, key="newer-key-id-not-real")
    status, error, _ = schedule.judge("sync_bitvavo", code, out, "")
    assert status == "failed" and "not the key confirmed" in error and error.endswith("--key-is-view-only")
    assert delivery.mask_account_numbers(error) == error
    code, out, _ = tool("--db", tool.db)
    assert schedule.judge("sync_bitvavo", code, out, "")[:2] == ("ok", None)
