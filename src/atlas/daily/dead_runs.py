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

DEAD-RUN-SWEEP-2 (#1514): a free lock proves the process dead, not its droplets, so a recorded
droplet is handed to the removal only when it is idle by campaign.pulse_alive's rule (no run of
its hour active, and silent SILENT or its hour ended AFTER_HOUR ago; DEAD-RUN-SWEEP-3 moved the
rule there, for the next hour's leftover sweep too). A daily run's workers never register
(campaign workers, no `atlas node`): no run, no heartbeat, so only their creation or the hour's
end counts (not our start), and since its clean-up is whole, the run is cleaned up only once
every worker up is idle. What stays is reported `alive` (the job result and a daily run's
dead-run.json), never alerted, and checked again by the next sweep.

DEAD-RUN-SWEEP-4 (#1517): a run of the hour stuck active (pulse_alive.STUCK_AFTER: its hour
ended 45 minutes ago, no progress for 10) no longer keeps its droplet; it is reported in the
pulse hour's report as `stuck` (node, batch, product, status, schedule, last progress) and
counted in the job's result. Its status is left as it is: failing it is the reaper's job.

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
from ..campaign.contracts import CAMPAIGN_ID_RE, CampaignSpec, short_id
from ..campaign.manager_pulse import PULSE_ROOT
from ..campaign.pulse_alive import HOUR, NEVER, Watch, booted_at, idle, split
from ..campaign.tick import load_hour, load_spec
from ..onboarding.files import atomic_json, lock, read_json
from ..onboarding.scheduler import Clock
from ..orchestrator.events import raise_alert
from . import runner
from .runner import RUN_LOCK

LOOKBACK = timedelta(days=2)  # the daily roots searched, by the hour in their name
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

    @property
    def watch(self) -> Watch:
        """The liveness rule's inputs (campaign.pulse_alive)."""
        return Watch(self.pulse, self.db, self.now, self.booted, self.started)


def _report(run: str, removed=(), refused=(), left=(), **extra) -> dict:
    """What a sweep did to one run: the droplets removed and refused (names), those not
    verified gone (ids for a daily run, names for a pulse hour), and why it stopped, if so."""
    lists = {"removed": removed, "refused": refused, "left": left}
    return {"run": run} | {key: sorted(value) for key, value in lists.items()} | extra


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
    not idle (pulse_alive.idle); else what its clean-up did."""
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
        alive = sorted(d.name for d in up if not idle(s.watch, d, NEVER, ended))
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
    what its removal did, its droplets still alive (pulse_alive.idle) left up as `alive`."""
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
        idle, alive, stuck = await split(s.watch, hour_root, up)
        reasons = await pulse_removal.retire_many(hour_root, idle, s.cloud, s.clock) if idle else {}
    records = pulse_fleet.load_nodes(hour_root)
    removed = [n for n in idle if records[n].status == "destroyed"]
    refused = [n for n in idle if records[n].status == "destroy_refused"]
    left = [name for name, reason in reasons.items() if reason]
    extra = {"alive": alive} if alive else {}
    runs = [{"node": name} | run for name, of in sorted(stuck.items()) for run in of]
    extra |= {"stuck": runs} if runs else {}
    return _report(f"{PULSE} {hour_root.name}", removed, refused, left, **extra)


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
    stuck = sum(len(r.get("stuck", ())) for r in reports)
    return {"removed": removed, "alive": alive, "stuck": stuck, "runs": reports}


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
