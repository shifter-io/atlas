"""PULSE-ONDEMAND-1: one hour of on-demand pulses on the manager (`daily pulse-hour`).

The pulse root holds the pulse fleet's `fleet.json` (pulse_fleet.load_config: account, images,
key, wheel, orchestrator_url, database_file and each network's product, provider config and
credentials). For the hour the job plans one droplet per network and region (daily.pulses, the
networks of both the formulas and `fleet.json`), removes the leftovers and refuses the hour
over the cap, then, with its ledger in `<root>/hours/<YYYYMMDDTHH>/`:

1. creates and arms the hour's nodes through the pulse fleet (`Fleet.reconcile` with the hour's
   cells: create under the pulse tag, confirm project Dev Resources, push the node and start it)
   and replaces a node that never booted or never started once (pulse_replace,
   PULSE-REPLACE-1, PULSE-STARTFAIL-1: `replaced`);
2. opens the hour's pulses for the armed cells (orchestrator.pulse_hour.open_hour): the regions
   where every node booted at once, the others after their replacements;
3. waits until no run of the hour is left to store, retiring and removing at once each armed
   node whose runs of the hour are all stored (pulse_wait, PULSE-COMPACT-1): a droplet lives
   about 15 to 20 minutes. A run still queued or running at HARD_STOP after the job started less
   REMOVE_LEAD ends the wait (timed_out); runs only uploading then are waited for until STORE_BY
   past the hour (PULSE-STATE-1, below);
4. retires the nodes of every planned cell (orchestrator.pulse_hour.retire_nodes), so the
   manager's offline job raises no alert for them, then removes every recorded node left
   (pulse_removal.retire_many: the guarded path, 16 at once), whatever happened before: an
   error, the limit or a signal (both are shielded; PULSE-NODE-RETIRE-1).

The cap counts only the droplets under the pulse tag younger than LEFTOVER_AGE; an older one is
a leftover of a finished hour: never counted, removed through the hour ledger that records it,
and the leftovers share one major alert, `pulse_leftover`, one per hour (PULSE-COMPACT-1). So is
a younger one an earlier hour's ledger records (that hour's job ended by STORE_BY, or a reset
killed it before its removal: on 2026-11-25 seven such droplets held the 21:00 hour at the cap),
or one whose record gave it up in any ledger (its assignment, removal, boot or start failed;
pulse_removal.finished, PULSE-TEARDOWN-1): a reset or one stuck droplet never blocks the next
hour. A recorded leftover goes only once idle (DEAD-RUN-SWEEP-3, pulse_alive: no run of its hour
active, silent 10 minutes counted from the manager's boot too, or its hour ended 15 minutes
ago); one still alive stays up, `alive` in the alert's data, never alerted alone. The leftovers
still up count only toward the account's room (daily.pulses.check_cap).
The hour holds its ledger's `RUN_LOCK` (daily.runner) while it runs, so after a reset the
orchestrator's dead-run sweep removes its droplets at once (daily.dead_runs, DEAD-RUN-SWEEP-1).

A node not verified gone opens the `pulse_teardown_failed` alert (major, one per hour) and is
listed in `leftover`. An hour that created none of its droplets (every create failed, or
`fleet.json` or the cap refused it) opens `pulse_hour_failed` (major, one per hour;
PULSE-FLEET-FIX-1; pulse_alerts has every alert of the hour). The
outcome is `<hour root>/pulse.json` (names and counts, no address): `created`, `create_failed`
(the count by error class) and each failed node's status, with the class and DigitalOcean's
message for a failed create. A planned cell with no armed node at the end has its countries
handed to another region's droplet of its network (`handed`); one whose network has none is
`lost` ("network/region"), and the lost cells share one major alert, `pulse_cells_lost`.
`state` (_state): done, partial (cells lost or droplets left over), timed_out (a batch still had
a run queued or running at the run limit: `still_open`), not_opened or failed.

PULSE-STATE-1: the hourly calculation (orchestrator jobs.py `calculate`, from about HH:06 for 6
to 17 minutes) holds the ingest lock, so an upload arriving then waits behind it as an
`uploading` run: its data is on the manager, only not stored yet. Once no run is queued or
running, the job waits for those stores until STORE_BY past the hour (each droplet stays until
its own runs are stored), then removes what is left: the hour is done, `waiting_to_store`
counting the batches still uploading. With a late phase the others' wait ends at the run limit
(their uploads are counted the same). Only real loss (cells lost, runs not uploaded by the
limit, droplets left over, nothing opened) makes the hour not done, opens its alert and exits 3.

PROXY-CHEAP-BUDGET-1: a budgeted network's nodes get their share of its connections
(daily.budget.pulse, `atlas node --max-connections`); its cells are held back and, once its
daily runs of the hour are done and stored (or at pulse_late.GATE_LATEST), created, armed
and opened (pulse_late, PULSE-LATE-START-1, PULSE-DROPLET-AGE-1; `late` in the outcome).
Others: unchanged.

PULSE-DB-RECONNECT-1: a database step of the hour (opening, polling, moving, retiring, an
alert) that finds its connection dropped (a database restart: AdminShutdown) is called again on
a new connection after 1, 2, 4, 8 then 15 s, for about 60 s (orchestrator.db.reconnecting);
only then does the hour fail and remove its droplets. Each step is safe to run twice.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..daily import budget, expected
from ..daily.planner import HourPlan, load_schedules
from ..daily.pulses import DEFAULT_CAP, CapError, check_cap, pulse_hour
from ..daily.runner import RUN_LOCK, start_hour
from ..onboarding.files import atomic_json, lock
from ..orchestrator import pulse_moves
from ..orchestrator.db import reconnecting
from ..orchestrator.pulse_hour import Armed, open_hour, retire_nodes
from . import current_wheel, pulse_fleet, pulse_late, pulse_replace, pulse_stall
from .contracts import PULSE_TAG, with_legacy
from .current_wheel import CurrentWheel
from .pulse_alerts import alert, hour_alerts, hour_failed
from .pulse_alive import Watch, booted_at
from .pulse_fleet import FleetConfig, FleetError, node_name
from .pulse_removal import finished, remove_all, remove_leftovers, still_alive
from .pulse_wait import NOTHING, WAIT_POLL_SECONDS, Deadlines, merge, remove_done, wait_and_remove

# A droplet's hard stop: created from HH:57, gone by HH+1:22 (the wait ends REMOVE_LEAD before),
# unless its runs are only waiting behind the hourly calculation to be stored: then by STORE_BY
# past the hour (HH+1:50, before the next hour's droplets at HH+1:57 and the cap's LEFTOVER_AGE).
HARD_STOP, REMOVE_LEAD = timedelta(minutes=25), timedelta(minutes=3)
STORE_BY = timedelta(minutes=50)
LEFTOVER_AGE = timedelta(minutes=30)  # older at an hour's start: a finished hour's leftover
__all__ = ["WAIT_POLL_SECONDS"]  # pulse_wait's, read by the tests' clocks


@dataclass(frozen=True)
class HourInputs:
    root: Path  # the pulse root: fleet.json, and hours/ for each hour's ledger
    formulas: Path
    start: str = "next-hour"
    cap: int = DEFAULT_CAP
    campaigns: Path | None = None  # the daily hour campaigns; default beside the template


@dataclass(frozen=True)
class Services:
    """The hour's cloud, SSH remote, node-token issuer, clock and orchestrator database, and the
    manager's boot time (None when unknown; the leftover sweep's liveness rule, pulse_alive)."""

    cloud: object
    remote: object
    issuer: object
    clock: object
    db: object
    booted: datetime | None = None


def hour_config(
    config: FleetConfig, plan: HourPlan, code: CurrentWheel | None = None
) -> FleetConfig:
    """The fleet config of the hour: only its cells; every region needs an image. The
    manager's current wheel (IMAGE-AUTO-1), when there is one, replaces fleet.json's."""
    missing = [r for r in plan.regions() if r not in config.image_by_region]
    if missing:
        raise FleetError(f"fleet.json: no image for {', '.join(missing)}")
    cells = tuple((c.network, c.region) for c in plan.cells)
    wheel = code.wheel if code else config.wheel
    limits = budget.pulse(plan)
    found = replace(config, regions=plan.regions(), cells=cells, wheel=wheel)
    return replace(found, max_connections=limits)


def _failed(name: str, records: dict) -> dict:
    """A cell not armed: its status; for a failed create also its class and message."""
    record = records.get(name)
    if record is None:  # a name another droplet under the pulse tag still holds
        return {"name": name, "status": "not_created"}
    entry = {"name": name, "status": record.status}
    if record.status == "create_failed":
        message = (record.error_detail or {}).get("message")
        entry |= {"error_class": record.error_class, "message": message}
    return entry


async def _open(s: Services, hour: datetime, cells: list[Armed], results: list) -> None:
    if cells:
        now = datetime.fromtimestamp(s.clock.now(), UTC)
        results.append(await reconnecting(s.clock, open_hour, s.db, hour, cells, now))


async def _arm_and_open(hour_root: Path, config, plan: HourPlan, hour: datetime, s: Services):
    """Arm the hour's nodes and open their pulses: the regions where every node booted at
    once, the others after their one replacement each, with the countries of the cells still
    without a node handed to another region's droplet of their network (pulse_replace).
    `config` and `plan` have no budgeted network's cell: those are armed late (pulse_late)."""
    report = await pulse_replace.arm(hour_root, config, s)
    records = pulse_fleet.load_nodes(hour_root)
    failing = pulse_replace.boot_failed(config, records)
    held = {records[name].region for name in failing}
    results: list[dict] = []
    first = pulse_replace.armed_cells(config, plan, records).values()
    await _open(s, hour, [c for c in first if c.region not in held], results)
    replaced = await pulse_replace.replace_once(hour_root, config, failing, s) if failing else []
    armed = pulse_replace.armed_cells(config, plan, pulse_fleet.load_nodes(hour_root))
    extra, handed, lost = pulse_replace.hand_off(plan, armed)
    await _open(s, hour, [c for c in armed.values() if c.region in held] + extra, results)
    found = {"replaced": replaced, "handed": handed, "lost": lost}
    return report, armed, pulse_replace.merge_opened(results), found


