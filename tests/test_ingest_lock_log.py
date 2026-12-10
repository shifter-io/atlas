"""INGEST-LOCK-LOG-1: an upload import's lock timeout names its stage and, at most once per 10 s,
who held that stage's advisory lock; an import over 5 s logs where its time went.
INGEST-LOCK-LOG-2: a failure of that logging never changes the upload's answer.

The first tests use fakes; the last ones a throwaway PostgreSQL (test_storage's fixtures): the
pipeline's error handling, the advisory-key encodings, the unchanged round trips and the answers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from ingest_cases import Proxy, daily_test, proxied, pulse, run_id
from psycopg.rows import dict_row
from test_upload_busy import busy, upload

from atlas import storage, storage_locks
from atlas.orchestrator import api, lock_holders
from atlas.providers.credentials import read_credentials
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

T0 = datetime(2026, 12, 9, 19, tzinfo=UTC)
RUNS = [
    SimpleNamespace(provider=p, run_id=run_id("pulse", n), batch_id=n, ips=[1] * n)
    for n, p in ((3, "net-b"), (4, "net-a"))
]


class Mark:
    """A mark's cursor: answered at `at` (seconds after T0), or never (None)."""

    def __init__(self, at=None):
        self.pgresult = None if at is None else object()
        self.at = at

    def fetchone(self):
        return (T0 + timedelta(seconds=self.at),)


def marks(*stages):
    found = storage_locks.Marks()
    found.marks = [(stage, Mark(at)) for stage, at in stages]
    return found


def attached(found):
    error = psycopg.errors.LockNotAvailable("lock timeout")
    storage_locks.attach(error, found, RUNS)
    return error


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(lock_holders, "_last", [-lock_holders.SPACING])
    monkeypatch.setattr(lock_holders, "_tasks", set())


def test_a_timeout_at_the_network_stage_names_the_networks_and_their_two_integer_lock():
    error = attached(marks(("start", 0), ("ingest_shared", 1), ("network", None), ("run", None)))
    assert error.ingest_stage == "network:net-a,net-b"
    assert error.ingest_lock == (storage.NETWORK_LOCK, 2, ["net-a", "net-b"], True)


def test_there_is_no_overlap_stage_a_failure_after_the_writes_names_no_advisory_lock():
    """INGEST-OVERLAP-OFF-1: the import takes no overlap lock, so the commit follows the writes."""
    assert "overlap" not in storage_locks.WAITS
    found = marks(("start", 0), ("ingest_shared", 0), ("network", 0), ("run", 1), ("write", 2))
    found.marks += [("commit", Mark())]
    error = attached(found)
    assert (error.ingest_stage, error.ingest_lock) == ("commit", None)


def test_a_write_or_unmarked_failure_names_no_advisory_lock():
    assert attached(marks(("run", 0), ("write", None))).ingest_lock is None
    error = attached(marks(("run", 0), ("commit", 1)))
    assert (error.ingest_stage, error.ingest_lock) == ("other", None)


def test_a_mark_is_listed_before_its_send_raises_an_earlier_statement_s_error():
    def execute(query):
        raise psycopg.errors.LockNotAvailable("lock timeout")

    cursor = SimpleNamespace(pgresult=None, execute=execute)
    conn = SimpleNamespace(cursor=lambda row_factory: cursor)
    found = storage_locks.Marks()
    with pytest.raises(psycopg.errors.LockNotAvailable):
        found.mark(conn, "network")
    assert found.failed() == "network"


def test_the_timing_line_sums_a_begin_s_retry_and_appears_only_above_five_seconds(caplog):
    caplog.set_level(logging.INFO, "atlas.storage")
    stages = [("start", 0), ("ingest_shared", 1), ("network", 3), ("run", 3.5), ("partition", 5)]
    stages += [("start", 5), ("ingest_shared", 5), ("network", 6), ("run", 6), ("write", 7)]
    found = marks(*stages, ("commit", 9.5))
    found.began -= 4.9
    found.log_slow(RUNS)
    assert not caplog.records
    found.began -= 1
    found.log_slow(RUNS)
    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith("slow import of batch 3,4 (net-a,net-b): 5.9s; waits ")
    assert (
        "waits ingest_shared=1.0s shared=0.0s network=3.0s run=0.5s partition=1.5s write=1.0s;"
        in line
    )
    assert "network lock held 3.5s; commit 2.5s; 7 IP rows; shared step " in line
    assert line.endswith(" other=1.0s; over 2s: none")


