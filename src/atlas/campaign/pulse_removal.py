"""PULSE-COMPACT-1: removing an hour's pulse droplets, REMOVE_CONCURRENCY at once.

Each removal is pulse_fleet's guarded path for one recorded node (pulse_fleet.retire_recorded:
its recorded id, the pulse tag, its name and project Dev Resources; then read until gone), about
12.5 s in production. One after the other, an hour's 144 droplets took about 30 minutes, so the
leftovers blocked the next hour's cap. `retire_many` runs REMOVE_CONCURRENCY of them at once
under one hold of the hour ledger's lock, with the same checks on every id and the same outcome
per node as pulse_fleet.retire (`destroyed`, `destroy_refused` or `destroy_failed`, saved once
at the end, also on a signal): a full hour goes in about ceil(144 / 16) x 12.5 s, under 2
minutes. A record left unsaved by a kill is removed again next time: its fresh GET is absent.

`remove_all` removes every recorded node of an hour not yet gone (`pending`: recorded ids only);
`remove_leftovers` removes the leftovers of finished hours found by the next hour's cap check
through the hour ledgers that record them. Only `remove_leftovers` first adopts the droplets of
the ledgers' unsure creates (a lost answer, or a create a stopped process left `requested`;
pulse_adopt: its own create's proof, never a name alone) and removes them on the guard's
own-unassigned path (pulse_fleet.remove_unassigned): they never reached Dev Resources
(PULSE-TEARDOWN-1). It runs before its hour creates any droplet, excluding every ledger's ids.

PULSE-TEARDOWN-2: `remove_all` never adopts, like the dead-run sweep (daily.dead_runs). Pulse
names carry no hour, and an hour's removal may run after the next hour has begun creating: an
unsure create of the ending hour would pass the adoption's proof with the next hour's droplet of
the same name (created after its request, the only one, not yet recorded) and remove it. A
`requested` create is listed as left over; a lost answer's droplet, if any, goes with the next
hour's leftover sweep.

DEAD-RUN-SWEEP-3 (#1516): an earlier hour's recorded droplet is not proof of a dead one: after a
reset its node may still heartbeat and run that hour's runs without the hour's process. So
`remove_leftovers` hands a recorded droplet to the guarded removal only when it is idle by the
dead-run sweep's own rule (pulse_alive.idle: no run of its hour active, and silent SILENT or its
hour ended AFTER_HOUR ago), read with one query per ledger. One still alive stays up, reported
`alive`, and is checked again by the next leftover sweep or the HH:02 dead-run sweep. A ledger
whose query fails (after the reconnect retries) is kept up whole, `alive: <error>`, and logged
once: no proof of idleness, no removal. This holds for every recorded droplet, a given-up one
(GIVEN_UP, the ledger mark) too, and one whose ledger is not named for an hour stays (its hour is
unknown). With no database (unreachable in production) only the hour's end counts, and a kept
droplet's reason says so: NO_DATABASE.

DEAD-RUN-SWEEP-4 (#1517): a run stuck active (pulse_alive.STUCK_AFTER) keeps no droplet; a
droplet's entry lists its node's stuck runs as `stuck`.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from ..onboarding.files import lock
from ..orchestrator.db import reconnecting
from . import pulse_adopt, pulse_alive, pulse_fleet
from .contracts import PULSE_PROJECT_NAME
from .pulse_alive import Watch

REMOVE_CONCURRENCY = 16  # guarded removals at once (each a few API calls, about 12.5 s)
LEDGER_HOURS = 48  # the newest hour ledgers searched for a leftover's record
# A record in one of these, or with the guard's ledger mark (its assignment failed), ended its
# droplet's work: a young droplet it holds is a leftover too.
GIVEN_UP = frozenset({"destroy_refused", "destroy_failed", "boot_failed", "start_failed"})
NO_DATABASE = "alive: hour-ended rule only, no database"  # kept: no node could be read
LOG = logging.getLogger(__name__)


async def retire_many(root: Path, names, cloud, clock) -> dict[str, str | None]:
    """Remove the recorded nodes `names` of a ledger through the guarded path, at most
    REMOVE_CONCURRENCY at once; returns each name's reason it is not verified gone (None: gone).
    A refusal or an error of one never stops the others; the lock held elsewhere, an unreadable
    ledger or a failed project lookup is each node's reason, so the caller still alerts."""
    names = sorted(set(names))
    if not names:
        return {}
    try:
        with lock(root / ".lock"):
            return await _retire_locked(root, names, cloud, clock)
    except Exception as error:  # boundary: reported per node, the caller goes on
        return dict.fromkeys(names, type(error).__name__)


