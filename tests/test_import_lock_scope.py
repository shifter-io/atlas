"""IMPORT-LOCK-SCOPE-1: an import adds the batch's addresses (ip_addresses) in a transaction of
its own, committed before it takes its network's lock, and holds the ingest lock shared for its
session from its first statement to after its COMMIT. IMPORT-LOCK-SCOPE-2 adds the batch's
releases, names and per-IP enrichment there too (test_import_lock_scope_2).

A throwaway PostgreSQL (test_storage's fixtures): two networks' imports sharing IPs never wait on
each other's uncommitted addresses; the rows stored are those of the order before; a failure
leaves only shared rows and no ingest lock; an exclusive taker of the ingest lock (a purge,
IP-RETENTION's sweep) never runs between the shared step and the import's transaction.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from ingest_cases import START, daily_test, dump, pulse
from test_ingest_many import mix

from atlas import storage, storage_batch, storage_ingest, storage_locks
from atlas.storage import IngestBatchError, connect, ingest, ingest_many, seed

pytest_plugins = ["test_storage"]

HERE = "database=(SELECT oid FROM pg_database WHERE datname=current_database())"
# The ingest lock (one number: classid 0, objsubid 1), granted or not; and any advisory lock of
# the asking session.
INGEST = (
    f"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND {HERE} AND classid=0 "
    f"AND objid={storage.INGEST_LOCK} AND objsubid=1 AND granted=%s"
)
MINE = "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()"
NETWORK_WAITS = (
    f"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND {HERE} AND NOT granted "
    f"AND classid={storage.NETWORK_LOCK} AND objsubid=2"
)
STAGED = (
    "SELECT count(*) FROM pg_class WHERE relpersistence='t' AND starts_with(relname,'incoming')"
)
RUN_ROWS = ("test_runs", "ip_observations", "product_ips", "run_enrichments", "run_buckets")


def small(directory, index, provider=None, enriched=True):
    """A daily test of 60 IPs, 18 of them in the next index's too; without its enrichment report
    (enriched False) it adds no release, name or per-IP enrichment row."""
    found = daily_test(directory, index, ips=60, repeats=20, provider=provider)
    for path in [] if enriched else [*found.glob("enrich*.json"), *found.glob("enriched-*")]:
        path.unlink()
    return found


def until(check, seconds=30.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def counts(database, tables=("ip_addresses", "ip_enrichment", *RUN_ROWS)):
    with connect(database) as conn:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}


def one(database, query, *params):
    with connect(database) as conn:
        return conn.execute(query, params).fetchone()[0]


def network_held(database, network):
    """A session holding the network's import lock, as another import of it does."""
    blocker = connect(database)
    blocker.autocommit = True
    blocker.execute("SELECT pg_advisory_lock(%s,hashtext(%s))", (storage.NETWORK_LOCK, network))
    return blocker


def recorded(monkeypatch):
    """The stages of every mark, in the order they are queued."""
    stages, real = [], storage_locks.Marks.mark

    def mark(self, conn, stage):
        stages.append(stage)
        real(self, conn, stage)

    monkeypatch.setattr(storage_locks.Marks, "mark", mark)
    return stages


class Paused:
    """An import of `network` stopped after its batch's statements (_scope_totals): it holds its
    network's lock and its uncommitted writes until go is set."""

    def __init__(self, monkeypatch, network):
        self.reached, self.go = threading.Event(), threading.Event()
        real = storage._scope_totals

        def paused(runs, scopes, new_ips):
            if runs[0].provider == network:
                self.reached.set()
                self.go.wait(30)
            return real(runs, scopes, new_ips)

        monkeypatch.setattr(storage, "_scope_totals", paused)


def shared_batch(database):
    """A pulse batch both networks' runs belong to, as at an hour start."""
    seed(database)
    with connect(database) as conn:
        return conn.execute(
            "INSERT INTO test_batches(kind,country_code,region_id,target_id,scheduled_for,"
            "start_at) SELECT 'pulse','DE',region_id,'generic_http',%s,%s FROM countries "
            "WHERE country_code='DE' RETURNING batch_id",
            (START, START),
        ).fetchone()[0]


