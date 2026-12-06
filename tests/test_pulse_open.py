"""PULSE-OPEN-1: one slow pulse node never holds the hour back. The cells armed by OPEN_BY past
the hour open then and a late cell opens once its node arms; a node not armed ARM_LIMIT after
SSH-ready is stopped and replaced like one that never started (campaign.pulse_ondemand,
pulse_replace, pulse_start). Fake cloud and fake SSH; the database is the test's own; nothing
leaves the machine."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta

import pytest
from orchestrator_cases import query
from pulse_fleet_cases import FakeClock, Remote, ids_named, world
from test_pulse_ondemand import FRA1, HOUR, LON1, HourClock, hour, ready
from test_pulse_start import START, Beats

from atlas.campaign import pulse_ondemand, pulse_replace, pulse_start
from atlas.campaign.fanout import RemoteError
from atlas.campaign.pulse_fleet import load_nodes
from atlas.campaign.pulse_start import ArmTimeout

pytest_plugins = ["test_storage", "orchestrator_cases"]

DEADLINE = HOUR + pulse_ondemand.OPEN_BY
REAL_WAIT = 3.0  # seconds of real time before the open deadline in the slow-arm tests
LIMIT = 0.5  # the arming limit in the limit tests (real seconds)


def recorded(monkeypatch, after_first=None) -> list[tuple[list[str], datetime]]:
    """Each open_hour call's regions and time; `after_first` runs once the first one ends."""
    real, calls = pulse_ondemand.open_hour, []

    async def opening(db_, hour_, cells, now):
        found = await real(db_, hour_, cells, now)
        calls.append((sorted({cell.region for cell in cells}), now))
        if after_first and len(calls) == 1:
            after_first()
        return found

    monkeypatch.setattr(pulse_ondemand, "open_hour", opening)
    return calls


class SlowBoot(Remote):
    """lon1's SSH is ready only once `release` is set, at the clock's `armed_at`."""

    def __init__(self, clock, armed_at):
        super().__init__()
        self.clock, self.armed_at, self.release = clock, armed_at, asyncio.Event()

    async def wait_ready(self, droplet, limit_seconds):
        if droplet.name == LON1:
            await self.release.wait()
            self.clock.t = self.armed_at.timestamp()
        return True


class LateAndFailing(Remote):
    """lon1's SSH is ready only after the open deadline (real time), at the clock's
    `armed_at`; fra1's first droplet never boots, and says so only once a cell has opened."""

    def __init__(self, clock, armed_at, opened: asyncio.Event):
        super().__init__()
        self.clock, self.armed_at, self.opened = clock, armed_at, opened
        self.refused: set[str] = set()
        self.failed_after_open: bool | None = None

    async def wait_ready(self, droplet, limit_seconds):
        if droplet.name == LON1:
            await asyncio.sleep(REAL_WAIT + 0.5)
            self.clock.t = self.armed_at.timestamp()
            return True
        if self.failed_after_open is None:  # fra1's first droplet
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.opened.wait(), 30)
            self.failed_after_open = self.opened.is_set()
            self.refused.add(droplet.id)
            return False
        return True

    def ready_failure(self, droplet):
        return "unreachable" if droplet.id in self.refused else None


class Hanging(Remote):
    """The push of lon1 never answers on its first `hangs` droplets (it is cancelled)."""

    def __init__(self, hangs):
        super().__init__()
        self.hangs, self.cancelled = hangs, 0

    async def push_start(self, droplet, payload, command):
        if droplet.name == LON1 and self.hangs > 0:
            self.hangs -= 1
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        await super().push_start(droplet, payload, command)