async def _retire_locked(root: Path, names: list[str], cloud, clock) -> dict[str, str | None]:
    """retire_many under the hour ledger's lock."""
    records = pulse_fleet.load_nodes(root)
    project_id = await cloud.project_id(PULSE_PROJECT_NAME)
    gate = asyncio.Semaphore(REMOVE_CONCURRENCY)

    async def one(name: str) -> tuple[str, str | None]:
        async with gate:
            args = (root, records, name, project_id, cloud, clock)
            return name, await pulse_fleet.retire_recorded(*args)

    try:
        return dict(await asyncio.gather(*(one(name) for name in names)))
    finally:
        pulse_fleet.save_nodes(root, records)


async def adopt_unsure(hour_root: Path, cloud, exclude=frozenset()) -> list[dict]:
    """The ledger's unsure creates (pulse_adopt.unsure): adopt each one's droplet (none of the
    ids in `exclude` or the ledger) and remove it on the own-unassigned path, under the hour
    ledger's lock. A `requested` one without a droplet stays unresolved, left over; a lost
    answer's without one made none. Only the leftover sweep calls it, before its hour creates
    any droplet (PULSE-TEARDOWN-2)."""
    with lock(hour_root / ".lock"):
        records = pulse_fleet.load_nodes(hour_root)
        unsure = {n: r for n, r in records.items() if pulse_adopt.unsure(r)}
        if not unsure:
            return []
        recorded = {r.droplet_id for r in records.values() if r.droplet_id}
        found = await pulse_adopt.adopt(cloud, unsure, set(exclude) | recorded)
        for name, droplet in found.items():
            records[name].droplet_id = droplet.id
        pulse_fleet.save_nodes(hour_root, records)
        if found:
            LOG.warning("pulse droplets of unsure creates adopted: %s", ", ".join(sorted(found)))
            ids = {droplet.id: name for name, droplet in found.items()}
            await pulse_fleet.remove_unassigned(hour_root, records, ids, cloud)
    return [
        {"name": name, "id": None, "reason": "in-flight create: not found"}
        for name in sorted(unsure)
        if name not in found and records[name].status == "requested"
    ]


def recovered(records: dict) -> list[dict]:
    """The records whose droplet the guard recovered from our project Atlas into Dev Resources
    before removing it (scope._recover, PULSE-TEARDOWN-3): name, id and the project it was in."""
    return [
        {"name": name, "id": r.droplet_id, "from": r.error_detail["assign_recovered_from"]}
        for name, r in sorted(records.items())
        if (r.error_detail or {}).get("assign_recovered_at")
    ]


def pending(hour_root: Path) -> list[str]:
    """The ledger's recorded nodes not destroyed: the only ones an hour's removal and the
    dead-run sweep remove; never an unsure create (PULSE-TEARDOWN-2)."""
    records = pulse_fleet.load_nodes(hour_root)
    return [name for name, r in records.items() if r.droplet_id and r.status != "destroyed"]


async def remove_all(hour_root: Path, cloud, clock) -> list[dict]:
    """Retire every recorded node not yet gone (`pending`, by its recorded id through the
    guarded path); returns those not verified gone, and each `requested` create, never taken
    by a name here (PULSE-TEARDOWN-2): the next hour's leftover sweep adopts them."""
    reasons = await retire_many(hour_root, pending(hour_root), cloud, clock)  # parallel, guarded
    records = pulse_fleet.load_nodes(hour_root)
    left = [
        {"name": name, "id": None, "reason": "in-flight create: left to the next hour's sweep"}
        for name, record in sorted(records.items())
        if pulse_adopt.unsure(record) and record.status == "requested"
    ]
    return left + [
        {"name": name, "id": records[name].droplet_id, "reason": reason}
        for name, reason in sorted(reasons.items())
        if reason
    ]


def hour_roots(root: Path) -> list[Path]:
    """The newest LEDGER_HOURS hour ledgers of the pulse root `root`, oldest first."""
    return sorted((root / "hours").glob("*T*"))[-LEDGER_HOURS:]


def _ledgers(root: Path) -> dict[str, tuple[Path, str, bool]]:
    """Each droplet id the newest hour ledgers record: its hour root, node name and whether its
    record gave it up (GIVEN_UP, or the ledger mark)."""
    found = {}
    for hour_root in hour_roots(root):
        try:
            records = pulse_fleet.load_nodes(hour_root)
        except (OSError, ValueError, TypeError, KeyError):  # corrupt: never blocks the hour
            continue
        for name, record in records.items():
            if record.droplet_id:
                dead = record.status in GIVEN_UP or bool(record.assign_failed_at)
                found[record.droplet_id] = (hour_root, name, dead)
    return found


