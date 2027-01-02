"""DEAD-RUN-SWEEP-1 (#1429): after a reset of the manager the droplets of a run whose process
died are removed through the runs' own guarded paths, at once and for every network alike; a
live run (its lock held), a run whose hour has not passed and anything the guard refuses stay.
DEAD-RUN-SWEEP-2 (#1514): a dead run's droplet still heartbeating, or with a run of its hour
active, stays up as `alive` (the 4 Dec 19:00 hour after reset 17). Fake DigitalOcean and fake
ledgers, the test's own database; nothing leaves the machine."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

from campaign_fakes import CAMPAIGN_PROJECT, CID, running
from campaign_hour_cases import PRE_CREATE, SCHEDULED, FakeClock, make_spec
from daily_cases import Borrowed
from orchestrator_cases import prepare, query, set_setting
from pulse_fleet_cases import DEV, make_root, world

from atlas.campaign import launch, pulse_alive, pulse_fleet
from atlas.campaign.contracts import (
    PULSE_TAG,
    WORKER_TAG,
    DropletRecord,
    HourRecord,
    campaign_tag,
    droplet_name,
    hour_tag,
    spec_path,
)
from atlas.campaign.tick import load_hour, save_hour
from atlas.daily import dead_runs
from atlas.daily.dead_runs import Sweep, booted_at, dead_sids, sweep
from atlas.daily.runner import RUN_LOCK
from atlas.onboarding.files import lock, read_json
from atlas.orchestrator.nodes import issue_token
from atlas.orchestrator.pulse_hour import Armed, open_hour
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

LIVE = "20270101t220000z-fedcba987654"  # a run of the same hour whose runner is alive
AFTER = datetime(2027, 1, 1, 23, 30, tzinfo=UTC)  # the 22:00 runs' hour has passed
BOOT = datetime(2027, 1, 1, 23, 0, tzinfo=UTC)  # a reset after the runs began
PULSE_NODES = ("atlas-pulse-lon1-shifter", "atlas-pulse-fra1-shifter")
ALERTS = "SELECT dedupe_key, severity, message FROM alerts WHERE kind=%s"


def take_lock(root):
    """The run's lock file, last touched when its run began (not at the real time)."""
    (root / RUN_LOCK).touch()
    os.utime(root / RUN_LOCK, (PRE_CREATE, PRE_CREATE))


def daily_run(daily, fake, cid=CID, count=2, *, lock_file=True, requested=None):
    """A daily run's root as a reset leaves it: `count` recorded workers up (created at
    `requested`, a datetime, if given), no daily.json."""
    spec = make_spec(campaign_id=cid, networks=("net00",), regions=("lon1",))
    root = daily / cid
    spec_path(root).parent.mkdir(parents=True)
    spec_path(root).write_text(spec.to_json())
    record = HourRecord(cid, 0, SCHEDULED, state="running")
    for index in range(count):
        add_worker(fake, record, cid, f"net{index:03d}")
    for worker in record.droplets:
        worker.requested_at = requested.isoformat() if requested else None
    save_hour(root, record)
    if lock_file:
        take_lock(root)
    return root, [d.droplet_id for d in record.droplets]


def add_worker(fake, record, cid, network, tags=None):
    name = droplet_name(cid, 0, "lon1", network)
    marks = tags or [WORKER_TAG, campaign_tag(cid), hour_tag(cid, 0)]
    rid = fake.add(name, marks, project=CAMPAIGN_PROJECT)
    record.droplets.append(DropletRecord(network, "lon1", 0, name, rid, status="running"))
    record.traffic[network] = dict.fromkeys(launch.TRAFFIC_KEYS, 0)
    return name, rid


def pulse_hour(pulse, fake, hour="20270101T22", names=PULSE_NODES, extra_tags=(), requested=None):
    """A pulse hour's ledger with its nodes armed (created at `requested`, if given), as a reset
    leaves it; a node's region and network are those its name ends with."""
    hour_root = pulse / "hours" / hour
    records = {}
    stamp = requested.isoformat() if requested else None
    for name in names:
        rid = fake.add(name, [PULSE_TAG, *extra_tags], project=DEV)
        _, _, region, network = name.split("-")
        record = DropletRecord(network, region, 22, name, rid, status="armed", requested_at=stamp)
        records[name] = record
    pulse_fleet.save_nodes(hour_root, records)
    take_lock(hour_root)
    return hour_root, [r.droplet_id for r in records.values()]


