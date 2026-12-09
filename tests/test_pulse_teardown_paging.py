"""PULSE-TEARDOWN-3 (4): a pulse droplet the guard recovers from Atlas is a digest record, never
a page; one it refuses is a digest record at the hour's removal and pages only when the next
hour's leftover sweep refuses it again. A replacement droplet gets the same check once active.
Fake cloud and fake SSH; the database is the test's own; nothing leaves the machine."""

from __future__ import annotations

from datetime import timedelta

import pytest
from campaign_fakes import CAMPAIGN_PROJECT, PROD_PROJECT
from orchestrator_cases import query
from pulse_fleet_cases import ids_named, world
from test_pulse_ondemand import FRA1, LON1, NOW, HourClock, hour, ready
from test_pulse_replace import FlakyRemote, run

from atlas.campaign import pulse_alerts, pulse_fleet, pulse_ondemand, scope
from atlas.campaign.contracts import PULSE_TAG, DropletRecord

pytest_plugins = ["test_storage", "orchestrator_cases"]


def alerts(database):
    return {kind: (key, message) for kind, key, message in query(
        database, "SELECT kind, dedupe_key, message FROM alerts"
    )}  # fmt: skip


def moved_after_arming(fake, monkeypatch, project):
    """Once the hour's nodes are armed, lon1's droplet is found in `project` instead. The
    guard's membership cache (60 s, scope.PROJECT_CACHE_SECONDS) is off: in production the
    removal comes 15 to 20 minutes after the assignment, here within the same second."""
    monkeypatch.setattr(scope, "PROJECT_CACHE_SECONDS", 0.0)
    real = pulse_ondemand.open_hour

    async def then_moved(*args):
        for rid in ids_named(fake, LON1):
            fake.move(rid, project)
        return await real(*args)

    monkeypatch.setattr(pulse_ondemand, "open_hour", then_moved)


async def test_a_droplet_recovered_from_atlas_is_a_digest_record_never_a_page(
    tmp_path, database, db, monkeypatch
):
    await ready(database, db)
    fake = world()
    moved_after_arming(fake, monkeypatch, CAMPAIGN_PROJECT)
    _, outcome = await hour(tmp_path, fake, db, HourClock(database))
    assert (outcome["state"], outcome["leftover"]) == ("done", [])
    [recovered] = outcome["assign_recovered"]
    assert (recovered["name"], recovered["from"]) == (LON1, "Atlas")
    assert not ids_named(fake, LON1) and not ids_named(fake, FRA1)
    found = alerts(database)
    assert sorted(found) == ["pulse_assign_recovered"]
    key, message = found["pulse_assign_recovered"]
    assert key == "pulse_assign_recovered:20261001T12"
    assert message == (
        "pulse hour 2026-10-01 12:00 UTC: 1 pulse droplet found outside Dev Resources, moved "
        f"back and removed: {LON1} (from Atlas)"
    )


async def test_a_first_refusal_is_a_digest_record_naming_the_project(
    tmp_path, database, db, monkeypatch
):
    await ready(database, db)
    fake = world()
    moved_after_arming(fake, monkeypatch, PROD_PROJECT)  # another team's: never touched
    _, outcome = await hour(tmp_path, fake, db, HourClock(database))
    [left] = outcome["leftover"]
    assert left["reason"] == "OwnershipError (in none of ours)" and ids_named(fake, LON1)
    found = alerts(database)
    assert sorted(found) == ["pulse_teardown_refused"]  # no pulse_teardown_failed: no page
    assert found["pulse_teardown_refused"][1] == (
        "pulse hour 2026-10-01 12:00 UTC: 1 pulse droplet refused by the ownership guard: "
        f"{LON1} (in none of ours). The next leftover sweep tries again; a second refusal pages."
    )


@pytest.mark.parametrize("project", [PROD_PROJECT, CAMPAIGN_PROJECT])
async def test_the_next_sweep_pages_only_a_second_refusal_and_records_a_recovery(
    tmp_path, database, db, project
):
    """The 11:00 hour left its droplet refused (destroy_refused); the 12:00 hour's leftover
    sweep tries again through the full guard: in another team's project it is refused again
    and pages; in Atlas it is recovered and removed, a digest record."""
    await ready(database, db)
    fake = world()
    young = (NOW - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    name = "atlas-pulse-syd1-shifter"
    rid = fake.add(name, [PULSE_TAG], project=project, created=young)
    record = DropletRecord("shifter", "syd1", 11, name, rid, status="destroy_refused")
    record.requested_at = (NOW - timedelta(minutes=11)).isoformat()
    ledger = {"20261001T11": {name: record}}
    root, outcome = await hour(tmp_path, fake, db, HourClock(database), ledger=ledger)
    assert outcome["state"] == "done"
    found = alerts(database)
    saved = pulse_fleet.load_nodes(root / "hours" / "20261001T11")[name]
    if project == PROD_PROJECT:
        assert sorted(found) == ["pulse_leftover", "pulse_teardown_failed"]
        key, message = found["pulse_teardown_failed"]
        assert key == "pulse_teardown_failed:20261001T12:sweep" and rid in fake.droplets
        assert message == (
            "pulse hour 2026-10-01 12:00 UTC: 1 pulse droplet of an earlier hour refused again "
            f"by the ownership guard: {name} (in none of ours). They stay up until the operator "
            "checks them."
        )
        assert saved.status == "destroy_refused"
    else:
        assert sorted(found) == ["pulse_assign_recovered", "pulse_leftover"]
        assert found["pulse_assign_recovered"][0] == "pulse_assign_recovered:20261001T12:sweep"
        assert rid not in fake.droplets and saved.status == "destroyed"
        assert saved.error_detail["assign_recovered_from"] == "Atlas"


class FlakyThenMoved(FlakyRemote):
    """lon1's first droplet never boots; its replacement lands in Atlas as it comes up."""

    def __init__(self, fake):
        super().__init__({LON1: 1})
        self.fake = fake

    async def wait_ready(self, droplet, limit_seconds):
        ready_now = await super().wait_ready(droplet, limit_seconds)
        if ready_now and droplet.name == LON1:
            self.fake.move(droplet.id, CAMPAIGN_PROJECT)
        return ready_now


async def test_a_replacement_gets_the_same_check_once_active(tmp_path, database, db, monkeypatch):
    await ready(database, db)
    fake = world()
    remote = FlakyThenMoved(fake)
    root, outcome, _ = await run(tmp_path, fake, db, HourClock(database), remote, monkeypatch)
    [replaced] = outcome["replaced"]
    assert replaced["armed"] and outcome["state"] == "done"
    ledger = pulse_fleet.load_nodes(root / "hours" / "20261001T12")
    assert ledger[LON1].droplet_id != replaced["old_id"]
    assert ledger[LON1].error_detail["reassigned_at"] and ledger[LON1].assign_failed_at is None
    assert query(database, "SELECT kind FROM alerts") == []  # moved back at once: nothing left


def test_an_alert_names_each_refused_droplets_project_whole():
    items = [
        {"name": "a", "reason": "OwnershipError (its project not read (ApiError))"},
        {"name": "b", "reason": "OwnershipError"},
        {"name": "c", "reason": "RuntimeError"},
    ]
    refused = pulse_alerts.refused(items)
    assert [item["name"] for item in refused] == ["a", "b"]
    assert pulse_alerts._where(refused) == "a (its project not read (ApiError)), b (refused)"
