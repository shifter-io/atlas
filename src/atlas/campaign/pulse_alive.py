"""DEAD-RUN-SWEEP-2 (#1514) and DEAD-RUN-SWEEP-3 (#1516): whether a recorded droplet whose hour's
process is gone may be removed, or is still alive.

A free lock (or an earlier hour's ledger) proves a process dead, not its droplets: a pulse hour's
nodes heartbeat to the orchestrator and run its runs without their hour's process (reset 17, 4
Dec). So a recorded droplet may go only when both hold (`idle`):
- no run of it is active: none of its node's runs of the hour's batches (scheduled_for in the
  hour; node rows are shared by every hour of a cell) is queued, running or uploading;
- it is idle: its last sign of life is at least SILENT old, or its hour ended at least
  AFTER_HOUR ago. The last sign of life is the latest of its node's last heartbeat, its creation
  (`requested_at`; a beat older than it is an earlier droplet's: this one never registered) and
  our own start (the manager's boot and, where known, the orchestrator's start): while we were
  down no node could heartbeat, so a check right after a start never takes that silence for death.
A pulse droplet's node is the orchestrator's own key, (provider, product, region), its network
read from the pulse root's fleet.json; one query per hour reads them all (`lives`). A droplet
with no such key (a network not in fleet.json, or no database) is idle only by its hour's end.

DEAD-RUN-SWEEP-4 (#1517): a run stuck active (a `queued` run no node ever picks up) would keep
its droplet for ever. An active run stops keeping it once its hour ended at least STUCK_AFTER
ago and it shows no progress for SILENT (its last progress, else its start; a run that never
started has neither): a run still reporting progress always keeps it. The hour's end is the
reference, not the run's start (a `queued` run never starts). Such a run is `stuck`: `lives`
returns it (one query still), `split` reports it per droplet and logs one warning per ledger;
the sweep never changes a run's status (the reaper's job). The heartbeat counts only during the
hour and its AFTER_HOUR, as before: node rows are shared by every hour of a cell, so after that
the next hour's droplet beats on the same row.

Two callers: the orchestrator's dead-run sweep (daily.dead_runs, at its start and HH:02) and the
next hour's leftover sweep (pulse_removal.remove_leftovers, from pulse_ondemand at HH:57).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..orchestrator.sqlrows import _rows
from . import pulse_fleet
from .contracts import DropletRecord

HOUR = timedelta(hours=1)
SILENT = timedelta(minutes=10)  # a droplet silent this long (or created this long ago) is idle
AFTER_HOUR = timedelta(minutes=15)  # its hour ended this long ago: idle (uploads are done)
# An active run of an hour that ended this long ago, silent SILENT, keeps no droplet: AFTER_HOUR
# plus a 30-minute margin over the upload window (a node retries until the end of the run's hour
# and at least 10 minutes after its first try, INGEST-HANG-2).
STUCK_AFTER = timedelta(minutes=45)
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Watch:
    """What the rule reads: the pulse root (fleet.json), the orchestrator's pool (None: no
    droplet's node is known), the time now, the manager's boot time and the orchestrator
    process's start (each None when unknown)."""

    pulse: Path
    db: Any
    now: datetime
    booted: datetime | None = None
    started: datetime | None = None


@dataclass(frozen=True)
class Life:
    """A droplet's node as the orchestrator knows it: its last heartbeat, how many of the
    hour's runs on it are still queued, running or uploading (and not stuck), whether it
    heartbeats to us at all (a daily worker never does), and its stuck runs (STUCK_AFTER)."""

    beat: datetime | None = None
    active: int = 0
    beats: bool = True
    stuck: tuple[dict, ...] = ()


Key = tuple[str, str, str]  # a node's (provider, product, region slug)
NEVER = Life(beats=False)  # a daily worker: never registers, never runs an orchestrator run
RUN = (
    "json_build_object('batch_id',q.batch_id,'product_id',q.product_id,'status',q.status,"
    "'scheduled_for',q.scheduled_for,'last_progress_at',q.last_progress_at)"
)
LIVES = (
    "SELECT w.provider,w.product,w.region,n.last_heartbeat AS beat,a.active,a.stuck "
    "FROM unnest(%(providers)s::text[],%(products)s::text[],%(regions)s::text[]) "
    "w(provider,product,region) JOIN runner_regions r ON r.slug=w.region JOIN nodes n "
    "ON n.region_id=r.region_id AND n.provider=w.provider AND n.product=w.product "
    "CROSS JOIN LATERAL (SELECT count(*) FILTER (WHERE NOT q.stuck) AS active,"
    f"coalesce(json_agg({RUN} ORDER BY q.batch_id,q.product_id) FILTER (WHERE q.stuck),"
    "'[]') AS stuck FROM (SELECT br.batch_id,br.product_id,br.status,b.scheduled_for,"
    "br.last_progress_at,(%(late)s AND coalesce(br.last_progress_at,br.started_at,"
    "'-infinity')<%(quiet)s) AS stuck FROM batch_runs br JOIN test_batches b "
    "ON b.batch_id=br.batch_id WHERE br.node_id=n.node_id "
    "AND br.status IN ('queued','running','uploading') "
    "AND b.scheduled_for>=%(hour)s AND b.scheduled_for<%(end)s) q) a"
)


