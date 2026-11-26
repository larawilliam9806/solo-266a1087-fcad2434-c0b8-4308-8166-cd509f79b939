"""Runtime configuration, read from environment variables."""
from __future__ import annotations

import os


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


class Settings:
    """Process-wide settings.

    LEASE_TTL_SECONDS: lease lifetime written at allocation / renewal time.
    DB_PATH:           SQLite database file (WAL journal mode is enabled).
    """

    def __init__(self) -> None:
        self.lease_ttl_seconds: int = _int_env("LEASE_TTL_SECONDS", 86400)
        self.db_path: str = os.environ.get("DB_PATH", "/data/leases.db")

    @property
    def sqlite_url(self) -> str:
        # check_same_thread=False is safe because every request opens its own
        # connection and all writers use BEGIN IMMEDIATE.
        return self.db_path


settings = Settings()
