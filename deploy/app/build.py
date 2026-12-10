"""Put together the project that goes to Vercel for the hosted app, and nothing else. Run on the owner's Mac:

  .venv/bin/python deploy/app/build.py [--out ~/plutus-vercel] [--check]

What goes in is worked out from the code, not typed by hand, so it cannot drift:
  * the app itself (app/server.py, app/hosted.py, its door app/door.py, the page) and the chat code (local_cfo/, without the research step);
  * exactly the tool scripts that the app and the chat can start (the names in app/server.py and tools/mcp_server.py),
    with tools/lib/;
  * the Radar definitions (workflows/radars/), which hold rules, not figures;
What never goes in: data/, memory/, outputs/, .env, any token file, the tools that send (email, Telegram), the tools
that sign in to a bank, broker or exchange, the daily job's sync and backup, and the Mac-side vault tool. `--check`
starts every copied tool once with --help in the built folder, so a missing file shows here and not on the server.
The folder is outside this project on purpose: Vercel's program then cannot see the git
repository. Its .vercel link is kept. Prints one JSON object.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
NEVER = {"send_email.py", "send_telegram.py", "telegram_bot.py", "sync_bitvavo.py", "sync_lightyear.py", "cloud_ledger.py",
         "backup_ledger.py", "export_dashboard.py", "import_inbox.py"}
NEVER_LIB = {"lightyear_mcp.py"}
NEVER_CHAT = {"research.py", "evaluate.py"}
EXTRA_TOOLS = {"mcp_server.py"}


def tools() -> list[str]:
    """The tool scripts the app and the chat can start."""
    named = set(EXTRA_TOOLS)
    for src in (ROOT / "app" / "server.py", ROOT / "tools" / "mcp_server.py", ROOT / "local_cfo" / "conversation.py"):
        named |= set(re.findall(r'"([a-z_]+\.py)"', src.read_text()))
    named = {n for n in named if (ROOT / "tools" / n).is_file()}
    todo = list(named)
    while todo:                                        # and the tool modules those import
        text = (ROOT / "tools" / todo.pop()).read_text()
        found = set(re.findall(r"^\s*from tools\.([a-z_]+) import", text, re.M))
        for line in re.findall(r"^\s*from tools import ([^\n#]+)", text, re.M):
            found |= {part.split(" as ")[0].strip() for part in line.split(",")}
        for mod in found - {"lib"}:
            if (ROOT / "tools" / f"{mod}.py").is_file() and f"{mod}.py" not in named:
                named.add(f"{mod}.py")
                todo.append(f"{mod}.py")
    wrong = named & NEVER
    if wrong:
        raise SystemExit(f"the app would start a tool that may not go to the server: {sorted(wrong)}")
    return sorted(named)


def files() -> list[str]:
    """Every file of the build, as a path relative to the project root."""
    out = ["app/__init__.py", "app/server.py", "app/hosted.py", "app/door.py", "app/static/index.html", "tools/__init__.py"]
    out += [f"tools/{n}" for n in tools()]
    out += [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "tools" / "lib").iterdir())
            if p.is_file() and p.name not in NEVER_LIB and p.suffix in (".py", ".json", ".sql", ".html")]
    out += [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "local_cfo").glob("*.py")) if p.name not in NEVER_CHAT]
    out += [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "workflows" / "radars").glob("*.md"))]
    return [f for f in out if (ROOT / f).is_file()]


def build(out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    for old in ("api", "app", "tools", "local_cfo", "workflows", "trading_lab", "public"):      # trading_lab: what an older build left there
        shutil.rmtree(out / old, ignore_errors=True)
    listed = files()
    for rel in listed:
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, out / rel)
    for rel in ("api/app.py", "public/robots.txt", "vercel.json", "requirements.txt"):
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(HERE / rel, out / rel)
    (out / ".python-version").write_text("3.12\n")
    (out / ".env.local").unlink(missing_ok=True)       # `vercel link` leaves a development token there; nothing uses it
    return {"command": "build", "out": str(out), "files": len(listed) + 5, "tools": tools()}


def check(out: Path) -> list[str]:
    """Start every copied tool with --help inside the built folder. Returns the ones that do not start."""
    bad = []
    for name in tools():
        p = subprocess.run([sys.executable, str(out / "tools" / name), "--help"], capture_output=True, text=True, timeout=60,
                           cwd=out, env={"PATH": "/usr/bin:/bin", "PLUTUS_NO_ENV": "1"})
        if p.returncode != 0:
            bad.append(f"{name}: {(p.stderr or p.stdout).strip().splitlines()[-1][:160] if (p.stderr or p.stdout).strip() else 'no output'}")
    p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, '.'); import api.app"], capture_output=True, text=True,
                       timeout=60, cwd=out, env={"PATH": "/usr/bin:/bin", "PLUTUS_NO_ENV": "1"})
    if p.returncode != 0:
        bad.append(f"api/app.py: {p.stderr.strip().splitlines()[-1][:200]}")
    return bad


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(Path.home() / "plutus-vercel"))
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    out = Path(a.out).expanduser().resolve()
    if ROOT == out or ROOT in out.parents:
        print(json.dumps({"command": "build", "ok": False, "error": "the build folder must be outside the project"}))
        return 1
    res = build(out)
    if a.check:
        res["do_not_start"] = check(out)
    res["ok"] = not res.get("do_not_start")
    print(json.dumps(res, indent=1))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