async def test_a_normal_hour_opens_every_cell_on_time_in_one_call(
    tmp_path, database, db, monkeypatch
):
    await ready(database, db)
    calls = recorded(monkeypatch)
    _, outcome = await hour(tmp_path, world(), db, HourClock(database))
    assert [regions for regions, _ in calls] == [["fra1", "lon1"]]
    cells = outcome["cells_opened"]
    assert sorted(cells) == ["shifter/fra1", "shifter/lon1"]
    assert {entry["why"] for entry in cells.values()} == {"on_time"}
    assert all(isinstance(entry["arm_s"], int) for entry in cells.values())
    assert (outcome["state"], outcome["replaced"], outcome["opened"]["runs"]) == ("done", [], 4)


async def test_a_slow_node_never_holds_the_other_cells_past_the_open_deadline(
    tmp_path, database, db, monkeypatch
):
    """lon1 arms at 12:03:20 (as blr1 did at 14:03:28 on 2026-12-06): fra1 opens at 12:00:30
    on its own, lon1 once armed, in a second call, with its runs."""
    await ready(database, db)
    clock = HourClock(database)
    clock.t = DEADLINE.timestamp() - REAL_WAIT
    late = HOUR + timedelta(minutes=3, seconds=20)
    remote = SlowBoot(clock, late)
    calls = recorded(monkeypatch, after_first=remote.release.set)
    _, outcome = await hour(tmp_path, world(), db, clock, remote=remote)
    assert [regions for regions, _ in calls] == [["fra1"], ["lon1"]]
    assert calls[0][1] <= DEADLINE + timedelta(seconds=1) and calls[1][1] == late
    cells = outcome["cells_opened"]
    assert cells["shifter/fra1"]["why"] == "on_time" and "late_s" not in cells["shifter/fra1"]
    assert (cells["shifter/lon1"]["why"], cells["shifter/lon1"]["late_s"]) == ("late_armed", 170)
    assert cells["shifter/lon1"]["at"] == late.isoformat()
    assert (outcome["state"], outcome["replaced"], outcome["armed"]) == ("done", [], 2)
    assert (outcome["opened"]["created"], outcome["opened"]["runs"]) == (4, 4)
    assert query(database, "SELECT kind FROM alerts") == []


async def test_a_late_cell_opens_as_it_arms_never_after_a_failing_node(
    tmp_path, database, db, monkeypatch
):
    """lon1 arms 10 s after the deadline while fra1 is still booting (it then fails): lon1
    opens at once, not once fra1's boot gives up; fra1 opens after its replacement."""
    await ready(database, db)
    clock, opened = HourClock(database), asyncio.Event()
    clock.t = DEADLINE.timestamp() - REAL_WAIT
    remote = LateAndFailing(clock, DEADLINE + timedelta(seconds=10), opened)
    calls = recorded(monkeypatch, after_first=opened.set)
    _, outcome = await hour(tmp_path, world(), db, clock, remote=remote)
    assert [regions for regions, _ in calls] == [["lon1"], ["fra1"]]
    assert remote.failed_after_open is True
    cells = outcome["cells_opened"]
    assert (cells["shifter/lon1"]["why"], cells["shifter/lon1"]["late_s"]) == ("late_armed", 10)
    assert cells["shifter/fra1"]["why"] == "replaced"
    [replaced] = outcome["replaced"]
    assert (replaced["name"], replaced["reason"], replaced["armed"]) == (FRA1, "boot_failed", True)
    assert (outcome["state"], outcome["opened"]["runs"]) == ("done", 4)


async def test_a_node_past_the_arming_limit_is_stopped_and_replaced(
    tmp_path, database, db, monkeypatch
):
    await ready(database, db)
    monkeypatch.setattr(pulse_replace, "ARM_LIMIT", LIMIT)
    calls, remote, fake = recorded(monkeypatch), Hanging(1), world()
    root, outcome = await hour(tmp_path, fake, db, HourClock(database), remote=remote)
    [replaced] = outcome["replaced"]
    assert (replaced["name"], replaced["reason"], replaced["armed"]) == (LON1, "arm_limit", True)
    assert isinstance(replaced["arm_s"], int) and remote.cancelled == 1
    assert ("droplet", replaced["old_id"]) in fake.deleted  # the guarded removal of the first
    assert load_nodes(root / "hours" / "20261001T12")[LON1].attempts == 2
    assert [regions for regions, _ in calls] == [["fra1"], ["lon1"]]
    assert outcome["cells_opened"]["shifter/lon1"]["why"] == "replaced"
    assert (outcome["state"], outcome["handed"], outcome["opened"]["runs"]) == ("done", [], 4)