def deleted(fake):
    return sorted(rid for kind, rid in fake.deleted if kind == "droplet")


async def swept(tmp_path, fake, now=AFTER, booted=None, db=None, started=None):
    async with running(fake, per_minute=10**6) as cloud:
        clock = FakeClock(PRE_CREATE)
        s = Sweep(tmp_path / "daily", tmp_path / "pulse", cloud, clock, now, booted, db, started)
        return await sweep(s)


async def test_a_reset_leaves_one_runs_workers_and_one_pulse_hour_and_exactly_those_go(tmp_path):
    fake = world(production=20)
    root, dead = daily_run(tmp_path / "daily", fake)
    live_root, live = daily_run(tmp_path / "daily", fake, LIVE)
    hour_root, pulses = pulse_hour(tmp_path / "pulse", fake)
    next_root, running_pulse = pulse_hour(tmp_path / "pulse", fake, "20270101T23", PULSE_NODES[:1])
    with lock(live_root / RUN_LOCK), lock(next_root / RUN_LOCK):  # both still running
        reports = await swept(tmp_path, fake)
        again = await swept(tmp_path, fake)
    assert deleted(fake) == sorted(dead + pulses)
    assert all(rid in fake.droplets for rid in live + running_pulse)
    assert len(fake.droplets) == 20 + len(live) + len(running_pulse)  # production untouched
    daily, pulse = reports
    assert daily["run"] == f"daily run {CID}" and len(daily["removed"]) == 2 and not daily["left"]
    expected = {"run": "pulse hour 20270101T22", "removed": sorted(PULSE_NODES), "refused": []}
    assert pulse == expected | {"left": []}
    assert all(r.status == "destroyed" for r in pulse_fleet.load_nodes(hour_root).values())
    assert read_json(root / dead_runs.REPORT)["left"] == []
    assert all(d.status == "destroyed" for d in load_hour(root, make_spec(), 0).droplets)
    assert again == []  # known clean: nothing removed again


async def test_an_older_runners_root_counts_as_dead_only_after_a_boot_since_it_began(tmp_path):
    fake = world()
    _, workers = daily_run(tmp_path / "daily", fake, lock_file=False)
    assert await swept(tmp_path, fake) == [] and not fake.deleted  # no boot known
    assert await swept(tmp_path, fake, booted=datetime(2027, 1, 1, 20, tzinfo=UTC)) == []
    assert not fake.deleted  # booted before the run began: it may still be running
    young = datetime(2027, 1, 1, 22, 40, tzinfo=UTC)
    assert await swept(tmp_path, fake, now=young, booted=BOOT) == []
    assert not fake.deleted  # its hour has not passed
    (report,) = await swept(tmp_path, fake, booted=BOOT)
    assert deleted(fake) == sorted(workers) and len(report["removed"]) == 2


async def test_a_run_killed_mid_hour_goes_at_once_but_never_while_its_lock_is_young(tmp_path):
    """A free lock file proves the process dead whatever the hour (a reset at 02:01 is swept at
    the boot); one younger than LOCK_SETTLE may be a run about to take it and is left alone. Its
    idle droplets go at once; a pulse node not known (no database) waits for its hour's end."""
    fake = world()
    created = datetime(2027, 1, 1, 21, 59, tzinfo=UTC)
    root, workers = daily_run(tmp_path / "daily", fake, requested=created)
    hour_root, pulses = pulse_hour(tmp_path / "pulse", fake, requested=created)
    mid = datetime(2027, 1, 1, 22, 20, tzinfo=UTC)
    for path in (root / RUN_LOCK, hour_root / RUN_LOCK):
        os.utime(path, (mid.timestamp() - 10, mid.timestamp() - 10))
    assert await swept(tmp_path, fake, now=mid) == [] and not fake.deleted
    later = mid + timedelta(minutes=2)
    daily, pulse = await swept(tmp_path, fake, now=later)
    assert deleted(fake) == sorted(workers) and len(daily["removed"]) == 2
    assert pulse["alive"] == sorted(PULSE_NODES) and pulse["removed"] == []
    ended = datetime(2027, 1, 1, 23, 15, tzinfo=UTC)  # its hour ended AFTER_HOUR ago
    (pulse,) = await swept(tmp_path, fake, now=ended)
    assert deleted(fake) == sorted(workers + pulses) and "alive" not in pulse


