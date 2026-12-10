"""BATCH-LOCK-1: a run's end locks the shared batch row last (FOR NO KEY UPDATE), for one round
trip. Concurrent finishes of one batch close it exactly once; a finish held between its awaits (a
slow event loop) holds no lock another session waits for, never waits for an upload ingest's FK
share lock on the row, and keeps no heartbeat waiting for a pool connection; the first progress
starts the batch once; an operator stop racing the last finish never closes it twice; a late
upload's reopen and the planner's rerun of one batch never deadlock. Real PostgreSQL."""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from browser_ingest_cases import browser_run
from orchestrator_cases import bearer, prepare, query

from atlas.orchestrator import batches, browser_ingest, browser_rerun, nodework, nodework_finish
from atlas.orchestrator.admin import writers
from atlas.orchestrator.db import Database
from atlas.orchestrator.nodes import issue_token
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

NETWORKS = 12
# Seconds: a step still waiting after this is blocked (as under the old lock order).
WAIT = 10
# Another session's try for the batch row's lock; autocommit, so it is released at once.
LOCK_NOWAIT = "SELECT 1 FROM test_batches WHERE batch_id=%s FOR NO KEY UPDATE NOWAIT"
# The steps a finish awaits between its run's update and its barrier.
STEPS = ("census_recovered", "run_finished", "census_down", "census_retry")


async def shared_batch(database, db, networks):
    """One census batch in DE that `networks` networks (one fra1 node each) all run; returns
    the batch id, the nodes ({node_id, token}) and the planning time."""
    now = datetime.now(UTC)
    prepare(database, ("DE",), DE=now.time())
    nodes = [
        issue_token(database, provider=f"net{index:02}", product="res", region="fra1")
        for index in range(networks)
    ]
    await batches.census_plan(db, now)
    ((batch_id,),) = query(database, "SELECT min(batch_id) FROM test_batches")
    for node in nodes:
        await nodework.assignments(db, node, now)
    return batch_id, nodes, now


def summary(now, successes=100):
    return {
        "status": "completed",
        "started_at": now.isoformat(),
        "finished_at": now.isoformat(),
        "completed": 500,
        "successes": successes,
        "unique_ips": successes,
        "stop_reason": "unique_ratio",
    }


def closes(db):
    """The batch ids the pool's close hook reports, in order."""
    closed = []

    async def hook(batch_ids):
        closed.extend(batch_ids)

    db.on_close["test"] = hook
    return closed


def batch_state(database, batch_id):
    return query(
        database,
        "SELECT status,finished_at IS NOT NULL FROM test_batches WHERE batch_id=%s",
        (batch_id,),
    )


async def end(db, node, batch_id, index, now):
    """The index-th network's end: done, failed by its node, or refused for our account."""
    if index % 3 == 0:
        return await nodework.finish_run(db, node, batch_id, summary(now), None)
    if index % 3 == 1:
        return await nodework.fail_run(db, node, batch_id, "node erred")
    return await nodework.refuse_run(db, node, batch_id, summary(now, 0), "refused")


# --- closed exactly once --------------------------------------------------------------------