def test_imports_of_two_networks_sharing_ips_never_wait_on_each_other(
    database, tmp_path, monkeypatch
):
    """net-a's import of a batch stops after its writes, its network's lock held and COMMIT not
    sent; net-b's import into the same batch of 18 of the same 60 IPs commits meanwhile within a
    2 s lock wait. Before, net-b waited in INSERT INTO ip_addresses on net-a's uncommitted rows
    (the hour-start Lock/transactionid waits) and timed out. The batch row stays free for a
    run's end (BATCH-LOCK-1's FOR NO KEY UPDATE): the import holds only the foreign key's KEY
    SHARE on it."""
    batch = shared_batch(database)
    ingest(small(tmp_path / "first", 9, "net-c"), database)  # the day's partitions, the target
    paused = Paused(monkeypatch, "net-a")
    a = small(tmp_path / "a", 0, "net-a", enriched=False)
    b = small(tmp_path / "b", 1, "net-b", enriched=False)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(ingest, a, database, batch_id=batch)
        try:
            assert paused.reached.wait(30)
            with connect(database) as finisher:  # a run's end of the same batch
                row = "SELECT 1 FROM test_batches WHERE batch_id=%s FOR NO KEY UPDATE NOWAIT"
                assert finisher.execute(row, (batch,)).fetchone() == (1,)
            began = time.monotonic()
            assert ingest(b, database, batch_id=batch, lock_wait="2s")["imported"]
            took = time.monotonic() - began
        finally:
            paused.go.set()
        assert first.result(60)["imported"]
    assert took < 10
    both = "SELECT count(*) FROM (SELECT ip_id FROM product_ips GROUP BY ip_id HAVING count(*)=2) s"
    assert one(database, both) == 18
    assert one(database, "SELECT count(*) FROM test_runs WHERE batch_id=%s", batch) == 2


def test_no_exclusive_taker_of_the_ingest_lock_runs_between_the_two_transactions(
    database, tmp_path
):
    """While an import waits for its network's lock, its addresses committed, an exclusive
    taker of the ingest lock (IP-RETENTION's sweep, a purge) waits: no address the import found
    is deleted before its writes join it. The taker proceeds once the import ends; the import's
    session, still open, holds no advisory lock and no staged table after it."""
    ingest(pulse(tmp_path / "first", 2), database)  # the day's partitions
    blocker, conn = network_held(database, "net-a"), connect(database, "lock_timeout=60s")

    def exclusive():
        with connect(database, "lock_timeout=60s") as taker:
            taker.execute(f"SELECT pg_advisory_xact_lock({storage.INGEST_LOCK})")

    with ThreadPoolExecutor(2) as pool:
        try:
            directory = small(tmp_path / "a", 0, "net-a")
            imported = pool.submit(ingest_many, [directory], None, conn=conn)
            assert until(lambda: one(database, NETWORK_WAITS) == 1)
            assert one(database, INGEST, True) == 1  # the import's, between its transactions
            taker = pool.submit(exclusive)
            assert until(lambda: one(database, INGEST, False) == 1)
            time.sleep(0.5)
            assert not taker.done() and not imported.done()
        finally:
            blocker.close()  # before the pool waits for its threads
        assert imported.result(30)[0]["imported"]
        taker.result(30)
    assert conn.execute(MINE).fetchone()[0] == 0 and conn.execute(STAGED).fetchone()[0] == 0
    conn.close()


def fail_in_shared(database, monkeypatch):
    """Another session holds ip_addresses locked: the shared step's first insert times out."""
    blocker = connect(database)
    blocker.execute("LOCK TABLE ip_addresses IN EXCLUSIVE MODE")
    return blocker


def fail_at_network(database, monkeypatch):
    return network_held(database, "net-a")


def fail_in_write(database, monkeypatch):
    def broken(runs, scopes, new_ips):
        raise RuntimeError("broken")

    monkeypatch.setattr(storage, "_scope_totals", broken)
    return None


def fail_by_crash(database, monkeypatch):
    """The import's backend ends between the shared step's COMMITs and its own (IMPORT-LOCK-
    SCOPE-2): after its writes, before its COMMIT, the only open transaction in the database."""

    def crashed(runs, scopes, new_ips):
        with connect(database) as killer:
            killer.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid<>"
                "pg_backend_pid() AND datname=current_database() AND state='idle in transaction'"
            )
        return storage_scope_totals(runs, scopes, new_ips)

    monkeypatch.setattr(storage, "_scope_totals", crashed)
    return None


storage_scope_totals = storage._scope_totals