class Database:
    """The orchestrator's pool, answering `rows`, raising `error` or never answering."""

    def __init__(self, rows=(), error=None, hang=False):
        self.rows, self.error, self.hang, self.queries = list(rows), error, hang, []

    @contextlib.asynccontextmanager
    async def connection(self):
        if self.hang:
            await asyncio.sleep(60)
        yield self

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, query, params=None):
        self.queries.append((query, params))
        if self.error:
            raise self.error
        return self

    async def fetchall(self):
        return self.rows


HOLDER = {"pid": 7, "mode": "ExclusiveLock", "granted": True, "xact_age": 31, "state": "active"}
HOLDER |= {"application_name": "atlas-ingest", "query": "SELECT pg_advisory_xact_lock(1)"}
HOLDER |= {"wait_event_type": None, "wait_event": None, "blockers": []}  # INGEST-LOCK-LOG-3


async def settled():
    await asyncio.gather(*lock_holders._tasks)


async def test_a_timeout_logs_its_stage_and_one_bounded_snapshot_per_ten_seconds(caplog):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_holders")
    db = Database([HOLDER])
    error = attached(marks(("ingest_shared", 0), ("network", None)))
    lock_holders.timed_out(db, 12, error, "30s")
    lock_holders.timed_out(db, 13, error, "30s")
    await settled()
    lines = [r.getMessage() for r in caplog.records]
    assert lines[0] == "ingest of batch 12 waited 30s for a lock; retry stage=network:net-a,net-b"
    assert lines[2] == "lock holders of batch 13: snapshot skipped (one per 10s)"
    assert "lock holders of batch 12 (network:net-a,net-b): 1 sessions" in lines
    assert lines[-1].startswith("lock holder of batch 12: pid=7 mode=ExclusiveLock granted=True")
    (timeout, _), (holders, params) = db.queries
    assert timeout == "SET LOCAL statement_timeout='2s'" and " LIMIT 10) h " in holders
    assert params == (storage.NETWORK_LOCK, 2, True, ["net-a", "net-b"])


async def test_a_snapshot_fails_quietly_and_never_runs_past_its_bound(caplog, monkeypatch):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_holders")
    monkeypatch.setattr(lock_holders, "SECONDS", 0.05)
    error = attached(marks(("ingest_shared", 0), ("network", None)))
    lock_holders.timed_out(Database(error=psycopg.errors.QueryCanceled("timeout")), 1, error, "30s")
    await settled()
    monkeypatch.setattr(lock_holders, "_last", [-lock_holders.SPACING])
    lock_holders.timed_out(Database(hang=True), 2, error, "30s")
    await settled()
    lines = [r.getMessage() for r in caplog.records]
    stage = "network:net-a,net-b"
    assert f"lock holders of batch 1 ({stage}): snapshot failed: QueryCanceled('timeout')" in lines
    assert f"lock holders of batch 2 ({stage}): snapshot failed: TimeoutError()" in lines


async def test_a_stage_without_an_advisory_lock_or_a_pool_takes_no_snapshot(caplog):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_holders")
    lock_holders.timed_out(Database(), 1, attached(marks(("run", 0), ("write", None))), "30s")
    lock_holders.timed_out(
        None,
        2,
        attached(
            marks(
                ("network", None),
            )
        ),
        "30s",
    )
    assert not lock_holders._tasks and len(caplog.records) == 2
    assert caplog.records[0].getMessage().endswith("retry stage=write")


def held(database, *key):
    """A session holding the advisory lock `key` (one number, or two integers)."""
    blocker = connect(database)
    blocker.autocommit = True
    blocker.execute(f"SELECT pg_advisory_lock({','.join(['%s'] * len(key))})", key)
    return blocker


def holders(database, lock):
    """The snapshot's query over a connection of its own: (pid, mode, granted) of each row."""
    classid, objsubid, keys, hashed = lock
    with connect(database) as conn, conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(lock_holders.HOLDERS, (classid, objsubid, hashed, keys)).fetchall()
    return [(r["pid"], r["mode"], r["granted"]) for r in rows]


def test_an_import_waiting_on_its_network_names_that_stage_and_its_holder(database, tmp_path):
    storage.ingest(pulse(tmp_path / "first", 2), database)  # the day's partitions
    blocker = connect(database)
    blocker.autocommit = True
    blocker.execute("SELECT pg_advisory_lock(%s,hashtext(%s))", (storage.NETWORK_LOCK, "net-a"))
    pid = blocker.info.backend_pid
    try:
        with pytest.raises(psycopg.errors.LockNotAvailable) as raised:
            storage.ingest(pulse(tmp_path / "late", 3, provider="net-a"), database, lock_wait="1s")
        error = raised.value
        assert error.ingest_stage == "network:net-a"
        assert holders(database, error.ingest_lock) == [(pid, "ExclusiveLock", True)]
    finally:
        blocker.close()


