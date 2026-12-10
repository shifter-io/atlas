"""IMPORT-LOCK-SCOPE-1: an import adds the rows every network shares (addresses, releases,
labels, per-IP enrichment) in a transaction of its own, committed before it takes its network's
lock, and holds the ingest lock shared for its session from its first read to after its COMMIT.

A throwaway PostgreSQL (test_storage's fixtures): two networks' imports sharing IPs never wait on
each other's uncommitted rows; the rows stored are those of today's order; a failure leaves only
the shared rows and no ingest lock; an exclusive taker of the ingest lock (a purge, IP-RETENTION's
sweep) never runs between the two transactions.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from ingest_cases import START, daily_test, dump, pulse
from test_ingest_many import mix, rewrite

from atlas import storage, storage_locks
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
    "SELECT count(*) FROM pg_class WHERE relpersistence='t' "
    "AND (relname LIKE 'incoming%' OR relname LIKE 'shared%')"
)
SHARED_ROWS = ("ip_addresses", "ip_enrichment")
RUN_ROWS = ("test_runs", "ip_observations", "product_ips", "run_enrichments", "run_buckets")


def small(directory, index, provider=None):
    return daily_test(directory, index, ips=60, repeats=20, provider=provider)


def until(check, seconds=30.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def counts(database, tables=SHARED_ROWS + RUN_ROWS):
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
    sent; net-b's import into the same batch of 18 of the same 60 IPs, with the same release's
    enrichment, commits meanwhile within a 2 s lock wait. Before, net-b waited in INSERT INTO
    ip_addresses on net-a's uncommitted rows (the hour-start Lock/transactionid waits) and timed
    out. The batch row stays free for a run's end (BATCH-LOCK-1's FOR NO KEY UPDATE): the import
    holds only the foreign key's KEY SHARE on it."""
    batch = shared_batch(database)
    ingest(small(tmp_path / "first", 9, "net-c"), database)  # the day's partitions, the target
    paused = Paused(monkeypatch, "net-a")
    a, b = small(tmp_path / "a", 0, "net-a"), small(tmp_path / "b", 1, "net-b")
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
    """While an import waits for its network's lock, its shared rows committed, an exclusive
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


@pytest.mark.parametrize(
    ("failing", "stage", "shared"),
    [
        (fail_in_shared, "shared", 0),
        (fail_at_network, "network:net-a", 60),
        (fail_in_write, None, 60),
    ],
)
def test_a_failed_import_closes_its_session_and_leaves_only_shared_rows(
    failing, stage, shared, database, tmp_path, monkeypatch
):
    """A failure in the shared step, waiting for the network's lock or after the locked writes:
    its connection is closed (its ingest lock goes with it, never back to a pool) and only the
    shared rows committed before the lock stay, which nothing reads without a run's row (and
    IP-RETENTION's sweep removes): no run, observation, membership or enrichment report."""
    ingest(pulse(tmp_path / "first", 2), database)  # the day's partitions
    before = counts(database)
    blocker = failing(database, monkeypatch)
    conn = connect(database, "lock_timeout=1s")
    try:
        with pytest.raises((IngestBatchError, RuntimeError)) as raised:
            ingest_many([small(tmp_path / "a", 0, "net-a")], None, conn=conn)
    finally:
        if blocker is not None:
            blocker.close()
    assert conn.closed
    if stage is not None:
        assert raised.value.__cause__.ingest_stage == stage
    assert one(database, INGEST, True) == 0
    after = counts(database)
    assert {t: after[t] - before[t] for t in after} == dict.fromkeys(SHARED_ROWS, shared) | (
        dict.fromkeys(RUN_ROWS, 0)
    )


