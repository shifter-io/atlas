"""PULSE-TEARDOWN-2: an hour's on-demand teardown (pulse_removal.remove_all) removes only the
ids its own ledger records, through the guarded path, and never takes a droplet by its name.

Pulse names carry no hour. Around the hour change the ending hour's removal may run after the
next hour has created its droplets: an unsure create of the ending hour (a lost answer, or a
create left `requested`) would pass the adoption's proof with the next hour's droplet of the
same name (created after the request, the only one, not yet recorded or assigned) and remove
it. Fake cloud; nothing leaves the machine."""

from __future__ import annotations

import json

from campaign_fakes import PROD_PROJECT, running
from pulse_fleet_cases import DEV, NODE, FakeClock, ended, world
from test_pulse_ondemand import FRA1

from atlas.campaign import pulse_fleet, pulse_removal
from atlas.campaign.contracts import PULSE_TAG, DropletRecord

REQUESTED = "2026-06-01T00:00:00+00:00"  # the hour-20 requests; the fake's droplets are later


def armed(name: str, region: str, rid: str, hour: int) -> DropletRecord:
    return DropletRecord("shifter", region, hour, name, rid, status="armed")


def unsure(name: str, region: str, status: str) -> DropletRecord:
    error = "uncertain" if status == "create_failed" else None
    return DropletRecord(
        "shifter", region, 20, name, status=status, requested_at=REQUESTED, error_class=error
    )


def audit(root):
    return [json.loads(line) for line in (root / "audit.jsonl").read_text().splitlines()]


def hour_change(tmp_path, status: str = "create_failed"):
    """The 20:00 hour ending after 21:00 began: its ledger records NODE (its own droplet) and an
    unsure FRA1 create that made none. The 21:00 hour has created NODE (recorded, assigned) and
    FRA1 (in flight: neither recorded nor assigned yet), both under the pulse tag."""
    fake = world()
    ours = fake.add(NODE, [PULSE_TAG], project=DEV)
    live_node = fake.add(NODE, [PULSE_TAG], project=DEV)
    live_fra1 = fake.add(FRA1, [PULSE_TAG], project=PROD_PROJECT)
    hour20, hour21 = tmp_path / "hours" / "20261123T20", tmp_path / "hours" / "20261123T21"
    ending = {NODE: armed(NODE, "lon1", ours, 20), FRA1: unsure(FRA1, "fra1", status)}
    pulse_fleet.save_nodes(hour20, ending)
    pulse_fleet.save_nodes(hour21, {NODE: armed(NODE, "lon1", live_node, 21)})
    return fake, hour20, (ours, live_node, live_fra1)


async def test_at_the_hour_change_the_teardown_never_takes_the_next_hours_same_name_droplet(
    tmp_path,
):
    """The issue's collision: before PULSE-TEARDOWN-2 the 20:00 removal adopted the 21:00
    FRA1 droplet for its own lost FRA1 create and removed it on the own-unassigned path."""
    fake, hour20, (ours, live_node, live_fra1) = hour_change(tmp_path)
    async with running(fake, per_minute=10**6) as cloud:
        left = await pulse_removal.remove_all(hour20, cloud, FakeClock())
    assert left == [] and fake.deleted == [("droplet", ours)]
    assert live_node in fake.droplets and live_fra1 in fake.droplets
    hour20_records = pulse_fleet.load_nodes(hour20)
    assert hour20_records[NODE].status == "destroyed"
    assert hour20_records[FRA1].droplet_id is None  # never given the live hour's id
    lines = [(line["id"], line["result"]) for line in audit(hour20)]
    assert lines == [(ours, "attempt"), (ours, "deleted")]


async def test_a_requested_create_is_left_over_never_taken_by_its_name(tmp_path):
    fake, hour20, (ours, live_node, live_fra1) = hour_change(tmp_path, status="requested")
    async with running(fake, per_minute=10**6) as cloud:
        left = await pulse_removal.remove_all(hour20, cloud, FakeClock())
    reason = "in-flight create: left to the next hour's sweep"
    assert left == [{"name": FRA1, "id": None, "reason": reason}]
    assert fake.deleted == [("droplet", ours)]
    assert live_node in fake.droplets and live_fra1 in fake.droplets


