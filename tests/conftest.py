"""Shared test setup: no test may write to the real run log, outputs folder, or heartbeat, or read .env."""
import pytest


@pytest.fixture(autouse=True)
def _isolate_side_files(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUTUS_RUN_LOG", str(tmp_path / "run_log.jsonl"))
    monkeypatch.setenv("PLUTUS_OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setenv("PLUTUS_HEARTBEAT", str(tmp_path / "heartbeat.jsonl"))
    monkeypatch.setenv("PLUTUS_NO_ENV", "1")   # never the owner's .env: no real keys, no real sends
