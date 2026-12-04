"""DEAD-RUN-SWEEP-1 (#1429): the droplets of a run whose process died (a reset of the manager)
are removed at the orchestrator's start and every hour, not left up for hours.

A daily run (`daily hour`, daily.runner) holds RUN_LOCK in its root and an hour of on-demand
pulses (`daily pulse-hour`, campaign.pulse_ondemand) in its ledger for as long as the process
lives; the kernel frees it when the process dies. The orchestrator's job `dead_runs` (at its
start, so after a boot, and at HH:02) takes that lock first and leaves a run whose lock is held,
or whose lock file is younger than LOCK_SETTLE (a run taking it), alone: the live run is never
read past it. With the lock taken:

- a daily run of the last LOOKBACK that is not known clean (its `daily.json` or its last sweep
  found nothing left) goes through the runner's own clean-up (runner.clean_up: an in-flight
  create taken by its exact name under the hour tag, then every recorded worker through
  scope.guarded_delete on the run's own spec and ledger, RETIRE_BATCH at once, and checked
  gone); the result is written to `<root>/dead-run.json`. A root an older runner wrote (no lock
  file) counts as dead only once its hour has passed and the manager booted after it began;
- a pulse hour ledger (pulse_removal.hour_roots) with a recorded node not destroyed goes
  through pulse_removal.retire_many (the guarded path, 16 at once). It never adopts an unsure
  create: pulse names carry no hour, so a later hour's droplet of the same name would pass the
  adoption's proof; the next hour's leftover sweep (pulse_ondemand) adopts them, excluding every
  ledger's ids before that hour creates its own. A ledger without the lock file is left to that
  sweep too, as before.

DEAD-RUN-SWEEP-2 (#1514): a free lock proves the process dead, not its droplets: a pulse hour's
nodes heartbeat to the orchestrator and run its runs without their hour's process (reset 17, 4
Dec). So a recorded droplet is handed to the removal only when both hold (`_idle`):
- no run of it is active: none of its node's runs of the hour's batches (scheduled_for in the
  hour; node rows are shared by every hour of a cell) is queued, running or uploading;
- it is idle: its last sign of life is at least SILENT old, or its hour ended at least
  AFTER_HOUR ago. The last sign of life is the latest of its node's last heartbeat, its creation
  (`requested_at`; a beat older than it is an earlier droplet's: this one never registered) and
  our own start (the manager's boot and the orchestrator's start; Sweep.started): while we were
  down no node could heartbeat, so a sweep at the start never takes that silence for death.
A pulse droplet's node is the orchestrator's own key, (provider, product, region), its network
read from the pulse root's fleet.json; one query per hour reads them all (`_lives`). A droplet
with no such key (a network not in fleet.json, or no database) is idle only by its hour's end.
A daily run's workers never register (campaign workers, no `atlas node`): no run, no heartbeat,
so only their creation or the hour's end counts (not our start), and since its clean-up is
whole, the run is cleaned up only once every worker up is idle. What stays is reported `alive`
(the job result and a daily run's dead-run.json), never alerted, and checked again by the next
sweep.

`dead_sids` gives the droplet check (verify_cloud) the runs that are dead by the same rule, so
it pages for their workers soon after their hour, not at the age limit.

A run with more than RUN_CAP droplets up is refused whole (a broken ledger, not a reset). Nothing
is deleted by a tag alone; what the guard refuses stays up, its record `destroy_refused`. A run
with droplets refused or not verified gone opens the major alert `dead_run_leftover`, one per
run; every report (names and counts, no address) is in the job's result.
"""

from __future__ import annotations

import logging
import re
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..campaign import pulse_fleet, pulse_removal
from ..campaign.contracts import CAMPAIGN_ID_RE, CampaignSpec, DropletRecord, short_id
from ..campaign.manager_pulse import PULSE_ROOT
from ..campaign.tick import load_hour, load_spec
from ..onboarding.files import atomic_json, lock, read_json
from ..onboarding.scheduler import Clock
from ..orchestrator.events import raise_alert
from ..orchestrator.sqlrows import _rows
from . import runner
from .runner import RUN_LOCK