def booted_at(stat: Path = Path("/proc/stat")) -> datetime | None:
    """The manager's boot time (`btime` of /proc/stat); None where it cannot be read."""
    try:
        lines = stat.read_text().splitlines()
        stamps = [int(line.split()[1]) for line in lines if line.startswith("btime ")]
    except (OSError, ValueError, IndexError):
        return None
    return datetime.fromtimestamp(stamps[0], UTC) if stamps else None


def _moment(stamp: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp).astimezone(UTC) if stamp else None
    except ValueError:
        return None


def idle(w: Watch, record: DropletRecord, life: Life | None, ended: datetime) -> bool:
    """Whether a dead run's droplet may go: no run of it active, and silent for SILENT since its
    creation and its node's last heartbeat, or its hour ended AFTER_HOUR ago. `life` None: no
    node is known for it (no key), so only its hour's end counts."""
    if life is not None and life.active:
        return False
    if ended + AFTER_HOUR <= w.now:
        return True
    created = _moment(record.requested_at)
    if life is None or created is None:
        return False
    ours = (w.booted, w.started) if life.beats else ()  # no beat could reach us before
    signs = (created, life.beat, *ours)
    return max(t for t in signs if t is not None) + SILENT <= w.now


def keys(pulse: Path, records: dict[str, DropletRecord], names: list[str]) -> dict[str, Key]:
    """The node key of each named pulse droplet whose network fleet.json names."""
    try:
        networks = pulse_fleet.load_config(pulse).networks
    except (OSError, ValueError, KeyError, TypeError):  # no fleet: no node is known
        return {}
    found = {}
    for name in names:
        network = networks.get(records[name].network)
        if network is not None:
            found[name] = (network.provider, network.product, records[name].region)
    return found


async def lives(db, wanted: set[Key], hour: datetime, now: datetime) -> dict[Key, Life]:
    """Each key's node row (one query): its last heartbeat, its active runs of the hour that
    are not stuck at `now`, and the stuck ones (the hour ended STUCK_AFTER ago, no progress
    for SILENT)."""
    if db is None or not wanted:
        return {}
    ordered = sorted(wanted)
    late = hour + HOUR + STUCK_AFTER <= now  # the same for every run of the hour
    params: dict[str, Any] = {"hour": hour, "end": hour + HOUR, "late": late}
    params["quiet"] = now - SILENT  # no progress since: silent
    for index, part in enumerate(("providers", "products", "regions")):
        params[part] = [key[index] for key in ordered]
    async with db.connection() as conn:
        rows = await _rows(conn, LIVES, params)
    found = {}
    for r in rows:
        life = Life(r["beat"], r["active"], True, tuple(r["stuck"]))
        found[(r["provider"], r["product"], r["region"])] = life
    return found


Stuck = dict[str, tuple[dict, ...]]  # a droplet's name: its node's stuck runs of the hour


async def split(w: Watch, hour_root: Path, up: list[str]) -> tuple[list[str], list[str], Stuck]:
    """The hour ledger's droplets `up` that may go and those still alive (`idle`), each by its
    node: one with a key but no node row never registered; one without a key (or no database)
    has no node known. A ledger not named for an hour: its hour is unknown, nothing goes. Also
    the stuck runs that no longer keep a droplet, logged once per ledger as a warning."""
    try:
        hour = datetime.strptime(hour_root.name, "%Y%m%dT%H").replace(tzinfo=UTC)
    except ValueError:
        return [], sorted(up), {}
    records = pulse_fleet.load_nodes(hour_root)
    found = keys(w.pulse, records, up) if w.db is not None else {}
    known = await lives(w.db, set(found.values()), hour, w.now)
    may_go, alive, stuck = [], [], {}
    for name in up:
        life = known.get(found[name], Life()) if name in found else None  # no row: never beat
        (may_go if idle(w, records[name], life, hour + HOUR) else alive).append(name)
        if life is not None and life.stuck:
            stuck[name] = life.stuck
    if stuck:
        runs = [f"{name}: {run}" for name, runs_of in sorted(stuck.items()) for run in runs_of]
        message = "; ".join(runs)
        LOG.warning("pulse hour %s: stuck runs keep no droplet: %s", hour_root.name, message)
    return may_go, sorted(alive), stuck