async def _late(hour_root: Path, hour: datetime, held: tuple, s, where) -> dict:
    """The held cells' phase (pulse_late): wait for their networks' daily runs of the hour to
    end and be stored (or GATE_LATEST), then create and arm their nodes (PULSE-LATE-START-1),
    open their pulses in their own slot, wait for them and remove each node once its runs are
    stored (pulse_late.open_and_wait). `held`: the held cells' config and plan."""
    networks = set(held[0].max_connections)
    gate = await pulse_late.wait_for_daily(s.clock, where, hour, networks)
    if gate.get("daily_still_running"):
        running = ", ".join(gate["daily_still_running"])
        at = pulse_late.GATE_LATEST.seconds // 60
        message = f"pulse hour {hour:%Y-%m-%d %H}:00 UTC: budgeted pulses at :{at}, daily runs "
        message += f"still going: {running}"
        data = {"cells": gate["daily_still_running"]}
        if storing := gate.get("daily_not_stored"):  # PULSE-GATE-1: ended, not running
            message += f"; ended, results not stored yet: {', '.join(storing)}"
            data["ended_not_stored"] = storing
        await reconnecting(s.clock, alert, s.db, hour, "pulse_budget_overlap", message, data)
    armed = await pulse_late.arm_late(hour_root, held, s)
    cells, left = armed.pop("cells"), NOTHING | {"opened": {"created": 0}}
    if cells:
        left = await pulse_late.open_and_wait(
            hour_root, hour, (armed["armed"], cells), s, held[0].max_connections
        )
    return gate | armed | left