def test_the_droplet_check_learns_the_dead_runs_after_their_hour(tmp_path):
    fake = world()
    daily_run(tmp_path / "daily", fake)
    live_root, _ = daily_run(tmp_path / "daily", fake, LIVE)
    old, _ = daily_run(tmp_path / "daily", fake, "20270101t220000z-aaaaaaaaaaaa", lock_file=False)
    after = timedelta(minutes=15)
    early = datetime(2027, 1, 1, 23, 10, tzinfo=UTC)  # 10 minutes after the hour's end
    assert dead_sids(tmp_path / "daily", early, BOOT, after) == set()
    with lock(live_root / RUN_LOCK):
        assert dead_sids(tmp_path / "daily", AFTER, None, after) == {"01234567"}
        assert dead_sids(tmp_path / "daily", AFTER, BOOT, after) == {"01234567", "aaaaaaaa"}
    assert not (old / RUN_LOCK).exists()  # an older runner's root is never given a lock file
    assert dead_sids(tmp_path / "daily", AFTER, None, after) == {"01234567", "fedcba98"}


async def test_a_dead_hours_unsure_create_never_takes_the_live_hours_same_name_droplet(tmp_path):
    """Pulse names carry no hour: a dead hour's create left `requested` (no droplet) would prove
    the live hour's droplet of the same name its own. The sweep never adopts; it retires only
    recorded ids, and the next hour's leftover sweep adopts with every ledger's ids excluded."""
    fake = world()
    old = tmp_path / "pulse" / "hours" / "20270101T22"
    pending = DropletRecord(
        "shifter", "lon1", 22, PULSE_NODES[0], status="requested", requested_at=SCHEDULED
    )
    pulse_fleet.save_nodes(old, {PULSE_NODES[0]: pending})
    take_lock(old)
    live_root, live = pulse_hour(tmp_path / "pulse", fake, "20270101T23", PULSE_NODES[:1])
    with lock(live_root / RUN_LOCK):
        assert await swept(tmp_path, fake) == []
    assert not fake.deleted and live[0] in fake.droplets
    assert pulse_fleet.load_nodes(old)[PULSE_NODES[0]].droplet_id is None


async def test_what_the_guard_refuses_stays_up_and_is_reported(tmp_path):
    fake = world()
    root, ours = daily_run(tmp_path / "daily", fake, count=1)
    record = load_hour(root, make_spec(), 0)
    # Recorded, but its droplet lacks the campaign's tag: never ours to delete.
    name, foreign = add_worker(fake, record, CID, "net999", [WORKER_TAG, hour_tag(CID, 0)])
    save_hour(root, record)
    _, pulses = pulse_hour(tmp_path / "pulse", fake, extra_tags=("prod",))  # not only pulse tags
    daily, pulse = await swept(tmp_path, fake)
    assert deleted(fake) == ours and foreign in fake.droplets
    assert all(rid in fake.droplets for rid in pulses)
    assert daily["refused"] == [name] and daily["left"] == [foreign]
    assert pulse["refused"] == sorted(PULSE_NODES) and pulse["removed"] == []
    assert load_hour(root, make_spec(), 0).droplets[1].status == "destroy_refused"
    lines = (root / "ledger" / "delete-audit.jsonl").read_text().splitlines()
    results = {(entry["id"], entry["result"]) for entry in map(json.loads, lines)}
    assert {(foreign, "refused"), (ours[0], "deleted")} <= results


async def test_a_large_reset_is_removed_per_run_in_batches(tmp_path):
    fake = world()
    _, workers = daily_run(tmp_path / "daily", fake, count=150)
    nodes = [f"atlas-pulse-r{i:03d}-shifter" for i in range(120)]
    _, pulses = pulse_hour(tmp_path / "pulse", fake, names=nodes)
    daily, pulse = await swept(tmp_path, fake)
    assert deleted(fake) == sorted(workers + pulses)
    assert (len(daily["removed"]), len(pulse["removed"])) == (150, 120)
    assert not daily["left"] and not pulse["left"]


