"""The Vercel CLI as the set-up of the hosted app uses it (deploy/app/set_up.py): one pinned version, a value handed
over on standard input only, and the writer of a file that only the owner can read.

The CLI is one fixed version (VERCEL_CLI below), started through `npx --no`, which runs what is installed and never
installs. Before the first value is piped the program asks once whether that version is there; when it is not, nothing
is sent and the answer names the one command that installs it, typed by the owner in a terminal, where npx asks first.
So a value never goes to a package that was fetched at that moment, and never appears on a command line, in the shell
history or in a program's output.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

# The one version of the Vercel CLI that is handed a secret. A published version on the npm registry cannot be replaced,
# so the pin is what keeps a new (possibly tampered) release from being picked up. To move to a newer one: change it
# here and wherever a command line shows it (deploy/app/README.md and the docstrings; tests/test_deploy_setup.py names every
# file that still shows another version), then install it once on purpose (INSTALL).
VERCEL_CLI = "vercel@68.7.0"
# How this program starts it. --no: npx may run what is installed and never installs (with standard input not a
# terminal, npx without it installs a missing package after only a warning). The bare -- ends npx's own options:
# without it npm takes what follows the package for itself, and `npx --no <package> --version` prints npm's version.
NPX = ("npx", "--no", "--", VERCEL_CLI)
SHOWN = f"npx {VERCEL_CLI}"                    # what the owner types: in a terminal npx asks before it installs anything
INSTALL = f"{SHOWN} --version"                # the one command that installs the pinned CLI; run once, by the owner
NO_CLI = 127                                  # vercel_add's code when the pinned CLI is not there: no value was piped
WAIT = 180                                    # seconds the CLI gets to store one value
_CLI: dict = {}                               # (runner, folder) -> None when it is there, else what to tell the owner


def cli_missing(folder: Path, run=None) -> str | None:
    """None when npx can start the pinned Vercel CLI as it is installed now; otherwise what the owner has to do.
    Asked once per run, with standard input closed, so it is settled before any value is piped. The version the CLI
    prints has to be the pinned one: an answer from anything else (npm's own --version, say) counts as missing."""
    run = run or subprocess.run
    key = (run, str(folder))
    if key not in _CLI:
        try:
            r = run([*NPX, "--version"], stdin=subprocess.DEVNULL, cwd=folder, capture_output=True, text=True, timeout=120)
            there = r.returncode == 0 and (r.stdout or "").split()[-1:] == [VERCEL_CLI.rpartition("@")[2]]
        except (OSError, subprocess.TimeoutExpired):
            there = False
        _CLI[key] = None if there else (
            f"nothing was sent: the pinned Vercel CLI ({VERCEL_CLI}) is not installed for npx, and no value is piped to a "
            f"package fetched on the spot. Install it once yourself, in a terminal: `{INSTALL}` (npx asks before it "
            f"installs), then run this again")
    return _CLI[key]


def vercel_add(name: str, value: str, folder: Path, run=None) -> tuple[int, str]:
    """Hand one value to the pinned Vercel CLI on standard input: (0, text) when it is stored. (NO_CLI, what to do) when
    that CLI is not installed: then no process was given the value. `run` stands in for subprocess.run in tests."""
    run = run or subprocess.run
    problem = cli_missing(folder, run)
    if problem:
        return NO_CLI, problem
    # A CLI that hangs or cannot be started now is one failed value, in this program's own words (so the value is not
    # in them): the caller lists it under `failed` and still says which values were stored, instead of a traceback.
    try:
        r = run([*NPX, "env", "add", name, "--environment", "production", "--sensitive", "--force"],
                input=value, cwd=folder, capture_output=True, text=True, timeout=WAIT)
    except subprocess.TimeoutExpired:
        return 1, f"the Vercel CLI did not answer within {WAIT} seconds; whether it stored this value is not known"
    except OSError as e:
        return 1, f"the Vercel CLI could not be started ({type(e).__name__})"
    # NO_CLI is this program's own answer, and a caller prints its text as it is. A CLI that was started and exits with
    # that same number has failed like any other: its text is a stranger's, which a caller strips of the value first.
    return (1 if r.returncode == NO_CLI else r.returncode), (r.stderr or r.stdout or "").strip()


def write_private(path: Path, text: str) -> str:
    """Write a file that only the owner can read, and that is at no moment wider than that. The file is made as 0600
    (not made and narrowed afterwards, which leaves it open in between under the usual umask), and one that was
    already there is narrowed before the first byte goes in. A write that fails leaves a 0600 file. Returns the path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(fd, 0o600)                   # a file that was already there kept its old mode through O_CREAT
        f.write(text)
    return str(path)
