"""A browser host's run limit and stuck runs (orchestrator/browser_hosts.py, BROWSER-HOST-LIMIT-1):
the queue planner never opens past browsers_per_host, last_progress_at moves only with the
counters, and the reaper abandons a browser run without progress or past its deadline; its alert
pages only for an unreachable node and closes once its runs finish (ALERT-ABANDONED-1)."""

from dataclasses import replace
from datetime import timedelta

import pytest
from browser_queue_cases import DAY, networks, queue_document
from orchestrator_cases import prepare, query, set_setting
from test_browser_settings import write

from atlas.browser.settings import load_settings
from atlas.orchestrator import browser, nodework
from atlas.orchestrator.browser import browser_plan
from atlas.orchestrator.browser_hosts import (
    ABANDONED_ALERT,
    OUTDATED_ALERT,
    OVER_ALERT,
    abandoned,
    finished,
)
from atlas.orchestrator.browser_queue import EPOCH, queues
from atlas.orchestrator.db import Database
from atlas.orchestrator.nodes import issue_token

pytest_plugins = ["test_storage"]

PERIOD = timedelta(days=1)
LEAD = timedelta(seconds=60)
D = (DAY - EPOCH) // PERIOD
MINUTE = timedelta(minutes=1)
ALERTS = "SELECT dedupe_key,message,occurrences,acknowledged_at IS NULL FROM alerts WHERE kind=%s"
RUNS = "SELECT data->'runs' FROM alerts WHERE kind=%s"
REOPEN = "UPDATE batch_runs SET status='uploading',error='stale' WHERE batch_id=%s RETURNING 1"
NOTE = "SELECT data->>'note' FROM alerts WHERE kind=%s"


@pytest.fixture
async def db(database):
    pool = Database(database)
    yield pool
    await pool.close()


@pytest.fixture(autouse=True)
def fresh_cache():
    browser._LOADED.clear()
    yield
    browser._LOADED.clear()


def setup(database, tmp_path, **schedule):
    """browser-1's 6 networks with their nodes; its queue entries of day D; the settings file."""
    prepare(database)
    nodes = {}
    for network in networks(1):
        provider, product = network.split("/")
        nodes[network] = issue_token(
            database, provider=provider, product=product, region="browser", host="browser-1"
        )
    doc = queue_document()
    doc["schedule"].update(schedule)
    path = write(tmp_path, doc)
    settings = load_settings(path)
    return settings, queues(settings)[0].entries(D, LEAD), nodes, path


def heartbeat(database, node, at):
    query(
        database,
        "UPDATE nodes SET last_heartbeat=%s WHERE node_id=%s RETURNING 1",
        (at, node["node_id"]),
    )


async def started(db, database, settings, nodes, entry):
    """The entry's batch opened two minutes ahead, then claimed and started by its node."""
    assert (await browser_plan(db, entry.start - 2 * MINUTE, settings))["created"] == 1
    node = nodes[entry.network]
    await nodework.assignments(db, node, entry.start)
    batch = query(
        database, "SELECT batch_id FROM test_batches WHERE scheduled_for=%s", (entry.start,)
    )[0][0]
    assert await nodework.progress(db, node, batch, {"requests": 0}, entry.start) == {"stop": False}
    return node, batch


def run(database, batch):
    return query(
        database,
        "SELECT status,error,last_progress_at FROM batch_runs WHERE batch_id=%s",
        (batch,),
    )[0]


async def test_a_full_host_opens_nothing_until_a_run_ends(database, db, tmp_path):
    settings, entries, nodes, _ = setup(database, tmp_path)
    _, first = await started(db, database, settings, nodes, entries[0])
    await started(db, database, settings, nodes, entries[1])
    # browsers_per_host = 2 runs are open on browser-1: the third entry waits.
    full = await browser_plan(db, entries[2].start - 2 * MINUTE, settings)
    assert (full["created"], full["waiting"]) == (0, 1)
    assert query(database, ALERTS, (OVER_ALERT,)) == []
    # Late and still full: neither caught up nor skipped yet, it keeps waiting.
    late = await browser_plan(db, entries[2].start + 5 * MINUTE, settings)
    assert (late["created"], late["caught_up"], late["missed"], late["waiting"]) == (0, 0, 0, 1)
    query(database, "UPDATE batch_runs SET status='done' WHERE batch_id=%s RETURNING 1", (first,))
    freed = await browser_plan(db, entries[2].start + 6 * MINUTE, settings)
    assert freed["opened"] == [entries[2].target] and freed["caught_up"] == 1
    assert "waiting" not in freed