LOOKBACK = timedelta(days=2)  # the daily roots searched, by the hour in their name
HOUR = timedelta(hours=1)
SILENT = timedelta(minutes=10)  # a droplet silent this long (or created this long ago) is idle
AFTER_HOUR = timedelta(minutes=15)  # its hour ended this long ago: idle (uploads are done)
LOCK_SETTLE = 60.0  # seconds: a younger lock file may be one a starting run is about to take
DAILY, PULSE = "daily run", "pulse hour"  # the reports' labels
RUN_CAP = 200  # more droplets up than any hour plans (18 networks x 8 regions = 144)
KIND = "dead_run_leftover"
REPORT = "dead-run.json"
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Sweep:
    """The daily runs' folder (beside the template), the pulse root, the cloud client and its
    clock, the time now and the manager's boot time (None when unknown)."""

    daily: Path
    pulse: Path
    cloud: Any
    clock: Any
    now: datetime
    booted: datetime | None = None
    db: Any = None  # the orchestrator's pool; None: no droplet's node is known
    started: datetime | None = None  # the orchestrator process's start


@dataclass(frozen=True)
class Life:
    """A droplet's node as the orchestrator knows it: its last heartbeat, how many of the
    hour's runs on it are still queued, running or uploading, and whether it heartbeats to us
    at all (a daily worker never does)."""

    beat: datetime | None = None
    active: int = 0
    beats: bool = True


Key = tuple[str, str, str]  # a node's (provider, product, region slug)
NEVER = Life(beats=False)  # a daily worker: never registers, never runs an orchestrator run
LIVES = (
    "SELECT w.provider,w.product,w.region,n.last_heartbeat AS beat,"
    "(SELECT count(*) FROM batch_runs br JOIN test_batches b ON b.batch_id=br.batch_id "
    "WHERE br.node_id=n.node_id AND br.status IN ('queued','running','uploading') "
    "AND b.scheduled_for>=%(hour)s AND b.scheduled_for<%(end)s) AS active "
    "FROM unnest(%(providers)s::text[],%(products)s::text[],%(regions)s::text[]) "
    "w(provider,product,region) JOIN runner_regions r ON r.slug=w.region JOIN nodes n "
    "ON n.region_id=r.region_id AND n.provider=w.provider AND n.product=w.product"
)


def booted_at(stat: Path = Path("/proc/stat")) -> datetime | None:
    """The manager's boot time (`btime` of /proc/stat); None where it cannot be read."""
    try:
        lines = stat.read_text().splitlines()
        stamps = [int(line.split()[1]) for line in lines if line.startswith("btime ")]
    except (OSError, ValueError, IndexError):
        return None
    return datetime.fromtimestamp(stamps[0], UTC) if stamps else None


def _report(run: str, removed=(), refused=(), left=(), **extra) -> dict:
    """What a sweep did to one run: the droplets removed and refused (names), those not
    verified gone (ids for a daily run, names for a pulse hour), and why it stopped, if so."""
    lists = {"removed": removed, "refused": refused, "left": left}
    return {"run": run} | {key: sorted(value) for key, value in lists.items()} | extra


def _moment(stamp: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp).astimezone(UTC) if stamp else None
    except ValueError:
        return None


def _idle(s: Sweep, record: DropletRecord, life: Life | None, ended: datetime) -> bool:
    """Whether a dead run's droplet may go: no run of it active, and silent for SILENT since its
    creation and its node's last heartbeat, or its hour ended AFTER_HOUR ago. `life` None: no
    node is known for it (no key), so only its hour's end counts."""
    if life is not None and life.active:
        return False
    if ended + AFTER_HOUR <= s.now:
        return True
    created = _moment(record.requested_at)
    if life is None or created is None:
        return False
    ours = (s.booted, s.started) if life.beats else ()  # no beat could reach us before
    signs = (created, life.beat, *ours)
    return max(t for t in signs if t is not None) + SILENT <= s.now


def _keys(pulse: Path, records: dict[str, DropletRecord], names: list[str]) -> dict[str, Key]:
    """The node key of each named pulse droplet whose network fleet.json names."""
    try:
        networks = pulse_fleet.load_config(pulse).networks
    except (OSError, ValueError, KeyError, TypeError):  # no fleet: no node is known
        return {}
    keys = {}
    for name in names:
        network = networks.get(records[name].network)
        if network is not None:
            keys[name] = (network.provider, network.product, records[name].region)
    return keys


async def _lives(db, keys: set[Key], hour: datetime) -> dict[Key, Life]:
    """Each key's node row (one query): its last heartbeat and its active runs of the hour."""
    if db is None or not keys:
        return {}
    ordered = sorted(keys)
    params: dict[str, Any] = {"hour": hour, "end": hour + HOUR}
    for index, part in enumerate(("providers", "products", "regions")):
        params[part] = [key[index] for key in ordered]
    async with db.connection() as conn:
        rows = await _rows(conn, LIVES, params)
    return {(r["provider"], r["product"], r["region"]): Life(r["beat"], r["active"]) for r in rows}