async def _pulses(
    hour_root: Path, config, plan: HourPlan, hour: datetime, s: Services, times: tuple
) -> dict:
    """Create and arm the hour's nodes, open their pulses and remove each as it is done; a
    budgeted network's after the others' (`times`: the wait's limits and the daily campaigns;
    with a late phase the others' wait ends at the run limit)."""
    limits, where = times
    first, held = pulse_late.split(config, plan)
    report, armed, opened, found = await _arm_and_open(hour_root, *first, hour, s)
    labels = {node_name(c.network, c.region): f"{c.network}/{c.region}" for c in plan.cells}
    stalls = pulse_stall.Stalls(hour_root, hour, config, labels)
    if held[1].cells:
        limits = Deadlines(limits.runs, limits.runs)
    left = NOTHING
    if opened["created"] or opened.get("runs"):
        left = await wait_and_remove(hour_root, hour, armed, s, limits, stalls)
    if held[1].cells:  # the others' nodes still up at their deadline go now, as without one
        if busy := {name: cell for name, cell in armed.items() if name not in left["removed"]}:
            await remove_done(hour_root, busy, s)
        late_phase = await _late(hour_root, hour, held, s, where)
        armed = armed | late_phase.pop("armed")
        for key in ("replaced", "handed", "lost"):
            found[key] = found[key] + late_phase.pop(key)
        left = merge(left, late_phase)
        found["late"] = {k: v for k, v in late_phase.items() if k != "removed"}
    removed = left["removed"]
    found["stalled"] = stalls.summary()
    found["lost"] = sorted(set(found["lost"]) | set(stalls.lost()))
    names = [node_name(c.network, c.region) for c in plan.cells]
    records = pulse_fleet.load_nodes(hour_root)
    failed = [_failed(n, records) for n in names if n not in armed]
    classes = Counter(f["error_class"] or "unknown" for f in failed if "error_class" in f)
    return {
        "armed": len(armed),
        **found,
        "created": sum(1 for n in names if n in records and records[n].droplet_id),
        "create_failed": dict(sorted(classes.items())),
        "failed": failed,
        "unknown": report["unknown"],
        "opened": opened,
        **{k: v for k, v in left.items() if k != "removed"},
        "removed_when_done": len(removed),
    }


