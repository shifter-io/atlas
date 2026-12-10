"""INGEST-LOCK-LOG-3: the write step's statements timed in the slow-import line, the holder
snapshot's waits and blockers, and the hour-start lock sampler.

The first tests use fakes; the last ones a throwaway PostgreSQL (test_storage's fixtures): a
session blocked by another's uncommitted insert. test_ingest_lock_log's round-trip test checks
that the statement marks add no round trip.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from test_ingest_lock_log import RUNS, attached, marks, settled

from atlas import storage
from atlas.orchestrator import lock_holders, lock_sampler
from atlas.orchestrator.db import DEFAULTS
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

IP = "192.0.2.7"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(lock_holders, "_last", [-lock_holders.SPACING])
    monkeypatch.setattr(lock_holders, "_tasks", set())


def test_the_slow_line_lists_each_write_statement_and_names_those_over_two_seconds(caplog):
    """The shared statements marked inside the write step (a run stored meanwhile, the order
    before IMPORT-LOCK-SCOPE-1): their time counts in write."""
    caplog.set_level(logging.INFO, "atlas.storage")
    stages = [("start", 0), ("ingest_shared", 0), ("network", 1), ("run", 1), ("write", 2)]
    stages += [("ip_addresses", 2.5), ("observations", 3), ("write", 3)]
    stages += [("enrichment_check", 6), ("names", 6.2), ("ip_enrichment", 7), ("write", 7.1)]
    stages += [("memberships", 7.5), ("product_ips", 8), ("memberships", 8.2), ("write", 8.5)]
    found = marks(*stages, ("counters", 9), ("commit", 9.5))
    found.began -= 10
    found.log_slow(RUNS)
    (line,) = [r.getMessage() for r in caplog.records]
    assert " shared=0.0s network=1.0s run=0.0s partition=0.0s write=8.0s; " in line
    assert "; network lock held 8.5s; commit 0.5s; 7 IP rows; shared step " in line
    assert line.endswith(
        "shared step ip_addresses=0.5s; write step observations=0.5s enrichment_check=3.0s "
        "names=0.2s ip_enrichment=0.8s memberships=0.6s product_ips=0.5s counters=0.5s "
        "other=1.4s; over 2s: enrichment_check"
    )


def test_a_timeout_in_a_write_statement_keeps_stage_write_and_names_the_statement(caplog):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_holders")
    error = attached(marks(("run", 0), ("write", 1), ("ip_enrichment", None), ("write", None)))
    assert (error.ingest_stage, error.ingest_statement, error.ingest_lock) == (
        "write",
        "ip_enrichment",
        None,
    )
    lock_holders.timed_out(None, 5, error, "30s")
    assert caplog.records[0].getMessage() == (
        "ingest of batch 5 waited 30s for a lock; retry stage=write statement=ip_enrichment"
    )
    assert attached(marks(("run", 0), ("write", None))).ingest_statement is None
    # IMPORT-LOCK-SCOPE-1: the addresses' statement, before the network's lock, names shared.
    shared = marks(("ingest_shared", 0), ("shared", 1), ("ip_addresses", None), ("shared", None))
    lock_holders.timed_out(None, 6, attached(shared), "30s")
    assert caplog.records[1].getMessage() == (
        "ingest of batch 6 waited 30s for a lock; retry stage=shared statement=ip_addresses"
    )


def test_the_shared_step_counts_apart_and_outside_the_network_lock_s_hold(caplog):
    """IMPORT-LOCK-SCOPE-1: the addresses, added before the network's lock, count in shared, not
    in write or the hold; a timeout there names stage shared and the statement."""
    caplog.set_level(logging.INFO, "atlas.storage")
    stages = [("start", 0), ("ingest_shared", 0.5), ("shared", 1), ("ip_addresses", 2)]
    stages += [("shared", 2.5), ("network", 3), ("run", 3), ("write", 3.5)]
    stages += [("observations", 4), ("write", 4), ("enrichment_check", 5), ("names", 5.5)]
    stages += [("ip_enrichment", 6), ("write", 6), ("product_ips", 6.5), ("write", 6.5)]
    found = marks(*stages, ("counters", 7), ("commit", 7.5))
    found.began -= 10
    found.log_slow(RUNS)
    (line,) = [r.getMessage() for r in caplog.records]
    assert "waits ingest_shared=0.5s shared=2.0s network=0.5s run=0.0s partition=0.0s " in line
    assert "write=4.0s; network lock held 4.5s; " in line
    assert "; shared step ip_addresses=1.0s; write step observations=0.5s " in line
    assert line.endswith("product_ips=0.5s counters=0.5s other=0.5s; over 2s: none")
    error = attached(marks(*stages[:3], ("ip_addresses", None), ("shared", None)))
    assert (error.ingest_stage, error.ingest_statement, error.ingest_lock) == (
        "shared",
        "ip_addresses",
        None,
    )


class Activity:
    """The orchestrator's pool over a fake pg_stat_activity: each query's rows by its text
    (HOLDERS, BLOCKERS, SAMPLE, the settings read), or `error` raised, or never answering."""

    def __init__(self, answers=None, error=None, hang=False):
        self.answers, self.error, self.hang, self.queries = answers or {}, error, hang, []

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
        self.rows = self.answers.get(query, [])
        return self

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None


WAITING = {"pid": 7, "mode": "ExclusiveLock", "granted": True, "xact_age": 31, "state": "active"}
WAITING |= {"wait_event_type": "Lock", "wait_event": "transactionid", "blockers": [8]}
WAITING |= {"application_name": "atlas-ingest", "query": "INSERT INTO ip_addresses(ip) ..."}
BLOCKER = {"pid": 8, "application_name": "atlas-ingest", "xact_age": 40}
BLOCKER |= {"state": "idle in transaction", "wait_event_type": "Client"}
BLOCKER |= {"wait_event": "ClientRead", "query": "SELECT clock_timestamp()"}


async def test_the_snapshot_shows_each_holder_s_wait_and_its_blockers(caplog):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_holders")
    db = Activity({lock_holders.HOLDERS: [WAITING], lock_holders.BLOCKERS: [BLOCKER]})
    lock_holders.timed_out(db, 12, attached(marks(("ingest_shared", 0), ("network", None))), "30s")
    await settled()
    lines = [r.getMessage() for r in caplog.records]
    assert "wait=Lock/transactionid blocked_by=[8] app=atlas-ingest" in lines[2]
    assert lines[3] == (
        "lock blocker of batch 12: pid=8 app=atlas-ingest xact_age=40s state=idle in transaction "
        "wait=Client/ClientRead query='SELECT clock_timestamp()'"
    )
    (timeout, _), (holders, _), (blockers, params) = db.queries
    assert timeout == "SET LOCAL statement_timeout='2s'"
    assert "pg_blocking_pids(h.pid)" in holders and " LIMIT 10) h ORDER BY" in holders
    assert blockers.endswith(" LIMIT 10") and params == ([8],)


async def test_a_snapshot_without_blockers_sends_no_blocker_query_and_logs_quietly(caplog):
    caplog.set_level(logging.DEBUG)
    db = Activity({lock_holders.HOLDERS: [WAITING | {"blockers": []}]})
    lock_holders.timed_out(db, 1, attached(marks(("network", None))), "30s")
    await settled()
    assert len(db.queries) == 2
    broken = Activity({lock_holders.HOLDERS: [{"pid": 7, "blockers": []}]})  # no "mode"
    lock_holders._last[0] = -lock_holders.SPACING
    lock_holders.timed_out(broken, 2, attached(marks(("network", None))), "30s")
    await settled()
    assert "lock logging _logged failed: KeyError('mode')" in caplog.messages


class Clock:
    """lock_sampler's clock from `at`, moved on by its sleeps (its own asyncio's only) and by
    `took` per sample."""

    def __init__(self, monkeypatch, at, took=0.0):
        self.at, self.sleeps = at, []
        monkeypatch.setattr(lock_sampler, "now", lambda: self.at)

        async def sleep(seconds):
            self.sleeps.append(round(seconds, 3))
            self.at += timedelta(seconds=seconds)

        async def sample(db, counts):
            await real(db, counts)
            self.at += timedelta(seconds=took)

        real = lock_sampler.sample
        fake = SimpleNamespace(sleep=sleep, wait_for=asyncio.wait_for)
        monkeypatch.setattr(lock_sampler, "asyncio", fake)
        monkeypatch.setattr(lock_sampler, "sample", sample)


SETTING = "SELECT value FROM settings WHERE key=%s"
HOUR = datetime(2026, 12, 10, 1, tzinfo=UTC)
HELD = {"pid": 7, "networks": "net-a", "xact_age": 12, "state": "active"}
HELD |= {"wait_event_type": "Lock", "wait_event": "transactionid", "blockers": [8]}


def sampled(on=True, rows=(), blockers=()):
    answers = {SETTING: [{"value": on}], lock_sampler.SAMPLE: list(rows)}
    return Activity(answers | {lock_holders.BLOCKERS: list(blockers)})


async def test_the_sampler_runs_every_five_seconds_from_hh00_to_hh10(monkeypatch, caplog):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_sampler")
    clock = Clock(monkeypatch, HOUR, took=1.5)
    rows = [HELD, HELD | {"pid": 9, "networks": "net-b", "blockers": [7]}]
    db = sampled(rows=rows, blockers=[BLOCKER])
    assert await lock_sampler.job(db) == {"samples": 120, "lines": 120, "failed": 0}
    assert set(clock.sleeps) == {3.5} and clock.at == HOUR + timedelta(minutes=10)
    line = caplog.messages[0]
    assert line.startswith("lock sampler: 2 sessions held a network lock over 5s: pid=7 ")
    assert "; pid=9 networks=net-b " in line
    assert "networks=net-a xact_age=12s state=active wait=Lock/transactionid" in line
    assert line.endswith(
        "; blocker pid=8 app=atlas-ingest xact_age=40s state=idle in transaction "
        "wait=Client/ClientRead query='SELECT clock_timestamp()'"
    )
    sample = [params for query, params in db.queries if query == lock_sampler.SAMPLE]
    assert sample[0] == (5,) and " LIMIT 10) a ORDER BY" in lock_sampler.SAMPLE
    blockers = [params for query, params in db.queries if query == lock_holders.BLOCKERS]
    assert blockers[0] == ([8],)  # only the blockers not sampled themselves (not pid 7)


async def test_the_sampler_logs_no_line_for_an_empty_sample(monkeypatch, caplog):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_sampler")
    Clock(monkeypatch, HOUR + timedelta(minutes=9, seconds=50))
    assert await lock_sampler.job(sampled()) == {"samples": 2, "lines": 0, "failed": 0}
    assert not caplog.messages


async def test_the_sampler_is_off_by_default_and_never_samples_outside_the_window(monkeypatch):
    assert DEFAULTS[lock_sampler.SETTING] is False
    Clock(monkeypatch, HOUR + timedelta(minutes=10))
    db = sampled()
    assert await lock_sampler.job(db) == {"skipped": "outside HH:00-HH:10"}
    assert not db.queries
    Clock(monkeypatch, HOUR + timedelta(minutes=3))
    db = sampled(on=False)
    assert await lock_sampler.job(db) == {"skipped": "off"}
    assert [query for query, _ in db.queries] == [SETTING]


async def test_the_sampler_is_quiet_on_errors(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(lock_sampler, "now", lambda: HOUR + timedelta(minutes=9))
    failing = Activity(error=psycopg.errors.QueryCanceled("timeout"))
    assert await lock_sampler.job(failing) == {"skipped": "setting unread"}
    monkeypatch.setattr(lock_sampler, "SECONDS", 0.05)
    counts = {"samples": 0, "lines": 0, "failed": 0}
    await lock_sampler.sample(failing, counts)
    await lock_sampler.sample(Activity(hang=True), counts)
    monkeypatch.setattr(lock_holders, "describe", lambda row: row["missing"])
    await lock_sampler.sample(sampled(rows=[HELD], blockers=[BLOCKER]), counts)
    assert counts == {"samples": 3, "lines": 1, "failed": 2}
    failures = [m for m in caplog.messages if "sample failed" in m]
    assert failures == [
        "lock sampler: sample failed (later failures only counted): QueryCanceled('timeout')"
    ]
    assert "lock logging _logged failed: KeyError('missing')" in caplog.messages


def blocked(database, network):
    """A session that took `network`'s lock, then waits on a row another session inserted and has
    not committed; (the blocker's pid, the waiting pid, release())."""
    blocker = connect(database)
    blocker.execute("INSERT INTO ip_addresses(ip) VALUES (%s)", (IP,))
    waiter = connect(database)
    waiter.execute("SELECT pg_advisory_xact_lock(%s,hashtext(%s))", (storage.NETWORK_LOCK, network))
    pid = waiter.info.backend_pid
    thread = threading.Thread(
        target=waiter.execute,
        args=("INSERT INTO ip_addresses(ip) VALUES (%s) ON CONFLICT DO NOTHING", (IP,)),
    )
    thread.start()
    with connect(database) as watch:
        watch.autocommit = True
        for _ in range(100):
            wait = watch.execute("SELECT wait_event FROM pg_stat_activity WHERE pid=%s", (pid,))
            if wait.fetchone()[0] == "transactionid":
                break
            time.sleep(0.05)

    def release():
        blocker.rollback()
        thread.join(10)
        blocker.close()
        waiter.close()

    return blocker.info.backend_pid, pid, release


async def test_a_holder_waiting_on_an_uncommitted_insert_shows_lock_and_its_blocker(
    database, db, caplog, monkeypatch
):
    caplog.set_level(logging.INFO, "atlas.orchestrator.lock_sampler")
    with connect(database) as conn:
        conn.execute("INSERT INTO providers VALUES ('net-a') ON CONFLICT DO NOTHING")
    blocker, waiter, release = blocked(database, "net-a")
    try:
        lock = (storage.NETWORK_LOCK, 2, ["net-a"], True)
        rows, blockers = await lock_holders._holders(db, lock)
        (row,) = rows
        assert (row["pid"], row["wait_event_type"], row["wait_event"]) == (
            waiter,
            "Lock",
            "transactionid",
        )
        assert row["blockers"] == [blocker]
        assert [(b["pid"], b["state"]) for b in blockers] == [(blocker, "idle in transaction")]
        monkeypatch.setattr(lock_sampler, "HELD_S", 0)
        counts = {"samples": 0, "lines": 0, "failed": 0}
        await lock_sampler.sample(db, counts)
        assert counts == {"samples": 1, "lines": 1, "failed": 0}
        line = caplog.messages[-1]
        assert f"pid={waiter} networks=net-a " in line and f"blocked_by=[{blocker}]" in line
        assert f"; blocker pid={blocker} " in line and "state=idle in transaction" in line
    finally:
        release()
