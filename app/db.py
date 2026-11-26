"""SQLite persistence layer.

Two tables back the service:

* ``pools`` / ``pool_blocks`` -- every pool swap creates a new pool version;
  old versions are retained so a lease can remember the pool it belongs to.
* ``leases`` -- one row per allocated subnet.  A station can have several
  unexpired rows at the same time (the current segment plus legacy segments
  that are still inside some pool and have not expired).

Permanent revocation
--------------------
A lease whose addresses (or any part of them) are reallocated to another
lease is permanently invalidated: ``revoked_at`` is stamped and the row is
kept for history with its original ``expires_at`` untouched.  A revoked lease

* never appears in site lease queries,
* can never be renewed in place,
* never counts as occupied address space,

and this survives process restarts and host clock rollbacks because the
marker is persisted instead of being derived from the wall clock.

Concurrency
-----------
Every mutating request runs inside ``BEGIN IMMEDIATE`` and holds a
``site_locks`` row for the duration of the transaction.  Two concurrent
renewals for the same site are therefore serialized by SQLite itself: the
second one re-reads the lease written by the first and only renews it in
place instead of allocating a second new segment.
"""
from __future__ import annotations

import ipaddress
import sqlite3
from contextlib import contextmanager
from datetime import datetime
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
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_leases_site     ON leases(site_id);
CREATE INDEX IF NOT EXISTS idx_leases_expires  ON leases(expires_at);
CREATE INDEX IF NOT EXISTS idx_leases_pool     ON leases(pool_id);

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
        _migrate_legacy_db(conn)
    finally:
        conn.close()


def _migrate_legacy_db(conn: sqlite3.Connection) -> None:
    """Upgrade databases created before permanent revocation existed.

    The column is added in place, then reallocations that happened on the old
    code are reconstructed: whenever two historical leases overlap in address
    space, the earlier one must have expired before the later one was granted
    (live leases always blocked allocation), so the earlier one is revoked.
    Historical rows and their original expiry times are preserved -- only the
    revocation marker is written.  The whole routine is idempotent and safe to
    run on every startup.
    """
    table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='leases'"
    ).fetchone()
    if table is None:
        # Fresh database: SCHEMA above already created the current layout.
        return

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(leases)")}
    if "revoked_at" not in columns:
        conn.execute("ALTER TABLE leases ADD COLUMN revoked_at TEXT")

    # Safe on both fresh databases (column now exists) and upgraded ones.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_leases_revoked ON leases(revoked_at)"
    )

    rows = conn.execute(
        "SELECT id, cidr, created_at, revoked_at FROM leases ORDER BY id"
    ).fetchall()
    parsed = [(row, ipaddress.ip_network(row["cidr"])) for row in rows]

    updates: list[tuple[str, int]] = []
    for index, (row, network) in enumerate(parsed):
        if row["revoked_at"] is not None:
            continue
        reallocated_at = [
            datetime.fromisoformat(later["created_at"])
            for later, later_network in parsed[index + 1:]
            if network.overlaps(later_network)
        ]
        if reallocated_at:
            # The first overlapping later lease marks the moment of reuse.
            revoked_at = min(reallocated_at).isoformat()
            updates.append((revoked_at, row["id"]))

    if not updates:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "UPDATE leases SET revoked_at=? WHERE id=?", updates
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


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
