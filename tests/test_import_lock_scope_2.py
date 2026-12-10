"""IMPORT-LOCK-SCOPE-2: the shared step, before the network's lock, also commits the batch's
releases and name lists (with its addresses, in its first transaction) and then, after both
conflict checks and only when they are clean, its per-IP enrichment (its second transaction), from
the batch's rows staged once in session temp tables.

A throwaway PostgreSQL (test_storage's fixtures): two networks' imports sharing (IP, release)
pairs never wait on each other's uncommitted ip_enrichment rows; the dictionary rows are
committed before the checks run; a conflicting batch commits no ip_enrichment row; a run stored
by another import between the two reads of the stored runs is staged again, its import a replay.
The failures, the partitions' order and the stored rows are in test_import_lock_scope (the
sweep race, schema v25's test_ip_retention, is not on release/v24).
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from ingest_cases import RELEASE, dump
from test_import_lock_scope import (
    HERE,
    MINE,
    STAGED,
    Paused,
    counts,
    one,
    shared_batch,
    small,
    until,
)
from test_ingest_many import rewrite

from atlas import storage, storage_batch
from atlas.storage import IngestBatchError, connect, ingest, ingest_many

pytest_plugins = ["test_storage"]

CHECKING = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND "
    "wait_event_type='Lock' AND starts_with(query,'CREATE TEMP TABLE incoming_checks')"
)


def test_imports_of_two_networks_sharing_ip_release_pairs_never_wait_on_each_other(
    database, tmp_path, monkeypatch
):
    """net-a's import stops after its writes, its network's lock held and COMMIT not sent; net-b's
    import of 18 of the same 60 IPs, for the same release, commits meanwhile within a 2 s lock
    wait. Before, net-b waited in INSERT INTO ip_enrichment on net-a's uncommitted rows (10 Dec
    08:00Z: 19-23 s, its own network's lock held) and timed out."""
    batch = shared_batch(database)
    ingest(small(tmp_path / "first", 9, "net-c"), database)  # the day's partitions, the release
    paused = Paused(monkeypatch, "net-a")
    a, b = small(tmp_path / "a", 0, "net-a"), small(tmp_path / "b", 1, "net-b")
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(ingest, a, database, batch_id=batch)
        try:
            assert paused.reached.wait(30)
            began = time.monotonic()
            assert ingest(b, database, batch_id=batch, lock_wait="2s")["imported"]
            took = time.monotonic() - began
        finally:
            paused.go.set()
        assert first.result(60)["imported"]
    assert took < 10
    both = "SELECT count(*) FROM (SELECT ip_id FROM product_ips GROUP BY ip_id HAVING count(*)=2) s"
    assert one(database, both) == 18
    assert one(database, "SELECT count(*) FROM ip_enrichment") == 60 + 60 + 42
    assert one(database, "SELECT count(*) FROM run_enrichments") == 3


def test_the_dictionary_rows_are_committed_before_the_checks(database, tmp_path):
    """While the second shared transaction's check waits (here on a lock another session holds on
    ip_enrichment), the batch's new addresses are committed: another session sees them and adds
    the same one without waiting, and the import holds no network lock yet."""
    ingest(small(tmp_path / "first", 0, "net-a"), database)  # IPs 0-59, the release
    newest = "SELECT host(ip) FROM ip_addresses ORDER BY ip_id DESC LIMIT 1"
    before = one(database, newest)
    blocker = connect(database)  # a transaction of its own, open until closed
    blocker.execute("LOCK TABLE ip_enrichment IN ACCESS EXCLUSIVE MODE")
    with ThreadPoolExecutor(1) as pool:
        try:
            imported = pool.submit(ingest, small(tmp_path / "b", 1, "net-b"), database)
            assert until(lambda: one(database, CHECKING) == 1)
            added = one(database, newest)  # IPs 60-101, committed
            assert added != before
            with connect(database, "lock_timeout=1s") as other:
                other.execute(
                    "INSERT INTO ip_addresses(ip) VALUES (%s) ON CONFLICT DO NOTHING", (added,)
                )
            # This database's network locks only: other xdist workers' imports share the cluster.
            held = f"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND {HERE} AND "
            held += "classid=%s"
            assert one(database, held, storage.NETWORK_LOCK) == 0
        finally:
            blocker.close()
        assert imported.result(30)["imported"]
    assert one(database, "SELECT count(*) FROM ip_enrichment") == 102


def disagreeing(directory):
    """Its report gives every IP another city in its second bucket than in its first."""
    seen = {}

    def change(n, row):
        if seen.setdefault(row["ip"], n) != n:
            return row | {"enrichment": row["enrichment"] | {"city": "Elsewhere"}}
        return row

    rewrite(directory / f"enriched-{RELEASE}.jsonl.gz", change)
    return directory


def unlike_stored(directory):
    """Its report gives every IP another city than the one stored for the release."""
    change = lambda n, row: row | {"enrichment": row["enrichment"] | {"city": "Elsewhere"}}  # noqa: E731
    rewrite(directory / f"enriched-{RELEASE}.jsonl.gz", change)
    return directory


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (disagreeing, "Conflicting enrichment for the same IP"),
        (unlike_stored, "Enrichment release conflicts with prior data"),
    ],
)
def test_a_conflicting_batch_commits_no_enrichment_row(change, message, database, tmp_path):
    """A batch whose report disagrees with itself or with the stored rows of its release (IPs
    42-59 stored, 60-101 new) fails as before and adds no ip_enrichment row and no run: only
    the dictionary rows its first shared transaction committed (its new addresses)."""
    ingest(small(tmp_path / "first", 0, "net-a"), database)
    before = counts(database)
    conn = connect(database)
    with pytest.raises(IngestBatchError) as raised:
        ingest_many([change(small(tmp_path / "b", 1, "net-b"))], None, conn=conn)
    assert str(raised.value.__cause__) == message and conn.closed
    after = counts(database)
    assert {t: after[t] - before[t] for t in after if after[t] != before[t]} == {"ip_addresses": 42}


def test_a_run_stored_between_the_two_reads_is_staged_again(
    databases, database_template, tmp_path, monkeypatch
):
    """Another import of the same run commits between the first read of the stored runs and the
    read under the locks (an upload retried while its first try is imported): the import stages
    again and ends as a replay, adding nothing, holding no lock and no staged table; the rows are
    those of the run imported once."""
    directory, found = small(tmp_path / "a", 0, "net-a"), {}
    for order in ("once", "raced"):
        database = databases(template=database_template)
        ingest(small(tmp_path / f"first-{order}", 9, "net-c"), database)  # the day's partitions
        if order == "raced":
            raced(monkeypatch, directory, database)
        conn = connect(database)
        result = ingest_many([directory], None, conn=conn)[0]
        assert result["imported"] is (order == "once")
        assert conn.execute(MINE).fetchone()[0] == 0 and conn.execute(STAGED).fetchone()[0] == 0
        conn.close()
        with connect(database) as reader:
            found[order] = dump(reader)
    assert found["raced"] == found["once"]


def raced(monkeypatch, directory, database):
    """The first import's read under the locks comes after a whole other import of directory."""
    real, ran = storage._locked, []

    def locked(conn, pipeline, runs, marks):
        if not ran:
            ran.append(True)
            storage_batch.sync(conn, pipeline)  # its shared step committed first
            assert ingest(directory, database)["imported"]
        return real(conn, pipeline, runs, marks)

    monkeypatch.setattr(storage, "_locked", locked)
