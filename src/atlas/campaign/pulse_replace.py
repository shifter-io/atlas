"""PULSE-REPLACE-1: arming an hour's pulse droplets, with one replacement for a droplet that never
boots or never starts.

A droplet ends `boot_failed` when it never became active or never answered SSH within the pulse
fleet's limits, `start_failed` when pushing or starting its node failed (PULSE-STARTFAIL-1: on
2026-11-19 one such droplet stayed up 54 minutes, until the hour's final removal, and its cell
had no pulses). Such a node is replaced once, at once: its droplet is removed through the
guarded path (pulse_removal.retire_many) and the pulse fleet creates and arms one new droplet for
the same cell (`Fleet.reconcile` for that cell only: the same create, project and arming
checks; one for one, so the hour's cap still holds); a replacement that fails too is removed at
once, never kept up to the end of the hour. The ledger record of the cell then counts
two `attempts`; the hour's `replaced` lists the old droplet, the reason and whether the new one
armed. A replacement that fails too, or an old droplet not verified gone, leaves the cell
without a node: `hand_off` gives its countries to the armed droplet of the same network with the
fewest countries in another region (its runs go from there, in those countries' batches; the
pulse evaluator then counts them in the countries' own region). `handed` lists each such cell
and its helper; a cell whose network has no armed droplet at all is lost.

A pulse batch is one per country, target and hour, shared by every network of the country's
region, and a run must start within batch.start_grace_seconds of its batch, so a replacement
armed minutes later would find its region's batches already run. The hour therefore opens in
two steps (campaign.pulse_ondemand): first the regions where no droplet failed to boot, then,
after the replacements, the regions that had one (their other droplets wait those 2 to 3
minutes), together with the handed-off countries. `opened` merges the two open_hour results.

PULSE-OPEN-1: a node not armed ARM_LIMIT after SSH-ready (normally 3 to 11 s; on 2026-12-06 one
took 234 s and held the whole hour back) is start_failed too (`ArmTimeout`, pulse_start): its
push is stopped, it gets the PULSE-ARM-1 heartbeat wait (one that heartbeats is armed, never
removed), then it goes this same path; its `replaced` entry reads `arm_limit`, with `arm_s`. The
limit holds for every arming pass of the hour (`arm`): the first, a replacement's, the late
phase's (pulse_late) and a stalled node's replacement (pulse_stall).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path

from ..daily.planner import HourPlan
from ..onboarding.files import lock
from ..orchestrator.db import reconnecting
from ..orchestrator.pulse_hour import Armed, heartbeat_since
from . import pulse_fleet
from .pulse_fleet import Fleet, FleetClients, FleetConfig, node_name
from .pulse_removal import retire_many
from .pulse_start import ArmTimeout

REPLACEABLE = frozenset({"boot_failed", "start_failed"})  # never booted, or never started
ARM_LIMIT = 120.0  # seconds from a node's SSH-ready to armed, else start_failed (PULSE-OPEN-1)


async def arm(hour_root: Path, config: FleetConfig, s) -> dict:
    """One pulse fleet pass for `config`'s cells under the hour ledger's lock; its report. A
    start whose SSH failed is confirmed by the node's heartbeat in the hour's database
    (pulse_start, PULSE-ARM-1)."""

    async def beats(node_id: int, since: datetime) -> bool:
        return await reconnecting(s.clock, heartbeat_since, s.db, node_id, since)

    with lock(hour_root / ".lock"):
        clients = FleetClients(s.cloud, s.remote, s.issuer, s.clock, beats, ARM_LIMIT)
        return await Fleet(hour_root, config, clients).reconcile()


def armed_cells(config: FleetConfig, plan: HourPlan, records: dict) -> dict[str, Armed]:
    """The cells whose node was armed, by node name, as open_hour takes them."""
    armed = {}
    for cell in plan.cells:
        name = node_name(cell.network, cell.region)
        record = records.get(name)
        if record is not None and record.status == "armed":
            network = config.networks[cell.network]
            armed[name] = Armed(network.provider, network.product, cell.region, cell.countries)
    return armed


def boot_failed(config: FleetConfig, records: dict) -> list[str]:
    """The names of the cells' nodes that never booted or never started (REPLACEABLE)."""
    names = [node_name(network, region) for network, region in config.cells or ()]
    return [name for name in names if name in records and records[name].status in REPLACEABLE]


