"""PULSE-TEARDOWN-3: a pulse droplet that ends up outside Dev Resources (9 Dec 2026: assigned and
verified while still `new`, found in the default project Atlas once active) is re-assigned once
active, or recovered from Atlas by the guard at removal on its ledger evidence; anything else is
refused, never touched, and the refusal names where it is. Every assignment attempt is logged
and audited. Fake cloud and fake SSH; nothing leaves the machine."""

from __future__ import annotations

import json
import logging

import pytest
from campaign_fakes import CAMPAIGN_PROJECT, PROD_PROJECT, Fault, running
from pulse_fleet_cases import DEV, NODE, FakeClock, Remote, ids_named, make_root, records, world
from pulse_fleet_cases import reconcile as fleet_reconcile

from atlas.campaign import pulse_fleet, pulse_removal, scope
from atlas.campaign.contracts import PULSE_TAG, DropletRecord
from atlas.campaign.scope import Ledger, OwnershipError, retire_pulse_node

REQUESTED = "2026-06-01T00:00:00+00:00"  # the fake creates at 2027-01-01T21:58:30Z
BEFORE = "2026-01-01T00:00:00Z"  # created before the request
DEV_RESOURCES = f"/v2/projects/{DEV}/resources"
IN_ATLAS = "in Atlas, not in Dev Resources"


def audit(root, kind=None):
    lines = [json.loads(line) for line in (root / "audit.jsonl").read_text().splitlines()]
    return [line for line in lines if kind is None or line["kind"] == kind]


def assign_posts(fake):
    return [r for r in fake.requests if r[0] == "POST" and r[1].endswith("/resources")]


class MovedOnceUp(Remote):
    """DigitalOcean puts the droplet back into Atlas as it finishes provisioning (9 Dec), here
    when SSH is first asked; `refuse` then also refuses every later assignment into Dev
    Resources (403), so the re-assignment is never confirmed."""

    def __init__(self, fake, refuse=False):
        super().__init__()
        self.fake, self.refuse = fake, refuse

    async def wait_ready(self, droplet, limit_seconds):
        self.fake.move(droplet.id, CAMPAIGN_PROJECT)
        if self.refuse:
            body = {"id": "forbidden", "message": "not allowed from 203.0.113.9"}
            self.fake.faults.append(Fault("POST", DEV_RESOURCES, 403, times=10**6, body=body))
        return await super().wait_ready(droplet, limit_seconds)


async def test_a_droplet_moved_to_atlas_once_active_is_assigned_again_and_verified(
    tmp_path, caplog
):
    root, fake, clock = make_root(tmp_path), world(), FakeClock()
    caplog.set_level(logging.INFO, logger="atlas.campaign")
    report = await fleet_reconcile(fake, root, remote=MovedOnceUp(fake), clock=clock)
    [rid] = ids_named(fake, NODE)
    record = records(root)[NODE]
    assert report["created"] == [NODE] and record.status == "armed"
    assert rid in fake.projects[DEV] and rid not in fake.projects[CAMPAIGN_PROJECT]
    assert record.assign_failed_at is None and record.error_detail["reassigned_at"]
    lines = [(a["path"], a["id"], a["post"], a["verified"]) for a in audit(root, "assign")]
    assert lines == [("create", rid, 200, True), ("recheck", rid, 200, True)]
    assert audit(root, "assign")[-1]["droplet_status"] == "active"
    assert f"pulse assign recheck {rid}: POST 200, verified True, droplet active" in caplog.text
    assert f"pulse droplet {rid} {NODE} not in Dev Resources once active: assigned" in caplog.text
    assert clock.t - 1000 >= scope.RECHECK_SECONDS  # read again after 10 s before repairing
    assert not fake.deleted


async def test_one_never_confirmed_is_marked_and_its_removal_takes_the_own_unassigned_path(
    tmp_path,
):
    root, fake = make_root(tmp_path), world()
    await fleet_reconcile(fake, root, remote=MovedOnceUp(fake, refuse=True))
    [rid] = ids_named(fake, NODE)
    record = records(root)[NODE]
    assert record.status == "armed" and record.assign_failed_at  # it runs its hour
    assert record.error_detail["reassign"]["failed"] == ["project"]
    rechecks = audit(root, "assign")[1:]
    assert len(rechecks) == scope.ASSIGN_RETRY.attempts
    assert {(a["path"], a["post"], a["verified"]) for a in rechecks} == {("recheck", 403, None)}
    assert "forbidden" in rechecks[0]["error"] and "203.0.113.9" not in rechecks[0]["error"]
    async with running(fake, per_minute=10**6) as cloud:  # the hour's removal, a new client
        assert await pulse_removal.remove_all(root, cloud, FakeClock()) == []
    assert fake.deleted == [("droplet", rid)]
    assert audit(root, "droplet")[-1]["path"] == "own_unassigned"