def test_an_import_takes_no_overlap_lock(database, tmp_path):
    """INGEST-OVERLAP-OFF-1: with the retired overlap lock held elsewhere, an import of IPs
    shared with another network's (first) still goes through at once."""
    storage.ingest(daily_test(tmp_path / "first", 0, ips=60, repeats=20), database)
    blocker = held(database, storage_locks.OVERLAP_LOCK)
    try:
        other = daily_test(tmp_path / "d1", 1, ips=60, repeats=20, provider="other")
        assert storage.ingest(other, database, lock_wait="1s")["imported"]
    finally:
        blocker.close()


def test_an_import_waiting_on_a_table_lock_names_the_shared_stage_and_no_advisory_lock(
    database, tmp_path
):
    """IMPORT-LOCK-SCOPE-1: the addresses are added in the shared step, before the network's
    lock."""
    storage.ingest(daily_test(tmp_path / "first", 0, ips=60, repeats=20), database)
    blocker = connect(database)  # a transaction of its own, open until closed
    blocker.execute("LOCK TABLE ip_addresses IN EXCLUSIVE MODE")
    try:
        with pytest.raises(psycopg.errors.LockNotAvailable) as raised:
            storage.ingest(
                daily_test(tmp_path / "d1", 1, ips=60, repeats=20), database, lock_wait="1s"
            )
        assert (raised.value.ingest_stage, raised.value.ingest_lock) == ("shared", None)
        assert raised.value.ingest_statement == "ip_addresses"  # INGEST-LOCK-LOG-3
    finally:
        blocker.close()


def test_the_marks_add_no_round_trip(database, tmp_path, monkeypatch):
    """The same imports with and without the marks: the same round trips; the marked one with
    every write statement's mark (INGEST-LOCK-LOG-3)."""
    tests = [daily_test(tmp_path / f"d{n}", n, ips=60, repeats=20) for n in range(3)]
    storage.ingest(tests[0], database)
    values = read_credentials(database, "postgres")
    found, stages, real = [], [], storage_locks.Marks.mark

    def mark(self, conn, stage):
        stages.append(stage)
        real(self, conn, stage)

    monkeypatch.setattr(storage_locks.Marks, "mark", mark)
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        for directory, marked in ((tests[1], True), (tests[2], False)):
            if not marked:
                monkeypatch.setattr(storage_locks.Marks, "mark", lambda self, conn, stage: None)
            proxy.reset()
            storage.ingest(directory, credentials)
            found.append(proxy.round_trips())
    assert found[0] == found[1] <= 5
    assert set(storage_locks.STATEMENTS) <= set(stages)


def failing_logging(monkeypatch, caplog):
    """Every import "slow", its timing line and the API's timeout logging raising: the API's
    timeout handler records the error it caught first."""
    caplog.set_level(logging.DEBUG, "atlas.storage")
    monkeypatch.setattr(storage_locks, "SLOW_SECONDS", 0)
    monkeypatch.setattr(api, "UPLOAD_LOCK_WAIT", "1s")

    def log_slow(self, runs):
        raise RuntimeError("log_slow broke")

    caught = []

    def timed_out(db, batch_id, error, wait):
        caught.append(error)
        raise RuntimeError("timed_out broke")

    monkeypatch.setattr(storage_locks.Marks, "log_slow", log_slow)
    monkeypatch.setattr(lock_holders, "_timed_out", timed_out)
    return caught


def debug_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]


async def test_a_lock_timeout_stays_503_when_its_logging_raises(
    database, db, client, tmp_path, monkeypatch, caplog
):
    caught = failing_logging(monkeypatch, caplog)
    send = await upload(database, db, client, tmp_path)
    with connect(database) as blocker:  # another import of the network, holding its lock
        blocker.autocommit = True
        lock = (storage.NETWORK_LOCK, "fixture")
        blocker.execute("SELECT pg_advisory_lock(%s,hashtext(%s))", lock)
        await busy(await send())
    (error,) = caught
    assert isinstance(error, psycopg.errors.LockNotAvailable)
    assert error.ingest_stage == "network:fixture"
    assert "lock logging log_slow failed: RuntimeError('log_slow broke')" in debug_lines(caplog)
    assert "lock logging timed_out failed: RuntimeError('timed_out broke')" in debug_lines(caplog)


async def test_a_successful_import_stays_200_when_its_timing_line_raises(
    database, db, client, tmp_path, monkeypatch, caplog
):
    caught = failing_logging(monkeypatch, caplog)
    reply = await (await upload(database, db, client, tmp_path))()
    assert reply.status == 200, await reply.text()
    assert (await reply.json())["imported"] and not caught
    assert debug_lines(caplog) == ["lock logging log_slow failed: RuntimeError('log_slow broke')"]