def planned_cells(config: FleetConfig, plan: HourPlan) -> list[Armed]:
    """Every planned cell as a node key, armed or not."""
    nets = config.networks
    return [
        Armed(nets[c.network].provider, nets[c.network].product, c.region, c.countries)
        for c in plan.cells
        if c.network in nets
    ]


async def retire_then_remove(
    hour_root: Path, hour: datetime, cells: list[Armed], s: Services, outcome: dict
):
    """Retire the hour's nodes, then remove their droplets: a failed retire never keeps a
    droplet up (its nodes then go offline, and the offline job retires them once the hour is
    closed). Then their runs still queued or running fail `node_removed` (`closed_at_removal`)
    and the reaper's run alerts of their nodes are acknowledged (pulse_moves)."""
    try:
        outcome["retired"] = await reconnecting(s.clock, retire_nodes, s.db, cells)
    except Exception as error:  # boundary: the removal goes on
        outcome["retire_error"] = type(error).__name__
    left = await remove_all(hour_root, s.cloud, s.clock)
    keys = [(cell.provider, cell.product, cell.region) for cell in cells]
    try:
        closed = await reconnecting(s.clock, pulse_moves.fail_removed, s.db, hour, keys)
        outcome["closed_at_removal"] = closed
        await reconnecting(s.clock, pulse_moves.acknowledge_runs, s.db, keys)
    except Exception as error:  # boundary: the reaper fails them later
        outcome["close_error"] = type(error).__name__
    return left


