"""RELEASE-V24-1: IMPORT-LOCK-SCOPE-2 ported onto schema 24 (release/v24, cut at ff828fee).

A throwaway PostgreSQL (test_storage's fixtures). The pool and scope memberships (pool_ips,
scope_ips, pool_stats.unique_ips and each scope's metrics unique_ips), which schema v25 drops,
stay in the import's locked transaction: for batches whose runs share IPs (within a network and
across two) they are the rows ff828fee's order stores. The per-IP enrichment the shared step
commits before the network's lock is kept from an exclusive taker of the ingest lock (a purge, a
migration) until the import's writes join it, as its addresses are (IMPORT-LOCK-SCOPE-1): the
part of test_ip_retention's sweep race (schema v25 only) that holds on schema 24.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from ingest_cases import dump
from test_import_lock_scope import (
    INGEST,
    NETWORK_WAITS,
    network_held,
    one,
    small,
    today_s_order,
    until,
)

from atlas import storage, storage_locks
from atlas.storage import connect, ingest, ingest_many

pytest_plugins = ["test_storage"]

MEMBERSHIPS = ("pool_ips", "scope_ips", "pool_stats", "scope_stats")
# Each pool's and scope's lifetime count against its membership rows, on a database that started
# empty: they agree only if every new membership was counted once.
POOL_COUNTS = (
    "SELECT count(*) FROM pool_stats p WHERE unique_ips IS DISTINCT FROM "
    "(SELECT count(*) FROM pool_ips i WHERE i.pool_id=p.pool_id)"
)
SCOPE_COUNTS = (
    "SELECT count(*) FROM scope_stats s WHERE (metrics->>'unique_ips')::bigint IS DISTINCT FROM "
    "(SELECT count(*) FROM scope_ips i WHERE i.scope_id=s.scope_id)"
)


def shared_ip_batches(tmp_path):
    """Daily tests whose IPs overlap (each shares 18 of its 60 with the next index): three of
    net-a, one of net-b sharing 18 with net-a's last; then a replay of one with a new net-a run."""
    first = [small(tmp_path / f"a{n}", n, "net-a") for n in range(3)]
    first.append(small(tmp_path / "b3", 3, "net-b"))
    return [first, [first[1], small(tmp_path / "a4", 4, "net-a")]]


def test_the_memberships_are_those_of_ff828fee_s_order(
    databases, database_template, tmp_path, monkeypatch
):
    """The same batches stored by the port and by ff828fee's order (every shared row added in the
    import's locked transaction): the same pool_ips, scope_ips, pool_stats (unique_ips) and
    scope_stats (metrics' unique_ips), each count equal to its rows, net-a's pool holding the
    union of its runs' IPs and every statement's mark in schema 24's order."""
    found, given = {}, shared_ip_batches(tmp_path)
    for order in ("now", "before"):
        if order == "before":
            today_s_order(monkeypatch)
        database = databases(template=database_template)
        for directories in given:
            ingest_many(directories, database)
        with connect(database) as conn:
            found[order] = {t: rows for t, rows in dump(conn).items() if t in MEMBERSHIPS}
            assert conn.execute(POOL_COUNTS).fetchone()[0] == 0
            assert conn.execute(SCOPE_COUNTS).fetchone()[0] == 0
            pools = "SELECT array_agg(unique_ips ORDER BY unique_ips) FROM pool_stats"
            # net-a: IPs 0-143 (indexes 0-2) and 168-227 (index 4); net-b: 126-185 (index 3).
            assert conn.execute(pools).fetchone()[0] == [60, 204]
    assert found["now"] == found["before"]
    assert found["now"]["scope_ips"] and found["now"]["pool_ips"]


def test_the_write_step_marks_keep_the_memberships(database, tmp_path, monkeypatch):
    """storage_locks.WRITES keeps schema 24's memberships mark, and a batch's write step marks the
    pool memberships before product_ips and the scope memberships after."""
    assert storage_locks.WRITES == ("observations", "memberships", "product_ips", "counters")
    stages, real = [], storage_locks.Marks.mark

    def mark(self, conn, stage):
        stages.append(stage)
        real(self, conn, stage)

    ingest(small(tmp_path / "first", 9, "net-c"), database)  # the day's partitions
    monkeypatch.setattr(storage_locks.Marks, "mark", mark)
    ingest(small(tmp_path / "a", 0, "net-a"), database)
    write = stages[stages.index("network") :]
    assert write == [
        *("network", "run", "write", "observations"),
        *("write", "memberships", "product_ips", "memberships", "write", "counters", "commit"),
    ]


def test_the_enrichment_committed_before_the_lock_outlasts_no_exclusive_taker(database, tmp_path):
    """While an import waits for its network's lock, its per-IP enrichment already committed (and
    visible to another session), an exclusive taker of the ingest lock waits for the import's end:
    nothing can delete those rows before the import's writes join them. Afterwards the rows stay,
    each with its run's enrichment."""
    ingest(small(tmp_path / "first", 9, "net-c"), database)  # the day's partitions
    before = one(database, "SELECT count(*) FROM ip_enrichment")
    blocker, conn = network_held(database, "net-a"), connect(database, "lock_timeout=60s")

    def exclusive():
        with connect(database, "lock_timeout=60s") as taker:
            taker.execute(f"SELECT pg_advisory_xact_lock({storage.INGEST_LOCK})")

    with ThreadPoolExecutor(2) as pool:
        try:
            directory = small(tmp_path / "a", 0, "net-a")
            imported = pool.submit(ingest_many, [directory], None, conn=conn)
            assert until(lambda: one(database, NETWORK_WAITS) == 1)
            assert one(database, "SELECT count(*) FROM ip_enrichment") == before + 60
            taker = pool.submit(exclusive)
            assert until(lambda: one(database, INGEST, False) == 1)
            time.sleep(0.5)
            assert not taker.done() and not imported.done()
        finally:
            blocker.close()  # before the pool waits for its threads
        assert imported.result(30)[0]["enrichment_releases_added"] == 1
        taker.result(30)
    conn.close()
    assert one(database, "SELECT count(*) FROM ip_enrichment") == before + 60
    assert one(database, "SELECT count(*) FROM run_enrichments") == 2