async def replace_once(hour_root: Path, config: FleetConfig, names: list[str], s) -> list[dict]:
    """Remove each named node's droplet (guarded) and arm one new droplet for its cell; one
    entry per name: the old droplet, the reason, whether it was removed and the new one armed.
    A failed replacement costs only its own cells (lost), never the hour."""
    old = pulse_fleet.load_nodes(hour_root)
    reasons = await retire_many(hour_root, names, s.cloud, s.clock)
    gone = {name for name in names if reasons.get(name) is None}
    cells = tuple(cell for cell in config.cells or () if node_name(*cell) in gone)
    error = None
    if cells:
        regions = tuple(sorted({region for _, region in cells}))
        try:
            await arm(hour_root, replace(config, cells=cells, regions=regions), s)
        except Exception as caught:  # boundary: the other regions' pulses go on
            error = type(caught).__name__
    records = pulse_fleet.load_nodes(hour_root)
    again = sorted(name for name in gone if records[name].status in REPLACEABLE)
    if again:  # the replacement failed too: no use keeping it up to the end of the hour
        await retire_many(hour_root, again, s.cloud, s.clock)
        records = pulse_fleet.load_nodes(hour_root)
    return [
        {"name": name, "old_id": old[name].droplet_id}
        | _reason(old[name])
        | {"removed": name in gone, "armed": name in gone and records[name].status == "armed"}
        | ({"error": error} if error and name in gone else {})
        for name in sorted(names)
    ]


def _reason(record) -> dict:
    """Why a node is replaced: its status, or `arm_limit` with its seconds (PULSE-OPEN-1)."""
    if record.error_class == ArmTimeout.__name__:
        return {"reason": "arm_limit", "arm_s": (record.error_detail or {}).get("arm_s")}
    return {"reason": record.status}


def merge_opened(results: list[dict]) -> dict:
    """The open_hour results of the hour's steps as one; {"created": 0} when none opened."""
    if not results:
        return {"created": 0}
    done = [r for r in results if "skipped" not in r]
    if not done:
        return results[0]
    return {
        "targets": sorted({t for r in done for t in r["targets"]}),
        "created": sum(r["created"] for r in done),
        "runs": sum(r["runs"] for r in done),
        "not_hourly": done[0]["not_hourly"],
    }


def hand_off(plan: HourPlan, armed: dict[str, Armed]) -> tuple[list[Armed], list[dict], list[str]]:
    """Each planned cell without an armed node, handed to the armed node of the same network
    with the fewest countries (counting those handed already): the cells to open for the
    helpers, the `handed` entries and the cells still lost ("network/region")."""
    load: dict[str, int] = {}
    helpers: dict[str, list[tuple[str, str]]] = {}
    for cell in plan.cells:
        name = node_name(cell.network, cell.region)
        if name in armed:
            load[name] = len(cell.countries)
            helpers.setdefault(cell.network, []).append((name, cell.region))
    cells, handed, lost = [], [], []
    for cell in plan.cells:
        label = f"{cell.network}/{cell.region}"
        if node_name(cell.network, cell.region) in armed:
            continue
        if not helpers.get(cell.network):
            lost.append(label)
            continue
        name, region = min(helpers[cell.network], key=lambda h: (load[h[0]], h[1]))
        load[name] += len(cell.countries)
        cells.append(replace(armed[name], countries=cell.countries))
        handed.append({"cell": label, "to": f"{cell.network}/{region}"})
    return cells, handed, sorted(lost)