@pytest.mark.parametrize("owner", [False, True])
def test_an_import_creating_partitions_ends_holding_no_lock(owner, database, tmp_path, monkeypatch):
    """A new day's partitions (over the import's connection or the owner's login): the import
    lets its shared lock go for the creation (over its own connection it takes it back before
    the creation's COMMIT; over the owner's it reads again) and ends holding none, marked in the
    new order."""
    stages = recorded(monkeypatch)
    runs = storage._read_all([small(tmp_path / "a", 0)], None, True)
    with connect(database) as conn:
        assert storage._store(runs, conn, database if owner else None)[0]["imported"]
        assert conn.execute(MINE).fetchone()[0] == 0 and conn.execute(STAGED).fetchone()[0] == 0
    again = ("start", "ingest_shared") if owner else ()  # the lock let go meanwhile: read again
    assert stages == [
        *("start", "ingest_shared", "partition", *again),
        *("shared", "ip_addresses", "shared", "enrichment_check", "names", "ip_enrichment"),
        *("shared", "network", "run", "write", "observations", "write", "memberships"),
        *("product_ips", "memberships", "write", "counters", "commit"),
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
    """The order before IMPORT-LOCK-SCOPE-1: no shared step, every statement under the locks
    (the batch always staged again there)."""
    real = storage._share

    def share(conn, runs, marks, step):
        return None if step == "shared" else real(conn, runs, marks, step)

    monkeypatch.setattr(storage, "_share", share)
    monkeypatch.setattr(storage, "_state", lambda runs: object())  # never equal


def test_the_stored_rows_are_those_of_today_s_order(
    databases, database_template, tmp_path, monkeypatch
):
    """The same batches stored now and in the order before IMPORT-LOCK-SCOPE-1: the same rows."""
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


def test_a_run_stored_meanwhile_is_staged_again_under_the_locks(
    databases, database_template, tmp_path, monkeypatch
):
    """Another import of one of the batch's runs commits between the shared step and the locks:
    the batch is staged again under them (its shared statements marked after network) and stores
    what importing that run first, then the batch, stores."""
    d0, d1 = small(tmp_path / "d0", 0), small(tmp_path / "d1", 1)
    expected, database = (databases(template=database_template) for _ in range(2))
    ingest(d0, expected)
    ingest_many([d0, d1], expected)
    stages, real, late = recorded(monkeypatch), storage._share, []

    def share(conn, runs, marks, step):
        if not late:  # the batch's shared step, after its reads: d0 is imported first
            late.append(None)
            late[0] = ingest(d0, database)
            stages.clear()
        return real(conn, runs, marks, step)

    monkeypatch.setattr(storage, "_share", share)
    results = ingest_many([d0, d1], database)
    assert [r["imported"] for r in results] == [False, True] and late[0]["imported"]
    checks = ["enrichment_check", "names", "ip_enrichment"]
    assert stages[:7] == ["shared", "ip_addresses", "shared", *checks, "shared"]
    assert stages[7:15] == ["network", "run", "write", "ip_addresses", "write", *checks]
    with connect(expected) as first, connect(database) as other:
        assert dump(other) == dump(first)


def test_a_batch_whose_enrichment_conflicts_commits_no_enrichment(database, tmp_path):
    """The enrichment checks run before the shared step's ip_enrichment insert, which adds nothing
    for a batch that fails them: a rejected batch never stores a value refusing later imports."""
    first, second = small(tmp_path / "d0", 0), small(tmp_path / "d1", 1)
    rewrite(
        next(second.glob("enriched-*.jsonl.gz")),
        lambda n, row: row | {"enrichment": row["enrichment"] | {"city": "Elsewhere"}},
    )
    with pytest.raises(IngestBatchError) as raised:
        ingest_many([first, second], database)
    assert str(raised.value.__cause__) == "Enrichment release conflicts with prior data"
    assert counts(database) == dict.fromkeys(RUN_ROWS + ("ip_enrichment",), 0) | {
        "ip_addresses": 102
    }
    assert ingest(first, database)["imported"]
    with pytest.raises(ValueError, match="conflicts with prior data"):
        ingest(second, database)
