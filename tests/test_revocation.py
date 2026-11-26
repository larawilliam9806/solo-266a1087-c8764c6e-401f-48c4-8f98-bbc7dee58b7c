"""Tests for permanent lease revocation, clock rollback and SQLite upgrade."""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys

from fastapi.testclient import TestClient

POOL_A = ["2001:db8:1::/48"]
POOL_B = ["2001:db8:2::/48"]


def _swap(client, blocks, note=None):
    resp = client.post("/admin/pools", json={"blocks": blocks, "note": note})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _acquire(client, site_id, prefix_len):
    return client.post(
        "/leases/acquire", json={"site_id": site_id, "prefix_len": prefix_len}
    )


def _renew(client, site_id):
    return client.post("/leases/renew", json={"site_id": site_id})


def _reload_app(db_path, ttl="3600"):
    """Simulate a service restart against the same database file."""
    os.environ["DB_PATH"] = str(db_path)
    os.environ["LEASE_TTL_SECONDS"] = ttl
    import app.config as config_module
    import app.db as db_module
    import app.main as main_module

    importlib.reload(config_module)
    importlib.reload(db_module)
    importlib.reload(main_module)
    db_module.init_db()
    return main_module, TestClient(main_module.app)


def test_reallocated_lease_dead_after_clock_rollback(client, frozen_clock, monkeypatch):
    """The headline bug: full reallocation + rolled-back clock."""
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)

    first = _acquire(c, "s1", 56).json()
    old_cidr = first["allocated"]["cidr"]
    old_expiry = first["allocated"]["expires_at"]

    # Old lease expires; another site takes the exact same segment.
    frozen_clock.advance(4000)
    taker = _acquire(c, "s2", 56).json()
    assert taker["allocated"]["cidr"] == old_cidr

    # Host clock is corrected backwards, into the old lease's validity window.
    frozen_clock.advance(-3000)

    # The old lease no longer shows up in site queries ...
    assert c.get("/sites/s1/leases").status_code == 404

    # ... and cannot be renewed in place: renewal must migrate to free space.
    renewed = _renew(c, "s1")
    assert renewed.status_code == 200, renewed.text
    body = renewed.json()
    assert body["renewed_in_place"] is False
    assert body["allocated"]["cidr"] != old_cidr
    assert all(v["cidr"] != old_cidr for v in body["legacy"])

    # The historical row survives with its original expiry and a revocation stamp.
    db_path = os.environ["DB_PATH"]
    with sqlite3.connect(db_path) as raw:
        raw.row_factory = sqlite3.Row
        rows = raw.execute(
            "SELECT * FROM leases WHERE cidr=? AND site_id='s1' ORDER BY id",
            (old_cidr,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["expires_at"] == old_expiry
        assert rows[0]["revoked_at"] is not None


def test_partial_reallocation_revokes_whole_old_lease(client, frozen_clock, monkeypatch):
    """Reusing one address out of an old prefix kills the whole old lease."""
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)

    first = _acquire(c, "s1", 56).json()
    old_cidr = first["allocated"]["cidr"]  # 2001:db8:1::/56

    # A finer-grained lease after expiry partially overlaps the old /56.
    frozen_clock.advance(4000)
    taker = _acquire(c, "s2", 64).json()
    assert taker["allocated"]["cidr"] == "2001:db8:1::/64"

    # Roll back while the old /56 would otherwise still be valid.
    frozen_clock.advance(-3000)
    assert c.get("/sites/s1/leases").status_code == 404

    # The free addresses inside the dead /56 still cannot be handed out under
    # s1's old lease.  Renewal in place is impossible (the lease is dead); the
    # migration lands on the first free /56 outside the reused range.
    body = _renew(c, "s1").json()
    assert body["allocated"]["cidr"] == "2001:db8:1:100::/56"

    # But the still-free addresses inside the reallocated /56 remain available
    # for other sites: only s2's /64 is occupied, the next /64 is free.
    extra = _acquire(c, "s3", 64).json()
    assert extra["allocated"]["cidr"] == "2001:db8:1:1::/64"


def test_revocation_survives_restart(client, frozen_clock, monkeypatch):
    """The revocation marker lives in SQLite, not in process memory."""
    c, main_module, config_module = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    old_cidr = _acquire(c, "s1", 56).json()["allocated"]["cidr"]

    frozen_clock.advance(4000)
    assert _acquire(c, "s2", 56).json()["allocated"]["cidr"] == old_cidr
    frozen_clock.advance(-3000)

    restarted_main, restarted_client = _reload_app(config_module.settings.db_path)
    monkeypatch.setattr(restarted_main, "_now", frozen_clock.now)

    assert restarted_client.get("/sites/s1/leases").status_code == 404
    renewed = _renew(restarted_client, "s1").json()
    assert renewed["allocated"]["cidr"] != old_cidr
    assert renewed["renewed_in_place"] is False
    # The reusing site's lease is untouched.
    s2 = restarted_client.get("/sites/s2/leases").json()
    assert s2["allocated"]["cidr"] == old_cidr


def test_legacy_sqlite_upgrade_backfills_reallocations(tmp_path, frozen_clock, monkeypatch):
    """An old database without revoked_at is upgraded and history is kept."""
    db_path = tmp_path / "legacy.db"
    t0 = "2026-11-20T00:00:00+00:00"
    t1 = "2026-11-21T00:00:00+00:00"
    expiry = "2026-11-20T01:00:00+00:00"

    # Build a database with the pre-upgrade schema.
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE pools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            note TEXT
        );
        CREATE TABLE pool_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pool_id INTEGER NOT NULL REFERENCES pools(id),
            cidr TEXT NOT NULL
        );
        CREATE TABLE leases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_id TEXT NOT NULL,
            cidr TEXT NOT NULL,
            prefix_len INTEGER NOT NULL,
            pool_id INTEGER NOT NULL REFERENCES pools(id),
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE TABLE site_locks (site_id TEXT PRIMARY KEY);
        """
    )
    raw.execute("INSERT INTO pools(id, created_at, note) VALUES (1, ?, 'A')", (t0,))
    raw.execute("INSERT INTO pool_blocks(pool_id, cidr) VALUES (1, '2001:db8:1::/48')")
    # Old lease, later reused (overlapped) by s2.
    raw.execute(
        "INSERT INTO leases(id, site_id, cidr, prefix_len, pool_id, created_at, expires_at)"
        " VALUES (1, 's1', '2001:db8:1::/56', 56, 1, ?, ?)",
        (t0, expiry),
    )
    raw.execute(
        "INSERT INTO leases(id, site_id, cidr, prefix_len, pool_id, created_at, expires_at)"
        " VALUES (2, 's2', '2001:db8:1::/64', 64, 1, ?, ?)",
        (t1, expiry),
    )
    # A plain expired lease that was never reallocated: not revoked.
    raw.execute(
        "INSERT INTO leases(id, site_id, cidr, prefix_len, pool_id, created_at, expires_at)"
        " VALUES (3, 's3', '2001:db8:1:8000::/56', 56, 1, ?, ?)",
        (t0, expiry),
    )
    raw.commit()
    raw.close()

    main_module, test_client = _reload_app(db_path)
    # Put the rolled-back clock inside the old leases' validity window.
    from datetime import datetime, timezone

    frozen_clock.t = datetime(2026, 11, 20, 0, 30, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)

    with sqlite3.connect(db_path) as check:
        check.row_factory = sqlite3.Row
        cols = {r["name"] for r in check.execute("PRAGMA table_info(leases)")}
        assert "revoked_at" in cols
        all_rows = check.execute("SELECT id, expires_at, revoked_at FROM leases ORDER BY id").fetchall()
        assert len(all_rows) == 3  # history preserved
        # Original expiry times are untouched.
        assert all_rows[0]["expires_at"] == expiry
        assert all_rows[0]["revoked_at"] == t1  # stamped at reuse time
        assert all_rows[1]["revoked_at"] is None
        assert all_rows[2]["revoked_at"] is None

    # Rolled-back clock: the reallocated lease stays hidden ...
    assert test_client.get("/sites/s1/leases").status_code == 404
    # ... while the never-reused expired lease is governed only by the clock
    # and is visible again under the rollback.
    s3 = test_client.get("/sites/s3/leases").json()
    assert s3["allocated"]["cidr"] == "2001:db8:1:8000::/56"
    # A fresh allocation skips the reused range even under the rollback:
    # 2001:db8:1::/56 overlaps s2's live /64, so the next free /56 is chosen.
    body = _acquire(test_client, "s4", 56).json()
    assert body["allocated"]["cidr"] == "2001:db8:1:100::/56"


def test_in_place_renewal_never_shortens_expiry(client, frozen_clock, monkeypatch):
    """Clock rollback must not move a live lease's expiry earlier."""
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    first = _acquire(c, "s1", 64).json()
    original_expiry = first["allocated"]["expires_at"]

    # Roll the clock backwards and renew the still-valid lease in place.
    frozen_clock.advance(-3600)
    body = _renew(c, "s1").json()
    assert body["renewed_in_place"] is True
    assert body["allocated"]["cidr"] == first["allocated"]["cidr"]
    assert body["allocated"]["expires_at"] == original_expiry

    # Forward renewal still extends the expiry.
    frozen_clock.advance(7200)
    later = _renew(c, "s1").json()
    assert later["allocated"]["expires_at"] > original_expiry


