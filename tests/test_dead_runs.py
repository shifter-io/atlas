"""DEAD-RUN-SWEEP-1 (#1429): after a reset of the manager the droplets of a run whose process
died are removed through the runs' own guarded paths, at once and for every network alike; a
live run (its lock held), a run whose hour has not passed and anything the guard refuses stay.
Fake DigitalOcean and fake ledgers; nothing leaves the machine."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

from campaign_fakes import CAMPAIGN_PROJECT, CID, running
from campaign_hour_cases import PRE_CREATE, SCHEDULED, FakeClock, make_spec
from daily_cases import Borrowed
from pulse_fleet_cases import DEV, world

from atlas.campaign import launch, pulse_fleet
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

pytest_plugins = ["test_storage", "orchestrator_cases"]

LIVE = "20270101t220000z-fedcba987654"  # a run of the same hour whose runner is alive
AFTER = datetime(2027, 1, 1, 23, 30, tzinfo=UTC)  # the 22:00 runs' hour has passed
BOOT = datetime(2027, 1, 1, 23, 0, tzinfo=UTC)  # a reset after the runs began
PULSE_NODES = ("atlas-pulse-lon1-shifter", "atlas-pulse-fra1-shifter")
ALERTS = "SELECT dedupe_key, severity, message FROM alerts WHERE kind=%s"


def daily_run(daily, fake, cid=CID, count=2, *, lock_file=True):
    """A daily run's root as a reset leaves it: `count` recorded workers up, no daily.json."""
    spec = make_spec(campaign_id=cid, networks=("net00",), regions=("lon1",))
    root = daily / cid
    spec_path(root).parent.mkdir(parents=True)
    spec_path(root).write_text(spec.to_json())
    record = HourRecord(cid, 0, SCHEDULED, state="running")
    for index in range(count):
        add_worker(fake, record, cid, f"net{index:03d}")
    save_hour(root, record)
    if lock_file:
        (root / RUN_LOCK).touch()
    return root, [d.droplet_id for d in record.droplets]


def add_worker(fake, record, cid, network, tags=None):
    name = droplet_name(cid, 0, "lon1", network)
    marks = tags or [WORKER_TAG, campaign_tag(cid), hour_tag(cid, 0)]
    rid = fake.add(name, marks, project=CAMPAIGN_PROJECT)
    record.droplets.append(DropletRecord(network, "lon1", 0, name, rid, status="running"))
    record.traffic[network] = dict.fromkeys(launch.TRAFFIC_KEYS, 0)
    return name, rid


def pulse_hour(pulse, fake, hour="20270101T22", names=PULSE_NODES, extra_tags=()):
    """A pulse hour's ledger with its nodes armed, as a reset leaves it."""
    hour_root = pulse / "hours" / hour
    records = {}
    for name in names:
        rid = fake.add(name, [PULSE_TAG, *extra_tags], project=DEV)
        records[name] = DropletRecord("shifter", name.split("-")[2], 22, name, rid, status="armed")
    pulse_fleet.save_nodes(hour_root, records)
    (hour_root / RUN_LOCK).touch()
    return hour_root, [r.droplet_id for r in records.values()]


def deleted(fake):
    return sorted(rid for kind, rid in fake.deleted if kind == "droplet")


async def swept(tmp_path, fake, now=AFTER, booted=None):
    async with running(fake, per_minute=10**6) as cloud:
        s = Sweep(tmp_path / "daily", tmp_path / "pulse", cloud, FakeClock(PRE_CREATE), now, booted)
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
    the boot); one younger than LOCK_SETTLE may be a run about to take it and is left alone."""
    fake = world()
    root, workers = daily_run(tmp_path / "daily", fake)
    hour_root, pulses = pulse_hour(tmp_path / "pulse", fake)
    mid = datetime(2027, 1, 1, 22, 20, tzinfo=UTC)
    for path in (root / RUN_LOCK, hour_root / RUN_LOCK):
        os.utime(path, (mid.timestamp() - 10, mid.timestamp() - 10))
    assert await swept(tmp_path, fake, now=mid) == [] and not fake.deleted
    later = mid + timedelta(minutes=2)
    daily, pulse = await swept(tmp_path, fake, now=later)
    assert deleted(fake) == sorted(workers + pulses) and len(daily["removed"]) == 2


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
    (old / RUN_LOCK).touch()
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
    (gone / RUN_LOCK).touch()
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