async def test_concurrent_ends_of_one_shared_batch_close_it_exactly_once(database):
    db = Database(database, size=NETWORKS + 4)
    try:
        batch_id, nodes, now = await shared_batch(database, db, NETWORKS)
        closed = closes(db)
        ends = [end(db, node, batch_id, index, now) for index, node in enumerate(nodes)]
        *results, reaped = await asyncio.wait_for(asyncio.gather(*ends, nodework.reap(db)), WAIT)
        await db.drain()
    finally:
        await db.close()
    assert results == ["done", "failed", "failed"] * (NETWORKS // 3)
    assert reaped["failed"] == {}
    assert closed == [batch_id]
    assert batch_state(database, batch_id) == [("done", True)]
    assert query(
        database,
        "SELECT status,count(*),sum(requests) FROM batch_runs WHERE batch_id=%s "
        "GROUP BY status ORDER BY status",
        (batch_id,),
    ) == [("done", 4, 2000), ("failed", 8, 2000)]
    assert query(
        database,
        "SELECT count(*) FROM test_events WHERE kind='census_finished' AND batch_id=%s",
        (batch_id,),
    ) == [(NETWORKS,)]
    assert query(database, "SELECT count(*) FROM not_measured_hours") == [(NETWORKS // 3,)]


async def test_two_last_finishers_released_together_close_the_batch_once(database, db, monkeypatch):
    batch_id, nodes, now = await shared_batch(database, db, 2)
    closed = closes(db)
    both = asyncio.Barrier(2)
    retry = nodework_finish.census_retry

    async def together(conn, *args):
        # Both runs are written, neither committed: each barrier's lock waits for the other.
        await asyncio.wait_for(both.wait(), WAIT)
        return await retry(conn, *args)

    monkeypatch.setattr(nodework_finish, "census_retry", together)
    finishes = (nodework.finish_run(db, node, batch_id, summary(now), None) for node in nodes)
    assert await asyncio.gather(*finishes) == ["done", "done"]
    await db.drain()
    assert closed == [batch_id]
    assert batch_state(database, batch_id) == [("done", True)]


# --- the lock is held for server time only ---------------------------------------------------


def slowed(step, probe):
    """`step` on a busy event loop: it returns late, and `probe` tries the batch row meanwhile."""

    async def late(*args):
        await asyncio.sleep(0.2)
        await probe()
        return await step(*args)

    return late


async def test_a_finish_held_between_its_awaits_holds_no_lock_on_the_batch_row(
    database, db, monkeypatch
):
    batch_id, nodes, now = await shared_batch(database, db, 2)
    free = []
    async with db.connection() as other:

        async def probe():
            try:
                await other.execute(LOCK_NOWAIT, (batch_id,))
                free.append(True)
            except psycopg.errors.LockNotAvailable:
                free.append(False)

        for name in STEPS:
            monkeypatch.setattr(
                nodework_finish, name, slowed(getattr(nodework_finish, name), probe)
            )
        finish = nodework.finish_run(db, nodes[0], batch_id, summary(now), None)
        assert await asyncio.wait_for(finish, WAIT) == "done"
    assert free == [True] * len(STEPS)


async def test_a_finish_never_waits_for_an_upload_ingest_holding_the_batch_row_s_key_share(
    database, db
):
    batch_id, nodes, now = await shared_batch(database, db, 1)
    closed = closes(db)
    # Another network's upload ingest inserting test_runs.batch_id: its FK check holds the
    # batch row's KEY SHARE until its commit, up to the ingest lock's wait at an hour start.
    with connect(database) as ingest:
        ingest.execute("SELECT 1 FROM test_batches WHERE batch_id=%s FOR KEY SHARE", (batch_id,))
        finish = nodework.finish_run(db, nodes[0], batch_id, summary(now), None)
        assert await asyncio.wait_for(finish, WAIT) == "done"
    await db.drain()
    assert closed == [batch_id]


async def test_a_held_finish_keeps_no_heartbeat_waiting_for_a_pool_connection(
    database, db, client, monkeypatch
):
    batch_id, nodes, now = await shared_batch(database, db, db.size + 1)
    held, release = asyncio.Event(), asyncio.Event()
    down, calls = nodework_finish.census_down, []

    async def first_held(conn, *args):
        calls.append(args)
        if len(calls) == 1:
            held.set()
            await release.wait()
        return await down(conn, *args)

    monkeypatch.setattr(nodework_finish, "census_down", first_held)
    first = asyncio.create_task(nodework.finish_run(db, nodes[0], batch_id, summary(now), None))
    await asyncio.wait_for(held.wait(), WAIT)
    # As many finishes of the same batch as the pool has connections, beside the held one.
    rest = asyncio.gather(
        *(nodework.finish_run(db, node, batch_id, summary(now), None) for node in nodes[1:])
    )
    beat = client.post("/v1/heartbeat", json={}, headers=bearer(nodes[1]["token"]))
    reply = await asyncio.wait_for(beat, WAIT)
    assert reply.status == 200, await reply.text()
    assert await asyncio.wait_for(rest, WAIT) == ["done"] * db.size
    assert not first.done()
    release.set()
    assert await asyncio.wait_for(first, WAIT) == "done"
    assert batch_state(database, batch_id) == [("done", True)]


# --- the other batch-row writers ------------------------------------------------------------


async def test_concurrent_first_progresses_start_the_batch_once(database, db):
    batch_id, nodes, now = await shared_batch(database, db, 6)
    times = [now + timedelta(seconds=index) for index in range(len(nodes))]
    progresses = (
        nodework.progress(db, node, batch_id, {"requests": 1}, at)
        for node, at in zip(nodes, times, strict=True)
    )
    assert await asyncio.gather(*progresses) == [{"stop": False}] * len(nodes)
    ((status, started),) = query(
        database, "SELECT status,started_at FROM test_batches WHERE batch_id=%s", (batch_id,)
    )
    assert status == "running" and started in times
    await nodework.progress(db, nodes[0], batch_id, {"requests": 2}, now + timedelta(minutes=1))
    assert query(
        database, "SELECT started_at FROM test_batches WHERE batch_id=%s", (batch_id,)
    ) == [(started,)]
    assert query(
        database,
        "SELECT count(*) FROM test_events WHERE kind='census_started' AND batch_id=%s",
        (batch_id,),
    ) == [(len(nodes),)]


async def test_an_operator_stop_racing_the_last_finish_never_closes_the_batch_twice(
    database, db, monkeypatch
):
    batch_id, nodes, now = await shared_batch(database, db, 1)
    closed = closes(db)
    end_runs = writers._end_runs

    async def after_the_finish(conn, *args):
        # The stop read the batch open; the last run finishes and closes it meanwhile.
        finish = nodework.finish_run(db, nodes[0], batch_id, summary(now), None)
        assert await asyncio.wait_for(finish, WAIT) == "done"
        return await end_runs(conn, *args)

    monkeypatch.setattr(writers, "_end_runs", after_the_finish)
    with pytest.raises(writers.Conflict):
        await writers.stop_batch(db, batch_id, "skipped")
    await db.drain()
    assert closed == [batch_id]
    assert batch_state(database, batch_id) == [("done", True)]
    assert query(database, "SELECT count(*) FROM test_events WHERE kind='census_skipped'") == [(0,)]


class Paused:
    """A pool whose transactions pause after their first statement until `release`."""

    def __init__(self, db, held, release):
        self.db, self.held, self.release = db, held, release

    @contextlib.asynccontextmanager
    async def transaction(self):
        async with self.db.transaction() as conn:
            yield PausedConnection(conn, self)


class PausedConnection:
    def __init__(self, conn, pool):
        self.conn, self.pool, self.first = conn, pool, True

    async def execute(self, *args):
        cursor = await self.conn.execute(*args)
        if self.first:
            self.first = False
            self.pool.held.set()
            await self.pool.release.wait()
        return cursor


async def test_a_late_upload_s_reopen_and_the_planner_s_rerun_of_one_batch_never_deadlock(
    database, db
):
    prepare(database, ("DE",))
    issue_token(database, provider="alpha", product="res", region="browser", host="browser-1")
    batch_id = browser_run(database, "alpha", status="failed")
    with connect(database) as conn:
        conn.execute("UPDATE test_batches SET status='failed' WHERE batch_id=%s", (batch_id,))
        conn.execute("UPDATE batch_runs SET error='not_started' WHERE batch_id=%s", (batch_id,))
    ((node_id,),) = query(database, "SELECT node_id FROM nodes")
    held, release = asyncio.Event(), asyncio.Event()
    paused = Paused(db, held, release)
    late = asyncio.create_task(browser_ingest._reopen(paused, batch_id, {"node_id": node_id}))
    await asyncio.wait_for(held.wait(), WAIT)  # the late upload holds its run's row
    async with db.transaction() as conn:
        rerun = asyncio.create_task(browser_rerun.reopen(conn, batch_id, datetime.now(UTC)))
        await asyncio.sleep(0.2)  # the rerun waits for that row
        release.set()
        await asyncio.wait_for(asyncio.gather(late, rerun), WAIT)
    assert query(
        database,
        "SELECT b.status,br.status FROM test_batches b JOIN batch_runs br USING(batch_id) "
        "WHERE batch_id=%s",
        (batch_id,),
    ) == [("running", "uploading")]