async def test_a_host_over_its_limit_alerts_until_it_is_back_under(database, db, tmp_path):
    settings, entries, nodes, _ = setup(database, tmp_path)
    _, first = await started(db, database, settings, nodes, entries[0])
    await started(db, database, settings, nodes, entries[1])
    one = replace(settings, browser=replace(settings.browser, browsers_per_host=1))
    for minute in (4, 3):
        result = await browser_plan(db, entries[2].start - minute * MINUTE, one)
        assert result["created"] == 0
    message = "browser-1 has 2 browser runs open, limit 1"
    assert query(database, ALERTS, (OVER_ALERT,)) == [(f"{OVER_ALERT}:browser-1", message, 2, True)]
    query(database, "UPDATE batch_runs SET status='done' WHERE batch_id=%s RETURNING 1", (first,))
    await browser_plan(db, entries[2].start - 2 * MINUTE, one)
    assert query(database, ALERTS, (OVER_ALERT,))[0][2:] == (2, False)


async def test_progress_moves_only_when_the_counters_do(database, db, tmp_path):
    settings, entries, nodes, _ = setup(database, tmp_path)
    node, batch = await started(db, database, settings, nodes, entries[0])
    assert run(database, batch)[2] is None  # started, nothing counted yet
    t = entries[0].start
    counters = {"requests": 5, "bytes_down": 100}
    for minute in (1, 2, 3):
        await nodework.progress(db, node, batch, counters, t + minute * MINUTE)
    assert run(database, batch)[2] == t + MINUTE
    await nodework.progress(db, node, batch, counters | {"bytes_down": 200}, t + 4 * MINUTE)
    assert run(database, batch)[2] == t + 4 * MINUTE


async def test_a_browser_run_without_progress_is_abandoned_after_stall_minutes(
    database, db, tmp_path
):
    settings, entries, nodes, _ = setup(database, tmp_path)
    node, batch = await started(db, database, settings, nodes, entries[0])
    t = entries[0].start
    await nodework.progress(db, node, batch, {"requests": 99}, t + MINUTE)
    # Silent for 20 minutes, past batch.stale_seconds (15): still a browser run's to finish.
    await nodework.progress(db, node, batch, {"requests": 99}, t + 21 * MINUTE)
    assert await nodework.reap(db, t + 21 * MINUTE) == {"failed": {}, "closed": 0}
    assert await nodework.reap(db, t + 32 * MINUTE) == {"failed": {"stale": 1}, "closed": 1}
    assert run(database, batch)[:2] == ("failed", "stale")
    message = (
        f"browser-1: browser run {batch} (ai_chatgpt) made no progress, its node never sent a "
        "heartbeat; abandoned"
    )
    assert query(database, ALERTS, (ABANDONED_ALERT,)) == [
        (f"{ABANDONED_ALERT}:browser-1:2026-11-08", message, 1, True)
    ]
    assert query(database, RUNS, (ABANDONED_ALERT,)) == [([batch],)]
    assert query(database, "SELECT count(*) FROM alerts") == [(1,)]  # no run_stale beside it
    # Its node, silent only to the manager, may still finish it (BROWSER-COVERAGE-1; told to
    # stop past its deadline: test_browser_stale_finish.py); the host's place is free.
    reply = await nodework.progress(db, node, batch, {"requests": 100}, t + 33 * MINUTE)
    assert reply == {"stop": False}
    assert run(database, batch) == ("failed", "stale", t + 33 * MINUTE)
    assert (await browser_plan(db, entries[1].start - 2 * MINUTE, settings))["created"] == 1
    # Its late upload (browser_ingest._reopen) ending failed keeps the alert; done closes it.
    for status in ("failed", "completed"):
        query(database, REOPEN, (batch,))
        summary = {"status": status, "completed": 100, "successes": 12}
        await nodework.finish_run(db, node, batch, summary, None, t + 40 * MINUTE)
        assert query(database, ALERTS, (ABANDONED_ALERT,))[0][3] is (status == "failed")
    assert query(database, NOTE, (ABANDONED_ALERT,)) == [
        (f"run {batch} finished after being reaped",)
    ]


async def test_a_browser_run_past_its_deadline_is_abandoned(database, db, tmp_path):
    settings, entries, nodes, path = setup(database, tmp_path, run_deadline_minutes=120)
    await set_setting(db, "browser.settings_file", str(path))
    node, batch = await started(db, database, settings, nodes, entries[0])
    t = entries[0].start
    for minute in (100, 119):  # progress, yet slow: only the deadline ends it
        await nodework.progress(db, node, batch, {"requests": minute}, t + minute * MINUTE)
    heartbeat(database, node, t + 121 * MINUTE)  # alive: a run past its deadline alerts anyway
    assert await nodework.reap(db, t + 119 * MINUTE) == {"failed": {}, "closed": 0}
    assert await nodework.reap(db, t + 121 * MINUTE) == {"failed": {"deadline": 1}, "closed": 1}
    assert run(database, batch)[:2] == ("failed", "deadline")
    assert query(database, ALERTS, (ABANDONED_ALERT,))[0][1].endswith(
        "(ai_chatgpt) passed its deadline; abandoned"
    )