async def test_a_droplet_still_in_dev_resources_needs_no_repair(tmp_path):
    root, fake = make_root(tmp_path), world()
    await fleet_reconcile(fake, root)
    assert [a["path"] for a in audit(root, "assign")] == ["create"]
    assert "reassigned_at" not in (records(root)[NODE].error_detail or {})


def ledger_node(fake, project=CAMPAIGN_PROJECT, **changes):
    """An armed hour ledger's node whose droplet is in `project`, read by a later process."""
    droplet = {"name": NODE, "tags": [PULSE_TAG], "project": project} | changes.pop("droplet", {})
    rid = fake.add(droplet.pop("name"), droplet.pop("tags"), **droplet)
    record = DropletRecord("shifter", "lon1", 11, NODE, rid, status="armed", requested_at=REQUESTED)
    for key, value in changes.items():
        setattr(record, key, value)
    return rid, record


async def test_the_guard_recovers_an_own_ledger_droplet_from_atlas_then_removes_it(tmp_path):
    fake = world()
    rid, record = ledger_node(fake)
    pulse_fleet.save_nodes(tmp_path, {NODE: record})
    async with running(fake, per_minute=10**6) as cloud:
        assert await pulse_removal.remove_all(tmp_path, cloud, FakeClock()) == []
        assert rid not in cloud.created_ids  # no create of this process: the ledger proves it
    assert fake.deleted == [("droplet", rid)]
    saved = pulse_fleet.load_nodes(tmp_path)[NODE]
    assert saved.status == "destroyed" and saved.assign_failed_at is None
    assert saved.error_detail["assign_recovered_from"] == "Atlas"
    assert pulse_removal.recovered({NODE: saved}) == [{"name": NODE, "id": rid, "from": "Atlas"}]
    [moved] = audit(tmp_path, "assign")
    assert (moved["path"], moved["post"], moved["verified"]) == ("recovered", 200, True)
    assert [(a["result"], a["path"]) for a in audit(tmp_path, "droplet")] == [
        ("attempt", "recovered"),
        ("deleted", "recovered"),
    ]


@pytest.mark.parametrize(
    "case, droplet, record, where",
    [
        ("other name", {}, {"name": "atlas-pulse-fra1-shifter"}, IN_ATLAS),
        ("no pulse tag", {"tags": ["atlas-pulse-other"]}, {}, IN_ATLAS),
        ("made before the request", {"created": BEFORE}, {}, IN_ATLAS),
        ("no request recorded", {}, {"requested_at": None}, IN_ATLAS),
        ("another team's project", {"project": PROD_PROJECT}, {}, "in none of ours"),
        ("in no project", {"project": None}, {}, "in none of ours"),
    ],
)
async def test_the_guard_refuses_and_never_touches_one_that_fails_any_proof(
    tmp_path, case, droplet, record, where
):
    fake = world()
    rid, node = ledger_node(fake, droplet=droplet, **record)
    async with running(fake, per_minute=10**6) as cloud:
        with pytest.raises(OwnershipError) as refused:
            await retire_pulse_node(
                cloud, rid, DEV, Ledger({"droplet": [rid]}, {rid: node}), tmp_path / "audit.jsonl"
            )
    assert refused.value.where == where, case
    assert str(refused.value).endswith(f"({where})")
    assert not assign_posts(fake) and not fake.deleted and rid in fake.droplets
    [line] = audit(tmp_path)
    assert (line["result"], line["where"], line["checks"]["project"]) == ("refused", where, False)
    assert node.error_detail is None


async def test_one_no_ledger_records_is_refused_even_in_atlas(tmp_path):
    fake = world()
    rid, node = ledger_node(fake)
    for ledger in (Ledger({"droplet": []}, {rid: node}), Ledger({"droplet": [rid]})):
        async with running(fake, per_minute=10**6) as cloud:
            with pytest.raises(OwnershipError, match=IN_ATLAS):
                await retire_pulse_node(cloud, rid, DEV, ledger, tmp_path / "audit.jsonl")
    assert not assign_posts(fake) and not fake.deleted


