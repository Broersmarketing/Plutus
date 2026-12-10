"""This project stands alone: it holds no trading program. The trading lab and the day trader were split off into a
project of their own; nothing here imports them, starts them or ships a file of theirs."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOREIGN = re.compile(r"^\s*(?:from|import)\s+(trading_lab|daytrader)\b", re.M)
SKIP = {".venv", ".venv-train", ".git", "__pycache__", ".tmp", "data", "memory", "outputs", "scripts", "models"}


def python_files() -> list[Path]:
    return [p for p in ROOT.rglob("*.py") if not SKIP & set(p.relative_to(ROOT).parts)]


def test_no_file_imports_a_trading_program():
    files = python_files()
    assert len(files) > 100                                  # the walk really found the project
    for p in files:
        found = FOREIGN.findall(p.read_text(errors="replace"))
        assert not found, f"{p.relative_to(ROOT)} imports {sorted(set(found))}"
    # the check itself: each of these it has to catch, and these it has to pass
    for line in ("from trading_lab import alpaca", "import trading_lab", "    from trading_lab.daytrader import door", "import daytrader"):
        assert FOREIGN.search(line), line
    for line in ("from app import door", "# from trading_lab import x is gone", "import trading_laboratory"):
        assert not FOREIGN.search(line), line


def test_no_folder_of_a_trading_program_is_here():
    for name in ("trading_lab", "deploy/vercel", "deploy/daytrader"):
        assert not (ROOT / name).exists(), name
