"""RESET-EVENTS-1: a node silent because of our own server is not its network's incident
(orchestrator/node_hearing.py, node_offline.mark_offline with the job's Hearing).

The offline job ticks every 15 s here as in production; the clock is the test's own."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from orchestrator_cases import prepare, query

from atlas.orchestrator import nodework
from atlas.orchestrator.job_table import _register_planners
from atlas.orchestrator.node_hearing import TICK_GAP, Hearing, our_side
from atlas.orchestrator.nodes import issue_token
from atlas.orchestrator.scheduler import Scheduler
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

T = datetime(2026, 12, 4, 10, 20, tzinfo=UTC)
TICK = timedelta(seconds=15)
LIMIT = timedelta(seconds=60)
EVENTS = "SELECT kind FROM test_events WHERE kind='node_offline'"


def fleet(database, *providers):
    """One node per provider (product res, region fra1); returns provider -> node id."""
    prepare(database)
    return {
        p: issue_token(database, provider=p, product="res", region="fra1")["node_id"]
        for p in providers
    }


def beat(database, at, *providers):
    with connect(database) as conn:
        conn.execute(
            "UPDATE nodes SET status='online',last_heartbeat=%s WHERE provider=ANY(%s)",
            (at, list(providers)),
        )


async def ticks(database, db, hearing, start, end, beating=()):
    """The offline job's ticks from `start` to `end`, 15 s apart, the `beating` providers'
    nodes sending a heartbeat just before each; their results."""
    results, now = [], start
    while now <= end:
        if beating:
            beat(database, now, *beating)
        results.append(await nodework.mark_offline(db, now, hearing))
        now += TICK
    return results


def status(database):
    return dict(query(database, "SELECT provider,status FROM nodes"))


# --- the rule alone -----------------------------------------------------------------------


def test_a_gap_in_the_ticks_moves_the_moment_the_server_heard_again():
    hearing = Hearing(since=T)
    assert hearing.tick(T + TICK) == T
    assert hearing.tick(T + 2 * TICK) == T
    assert hearing.tick(T + 2 * TICK + TICK_GAP) == T  # exactly the gap: still hearing
    late = T + 2 * TICK + 2 * TICK_GAP + timedelta(seconds=1)
    assert hearing.tick(late) == late and hearing.last_tick == late


def test_our_side_needs_a_silence_while_the_server_was_deaf():
    node = {"node_id": 1, "last_heartbeat": T}
    assert our_side(node, [(1, T), (2, T + timedelta(seconds=40))], LIMIT, None) is False
    assert our_side(node, [(1, T), (2, T + timedelta(seconds=9))], LIMIT, None) is True
    assert our_side(node, [(1, T)], LIMIT, None) is False  # alone: judged as before
    # A peer silent long before this node's last heartbeat is no peer.
    assert our_side(node, [(1, T), (2, T - timedelta(minutes=5))], LIMIT, None) is False
    assert our_side(node, [(1, T)], LIMIT, T + timedelta(seconds=1)) is True
    assert our_side({"node_id": 1, "last_heartbeat": None}, [], LIMIT, T + LIMIT) is False


# --- the offline job ----------------------------------------------------------------------


async def test_every_node_silent_through_a_server_restart_writes_no_incident(database, db):
    ids = fleet(database, "cheap", "alpha", "beta")
    hearing = Hearing(since=T - timedelta(hours=1))
    beat(database, T, "cheap", "alpha", "beta")
    assert (await ticks(database, db, hearing, T, T + 2 * TICK))[-1] == {
        "offline": [],
        "retired": [],
    }
    # The server is down from T+40s to T+3m: no tick, no heartbeat received.
    back = T + timedelta(minutes=3)
    first = await nodework.mark_offline(db, back, hearing)
    assert hearing.since == back and first["skipped"].startswith("hearing nodes again since")
    assert status(database) == dict.fromkeys(ids, "online")
    # Two nodes come back; proxy-cheap's node does not.
    results = await ticks(database, db, hearing, back + TICK, back + 5 * TICK, ("alpha", "beta"))
    assert [r.get("skipped") is not None for r in results] == [True] * 3 + [False] * 2
    assert results[3] == {
        "offline": [ids["cheap"]],
        "retired": [],
        "our_side": [ids["cheap"]],
    }
    assert status(database) == {"cheap": "offline", "alpha": "online", "beta": "online"}
    # Offline with its alert for the operator, but no tape event: not the network's incident.
    assert query(database, "SELECT kind FROM alerts") == [("node_offline",)]
    assert query(database, EVENTS) == []


async def test_every_node_silent_at_once_while_the_server_runs_writes_no_incident(database, db):
    """The nodes cannot reach us (a network reset): their silences start a few seconds apart,
    so the job sees them stale in different ticks; none is the network's incident."""
    ids = fleet(database, "cheap", "alpha", "beta")
    hearing = Hearing(since=T - timedelta(hours=1))
    beat(database, T, "cheap")
    beat(database, T + timedelta(seconds=5), "alpha")
    beat(database, T + timedelta(seconds=20), "beta")
    results = await ticks(database, db, hearing, T, T + timedelta(minutes=3))
    gone = sorted(i for r in results for i in r["offline"])
    ours = sorted(i for r in results for i in r.get("our_side", []))
    assert gone == ours == sorted(ids.values())
    assert len(query(database, "SELECT 1 FROM alerts")) == 3
    assert query(database, EVENTS) == []


async def test_one_node_silent_while_the_others_report_still_writes_its_event(database, db):
    ids = fleet(database, "cheap", "alpha", "beta")
    hearing = Hearing(since=T - timedelta(hours=1))
    beat(database, T, "cheap", "alpha", "beta")
    results = await ticks(database, db, hearing, T, T + timedelta(minutes=3), ("alpha", "beta"))
    assert [r for r in results if r["offline"]] == [{"offline": [ids["cheap"]], "retired": []}]
    assert status(database) == {"cheap": "offline", "alpha": "online", "beta": "online"}
    assert query(database, "SELECT kind,signal FROM test_events") == [("node_offline", -1)]
    assert query(database, "SELECT at FROM test_events") == [(T + LIMIT,)]


async def test_the_job_hears_from_the_process_start(database, db):
    """The registered job carries a Hearing from the start: the first minute judges no node."""
    fleet(database, "cheap")
    beat(database, datetime.now(UTC) - timedelta(hours=1), "cheap")
    scheduler = Scheduler(db)
    _register_planners(scheduler, db)
    result = await scheduler.tasks["offline"].job()
    assert result is not None and "skipped" in result
    assert status(database) == {"cheap": "online"}
