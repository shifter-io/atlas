"""DEAD-RUN-SWEEP-3 (#1516): the next hour's leftover sweep (pulse_ondemand.sweep_leftovers, at
HH:57) removes an earlier hour's recorded droplet only when it is idle by the dead-run sweep's
own rule (pulse_alive): no run of its hour active, and silent 10 minutes (counted from the
manager's boot too) or its hour ended 15 minutes ago. One still alive stays up, reported
`alive`, never alerted. Reset 17 (4 Dec) through this path: the 19:00 hour's process died, its
nodes kept working, and the 20:00 hour's sweep at 19:57 must leave them. Fake DigitalOcean, the
test's own database; nothing leaves the machine."""

from __future__ import annotations

import logging

import psycopg
from campaign_fakes import running
from orchestrator_cases import query
from pulse_fleet_cases import FakeClock, world
from test_dead_runs import MIN, RESET, RESET_HOUR, deleted, node_is, reset_hour

from atlas.campaign import pulse_fleet, pulse_removal
from atlas.campaign.pulse_alive import Watch
from atlas.campaign.pulse_ondemand import Services, sweep_leftovers

pytest_plugins = ["test_storage", "orchestrator_cases"]

SWEEP = RESET + 57 * MIN  # the 20:00 hour's sweep, before it creates any droplet
NEXT = RESET + 60 * MIN
LON1, FRA1 = "atlas-pulse-lon1-shifter", "atlas-pulse-fra1-shifter"
LEFTOVER = "SELECT message, data FROM alerts WHERE kind='pulse_leftover'"


async def swept(tmp_path, fake, db, booted=None):
    """The 20:00 hour's leftover sweep at 19:57: (droplets counted, leftovers still up)."""
    async with running(fake, per_minute=10**6) as cloud:
        s = Services(cloud, None, None, FakeClock(), db, booted)
        return await sweep_leftovers(tmp_path / "pulse", NEXT, s, SWEEP)


async def test_the_next_hours_sweep_leaves_a_dead_hours_nodes_still_working(tmp_path, database, db):
    """At 19:57 the 19:00 hour's process is dead: lon1 heartbeated 2 minutes ago (its runs
    done), fra1 is silent but still running a run of its hour. Neither is removed, and nothing
    is alerted; both still count toward the account's room as leftovers."""
    fake = world()
    await reset_hour(tmp_path, database, db, fake)
    node_is(database, "lon1", SWEEP - 2 * MIN, "done")
    node_is(database, "fra1", RESET - 5 * MIN, "running")
    assert await swept(tmp_path, fake, db) == (0, 2)
    assert not fake.deleted and query(database, LEFTOVER) == []


async def test_a_node_silent_since_the_boot_goes_one_heartbeating_stays(tmp_path, database, db):
    """lon1's last heartbeat is from before the reset; the silence counts from the manager's
    boot too, so it stays while the boot is under 10 minutes old and goes at 11. fra1, which
    heartbeated 2 minutes ago, stays: the alert counts only the other, `alive` in its data."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake)
    node_is(database, "lon1", RESET - 5 * MIN, "done")
    node_is(database, "fra1", SWEEP - 2 * MIN, "done")
    assert await swept(tmp_path, fake, db, SWEEP - 9 * MIN) == (0, 2)
    assert not fake.deleted and query(database, LEFTOVER) == []
    assert await swept(tmp_path, fake, db, SWEEP - 11 * MIN) == (0, 1)
    assert deleted(fake) == [ids["lon1"]]
    [(message, data)] = query(database, LEFTOVER)
    counted = "1 pulse droplets older than 30 minutes or left by an earlier hour were still up"
    assert message.endswith(f"{counted}; 1 removed")
    reasons = {n["name"]: (n["removed"], n["reason"]) for n in data["nodes"]}
    assert reasons == {LON1: (True, None), FRA1: (False, "alive")}


async def test_a_cleanly_torn_down_hour_leaves_the_sweep_as_before(tmp_path, database, db):
    """The normal case: the 19:00 hour removed every node; nothing is up, nothing is read,
    removed or alerted."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake)
    hour_root = tmp_path / "pulse" / "hours" / RESET_HOUR
    records = pulse_fleet.load_nodes(hour_root)
    for record in records.values():
        record.status = "destroyed"
        fake.droplets.pop(record.droplet_id)
    pulse_fleet.save_nodes(hour_root, records)
    assert sorted(ids.values()) == sorted(r.droplet_id for r in records.values())
    assert await swept(tmp_path, fake, None) == (0, 0)
    assert not fake.deleted and query(database, LEFTOVER) == []


class Unreachable:
    """An orchestrator database that cannot be reached."""

    def connection(self):
        raise psycopg.OperationalError("connection refused")


async def test_a_ledger_whose_liveness_cannot_be_read_is_kept_up_whole(
    tmp_path, database, db, caplog
):
    """No proof of idleness, no removal: after the reconnect retries the whole ledger stays,
    `alive: <error>`, logged once as a warning; the next sweep reads it again."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake)
    pulse = tmp_path / "pulse"
    watch = Watch(pulse, Unreachable(), SWEEP)
    async with running(fake, per_minute=10**6) as cloud:
        old = [await cloud.get(rid) for rid in ids.values()]
        with caplog.at_level(logging.WARNING, logger=pulse_removal.LOG.name):
            items = await pulse_removal.remove_leftovers(pulse, old, cloud, FakeClock(), watch)
    assert not fake.deleted
    assert {(i["removed"], i["reason"]) for i in items} == {(False, "alive: OperationalError")}
    assert all(pulse_removal.still_alive(item) for item in items)
    kept = [r for r in caplog.records if "liveness not read" in r.getMessage()]
    assert len(kept) == 1 and RESET_HOUR in kept[0].getMessage()