async def test_a_run_over_the_cap_is_refused_whole_and_the_others_still_go(tmp_path, monkeypatch):
    monkeypatch.setattr(dead_runs, "RUN_CAP", 3)
    fake = world()
    daily_run(tmp_path / "daily", fake, count=4)
    _, small = daily_run(tmp_path / "daily", fake, LIVE, count=2)
    pulse_hour(tmp_path / "pulse", fake, names=[f"atlas-pulse-r{i}-shifter" for i in range(4)])
    broken = tmp_path / "daily" / "20270101t220000z-aaaaaaaaaaaa"
    broken.mkdir()
    spec_path(broken).write_text("{not json")
    reports = {r["run"]: r for r in await swept(tmp_path, fake)}
    assert deleted(fake) == sorted(small)
    assert "over the cap of 3" in reports[f"daily run {CID}"]["skipped"]
    assert len(reports[f"daily run {CID}"]["left"]) == 4
    assert "over the cap of 3" in reports["pulse hour 20270101T22"]["skipped"]
    assert reports[f"daily run {broken.name}"]["error"] == "JSONDecodeError"


async def test_a_run_that_ended_clean_or_left_nothing_is_not_read(tmp_path):
    fake = world()
    root, _ = daily_run(tmp_path / "daily", fake)
    (root / "daily.json").write_text(json.dumps({"leftover": []}))
    gone = tmp_path / "pulse" / "hours" / "20270101T21"
    pulse_fleet.save_nodes(gone, {})
    take_lock(gone)
    pulse_fleet.save_nodes(tmp_path / "pulse" / "hours" / "20270101T20", {})  # no lock file
    assert await swept(tmp_path, fake) == [] and not fake.deleted and not fake.requests


def test_the_boot_time_is_read_from_the_kernel(tmp_path):
    stat = tmp_path / "stat"
    stat.write_text("cpu  1 2 3\nbtime 1798783200\nprocesses 9\n")
    assert booted_at(stat) == datetime(2027, 1, 1, 6, tzinfo=UTC)
    stat.write_text("cpu  1 2 3\n")
    assert booted_at(stat) is None and booted_at(tmp_path / "missing") is None


async def test_the_job_skips_a_server_without_a_token(tmp_path):
    skipped = {"skipped": "no DigitalOcean token on this server"}
    assert await dead_runs.job(None, tmp_path) == skipped


async def test_the_job_alerts_once_per_run_left_up(tmp_path, monkeypatch, db):
    fake = world()
    root = tmp_path / "manager"
    _, ours = daily_run(root / "daily", fake, count=1)
    pulse_hour(root / "pulse", fake, extra_tags=("prod",))
    monkeypatch.setattr(dead_runs, "booted_at", lambda: None)
    async with running(fake, per_minute=10**6) as cloud:
        monkeypatch.setattr(dead_runs, "_client", lambda _: Borrowed(cloud))
        result = await dead_runs.job(db, root, AFTER)
    assert result["removed"] == 1 and deleted(fake) == ours
    async with db.connection() as conn:
        rows = await (await conn.execute(ALERTS, (dead_runs.KIND,))).fetchall()
    keys = [(row["dedupe_key"], row["severity"]) for row in rows]
    assert keys == [("dead_run_leftover:pulse hour 20270101T22", "major")]
    assert "2 refused by the ownership guard" in rows[0]["message"]


RESET = datetime(2026, 12, 4, 19, tzinfo=UTC)  # the pulse hour reset 17 killed (4 Dec)
RESET_HOUR = "20261204T19"
MIN = timedelta(minutes=1)