async def _remove_shielded(
    hour_root: Path, hour: datetime, cells: list[Armed], s: Services, outcome: dict
) -> None:
    """Retire and remove the hour's nodes to the end, a signal never interrupting it; alert on
    leftovers."""
    removal = asyncio.ensure_future(retire_then_remove(hour_root, hour, cells, s, outcome))
    while not removal.done():
        try:
            await asyncio.shield(removal)
        except asyncio.CancelledError:
            outcome["error"] = "cancelled by a signal"
    left = outcome["leftover"] = removal.result()
    if left:
        message = f"{len(left)} pulse droplets of {hour:%Y-%m-%d %H}:00 UTC are not verified gone"
        data = {"nodes": left}
        await reconnecting(s.clock, alert, s.db, hour, "pulse_teardown_failed", message, data)


def _state(outcome: dict) -> str:
    """The hour's final state (PULSE-REPLACE-1): not_opened, the orchestrator opened none;
    timed_out, a batch still had a run queued or running at the run limit; partial, cells lost
    (`lost`) or droplets not verified gone (`leftover`); else done (every run stored, or still
    waiting for the manager to store it at the store limit: `waiting_to_store`)."""
    if "skipped" in outcome["opened"]:
        return "not_opened"
    if outcome["still_open"]:
        return "timed_out"
    return "partial" if outcome["lost"] or outcome.get("leftover") else "done"


async def sweep_leftovers(
    root: Path, hour: datetime, s: Services, now: datetime
) -> tuple[int, int]:
    """The droplets under the pulse tag that may still be working for `hour` (younger than
    LEFTOVER_AGE, and not pulse_removal.finished), which the cap counts, and the leftovers still
    up after the idle others were removed (DEAD-RUN-SWEEP-3: one still alive stays, never
    alerted), with one grouped alert for the rest."""
    up = {d.id: d for tag in with_legacy([PULSE_TAG]) for d in await s.cloud.list_tag(tag)}
    ended = finished(root, f"{hour:%Y%m%dT%H}")
    old = [d for d in up.values() if now - d.created_at > LEFTOVER_AGE or d.id in ended]
    if not old:
        return len(up), 0
    watch = Watch(root, s.db, now, s.booted)  # this process has no orchestrator start
    swept = await remove_leftovers(root, old, s.cloud, s.clock, watch)
    gone = sum(1 for item in swept if item["removed"])
    alive = sum(1 for item in swept if still_alive(item))
    if alive < len(old):
        message = (
            f"pulse hour {hour:%Y-%m-%d %H}:00 UTC: {len(old) - alive} pulse droplets older than "
            f"{LEFTOVER_AGE.seconds // 60} minutes or left by an earlier hour were still up; "
            f"{gone} removed"
        )
        data = {"nodes": swept}
        await reconnecting(s.clock, alert, s.db, hour, "pulse_leftover", message, data)
    return len(up) - len(old), len(old) - gone


async def _hour_plan(inputs: HourInputs, s: Services, hour: datetime, now: datetime):
    """The hour's fleet config, plan and wheel; refused over the cap or for a bad
    `fleet.json`."""
    config = pulse_fleet.load_config(inputs.root)
    schedules = load_schedules(inputs.formulas)
    skip = await expected.aread(s.db, inputs.formulas, hour)  # low availability: no pulses
    plan = pulse_hour(schedules, hour.hour, networks=tuple(sorted(config.networks)), skip=skip)
    running, leftovers = await sweep_leftovers(inputs.root, hour, s, now)
    check_cap(plan, inputs.cap, running=running, leftovers=leftovers)
    code = current_wheel.load(current_wheel.wheels_dir(inputs.root.parent))
    return hour_config(config, plan, code), plan, code


