"""SQLite persistence layer.

Two tables back the service:

* ``pools`` / ``pool_blocks`` -- every pool swap creates a new pool version;
  old versions are retained so a lease can remember the pool it belongs to.
* ``leases`` -- one row per allocated subnet.  A station can have several
  unexpired rows at the same time (the current segment plus legacy segments
  that are still inside some pool and have not expired).  ``cidr`` keeps the
  originally allocated segment for reference.
* ``lease_ranges`` -- the CIDRs a lease still *holds*.  A return splits a
  held range into its remainder, so one lease may own several rows; returned
  prefixes disappear from this table and become allocatable again.  The table
  is the source of truth for occupancy and in-place renewal checks.

Concurrency
-----------
Every mutating request runs inside ``BEGIN IMMEDIATE`` and holds a
``site_locks`` row for the duration of the transaction.  SQLite serializes
all writers process-wide, so returns, acquisitions and renewals can never
interleave: an address can belong to at most one valid lease at a time.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import settings

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS pools (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    note       TEXT
);

CREATE TABLE IF NOT EXISTS pool_blocks (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id INTEGER NOT NULL REFERENCES pools(id),
    cidr    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leases (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id    TEXT NOT NULL,
    cidr       TEXT NOT NULL,
    prefix_len INTEGER NOT NULL,
    pool_id    INTEGER NOT NULL REFERENCES pools(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leases_site     ON leases(site_id);
CREATE INDEX IF NOT EXISTS idx_leases_expires  ON leases(expires_at);
CREATE INDEX IF NOT EXISTS idx_leases_pool     ON leases(pool_id);

CREATE TABLE IF NOT EXISTS lease_ranges (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    lease_id INTEGER NOT NULL REFERENCES leases(id),
    cidr     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ranges_lease ON lease_ranges(lease_id);

CREATE TABLE IF NOT EXISTS site_locks (
    site_id TEXT PRIMARY KEY
);
"""


def connect() -> sqlite3.Connection:
    """Open a connection with sane SQLite pragmas for a small API service."""
    conn = sqlite3.connect(
        settings.sqlite_url,
        timeout=30.0,
        check_same_thread=False,
        isolation_level=None,  # transactions are managed explicitly
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        # Backfill leases created before the return feature existed: they
        # still hold their entire original segment.
        missing = conn.execute(
            "SELECT l.id, l.cidr FROM leases l "
            "WHERE NOT EXISTS (SELECT 1 FROM lease_ranges r WHERE r.lease_id = l.id)"
        ).fetchall()
        if missing:
            conn.executemany(
                "INSERT INTO lease_ranges(lease_id, cidr) VALUES(?,?)",
                [(row["id"], row["cidr"]) for row in missing],
            )
            conn.commit()
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection, site_id: str) -> Iterator[sqlite3.Connection]:
    """Serialize writers for one site.

    ``BEGIN IMMEDIATE`` takes the database write lock up front; the upsert
    into ``site_locks`` then queues same-site writers behind one another.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO site_locks(site_id) VALUES(?) "
            "ON CONFLICT(site_id) DO NOTHING",
            (site_id,),
        )
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