async def reset_hour(tmp_path, database, db, fake, regions=("lon1", "fra1")):
    """The 4 Dec 19:00 pulse hour as reset 17 left it: its process dead (lock free), a node per
    region (shifter/residential, the fleet's key) created at 18:57 and registered, the hour's
    runs opened on them (queued): a country each, as a product has one run per batch."""
    countries = dict(zip(regions, ("GB", "DE"), strict=False))
    make_root(tmp_path, regions=regions).rename(tmp_path / "pulse")
    prepare(database, tuple(countries.values()))
    with connect(database) as conn:
        conn.execute("UPDATE targets SET pulse_interval_minutes=60 WHERE engine='http'")
    for region in regions:
        issue_token(database, provider="shifter", product="residential", region=region)
    await set_setting(db, "pulse.on_demand", True)
    cells = [Armed("shifter", "residential", r, (c,)) for r, c in countries.items()]
    await open_hour(db, RESET, cells, RESET + MIN)
    per_node = "SELECT count(DISTINCT node_id) FROM batch_runs"
    assert query(database, per_node) == [(len(regions),)]
    names = [f"atlas-pulse-{region}-shifter" for region in regions]
    created = RESET - 3 * MIN
    hour_root, rids = pulse_hour(tmp_path / "pulse", fake, RESET_HOUR, names, requested=created)
    os.utime(hour_root / RUN_LOCK, (created.timestamp(), created.timestamp()))  # taken at 18:57
    return dict(zip(regions, rids, strict=True))


def node_is(database, region, beat=None, runs=None):
    """The region's node last heartbeated at `beat`, and its runs are now `runs` (if given)."""
    with connect(database) as conn:
        node = "(SELECT node_id FROM nodes JOIN runner_regions USING (region_id) WHERE slug=%s)"
        if beat is not None:
            conn.execute(f"UPDATE nodes SET last_heartbeat=%s WHERE node_id={node}", (beat, region))
        if runs is not None:
            conn.execute(f"UPDATE batch_runs SET status=%s WHERE node_id={node}", (runs, region))


async def test_the_4_dec_reset_leaves_every_node_still_heartbeating_or_running_up(
    tmp_path, database, db, monkeypatch
):
    """Reset 17: the 19:00 hour's process died, its nodes kept heartbeating to the restarted
    orchestrator (started 19:09) and running its runs. The sweep at the start removes none and
    alerts nothing; each goes only once it has no run active and is silent, or its hour is over."""
    fake = world()
    (tmp_path / "manager").mkdir()
    ids = await reset_hour(tmp_path / "manager", database, db, fake)
    node_is(database, "lon1", RESET + 8 * MIN, "done")  # heartbeated 2 minutes before the sweep
    node_is(database, "fra1", RESET - 5 * MIN, "running")  # silent (we were down), runs running
    monkeypatch.setattr(dead_runs, "booted_at", lambda: None)  # the server itself never rebooted

    async def job(now):
        async with running(fake, per_minute=10**6) as cloud:
            monkeypatch.setattr(dead_runs, "_client", lambda _: Borrowed(cloud))
            return await dead_runs.job(db, tmp_path / "manager", now, RESET + 9 * MIN)

    result = await job(RESET + 10 * MIN)  # at_start
    assert not fake.deleted and result["removed"] == 0 and result["alive"] == 2
    (report,) = result["runs"]
    assert report["alive"] == ["atlas-pulse-fra1-shifter", "atlas-pulse-lon1-shifter"]
    node_is(database, "lon1", RESET + 11 * MIN)  # then silent for 11 minutes
    node_is(database, "fra1", RESET - 60 * MIN)  # a running run keeps it, whatever its heartbeat
    result = await job(RESET + 22 * MIN)
    assert deleted(fake) == [ids["lon1"]] and result["runs"][0]["alive"] == [
        "atlas-pulse-fra1-shifter"
    ]
    assert (await job(RESET + 76 * MIN))["alive"] == 1  # its hour is over, its run still active
    node_is(database, "fra1", RESET + 75 * MIN, "done")  # heartbeated a minute ago, runs done
    result = await job(RESET + 76 * MIN)  # its hour ended 16 minutes ago
    assert deleted(fake) == sorted(ids.values()) and result["alive"] == 0
    async with db.connection() as conn:
        assert await (await conn.execute(ALERTS, (dead_runs.KIND,))).fetchall() == []