async def test_a_recorded_node_the_guard_refuses_stays_up_and_is_left_over(tmp_path):
    """The refusal case: the 20:00 ledger records an id whose droplet is not in Dev Resources
    (a broken record, or someone moved it): refused and audited, nothing else touched."""
    fake, hour20, (ours, live_node, live_fra1) = hour_change(tmp_path)
    fake.projects[DEV].discard(ours)
    async with running(fake, per_minute=10**6) as cloud:
        left = await pulse_removal.remove_all(hour20, cloud, FakeClock())
    reason = "OwnershipError (in none of ours)"  # the refusal names where it is
    assert left == [{"name": NODE, "id": ours, "reason": reason}]
    assert not fake.deleted
    assert {ours, live_node, live_fra1} <= set(fake.droplets)
    assert pulse_fleet.load_nodes(hour20)[NODE].status == "destroy_refused"
    [line] = audit(hour20)
    assert (line["id"], line["result"]) == (ours, "refused")
    assert line["checks"]["project"] is False


async def test_the_normal_teardown_removes_every_recorded_node_and_nothing_else(tmp_path):
    fake = world()
    production = set(fake.droplets)
    ours = {name: fake.add(name, [PULSE_TAG], project=DEV) for name in (NODE, FRA1)}
    gone = fake.add("atlas-pulse-syd1-shifter", [PULSE_TAG], project=DEV)
    records = {n: armed(n, n.split("-")[2], rid, 20) for n, rid in ours.items()}
    done = armed("atlas-pulse-syd1-shifter", "syd1", gone, 20)
    done.status = "destroyed"  # removed during the hour; its id is now someone else's
    records[done.name] = done
    pulse_fleet.save_nodes(tmp_path, records)
    async with running(fake, per_minute=10**6) as cloud:
        left = await pulse_removal.remove_all(tmp_path, cloud, FakeClock())
    assert left == [] and sorted(fake.deleted) == sorted(("droplet", rid) for rid in ours.values())
    assert set(fake.droplets) == production | {gone}
    assert {r.status for r in pulse_fleet.load_nodes(tmp_path).values()} == {"destroyed"}


async def test_the_next_hours_sweep_still_adopts_the_ending_hours_lost_create(tmp_path):
    """What the teardown leaves goes with the next hour's sweep, which runs before that hour
    creates any droplet: the 20:00 FRA1 droplet of the lost create (no ledger records it) is
    adopted and removed; the 21:00 hour's recorded NODE is never taken."""
    fake = world()
    ours = fake.add(NODE, [PULSE_TAG], project=DEV)
    stray = fake.add(FRA1, [PULSE_TAG], project=PROD_PROJECT)  # the 20:00 lost create's
    live = fake.add(NODE, [PULSE_TAG], project=DEV)
    hour20, hour21 = tmp_path / "hours" / "20261123T20", tmp_path / "hours" / "20261123T21"
    ending = {NODE: armed(NODE, "lon1", ours, 20), FRA1: unsure(FRA1, "fra1", "create_failed")}
    pulse_fleet.save_nodes(hour20, ending)
    pulse_fleet.save_nodes(hour21, {NODE: armed(NODE, "lon1", live, 21)})
    async with running(fake, per_minute=10**6) as cloud:
        assert await pulse_removal.remove_all(hour20, cloud, FakeClock()) == []
        assert stray in fake.droplets  # the teardown left it
        old = [await cloud.get(stray)]
        swept = await pulse_removal.remove_leftovers(
            tmp_path, old, cloud, FakeClock(), ended(tmp_path)
        )
    assert [(s["name"], s["removed"]) for s in swept] == [(FRA1, True)]
    assert live in fake.droplets and fake.deleted == [("droplet", ours), ("droplet", stray)]
    assert pulse_fleet.load_nodes(hour20)[FRA1].status == "destroyed"