def test_acquisition_works_during_clock_rollback(client, frozen_clock, monkeypatch):
    """Free prefixes remain available while the clock is behind."""
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    _acquire(c, "s1", 64)

    frozen_clock.advance(-1800)
    body = _acquire(c, "s2", 64).json()
    assert body["allocated"]["cidr"] == "2001:db8:1:1::/64"


def test_no_space_507_keeps_live_leases_under_rollback(client, frozen_clock, monkeypatch):
    """507 still fires and never rewrites live lease expiries."""
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    # s1's segment lives in pool A; after the swap its lease is no longer
    # contained, so renewal must migrate -- but the new pool is fully taken.
    _swap(c, POOL_A)
    before = _acquire(c, "s1", 52).json()["allocated"]
    _swap(c, ["2001:db8:f::/52"])
    _acquire(c, "taker", 52)

    frozen_clock.advance(-1800)  # rollback, s1's lease stays valid
    resp = _renew(c, "s1")
    assert resp.status_code == 507
    payload = resp.json()
    assert payload["allocated"]["cidr"] == before["cidr"]
    assert payload["allocated"]["expires_at"] == before["expires_at"]

    again = c.get("/sites/s1/leases").json()
    assert again["allocated"]["expires_at"] == before["expires_at"]
    assert again["allocated"]["cidr"] == before["cidr"]


def test_revoked_lease_skipped_even_with_later_live_legacy(client, frozen_clock, monkeypatch):
    """A site with a revoked old segment and a live current one stays clean."""
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    old = _acquire(c, "s1", 56).json()["allocated"]["cidr"]

    # Expire, get reused, then s1 acquires a different segment afterwards.
    frozen_clock.advance(4000)
    assert _acquire(c, "s2", 56).json()["allocated"]["cidr"] == old
    current = _acquire(c, "s1", 56).json()["allocated"]["cidr"]
    assert current != old

    frozen_clock.advance(-3000)  # back inside the old lease's old window
    view = c.get("/sites/s1/leases").json()
    assert view["allocated"]["cidr"] == current
    assert view["legacy"] == []  # revoked segment is not listed as legacy