async def test_a_reset_longer_than_the_silence_never_reads_our_downtime_as_death(
    tmp_path, database, db
):
    """Every heartbeat is old after a reset because our side was down: the silence counts from
    the boot (or, the boot unknown, the orchestrator's start) too."""
    fake = world()
    ids = await reset_hour(tmp_path, database, db, fake, ("lon1",))
    node_is(database, "lon1", RESET, "done")
    boot = RESET + 12 * MIN
    for booted, started in ((boot, None), (None, boot)):
        (report,) = await swept(tmp_path, fake, boot, booted, db, started)
        assert report["alive"] == ["atlas-pulse-lon1-shifter"] and not fake.deleted
    (report,) = await swept(tmp_path, fake, boot + 11 * MIN, None, db, boot)
    assert deleted(fake) == [ids["lon1"]] and report["removed"] == ["atlas-pulse-lon1-shifter"]


async def test_a_node_never_registered_goes_when_created_long_ago_one_not_known_at_hours_end(
    tmp_path, database, db
):
    """A droplet with its key but no node row never registered: idle SILENT after its creation.
    One whose network fleet.json lacks has no node known: only its hour's end counts."""
    fake = world()
    await reset_hour(tmp_path, database, db, fake, ("lon1",))
    hour = tmp_path / "pulse" / "hours" / RESET_HOUR
    nodes = pulse_fleet.load_nodes(hour)
    _, unregistered = pulse_hour(tmp_path, fake, "x", ["atlas-pulse-ams3-shifter"])
    _, unknown = pulse_hour(tmp_path, fake, "y", ["atlas-pulse-nyc3-other"])  # not in fleet.json
    for path in ("x", "y"):
        nodes |= pulse_fleet.load_nodes(tmp_path / "hours" / path)
    for record in nodes.values():
        record.requested_at = (RESET - 20 * MIN).isoformat()
    pulse_fleet.save_nodes(hour, nodes)
    node_is(database, "lon1", RESET - 1 * MIN, "queued")
    (report,) = await swept(tmp_path, fake, RESET, None, db)
    assert deleted(fake) == unregistered and report["removed"] == ["atlas-pulse-ams3-shifter"]
    assert report["alive"] == ["atlas-pulse-lon1-shifter", "atlas-pulse-nyc3-other"]
    node_is(database, "lon1", runs="done")
    (report,) = await swept(tmp_path, fake, RESET + 75 * MIN, None, db)
    assert len(deleted(fake)) == 3 and unknown[0] in deleted(fake) and "alive" not in report
    assert pulse_alive.keys(tmp_path / "nowhere", nodes, list(nodes)) == {}  # no fleet: none known
    stray = tmp_path / "pulse" / "hours" / "notTanhour"
    pulse_fleet.save_nodes(stray, pulse_fleet.load_nodes(tmp_path / "hours" / "x"))
    (stray / RUN_LOCK).touch()
    os.utime(stray / RUN_LOCK, (RESET.timestamp(), RESET.timestamp()))
    (report,) = await swept(tmp_path, fake, RESET + 75 * MIN, None, db)
    assert report["alive"] == ["atlas-pulse-ams3-shifter"]  # its hour unknown: it stays


async def test_a_daily_runs_workers_go_together_once_all_are_idle(tmp_path):
    """A dead daily run's workers never heartbeat: idle SILENT after their creation (our own
    start does not count), or AFTER_HOUR after the hour; its clean-up is whole, so while one is
    not idle all stay (that one reported alive), and the run is read again by the next sweep."""
    fake = world()
    created = datetime(2027, 1, 1, 22, 0, tzinfo=UTC)
    root, workers = daily_run(tmp_path / "daily", fake, requested=created)
    record = load_hour(root, make_spec(), 0)
    record.droplets[1].requested_at = (created + 5 * MIN).isoformat()  # a late create
    save_hour(root, record)
    (report,) = await swept(tmp_path, fake, created + 12 * MIN)
    assert not fake.deleted and report["alive"] == [record.droplets[1].name]  # all stay up
    assert read_json(root / dead_runs.REPORT)["alive"] == report["alive"]
    booted = created + 10 * MIN  # a reset: daily workers never waited on us
    (report,) = await swept(tmp_path, fake, created + 15 * MIN, booted)
    assert deleted(fake) == sorted(workers) and len(report["removed"]) == 2
    assert "alive" not in report and await swept(tmp_path, fake, created + 16 * MIN) == []