@pytest.mark.parametrize(
    ("failing", "stage", "shared"),
    [
        (fail_in_shared, "shared", 0),
        (fail_at_network, "network:net-a", 60),
        (fail_in_write, None, 60),
        (fail_by_crash, None, 60),
    ],
)
def test_a_failed_import_closes_its_session_and_leaves_only_shared_rows(
    failing, stage, shared, database, tmp_path, monkeypatch
):
    """A failure in the shared step, waiting for the network's lock, after the locked writes or by
    its backend's end before its COMMIT: its connection is closed (its ingest lock and staged
    tables go with it, never back to a pool) and only the shared rows committed before the lock
    stay, the addresses and per-IP enrichment, which nothing reads without a run's row (and
    IP-RETENTION's sweep removes): no run, observation, membership or run enrichment."""
    ingest(pulse(tmp_path / "first", 2), database)  # the day's partitions
    before = counts(database)
    blocker = failing(database, monkeypatch)
    conn = connect(database, "lock_timeout=1s")
    try:
        with pytest.raises((IngestBatchError, RuntimeError, psycopg.Error)) as raised:
            ingest_many([small(tmp_path / "a", 0, "net-a")], None, conn=conn)
    finally:
        if blocker is not None:
            blocker.close()
    assert conn.closed
    if stage is not None:
        assert raised.value.__cause__.ingest_stage == stage
    # Its backend may still be exiting (a closed or terminated session lets its locks go then).
    assert until(lambda: one(database, INGEST, True) == 0)
    assert until(lambda: one(database, STAGED) == 0)  # its staged tables went with it
    after = counts(database)
    shared_rows = {"ip_addresses": shared, "ip_enrichment": shared}
    assert {t: after[t] - before[t] for t in after} == shared_rows | dict.fromkeys(RUN_ROWS, 0)


@pytest.mark.parametrize("owner", [False, True])
def test_an_import_creating_partitions_ends_holding_no_lock(owner, database, tmp_path, monkeypatch):
    """A new day's partitions (over the import's connection or the owner's login): the import
    lets its shared lock go for the creation, takes it again and only then adds its shared rows
    (a sweep may have come between), and ends holding none, marked in the new order
    (IMPORT-LOCK-SCOPE-2: no second read; the one under the locks finds what changed)."""
    stages = recorded(monkeypatch)
    runs = storage._read_all([small(tmp_path / "a", 0)], None, True)
    with connect(database) as conn:
        assert storage._store(runs, conn, database if owner else None)[0]["imported"]
        assert conn.execute(MINE).fetchone()[0] == 0 and conn.execute(STAGED).fetchone()[0] == 0
    begin = ("start", "ingest_shared")
    assert stages == [
        *begin,
        "partition",
        *begin,
        *("shared", "staging", "ip_addresses", "releases", "names", "enrichment_check"),
        *("ip_enrichment", "shared", "network", "run", "write", "observations"),
        *("write", "memberships", "product_ips", "memberships", "write", "counters", "commit"),
    ]


def batches(tmp_path):
    """Daily tests and pulses (geo rows), a replay with a new run, and pulses counted (PULSE-
    COUNTERS-1): (directories, ingest_many options)."""
    mixed = mix(tmp_path)
    return [
        (mixed, {}),
        ([mixed[0], small(tmp_path / "d5", 5)], {}),
        ([pulse(tmp_path / f"c{n}", 10 + n) for n in range(2)], {"counters": True}),
    ]


def today_s_order(monkeypatch):
    """The order before IMPORT-LOCK-SCOPE-1 and -2: the addresses, releases, names and per-IP
    enrichment added in the import's transaction, under the locks, with the address statement it
    ran then; the batch staged just before it."""
    real, enrich = storage._add_observations, storage_ingest.enrich

    def staged(conn, runs, marks):
        conn.execute("BEGIN")
        storage_batch.load(conn, storage._rows(runs))
        conn.execute("COMMIT")

    def observations(conn, stored, counters, marks):
        conn.execute(
            "INSERT INTO ip_addresses(ip) SELECT DISTINCT ip FROM incoming_ips ORDER BY ip "
            "ON CONFLICT(ip) DO NOTHING"
        )
        real(conn, stored, counters, marks)

    def enriched(conn):
        marks = storage_locks.Marks()
        storage_ingest.share_names(conn, marks)
        storage_ingest.share_enrichment(conn, marks)
        enrich(conn)

    monkeypatch.setattr(storage, "_share", staged)
    monkeypatch.setattr(storage, "_add_observations", observations)
    monkeypatch.setattr(storage_ingest, "enrich", enriched)


def test_the_stored_rows_are_those_of_today_s_order(
    databases, database_template, tmp_path, monkeypatch
):
    """The same batches stored now and in the order before IMPORT-LOCK-SCOPE-1 and -2: the same
    rows, the addresses of counters pulses without an enrichment report (not counted) too."""
    found, given = {}, batches(tmp_path)
    for order in ("now", "before"):
        if order == "before":
            today_s_order(monkeypatch)
        database = databases(template=database_template)
        for directories, options in given:
            ingest_many(directories, database, **options)
        with connect(database) as conn:
            found[order] = dump(conn)
    assert found["now"] == found["before"]
    assert len(found["now"]["run_geo_buckets"]) > 100 and len(found["now"]["ip_enrichment_fields"])
