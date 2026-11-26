"""Shared pytest fixtures."""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

# Make the project importable when tests run from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("LEASE_TTL_SECONDS", "3600")

    # Import after env vars are set so Settings picks them up.
    import importlib

    import app.config as config_module
    import app.db as db_module
    import app.main as main_module

    importlib.reload(config_module)
    importlib.reload(db_module)
    importlib.reload(main_module)

    from fastapi.testclient import TestClient

    db_module.init_db()
    with TestClient(main_module.app) as c:
        yield c, main_module, config_module


@pytest.fixture()
def frozen_clock(monkeypatch):
    """Return a controllable fake UTC clock; ``advance(seconds)`` moves it."""

    class Clock:
        def __init__(self) -> None:
            self.t = datetime(2026, 11, 26, 0, 0, 0, tzinfo=timezone.utc)

        def now(self) -> datetime:
            return self.t

        def advance(self, seconds: float) -> None:
            self.t += timedelta(seconds=seconds)

    clock = Clock()
    return clock