async def test_slots_mode_has_no_deadline_cutoff_only_the_stall_rule(database, db, tmp_path):
    settings, entries, nodes, _ = setup(database, tmp_path)
    slots = tmp_path / "slots"
    slots.mkdir()
    doc = queue_document()
    doc["schedule"]["plan"] = "slots"  # a run's deadline is its slot's end, not 180 minutes
    await set_setting(db, "browser.settings_file", str(write(slots, doc)))
    node, batch = await started(db, database, settings, nodes, entries[0])
    t = entries[0].start
    await nodework.progress(db, node, batch, {"requests": 50}, t + 199 * MINUTE)
    assert await nodework.reap(db, t + 200 * MINUTE) == {"failed": {}, "closed": 0}
    assert run(database, batch)[0] == "running"


async def test_a_run_refused_for_an_outdated_chrome_alerts_once_a_day_per_host(
    database, db, tmp_path
):
    settings, entries, nodes, _ = setup(database, tmp_path)
    error = "chrome_outdated: Chrome 157, current Stable 158"
    batches = []
    for entry in entries[:2]:
        node, batch = await started(db, database, settings, nodes, entry)
        node = node | {"host": "browser-1"}  # as the API's node row has it
        assert await nodework.fail_run(db, node, batch, error, entry.start) == "failed"
        assert run(database, batch)[:2] == ("failed", error)
        batches.append(batch)
    message = f"browser-1: browser run {batches[1]} not measured ({error}); update its Chrome"
    day = entries[0].start.date().isoformat()
    assert query(database, ALERTS, (OUTDATED_ALERT,)) == [
        (f"{OUTDATED_ALERT}:browser-1:{day}", message, 2, True)
    ]
    # Any other failure a node reports raises no such alert.
    node, batch = await started(db, database, settings, nodes, entries[2])
    await nodework.fail_run(db, node, batch, "node error (OSError)", entries[2].start)
    assert len(query(database, ALERTS, (OUTDATED_ALERT,))) == 1


async def test_a_stale_run_whose_node_still_heartbeats_does_not_page(database, db, tmp_path):
    settings, entries, nodes, _ = setup(database, tmp_path)
    node, batch = await started(db, database, settings, nodes, entries[0])
    t = entries[0].start
    await nodework.progress(db, node, batch, {"requests": 99}, t + MINUTE)
    heartbeat(database, node, t + 31 * MINUTE)  # within node.offline_seconds of the reap
    assert await nodework.reap(db, t + 32 * MINUTE) == {"failed": {"stale": 1}, "closed": 1}
    assert query(database, ALERTS, (ABANDONED_ALERT,)) == []
    # Alive, only no progress: the reaper's minor run_stale, which the router never pages.
    assert query(database, "SELECT kind,severity FROM alerts") == [("run_stale", "minor")]
    # Silent for longer than node.offline_seconds: the next stale run of the host alerts.
    node, batch = await started(db, database, settings, nodes, entries[1])
    t = entries[1].start
    heartbeat(database, node, t + 20 * MINUTE)
    assert await nodework.reap(db, t + 32 * MINUTE) == {"failed": {"stale": 1}, "closed": 1}
    assert query(database, ALERTS, (ABANDONED_ALERT,))[0][1].endswith(
        "made no progress, its node silent 12 min; abandoned"
    )


async def test_an_abandoned_alert_closes_once_its_runs_finish(database, db):
    prepare(database)
    now = DAY.replace(hour=19, minute=36)
    key = f"{ABANDONED_ALERT}:browser-1:{now.date().isoformat()}"
    run = {"host": "browser-1", "node_id": 999999, "target_id": "google_search"}
    async with db.transaction() as conn:
        assert await abandoned(conn, 290591, run | {"error": "deadline"}, now)
        assert await abandoned(conn, 290592, run | {"error": "stale"}, now)
        await finished(conn, 290592)  # 33 s later its late upload arrived
    assert query(database, ALERTS, (ABANDONED_ALERT,))[0][2:] == (2, True)  # 290591 is open
    assert query(database, RUNS, (ABANDONED_ALERT,)) == [([290591],)]
    async with db.transaction() as conn:
        await finished(conn, 290591)
        await finished(conn, 1)  # a run never abandoned: no change
    assert query(
        database, "SELECT data->'runs',data->>'note',acknowledged_at IS NULL FROM alerts"
    ) == [([], "run 290591 finished after being reaped", False)]
    # The next abandoned run of the host and day reopens it with a list of its own.
    async with db.transaction() as conn:
        await abandoned(conn, 290593, run | {"error": "stale"}, now)
    assert query(database, RUNS + " AND acknowledged_at IS NULL", (ABANDONED_ALERT,)) == [
        ([290593],)
    ]
    # An alert raised before ALERT-ABANDONED-1 lists no runs: its batch_id closes it.
    query(
        database,
        "UPDATE alerts SET data=data-'runs' WHERE dedupe_key=%s RETURNING 1",
        (key,),
    )
    async with db.transaction() as conn:
        await finished(conn, 290593)
    assert query(database, ALERTS, (ABANDONED_ALERT,))[0][3] is False
