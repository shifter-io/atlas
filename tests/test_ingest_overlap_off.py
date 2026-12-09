"""INGEST-OVERLAP-OFF-1: an import no longer counts the lifetime cross-network overlap. It sends
no `new_provider_ips` table, no overlap lock and no `provider_overlap` write, and still stores
every other row; `db-status` labels the frozen counter with the date of its last update.

On a throwaway PostgreSQL (test_storage's fixtures)."""

from __future__ import annotations

import json

import psycopg
from ingest_cases import daily_test, dump, pulse

from atlas import storage, storage_locks, storage_status
from atlas.storage import connect, status

pytest_plugins = ["test_storage"]

REMOVED = ("new_provider_ips", "provider_overlap", str(storage_locks.OVERLAP_LOCK))
FROZEN = [
    ("alpha", "beta", 7, "2026-12-10 21:59:30+00"),
    ("alpha", "net-a", 2, "2026-12-09 03:00+00"),
]


def frozen(database):
    """The counter as the last import before the switch left it."""
    with connect(database) as conn:
        conn.execute("INSERT INTO providers VALUES ('alpha'),('beta') ON CONFLICT DO NOTHING")
        conn.execute("INSERT INTO providers VALUES ('net-a') ON CONFLICT DO NOTHING")
        for row in FROZEN:
            conn.execute("INSERT INTO provider_overlap VALUES (%s,%s,%s,%s)", row)


def overlap(database):
    with connect(database) as conn:
        return conn.execute("SELECT * FROM provider_overlap ORDER BY 1,2").fetchall()


def statements(monkeypatch):
    """Every statement any psycopg cursor sends from here on, in order."""
    sent, real = [], psycopg.Cursor.execute

    def execute(cursor, query, *args, **kwargs):
        sent.append(query if isinstance(query, str) else query.as_string(cursor))
        return real(cursor, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    return sent


def test_db_status_labels_the_overlap_frozen_since_its_last_update(database):
    assert status(database)["provider_overlaps"] == []  # a new database: nothing to label
    frozen(database)
    since = "lifetime, frozen since 2026-12-10T21:59Z (INGEST-OVERLAP-OFF-1)"
    assert storage_status.FROZEN.format("2026-12-10T21:59Z") == since
    assert status(database)["provider_overlaps"] == [
        {"provider_a": "alpha", "provider_b": "beta", "shared_ips": 7, "window": since},
        {"provider_a": "alpha", "provider_b": "net-a", "shared_ips": 2, "window": since},
    ]
    assert status(database)["counts"]["provider_overlap"] == 2


def test_imports_of_shared_ips_store_every_row_but_leave_the_overlap_as_it_was(
    database, tmp_path, monkeypatch
):
    """Daily tests of two networks sharing 30% of their IPs, and a pulse of a third network:
    the product memberships, observations and pool and scope memberships are stored, no overlap
    row is added or changed, and no statement names the removed table, counter or lock. (A
    pulse's counters-only import: test_storage_counters.)"""
    frozen(database)
    before = overlap(database)
    sent = statements(monkeypatch)
    for n, provider in ((0, "net-a"), (1, "net-b")):
        directory = daily_test(tmp_path / f"d{n}", n, ips=60, repeats=20, provider=provider)
        storage.ingest(directory, database)
    beat = pulse(tmp_path / "p", 1, provider="alpha")
    storage.ingest(beat, database)
    assert not [query for query in sent if any(name in query for name in REMOVED)]
    assert sum("INSERT INTO product_ips" in query for query in sent) == 3  # one per import
    assert overlap(database) == before
    with connect(database) as conn:
        stored = dump(conn)
    shared = "SELECT count(*) FROM (SELECT ip_id FROM product_ips GROUP BY 1 HAVING count(*)>1) s"
    with connect(database) as conn:
        assert conn.execute(shared).fetchone()[0] == 18  # 30% of 60, in both networks
    pulse_ips = json.loads((beat / "summary.json").read_text())["unique_ips"]
    assert len(stored["product_ips"]) == 60 + 60 + pulse_ips  # one per network and IP
    assert len(stored["ip_observations"]) > 0 and stored["pool_ips"] and stored["scope_ips"]


def test_the_network_lock_is_held_without_the_removed_statement(database, tmp_path, monkeypatch):
    """Between the network locks and COMMIT: the product memberships' upsert, never the
    per-provider new-IP table (the 34-s statement of the 9 Dec hour start)."""
    storage.ingest(daily_test(tmp_path / "first", 0, ips=60, repeats=20), database)
    sent = statements(monkeypatch)
    storage.ingest(daily_test(tmp_path / "d1", 1, ips=60, repeats=20), database)
    start = max(i for i, query in enumerate(sent) if query == storage.NETWORK_LOCKS)  # a retry's
    held = sent[start : sent.index("COMMIT", start)]
    assert any(query.startswith("INSERT INTO product_ips") for query in held)
    assert not [query for query in held if "CREATE TEMP TABLE new_provider_ips" in query]
    assert not [query for query in held if "pg_advisory_xact_lock(817452905)" in query]
