"""tools/radar_template.py: a new Radar from an existing one, with only its parameters changed.

Every test works on a copy of workflows/radars in a temp directory, so nothing is ever written to the real
folder. The new file must parse and validate with tools/lib/radar_core.py, the code that runs Radars.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.lib import radar_core as core  # noqa: E402
from tests.fixtures import seed_demo  # noqa: E402


@pytest.fixture
def radars(tmp_path) -> Path:
    folder = tmp_path / "radars"
    shutil.copytree(ROOT / "workflows" / "radars", folder)
    return folder


def tpl(folder: Path, *args: str, expect: int = 0) -> dict:
    proc = subprocess.run([sys.executable, str(ROOT / "tools" / "radar_template.py"), *args, "--radars-dir", str(folder)],
                          capture_output=True, text=True)
    assert proc.returncode == expect, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def test_every_starter_is_a_template_and_only_parameters_are_listed(radars):
    out = tpl(radars, "list")
    assert out["count"] == len(list(radars.glob("*.md"))) and all(t["valid"] for t in out["templates"])
    by = {t["slug"]: {p["key"]: p["value"] for p in t["parameters"]} for t in out["templates"]}
    # idle-cash.md: args [runway, --months, 6]; one threshold check runway_months > 12
    assert by["idle-cash"] == {"name": "Idle cash", "description": "Liquid cash covers more months of spending than the limit",
                               "enabled": "true", "schedule": "monthly:1", "silence_days": "90", "args.months": "6",
                               "find.0.op": ">", "find.0.limit": "12"}
    # large-move.md: a one-value 'changed' (no where) and a per-item 'changed' over lines with a where
    assert {k for k in by["large-move"] if k.startswith("find.")} == {
        "find.0.by_pct", "find.0.by_abs", "find.1.where", "find.1.by_pct", "find.1.by_abs"}
    # the subcommand 'concentration' is not a value after a flag, so concentration.md has no args parameter
    assert not any(k.startswith("args.") for k in by["concentration"])
    assert not any(k in ("check", "args") or k.endswith((".type", ".path", ".over", ".key", ".message"))
                   for keys in by.values() for k in keys)


def test_changed_parameters_round_trip_through_the_radar_parser(radars, tmp_path):
    sets = ["--set", "find.0.limit=6", "--set", "args.months=3", "--set", "schedule=weekly:fri",
            "--set", 'name=Idle cash: "strict" #1', "--set", "silence_days=14", "--set", "enabled=false"]
    pv = tpl(radars, "preview", "--from", "idle-cash", "--slug", "idle-cash-strict", *sets)
    assert pv["written"] is False and not (radars / "idle-cash-strict.md").exists()
    out = tpl(radars, "create", "--from", "idle-cash", "--slug", "idle-cash-strict", *sets, "--confirm",
              "--expect-sha256", pv["sha256"])
    path = radars / "idle-cash-strict.md"
    assert out["written"] is True and path.read_text(encoding="utf-8") == pv["text"]
    new, old = core.load_radar(path), core.load_radar(radars / "idle-cash.md")
    assert (new["name"], new["schedule"], new["silence_days"], new["enabled"]) == ('Idle cash: "strict" #1', "weekly:fri", 14, False)
    assert new["args"] == ["runway", "--months", "3"] and new["check"] == old["check"] == "cashflow.py"
    assert new["find"][0]["limit"] == Decimal("6") and new["find"][0]["op"] == ">"
    assert new["find"][0]["message"] == old["find"][0]["message"] and new["find"][0]["path"] == "runway_months"
    body = path.read_text(encoding="utf-8").split("\n---\n", 1)[1]
    assert body.startswith("> Made from the `idle-cash` Radar on ") and "# Idle cash Radar" in body
    # a where and a bound can be changed, added or removed, as long as the result still validates
    tpl(radars, "create", "--from", "large-move", "--slug", "large-move-crypto", "--set", "find.1.where=currency == USD",
        "--set", "find.1.by_pct=", "--set", "find.1.by_abs=500", "--set", "find.0.by_pct=3", "--confirm")
    lm = core.load_radar(radars / "large-move-crypto.md")
    assert lm["find"][1]["where"] == [{"field": "currency", "op": "==", "value": "USD"}]
    assert (lm["find"][1]["by_pct"], lm["find"][1]["by_abs"], lm["find"][0]["by_pct"]) == (None, Decimal("500"), Decimal("3"))
    tpl(radars, "create", "--from", "data-stale", "--slug", "data-medium", "--set", "args.min-severity=medium",
        "--set", "find.0.where=", "--confirm")
    assert core.load_radar(radars / "data-medium.md")["find"][0]["where"] == []
    # and it runs like any other Radar, on the demo ledger, with the changed arguments
    ledger = tmp_path / "demo.db"
    seed_demo.build(str(ledger))
    run = subprocess.run([sys.executable, str(ROOT / "tools" / "radar_run.py"), "run", "idle-cash-strict", "--as-of",
                          "2026-09-30", "--radars-dir", str(radars), "--db", str(ledger)], capture_output=True, text=True)
    res = json.loads(run.stdout)
    assert res["status"] == "ok" and res["state"] in ("triggered", "clear")


def test_the_tool_flags_and_shape_of_a_check_cannot_be_changed(radars):
    for key in ("check=net_worth.py", "args.--months=3", "args=runway", "find.0.path=liquid_cash", "find.0.type=each",
                "find.0.message=hello", "message=hello", "find.1.limit=3", "find.0.where=a == b"):
        out = tpl(radars, "preview", "--from", "idle-cash", "--slug", "x-one", "--set", key, expect=1)
        assert out["ok"] is False and "cannot be changed" in out["error"], key
    assert "check (the tool)" in tpl(radars, "list")["fixed"]
    # values that would change what runs, or break the file, are refused before anything is written
    for key in ("args.months=--db=/tmp/x", "args.months=-3", "find.0.limit=1e5", "find.0.op=>>", "schedule=hourly",
                "silence_days=-1", "enabled=yes", "name=", "name=back\\slash", "name=two\nlines", "find.0.limit="):
        assert tpl(radars, "preview", "--from", "idle-cash", "--slug", "x-one", "--set", key, expect=1)["ok"] is False, key
    # a where that is not 'field op value', and a bound a membership check may not have
    assert tpl(radars, "preview", "--from", "data-stale", "--slug", "x-one", "--set", "find.0.where=severity", expect=1)["ok"] is False
    assert "cannot be changed" in tpl(radars, "preview", "--from", "subscriptions", "--slug", "x-one", "--set",
                                      "find.0.by_pct=5", expect=1)["error"]
    assert "would not be valid" in tpl(radars, "preview", "--from", "large-move", "--slug", "x-one", "--set",
                                       "find.0.by_pct=", expect=1)["error"]          # a 'changed' needs one bound
    assert "nothing would change" in tpl(radars, "preview", "--from", "idle-cash", "--slug", "x-one",
                                         "--set", "find.0.limit=12", expect=1)["error"]
    assert list(radars.glob("x-*.md")) == []


def test_a_new_name_is_required_and_nothing_is_overwritten(radars):
    before = (radars / "concentration.md").read_bytes()
    for slug in ("concentration", "Concentration", "Bad_Slug", "-x", "a/b", "../escape", "x" * 61, ""):
        out = tpl(radars, "create", "--from", "idle-cash", f"--slug={slug}", "--set", "find.0.limit=6", "--confirm", expect=1)
        assert out["ok"] is False, slug
    assert (radars / "concentration.md").read_bytes() == before and not (radars.parent / "escape.md").exists()
    assert tpl(radars, "preview", "--from", "no-such-radar", "--slug", "x-one", "--set", "name=x", expect=1)["ok"] is False
    # create without --confirm only previews; a text other than the one previewed is refused
    assert tpl(radars, "create", "--from", "idle-cash", "--slug", "x-one", "--set", "find.0.limit=6")["written"] is False
    assert not (radars / "x-one.md").exists()
    assert "differ from the one that was previewed" in tpl(radars, "create", "--from", "idle-cash", "--slug", "x-one", "--set",
                                                           "find.0.limit=6", "--confirm", "--expect-sha256", "0" * 64, expect=1)["error"]
    tpl(radars, "create", "--from", "idle-cash", "--slug", "x-one", "--set", "find.0.limit=6", "--confirm")
    first = (radars / "x-one.md").read_bytes()
    assert "already exists" in tpl(radars, "create", "--from", "idle-cash", "--slug", "x-one", "--set", "find.0.limit=7",
                                   "--confirm", expect=1)["error"]
    assert (radars / "x-one.md").read_bytes() == first


def test_a_where_names_only_fields_the_check_already_uses_and_orders_only_numbers(radars):
    # large-move.md find[1]: key [account, label], where type == position, path price, message {label} {currency} {value_base}
    out = tpl(radars, "preview", "--from", "large-move", "--slug", "x-one", "--set", "find.1.where=asset_class == crypto", expect=1)
    assert "'asset_class' is not a field this check already uses; use one of account, currency, label, price, type, value_base" in out["error"]
    assert "needs a number" in tpl(radars, "preview", "--from", "large-move", "--slug", "x-one", "--set",
                                   "find.1.where=value_base > big", expect=1)["error"]
    assert tpl(radars, "preview", "--from", "large-move", "--slug", "x-one", "--set", "find.1.where=value_base >= 1000")["ok"] is True
    # data-stale.md: issues with key [code, subject], where severity == high, message {subject}: {detail}
    assert tpl(radars, "preview", "--from", "data-stale", "--slug", "x-one", "--set", "find.0.where=code != fx_stale")["ok"] is True
    assert tpl(radars, "preview", "--from", "data-stale", "--slug", "x-one", "--set", "find.0.where=severty == high",
               expect=1)["ok"] is False                                   # a typo would silently match nothing