def _known_clean(root: Path) -> bool:
    """The run's own end (`daily.json`) or its last sweep found none of its workers up (nor
    left any up as alive)."""
    for name, key in (("daily.json", "leftover"), (REPORT, "left")):
        try:
            data = read_json(root / name)
            if data.get(key) == [] and not data.get("alive"):
                return True
        except (OSError, ValueError, AttributeError):
            continue
    return False


def _daily_roots(s: Sweep) -> list[Path]:
    since = f"{s.now - LOOKBACK:%Y%m%dt%H}"
    return [
        path
        for path in sorted(s.daily.glob("*z-*"))
        if re.fullmatch(CAMPAIGN_ID_RE, path.name) and path.name >= since
        if path.is_dir() and not path.is_symlink() and not _known_clean(path)
    ]


def _settled(path: Path, now: datetime) -> bool:
    """The lock file exists and is at least LOCK_SETTLE old."""
    try:
        return now.timestamp() - path.stat().st_mtime >= LOCK_SETTLE
    except OSError:
        return False


def _may_be_dead(s: Sweep, root: Path, spec: CampaignSpec) -> bool:
    """Its lock file has settled (the caller then takes the lock), or, an older runner's root
    without one, its hour has passed and the manager booted after it began."""
    if (root / RUN_LOCK).exists():
        return _settled(root / RUN_LOCK, s.now)
    passed = datetime.fromisoformat(spec.starts_at) + HOUR <= s.now
    return passed and s.booted is not None and s.booted > datetime.fromisoformat(spec.created_at)


def _held(path: Path) -> bool:
    """Whether a live process holds the existing lock file `path` (probed, never kept)."""
    try:
        with lock(path):
            return False
    except ValueError:
        return True


def dead_sids(daily: Path, now: datetime, booted: datetime | None, after: timedelta) -> set:
    """The short ids of the daily runs under `daily` whose process is dead (as the sweep
    judges it) and whose hour ended at least `after` ago: the droplet check's dead runs."""
    s, found = Sweep(daily, daily, None, None, now, booted), set()
    for root in _daily_roots(s):
        try:
            spec = load_spec(root)
        except (OSError, ValueError, KeyError, TypeError):  # unreadable: the age limit pages
            continue
        ended = datetime.fromisoformat(spec.starts_at) + HOUR + after <= now
        probe = (root / RUN_LOCK).exists()
        if ended and _may_be_dead(s, root, spec) and not (probe and _held(root / RUN_LOCK)):
            found.add(short_id(spec.campaign_id))
    return found


async def _daily_run(s: Sweep, root: Path) -> dict | None:
    """One daily run: None when it is alive or too young; its workers as `alive` while any is
    not idle (`_idle`); else what its clean-up did."""
    spec = load_spec(root)
    if spec.synthetic or not _may_be_dead(s, root, spec):
        return None
    with ExitStack() as held:
        try:
            held.enter_context(lock(root / RUN_LOCK))
        except ValueError:  # held: its runner is alive
            return None
        was = load_hour(root, spec, 0).droplets
        up = [d for d in was if d.status != "destroyed"]
        if len(up) > RUN_CAP:
            reason = f"{len(up)} workers up, over the cap of {RUN_CAP}: none removed"
            ids = [d.droplet_id or d.name for d in up]
            return _report(f"{DAILY} {root.name}", left=ids, skipped=reason)
        ended = datetime.fromisoformat(spec.starts_at) + HOUR
        alive = sorted(d.name for d in up if not _idle(s, d, NEVER, ended))
        if alive:  # its clean-up is whole: none goes until all are idle
            report = _report(f"{DAILY} {root.name}", alive=alive)
            atomic_json(root / REPORT, report | {"swept_at": s.now.isoformat()})
            return report
        left, skipped = await runner.clean_up(root, spec, s.cloud, s.clock)
        after = load_hour(root, spec, 0).droplets
        pairs = [(old.status, new) for old, new in zip(was, after, strict=False)]
        removed = [n.name for o, n in pairs if o != "destroyed" and n.status == "destroyed"]
        refused = [d.name for d in after if d.status == "destroy_refused"]
        extra = {"skipped": skipped} if skipped else {}
        report = _report(f"{DAILY} {root.name}", removed, refused, left, **extra)
        atomic_json(root / REPORT, report | {"swept_at": s.now.isoformat()})
    return report if removed or refused or left or skipped else None