async def test_the_removal_reason_names_where_the_droplet_is(tmp_path):
    fake = world()
    rid, node = ledger_node(fake, droplet={"created": BEFORE})
    async with running(fake, per_minute=10**6) as cloud:
        reason = await pulse_fleet.retire_recorded(
            tmp_path, {NODE: node}, NODE, DEV, cloud, FakeClock()
        )
    assert reason == f"OwnershipError ({IN_ATLAS})" and node.status == "destroy_refused"
    message = str(OwnershipError("droplet", rid, ["project"], IN_ATLAS))
    assert message == f"refused droplet {rid}: failed project (in Atlas, not in Dev Resources)"


async def test_a_miss_is_read_again_after_10_s_before_anything_is_decided(tmp_path, monkeypatch):
    """A listing that lags: Dev Resources shows the droplet only at the second read."""
    fake = world()
    rid, node = ledger_node(fake, project=None)
    waits = []

    async def lagging(seconds):
        waits.append(seconds)
        fake.move(rid, DEV)

    monkeypatch.setattr(scope, "sleep", lagging)
    async with running(fake, per_minute=10**6) as cloud:
        ledger = Ledger({"droplet": [rid]}, {rid: node})
        assert await retire_pulse_node(cloud, rid, DEV, ledger, tmp_path / "a") == "deleted"
    assert waits == [10.0] and not assign_posts(fake)
    assert [json.loads(line)["path"] for line in (tmp_path / "a").read_text().splitlines()] == [
        "normal",
        "normal",
    ]


async def test_a_recovery_whose_assignment_is_never_confirmed_is_refused(tmp_path):
    fake = world()
    rid, node = ledger_node(fake)
    fake.faults.append(Fault("POST", DEV_RESOURCES, 403, times=10**6))
    async with running(fake, per_minute=10**6) as cloud:
        with pytest.raises(OwnershipError, match=IN_ATLAS):
            await retire_pulse_node(
                cloud, rid, DEV, Ledger({"droplet": [rid]}, {rid: node}), tmp_path / "audit.jsonl"
            )
    assert not fake.deleted and node.error_detail is None
    tries = audit(tmp_path, "assign")
    assert [(a["path"], a["post"], a["verified"]) for a in tries] == [("recovered", 403, None)] * 3


async def test_a_project_list_not_read_is_never_a_proof(tmp_path):
    fake = world()
    rid, node = ledger_node(fake)
    fake.faults.append(Fault("GET", "/v2/projects", 403))
    async with running(fake, per_minute=10**6) as cloud:
        with pytest.raises(OwnershipError) as refused:
            await retire_pulse_node(
                cloud, rid, DEV, Ledger({"droplet": [rid]}, {rid: node}), tmp_path / "audit.jsonl"
            )
    assert refused.value.where == "its project not read (ApiError)"
    assert not assign_posts(fake) and not fake.deleted


async def test_a_droplet_gone_before_the_recheck_is_marked_without_an_assignment(tmp_path):
    fake = world()
    async with running(fake, per_minute=10**6) as cloud:
        [droplet] = await cloud.create(
            [NODE], region="lon1", size="s-1vcpu-2gb-amd", image="1", tags=[PULSE_TAG],
            ssh_keys=["9"],
        )  # fmt: skip
        del fake.droplets[droplet.id]
        ledger = {droplet.id: DropletRecord("shifter", "lon1", 0, NODE, droplet.id)}
        failed = await scope.reassign_own(
            cloud, scope.pulse_scope(DEV), [droplet.id], ledger, tmp_path / "a",
            scope.Retry(sleep=FakeClock().sleep, settle=()),
        )  # fmt: skip
    record = ledger[droplet.id]
    assert failed == {droplet.id} and record.assign_failed_at
    assert record.error_detail["reassign"]["failed"] == ["exists"] and not assign_posts(fake)


class ProjectUnreadable(Remote):
    """Dev Resources cannot be read once the droplet is up."""

    def __init__(self, fake):
        super().__init__()
        self.fake = fake

    async def wait_ready(self, droplet, limit_seconds):
        self.fake.faults.append(Fault("GET", DEV_RESOURCES, 403, times=10**6))
        return await super().wait_ready(droplet, limit_seconds)


async def test_a_check_after_active_that_cannot_read_the_project_changes_nothing(
    tmp_path, caplog
):
    root, fake = make_root(tmp_path), world()
    report = await fleet_reconcile(fake, root, remote=ProjectUnreadable(fake))
    record = records(root)[NODE]
    assert report["created"] == [NODE] and record.status == "armed"
    assert record.assign_failed_at is None and "reassigned_at" not in (record.error_detail or {})
    assert "pulse project check after active not done: ApiError" in caplog.text
