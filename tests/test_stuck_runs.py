"""DEAD-RUN-SWEEP-4 (#1517): a run stuck active no longer keeps a dead hour's droplet up for
ever. Once its hour ended at least 45 minutes ago (pulse_alive.STUCK_AFTER) and it shows no
progress for 10 minutes (its last progress, else its start; a queued run has neither), it stops
counting: the droplet goes through the same guarded path and the run is reported `stuck`, its
status untouched. A run still reporting progress, or one of an hour not yet that late, keeps it.
Without a database the leftover sweep says why a droplet stays. The 4 Dec 19:00 hour after
reset 17, a node per region; fake DigitalOcean, the test's own database."""

from __future__ import annotations

import logging
from datetime import datetime

from campaign_fakes import running
from orchestrator_cases import query
from pulse_fleet_cases import FakeClock, world
from test_dead_runs import MIN, RESET, RESET_HOUR, deleted, reset_hour, swept

from atlas.campaign import pulse_alive, pulse_removal
from atlas.campaign.pulse_alive import Watch
from atlas.daily import dead_runs
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

END = RESET + 60 * MIN  # the 19:00 hour's end
LON1 = "atlas-pulse-lon1-shifter"
NODE = "(SELECT node_id FROM nodes JOIN runner_regions USING (region_id) WHERE slug=%s)"
RUNS = f"SELECT batch_id,product_id,status FROM batch_runs WHERE node_id={NODE} ORDER BY 1,2"


def runs_are(database, region, status, progress=None, started=None):
    """The region's node's runs of the hour are now `status`, started and last progressed then."""
    with connect(database) as conn:
        conn.execute(
            "UPDATE batch_runs SET status=%s,started_at=%s,last_progress_at=%s "
            f"WHERE node_id={NODE}",
            (status, started, progress, region),
        )


async def test_a_queued_run_never_started_keeps_no_droplet_46_minutes_after_its_hour(
    tmp_path, database, db, caplog
):
    """Queued runs no node picked up: 46 minutes after their hour the droplet goes, each run is
    reported (node, batch, product, status, schedule, last progress) with one warning line for
    the hour, and its status stays queued: failing it is the reaper's job."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake, ("lon1",))
    runs_are(database, "lon1", "queued")
    runs = query(database, RUNS, ("lon1",))
    assert runs and {status for _, _, status in runs} == {"queued"}
    with caplog.at_level(logging.WARNING, logger=pulse_alive.LOG.name):
        (report,) = await swept(tmp_path, fake, END + 46 * MIN, None, db)
    assert deleted(fake) == [ids["lon1"]] and report["removed"] == [LON1]
    assert "alive" not in report
    stuck = report["stuck"]
    found = [(r["node"], r["batch_id"], r["product_id"], r["status"]) for r in stuck]
    assert found == [(LON1, *run) for run in runs]
    assert all(r["last_progress_at"] is None for r in stuck)
    assert all(RESET <= datetime.fromisoformat(r["scheduled_for"]) < END for r in stuck)
    assert query(database, RUNS, ("lon1",)) == runs  # never changed by the sweep
    [line] = [r.getMessage() for r in caplog.records if "stuck runs" in r.getMessage()]
    assert RESET_HOUR in line and LON1 in line and str(runs[0][0]) in line


async def test_a_run_still_progressing_keeps_its_droplet_50_minutes_after_its_hour(
    tmp_path, database, db
):
    """A long run that reported progress 3 minutes ago is no stuck run: it keeps its droplet,
    whatever the hour's age; once it is silent 10 minutes the droplet goes."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake, ("lon1",))
    now = END + 50 * MIN
    runs_are(database, "lon1", "running", now - 3 * MIN, RESET + 2 * MIN)
    (report,) = await swept(tmp_path, fake, now, None, db)
    assert not fake.deleted and report["alive"] == [LON1] and "stuck" not in report
    (report,) = await swept(tmp_path, fake, now + 8 * MIN, None, db)  # silent 11 minutes
    assert deleted(fake) == [ids["lon1"]] and report["stuck"][0]["status"] == "running"


async def test_a_silent_run_keeps_its_droplet_while_its_hour_is_not_45_minutes_over(
    tmp_path, database, db
):
    """Silence alone is not enough: 30 minutes after the hour a run with no progress at all, and
    one silent for an hour, still count as active (not stuck), and the droplet stays."""
    fake = world()
    await reset_hour(tmp_path, database, db, fake, ("lon1",))
    for status, progress in (("queued", None), ("uploading", RESET)):
        runs_are(database, "lon1", status, progress, progress)
        (report,) = await swept(tmp_path, fake, END + 30 * MIN, None, db)
        assert not fake.deleted and report["alive"] == [LON1] and "stuck" not in report


async def test_the_leftover_sweep_retires_a_stuck_runs_droplet_and_lists_the_run(
    tmp_path, database, db
):
    """The next hours' leftover sweep reads the same rule: a droplet kept only by a run stuck
    queued is removed, its entry listing the run; the other, still progressing, stays."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake)
    now = END + 46 * MIN
    runs_are(database, "lon1", "queued")
    runs_are(database, "fra1", "running", now - 1 * MIN, RESET)
    pulse = tmp_path / "pulse"
    async with running(fake, per_minute=10**6) as cloud:
        old = [await cloud.get(rid) for rid in ids.values()]
        watch = Watch(pulse, db, now)
        items = await pulse_removal.remove_leftovers(pulse, old, cloud, FakeClock(), watch)
    assert deleted(fake) == [ids["lon1"]]
    entries = {i["name"]: i for i in items}
    queued = [(r["batch_id"], r["product_id"], r["status"]) for r in entries[LON1]["stuck"]]
    assert entries[LON1]["removed"] and queued == query(database, RUNS, ("lon1",))
    fra1 = entries["atlas-pulse-fra1-shifter"]
    assert (fra1["removed"], fra1["reason"]) == (False, "alive") and "stuck" not in fra1


async def test_without_a_database_a_kept_droplet_says_only_the_hours_end_was_read(
    tmp_path, database, db
):
    """No database (never in production): only the hour's end counts, so before it every
    droplet stays, its reason exactly the Design's label, still counted as alive."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake)
    pulse = tmp_path / "pulse"
    async with running(fake, per_minute=10**6) as cloud:
        old = [await cloud.get(rid) for rid in ids.values()]
        items = await pulse_removal.remove_leftovers(
            pulse, old, cloud, FakeClock(), Watch(pulse, None, RESET + 57 * MIN)
        )
    assert not fake.deleted
    label = "alive: hour-ended rule only, no database"
    assert pulse_removal.NO_DATABASE == label
    assert {(i["removed"], i["reason"]) for i in items} == {(False, label)}
    assert all(pulse_removal.still_alive(item) for item in items)


def test_the_stuck_limit_is_the_hours_end_plus_the_upload_window_and_a_margin():
    assert pulse_alive.STUCK_AFTER == pulse_alive.AFTER_HOUR + 30 * MIN
    assert dead_runs.split is pulse_alive.split  # both sweeps read one rule