async def _pulse_hour(s: Sweep, hour_root: Path) -> dict | None:
    """One pulse hour: None when its process is alive, an older job's or has nothing up; else
    what its removal did, its droplets still alive (`_idle`) left up as `alive`."""
    if not _settled(hour_root / RUN_LOCK, s.now):  # an older job's (no file) or one starting
        return None
    with ExitStack() as held:
        try:
            held.enter_context(lock(hour_root / RUN_LOCK))
        except ValueError:  # held: its hour is running
            return None
        up = pulse_removal.pending(hour_root)
        if not up:
            return None
        if len(up) > RUN_CAP:
            reason = f"{len(up)} pulse droplets up, over the cap of {RUN_CAP}: none removed"
            return _report(f"{PULSE} {hour_root.name}", left=up, skipped=reason)
        idle, alive = await _split(s, hour_root, up)
        reasons = await pulse_removal.retire_many(hour_root, idle, s.cloud, s.clock) if idle else {}
    records = pulse_fleet.load_nodes(hour_root)
    removed = [n for n in idle if records[n].status == "destroyed"]
    refused = [n for n in idle if records[n].status == "destroy_refused"]
    left = [name for name, reason in reasons.items() if reason]
    extra = {"alive": alive} if alive else {}
    return _report(f"{PULSE} {hour_root.name}", removed, refused, left, **extra)


async def _split(s: Sweep, hour_root: Path, up: list[str]) -> tuple[list[str], list[str]]:
    """The hour's droplets up that may go and those still alive (`_idle`), each by its node:
    one with a key but no node row never registered; one without a key (or no database) has
    no node known."""
    try:
        hour = datetime.strptime(hour_root.name, "%Y%m%dT%H").replace(tzinfo=UTC)
    except ValueError:  # not an hour's ledger name: its hour is unknown, nothing goes
        return [], sorted(up)
    records = pulse_fleet.load_nodes(hour_root)
    keys = _keys(s.pulse, records, up) if s.db is not None else {}
    lives = await _lives(s.db, set(keys.values()), hour)
    idle, alive = [], []
    for name in up:
        life = lives.get(keys[name], Life()) if name in keys else None  # no row: never beat
        (idle if _idle(s, records[name], life, hour + HOUR) else alive).append(name)
    return idle, sorted(alive)


async def sweep(s: Sweep) -> list[dict]:
    """Every dead run's report; one run's error never stops the others."""
    reports = []
    runs = [(DAILY, _daily_run, root) for root in _daily_roots(s)]
    runs += [(PULSE, _pulse_hour, root) for root in pulse_removal.hour_roots(s.pulse)]
    for kind, step, root in runs:
        try:
            report = await step(s, root)
        except Exception as error:  # boundary: reported and alerted; the next run still goes
            report = _report(f"{kind} {root.name}", error=type(error).__name__)
        if report:
            LOG.warning("dead run %s: %s", report["run"], report)
            reports.append(report)
    return reports


def _client(root: Path):
    """The manager's DigitalOcean client; None without its token (not a manager)."""
    from ..campaign.do_api import DigitalOcean, file_token

    token = root / ".secrets" / "do-token"
    return DigitalOcean(file_token(token)) if token.exists() else None


async def job(
    db, root: Path, now: datetime | None = None, started: datetime | None = None
) -> dict[str, Any]:
    """The orchestrator job `dead_runs` on the manager root `root`; `started`: the
    orchestrator process's start (no node could heartbeat before it)."""
    cloud = _client(root)
    if cloud is None:
        return {"skipped": "no DigitalOcean token on this server"}
    try:
        now = now or datetime.now(UTC)
        pulse = root / Path(PULSE_ROOT).name
        s = Sweep(root / "daily", pulse, cloud, Clock(), now, booted_at(), db, started)
        reports = await sweep(s)
    finally:
        await cloud.close()
    for report in reports:
        if report["refused"] or report["left"] or "error" in report:
            await _alert(db, report)
    removed = sum(len(r["removed"]) for r in reports)
    alive = sum(len(r.get("alive", ())) for r in reports)
    return {"removed": removed, "alive": alive, "runs": reports}


async def _alert(db, report: dict) -> None:
    message = (
        f"{report['run']}: its process died; {len(report['removed'])} droplets removed, "
        f"{len(report['refused'])} refused by the ownership guard, {len(report['left'])} "
        f"not verified gone{', ' + report['error'] if 'error' in report else ''}. "
        "They stay up until the operator checks them."
    )
    async with db.transaction() as conn:
        key = f"{KIND}:{report['run']}"
        await raise_alert(conn, KIND, message, severity="major", dedupe_key=key, data=report)