def finished(root: Path, hour: str) -> set[str]:
    """The droplet ids no running hour can still use (PULSE-TEARDOWN-1): recorded by the ledger
    of an hour before `hour` (YYYYMMDDTHH; its job ended by STORE_BY, or a reset killed it before
    its removal), or given up by their record in any ledger."""
    return {
        rid for rid, (hour_root, _, dead) in _ledgers(root).items() if dead or hour_root.name < hour
    }


def _always_on(root: Path) -> set[str] | None:
    """The ids the pulse root's own ledger records (the always-on fleet's, pulse_fleet); None
    when it cannot be read: then nothing is adopted."""
    try:
        return {r.droplet_id for r in pulse_fleet.load_nodes(root).values() if r.droplet_id}
    except (OSError, ValueError, TypeError, KeyError):
        return None


async def _adopt_ledgers(root: Path, cloud, exclude: set[str]) -> None:
    """adopt_unsure in each of the newest hour ledgers; a held lock or an error skips one."""
    for hour_root in hour_roots(root):
        try:
            await adopt_unsure(hour_root, cloud, exclude)
        except Exception as error:  # boundary: never blocks the hour; listed if still up
            LOG.warning("pulse ledger %s not adopted: %s", hour_root.name, type(error).__name__)


async def _idle_only(watch: Watch, hour_root: Path, names: list[str], clock):
    """The ledger's named droplets that may go (pulse_alive.split), each other's reason (`alive`,
    `NO_DATABASE` when only the hour's end could be read, or the whole ledger `alive: <error>`
    when its liveness could not be read), and the stuck runs (pulse_alive.split)."""
    try:
        found = await reconnecting(clock, pulse_alive.split, watch, hour_root, names)
    except Exception as error:  # boundary: no proof of idleness, nothing of it goes
        kind = type(error).__name__
        LOG.warning("pulse ledger %s kept up: liveness not read (%s)", hour_root.name, kind)
        return [], dict.fromkeys(names, f"alive: {kind}"), {}
    may_go, alive, stuck = found
    if alive:
        LOG.info("pulse ledger %s: still alive, left up: %s", hour_root.name, ", ".join(alive))
    return may_go, dict.fromkeys(alive, "alive" if watch.db is not None else NO_DATABASE), stuck


async def remove_leftovers(root: Path, old: list, cloud, clock, watch: Watch) -> list[dict]:
    """Remove the leftover droplets `old` through the hour ledgers of the pulse root that record
    them (the guarded path, in parallel), only those idle by `watch` (pulse_alive); one entry
    per droplet: removed, or why not (`alive`: still working, left up). A droplet no ledger
    records may be an unsure create's: the ledgers adopt theirs first."""
    ledgers = _ledgers(root)
    always_on = _always_on(root)
    if always_on is not None and any(droplet.id not in ledgers for droplet in old):
        await _adopt_ledgers(root, cloud, set(ledgers) | always_on)
        ledgers = _ledgers(root)
    by_root: dict[Path, dict[str, str]] = {}
    for droplet in old:
        if droplet.id in ledgers:
            hour_root, name, _ = ledgers[droplet.id]
            by_root.setdefault(hour_root, {})[name] = droplet.id
    reasons, stuck, moved = {}, {}, {}
    for hour_root, names in sorted(by_root.items()):
        may_go, kept, runs = await _idle_only(watch, hour_root, sorted(names), clock)
        removed = await retire_many(hour_root, may_go, cloud, clock)
        for name, reason in (kept | removed).items():
            reasons[names[name]] = reason
        stuck |= {names[name]: list(of) for name, of in runs.items()}
        mine = {name: r for name, r in pulse_fleet.load_nodes(hour_root).items() if name in may_go}
        moved |= {item["id"]: item["from"] for item in recovered(mine)}
    return [
        {"name": d.name, "id": d.id, "created_at": d.created_at.isoformat()}
        | {"removed": d.id in reasons and not reasons[d.id]}
        | {"reason": reasons[d.id] if d.id in reasons else "in no hour ledger"}
        | ({"stuck": stuck[d.id]} if d.id in stuck else {})
        | ({"recovered_from": moved[d.id]} if d.id in moved else {})
        for d in sorted(old, key=lambda d: d.name)
    ]


def still_alive(item: dict) -> bool:
    """A remove_leftovers entry left up because its droplet may still be working."""
    return (item["reason"] or "").startswith("alive")