def _limits(hour: datetime, now: datetime) -> Deadlines:
    runs = (now + HARD_STOP - REMOVE_LEAD).timestamp()
    return Deadlines(runs, max(runs, (hour + STORE_BY).timestamp()))


def _finish(outcome: dict) -> None:
    """The final state after the removal. `retired` (the nodes the final retire found not
    retired yet: those still up at the end, or a planned cell's node row an earlier hour left)
    is kept only for an hour that is not done: there it names nodes held by runs not stored."""
    if outcome["state"] == "done" and outcome["leftover"]:
        outcome["state"] = "partial"
    if outcome["state"] == "done":
        outcome.pop("retired", None)


async def run_hour(inputs: HourInputs, s: Services, now: datetime) -> dict:
    """Run one hour of on-demand pulses; returns the outcome written to `pulse.json`."""
    hour, _ = start_hour(inputs.start, now)
    try:
        config, plan, code = await _hour_plan(inputs, s, hour, now)
    except (FleetError, CapError) as error:
        await reconnecting(s.clock, hour_failed, s.db, hour, f"0 droplets created: {error}", {})
        raise
    hour_root = inputs.root / "hours" / f"{hour:%Y%m%dT%H}"
    hour_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with lock(hour_root / RUN_LOCK):  # alive while held: daily.dead_runs leaves the hour alone
        return await _run_locked(inputs, s, now, hour_root, (hour, config, plan, code))


async def _run_locked(inputs: HourInputs, s: Services, now: datetime, hour_root: Path, planned):
    """run_hour's hour, its ledger `hour_root` locked: (hour, config, plan, code) `planned`."""
    hour, config, plan, code = planned
    outcome = {"hour": hour.isoformat(), "plan": plan.to_dict(), "state": "failed"}
    outcome["code"] = code.record() if code else {"wheel": config.wheel.name}
    error = None
    try:
        where = inputs.campaigns or pulse_late.campaigns_dir(inputs.formulas)
        outcome |= await _pulses(hour_root, config, plan, hour, s, (_limits(hour, now), where))
        outcome["state"] = _state(outcome)
        await reconnecting(s.clock, hour_alerts, s.db, hour, len(plan.cells), outcome)
        await reconnecting(s.clock, pulse_stall.stall_alert, s.db, hour, outcome["stalled"])
    except asyncio.CancelledError:  # even after _state: the hour did not finish
        outcome["error"], outcome["state"] = "cancelled by a signal", "failed"
    except BaseException as caught:  # boundary: an interrupt too; re-raised after the removal
        error, outcome["error"] = caught, type(caught).__name__
    try:
        await _remove_shielded(hour_root, hour, planned_cells(config, plan), s, outcome)
        _finish(outcome)
        if outcome["state"] == "failed" and error is None:  # a signal: exit 3, so one alert
            cause = f"stopped: {outcome['error']}"
            await reconnecting(s.clock, hour_failed, s.db, hour, cause, {})
    finally:
        atomic_json(hour_root / "pulse.json", outcome)
    if error is not None:
        raise error
    return outcome


def services(root: Path) -> Services:
    """The manager's: its DigitalOcean token, the fleet's SSH key, issue_token, the orchestrator
    database (fleet.json `database_file`). Read without the fleet checks, so a refused
    `fleet.json` reaches run_hour, which opens `pulse_hour_failed`."""
    from ..onboarding.scheduler import Clock
    from ..orchestrator.db import Database
    from ..orchestrator.nodes import issue_token
    from .collector import MANAGER_ROOT
    from .do_api import DigitalOcean, file_token
    from .fanout import OpenSSHRemote

    raw = json.loads((root / "fleet.json").read_text())
    cloud = DigitalOcean(file_token(MANAGER_ROOT / ".secrets" / "do-token"))
    remote = OpenSSHRemote(root / raw["identity"], root / ".runtime", 0)
    db = Database(str(root / raw["database_file"]))
    return Services(cloud, remote, issue_token, Clock(), db, booted_at())