async def test_a_replacement_past_the_limit_too_hands_its_countries_off(
    tmp_path, database, db, monkeypatch
):
    await ready(database, db)
    monkeypatch.setattr(pulse_replace, "ARM_LIMIT", LIMIT)
    calls, remote = recorded(monkeypatch), Hanging(2)
    _, outcome = await hour(tmp_path, world(), db, HourClock(database), remote=remote)
    assert [(r["reason"], r["armed"]) for r in outcome["replaced"]] == [("arm_limit", False)]
    assert outcome["handed"] == [{"cell": "shifter/lon1", "to": "shifter/fra1"}]
    assert outcome["cells_opened"]["shifter/lon1"] == {
        "at": outcome["cells_opened"]["shifter/lon1"]["at"],
        "why": "handed",
        "to": "shifter/fra1",
    }
    assert [regions for regions, _ in calls] == [["fra1"], ["fra1"]]
    assert (outcome["state"], outcome["lost"], remote.cancelled) == ("done", [], 2)


async def test_a_signal_while_a_node_still_arms_stops_its_push_and_removes_both(
    tmp_path, database, db, monkeypatch
):
    """The hour cancelled after the deadline's first open while lon1's push still hangs: the
    background arming and lon1's push stop, the ledger's lock is free again and both droplets
    are removed (nothing left over)."""
    await ready(database, db)
    clock = HourClock(database)
    clock.t = (DEADLINE + timedelta(seconds=5)).timestamp()  # the deadline already passed
    remote, fake, job = Hanging(1), world(), {}
    calls = recorded(monkeypatch, after_first=lambda: job["task"].cancel())
    job["task"] = asyncio.ensure_future(hour(tmp_path, fake, db, clock, remote=remote))
    _, outcome = await job["task"]
    assert [regions for regions, _ in calls] == [["fra1"]]
    assert (outcome["error"], outcome["state"]) == ("cancelled by a signal", "failed")
    assert remote.cancelled == 1
    assert outcome["leftover"] == [] and sorted(k for k, _ in fake.deleted) == ["droplet"] * 2
    assert not ids_named(fake, LON1) and not ids_named(fake, FRA1)


class Stuck(Remote):
    async def push_start(self, droplet, payload, command):
        await asyncio.Event().wait()


async def test_a_push_within_its_limit_answers_as_before():
    remote = Remote()
    assert await pulse_start.push_start_within(remote, FakeClock(), None, START, 5.0) is None
    assert await pulse_start.push_start_within(remote, FakeClock(), None, START, None) is None
    assert len(remote.pushed) == 2


async def test_a_push_error_within_its_limit_is_raised_as_before():
    class Lost(Remote):
        async def push_start(self, droplet, payload, command):
            raise RemoteError("push and start failed (exit 255)")

    with pytest.raises(RemoteError):
        await pulse_start.push_start_within(Lost(), FakeClock(), None, START, 5.0)


async def test_a_node_heartbeating_after_its_limit_is_armed_never_failed():
    """A droplet that heartbeats is never replaced (so never removed) for its slow push."""
    found = await pulse_start.push_start_within(Stuck(), FakeClock(), Beats(2), START, 0.05)
    assert found == "heartbeat"


async def test_a_node_silent_after_its_limit_fails_with_arm_timeout():
    beats = Beats()
    with pytest.raises(ArmTimeout):
        await pulse_start.push_start_within(Stuck(), FakeClock(), beats, START, 0.05)
    assert beats.reads > 1  # the whole heartbeat wait, as for a lost SSH session
