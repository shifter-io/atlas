"""`daily run`: one hour's daily test, through the 24-hour campaign's own machinery.

Runs on the manager like `campaign tick`. A planned template campaign (`campaign plan`, uploaded
with `manager upload-spec`) supplies the account, project, images, worker key, wheel and each
network's manifest; the manager's current wheel (`<env>/wheels/current.json`, written by
`scripts/server-setup.sh`) replaces the template's wheel when there is one. For the hour, the
runner writes a fresh one-slot campaign beside it: a new campaign id, and per network a
manifest re-created for this hour with the template's settings (same concurrency and stop
rule as the 24-hour rounds, same target and HTTPS redirect) and the countries due
(`due_countries`); a network with a connection budget (daily.budget, PROXY-CHEAP-BUDGET-1)
runs at its share for the hour's droplets instead of the template's concurrency, recorded as
`budget`. `tick.run_tick` launches slot 0 (one worker per network and region with something
due), `collector.run_collector` harvests it, and whatever happens every
recorded worker still up is removed through `scope.guarded_delete` and checked gone: after a
failure, a signal (`daily run` cancels on SIGTERM, SIGHUP and SIGINT; the removal is shielded) or
the run's time limit (the hour's slot plus `RUN_MARGIN_MINUTES`). A worker whose create was in
flight is first taken by its exact name under the hour tag. A country test runs until it is
finished: the time limit is no slot end but daily.overtime's safety stop, which first stops the
workers still running so their finished countries are collected (DAILY-OVERTIME-1, #1152).
A network whose cells all ended while others run goes to `ready` at once (DAILY-IMPORT-1).
The run's outcome is written to `<root>/daily.json` (names and counts, never an address), with
the code that ran (`code`), each overtime stop's workers (`stopped`), failed cells (`failed_cells`).
The run holds `<root>/RUN_LOCK` locked while it runs and removes its workers, RETIRE_BATCH at
once; the lock is free once the process ends, so the orchestrator's dead-run sweep
(daily.dead_runs, DEAD-RUN-SWEEP-1) removes the workers of a run a reset killed.
"""

from __future__ import annotations

import asyncio
import secrets
import shutil
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..campaign import collector, current_wheel
from ..campaign.collector import Pacing, run_collector
from ..campaign.contracts import CampaignSpec, hour_path, hour_tag, spec_path
from ..campaign.current_wheel import CurrentWheel
from ..campaign.launch import HourWork, failed_cells, take_in_flight
from ..campaign.tick import load_hour, load_spec, run_tick, utc_now
from ..onboarding import manifest
from ..onboarding.files import atomic_bytes, atomic_json, lock
from ..onboarding.scheduler import Clock
from . import budget, overtime, pace
from .planner import HourPlan, load_schedules, plan_hour

GONE_CHECKS = 6  # reads of a removed worker before it counts as left over
GONE_POLL_SECONDS = 5.0
READY_POLL_SECONDS = 15.0  # how often the hour's cells are read for `ready`
WAITING = ("pending", "running")  # a cell whose round is not collected yet
RETIRE_BATCH = 16  # guarded removals at once (each a few API calls)
# Held (flock) by a live run in its root, and by the pulse hour in its ledger (pulse_ondemand);
# the kernel frees it when the process dies, a reset too (daily.dead_runs).
RUN_LOCK = "run.lock"


class RunError(ValueError):
    """An input the hour's test cannot run with; the message names it, never a secret."""


@dataclass(frozen=True)
class RunInputs:
    template: Path  # a planned campaign root on the manager
    formulas: Path  # the formula JSONs (`formulas/<network>.json`)
    start: str = "now-hour"  # "now-hour", "next-hour" or an ISO whole hour with offset
    database_file: Path | None = None  # the latest daily tests for the pace (daily.pace)


def start_hour(value: str, now: datetime) -> tuple[datetime, bool]:
    """(the test's whole UTC hour, whether it is the current one)."""
    current = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    if value == "now-hour":
        return current, True
    if value == "next-hour":
        return current + timedelta(hours=1), False
    begins = datetime.fromisoformat(value)
    if begins.utcoffset() is None:
        raise RunError("--start needs an explicit UTC offset")
    begins = begins.astimezone(UTC)
    return begins, begins == current


def time_limit(begins: datetime, now: datetime) -> float:
    """Seconds the run may take: until its safety stop plus the grace to collect what it
    stopped (daily.overtime), whatever its slot."""
    return overtime.limit(begins, now)


def hour_plan(inputs: RunInputs, now: datetime) -> tuple[CampaignSpec, HourPlan, datetime, bool]:
    """The template's spec, the hour's cells and the hour; nothing is written."""
    begins, current = start_hour(inputs.start, now)
    base = load_spec(inputs.template)
    plan = plan_hour(load_schedules(inputs.formulas), begins.hour, networks=base.networks)
    missing = [r for r in plan.regions() if r not in base.regions]
    if missing:
        raise RunError(f"the template campaign has no region {', '.join(missing)}")
    return base, plan, begins, current


def hour_budget(template: Path, base: CampaignSpec, plan: HourPlan) -> dict:
    """The hour's budgeted networks (budget.daily), the template's concurrency their cap."""
    listed = [network for network in plan.networks() if network in budget.budgets()]
    caps = {n: manifest.load(template / base.manifests[n])["settings"] for n in listed}
    caps = {network: settings["concurrency"] for network, settings in caps.items()}
    try:
        return budget.daily(plan, caps)
    except budget.BudgetError as error:
        raise RunError(str(error)) from None


@dataclass(frozen=True)
class HourSetup:
    """What `prepare` writes the hour's campaign from: the template's root and spec, the
    hour's cells, the hour, whether it is the current one, the time now, the manager's
    current wheel (IMAGE-AUTO-1), which replaces the template's when there is one, and the
    budgeted networks' shares (hour_budget) and what each country's pace starts from
    (daily.pace)."""

    template: Path
    base: CampaignSpec
    plan: HourPlan
    begins: datetime
    current: bool
    now: datetime
    code: CurrentWheel | None = None
    shares: dict = field(default_factory=dict)
    history: pace.History = field(default_factory=pace.History)


@dataclass(frozen=True)
class _Slot:
    """The hour's one-slot campaign and what runs it: (cloud, remote_factory, launcher,
    harvester) and the collector's pacing."""

    root: Path
    spec: CampaignSpec
    services: tuple
    pacing: Pacing | None
    begins: datetime | None = None  # the hour its overtime stops count from (daily.overtime)
    clock: object = None
    outcome: dict = field(default_factory=dict)  # the hour's outcome: what overtime stopped
    pulses: frozenset | None = None  # the networks whose pulses are planned (overtime.pulsed)
    ready: Callable | None = None  # ready(root, networks): their cells ended (`_ready`)


def _manifest(hour: HourSetup, root: Path, network: str) -> str:
    """The network's manifest for this hour: the template's settings, the countries due."""
    source = hour.template / hour.base.manifests[network]
    old = manifest.load(source)
    if old.get("execution_mode") != "ephemeral":
        raise RunError(f"{network}: the template manifest is not an ephemeral campaign")
    config = source.parent / "provider.toml"
    run_settings, expected = dict(old["settings"]), dict(old["settings"])
    if network in hour.shares:
        run_settings["concurrency"] = expected["concurrency"] = hour.shares[network]["concurrency"]
    due = hour.plan.due(network)
    paced = pace.country_pace(network, due, hour.history, run_settings["concurrency"])
    paced = budget.capped(network, paced)
    retry = bool(run_settings.pop("retry_http_469", False))
    classes = bool(run_settings.pop("answer_classes", False))
    path = manifest.create(
        config,
        old["product"],
        hour.begins.isoformat(),
        root / "networks",
        now=hour.now,
        execution_mode="ephemeral",
        grace_hours=old["grace_hours"],
        allow_current_hour=hour.current,
        run_settings=run_settings,
        retry_http_469=retry,
        answer_classes=classes,
        target_url=old["target_url"],
        slot_minutes=manifest.slot_minutes(old),
        due_countries=due,
        country_pace=paced,
    )
    if manifest.load(path)["settings"] != expected:
        raise RunError(f"{network}: the hour's settings differ from the template's")
    atomic_bytes(path.parent / "provider.toml", config.read_bytes())
    return path.relative_to(root).as_posix()


def prepare(hour: HourSetup) -> Path:
    """Write the hour's one-slot campaign beside the template; returns its root."""
    base, plan, begins, now = hour.base, hour.plan, hour.begins, hour.now
    code = hour.code
    wheel = {"wheel_sha256": code.sha256, "framework_version": code.version} if code else {}
    cid = f"{begins:%Y%m%dt%H%M%S}z-{secrets.token_hex(6)}"
    root = hour.template.parent / cid
    root.mkdir(mode=0o700)
    try:
        regions = plan.regions()
        manifests = {n: _manifest(hour, root, n) for n in plan.networks()}
        spec = replace(
            base,
            campaign_id=cid,
            created_at=now.isoformat(),
            starts_at=begins.isoformat(),
            regions=regions,
            networks=plan.networks(),
            manifests=manifests,
            size_by_region={r: base.size_by_region[r] for r in regions},
            image_by_region={r: base.image_by_region[r] for r in regions},
            hours=1,
            **wheel,
        ).validate()
        atomic_bytes(spec_path(root), spec.to_json().encode())
    except Exception:
        shutil.rmtree(root, ignore_errors=True)  # only the folder this run just made
        raise
    return root


async def _retire_recorded(root: Path, spec: CampaignSpec, record, cloud, clock) -> str | None:
    """Under the hour lock: take the in-flight workers, then retire every recorded one. A
    failure to take them never stops the retirement; it is returned as the reason they stay."""
    skipped = None
    try:
        await take_in_flight(spec, record, root, cloud, clock)
    except Exception as error:  # boundary: a clean-up guard; the recorded workers still go
        skipped = f"in-flight workers not taken ({type(error).__name__}); recorded ones retired"
    work = HourWork(spec, record, root, cloud, clock)
    up = [w for w in record.droplets if w.droplet_id and w.status != "destroyed"]
    for start in range(0, len(up), RETIRE_BATCH):  # each retire keeps its own errors
        await asyncio.gather(*(work.retire(w) for w in up[start : start + RETIRE_BATCH]))
    work.save()
    return skipped


async def clean_up(
    root: Path, spec: CampaignSpec, cloud, clock=None
) -> tuple[list[str], str | None]:
    """Remove every recorded worker not yet destroyed (guarded), a worker whose create was in
    flight taken first by its exact name under the hour tag. Returns the ids of the hour's
    workers (recorded or still tagged) not verified gone, and why some were not removed, if so."""
    if spec.synthetic or cloud is None:
        return [], None
    clock = clock or Clock()
    record = load_hour(root, spec, 0)
    with ExitStack() as held:
        try:
            held.enter_context(lock(hour_path(root, 0).parent / ".lock"))
        except ValueError:  # the hour is locked by a launcher still running: only check
            skipped = "not retired: the hour is locked by a launcher still running"
        else:
            skipped = await _retire_recorded(root, spec, record, cloud, clock)
    ids = {str(d.droplet_id) for d in record.droplets if d.droplet_id}
    ids |= {d.id for d in await cloud.list_tag(hour_tag(spec.campaign_id, 0))}
    left = sorted(ids)
    for attempt in range(GONE_CHECKS):
        left = [i for i in left if await cloud.get(i) is not None]
        if not left or attempt == GONE_CHECKS - 1:
            break
        await clock.sleep(GONE_POLL_SECONDS)
    return left, skipped


async def _ready(slot: _Slot, clock) -> None:
    """Call slot.ready(root, networks) once with each network whose cells all ended while
    another's still run, so its import never waits for theirs (DAILY-IMPORT-1, as #1200 did for
    a budgeted network); the last ones are left to the import once the run ends."""
    if slot.ready is None:
        return
    handed: set[str] = set()
    while True:
        cells = load_hour(slot.root, slot.spec, 0).cells
        waiting = {key.split("/")[0] for key, status in cells.items() if status in WAITING}
        if not waiting:
            return
        ended = {key.split("/")[0] for key in cells} - waiting - handed
        if ended:
            handed |= ended
            slot.ready(slot.root, frozenset(ended))
        await clock.sleep(READY_POLL_SECONDS)


def waiting(template: Path, begins: datetime) -> frozenset[str]:
    """The networks with a cell still pending or running in the hour's roots beside the template
    whose run has not ended (no `daily.json`): verify counts them late (DAILY-IMPORT-1)."""
    found: set[str] = set()
    for root in sorted(template.resolve().parent.glob(f"{begins:%Y%m%dt%H%M%S}z-*")):
        if (root / "daily.json").exists():  # ended (a signal, an error): nothing still runs
            continue
        try:
            cells = load_hour(root, load_spec(root), 0).cells
        except (OSError, ValueError):  # a root being written or removed: nothing known
            continue
        found |= {key.split("/")[0] for key, status in cells.items() if status in WAITING}
    return frozenset(found)


async def _work(slot: _Slot) -> None:
    """Launch the hour's slot and harvest it until done, its workers stopped at their
    overtime stops meanwhile (daily.overtime.watch) and the networks that ended first handed
    to `ready`."""
    cloud, remote_factory, launcher, harvester = slot.services
    await run_tick(slot.root, launcher=launcher, now_mode=True, slot=0)
    clock = slot.clock or Clock()
    stopper = overtime.watch(
        slot.root, slot.spec, remote_factory, slot.begins, clock, slot.outcome, slot.pulses
    )
    watchers = [asyncio.ensure_future(stopper), asyncio.ensure_future(_ready(slot, clock))]
    try:
        await run_collector(
            slot.root,
            harvester=harvester,
            cloud=cloud,
            remote_factory=remote_factory,
            until_done=True,
            pacing=slot.pacing,
        )
    finally:
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)


async def _bounded(slot: _Slot, limit: float, outcome) -> BaseException | None:
    """Run the hour within the limit, writing its state or error into `outcome`; returns the
    failure to raise once the workers are removed (none for the limit or a signal)."""
    error = None
    bound = asyncio.timeout(limit)
    try:
        async with bound:
            await _work(slot)
        outcome["state"] = load_hour(slot.root, slot.spec, 0).state
    except TimeoutError as caught:
        if bound.expired():
            outcome["error"] = f"stopped at the time limit ({limit:.0f} s)"
        else:  # raised inside the run (a socket, say): a failure like any other
            error = caught
            outcome["error"] = type(caught).__name__
    except asyncio.CancelledError:
        outcome["error"] = "cancelled by a signal"
    except BaseException as caught:  # boundary: an interrupt too; re-raised after the clean-up
        error = caught
        outcome["error"] = type(caught).__name__
    return error


async def _remove_shielded(root: Path, spec: CampaignSpec, cloud, clock, outcome) -> None:
    """Remove the hour's workers (`clean_up`) to its end, then close the cloud and write
    `<root>/daily.json`, whatever happens."""
    cleanup = asyncio.ensure_future(clean_up(root, spec, cloud, clock))
    try:
        while not cleanup.done():  # a signal during the removal never interrupts it
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                outcome["error"] = "cancelled by a signal"
        outcome["leftover"], skipped = cleanup.result()
        if skipped:
            outcome["cleanup"] = skipped
    finally:
        if cloud is not None:
            await cloud.close()
        outcome["failed_cells"] = failed_cells(load_hour(root, spec, 0))
        atomic_json(root / "daily.json", outcome)


async def run_hour(
    inputs: RunInputs,
    *,
    services: Callable = collector.services,
    now: datetime | None = None,
    pacing: Pacing | None = None,
    clock=None,
    limit: float | None = None,
    ready: Callable | None = None,
) -> dict:
    """Run the hour's daily test; returns the outcome written to `<root>/daily.json`.

    `limit` (seconds) defaults to `time_limit`; a cancellation (a signal) or the limit ends the
    run as failed, and the clean-up then runs to its end even if cancelled again. `ready`, if
    given, is called with the hour's root and the networks whose cells ended while another
    network's still run (`_ready`)."""
    now = now or utc_now()
    base, plan, begins, current = hour_plan(inputs, now)
    if not plan.cells:
        return {"state": "nothing_due", "plan": plan.to_dict()}
    shares = hour_budget(inputs.template, base, plan)
    code = current_wheel.load(current_wheel.wheels_dir(inputs.template.parent.parent))
    history = pace.history(inputs.formulas, inputs.database_file, now)
    setup = HourSetup(inputs.template, base, plan, begins, current, now, code, shares, history)
    root = prepare(setup)
    spec = load_spec(root)
    limit = time_limit(begins, now) if limit is None else limit
    cloud, remote_factory, launcher, harvester = services(root, spec)
    outcome = {
        "campaign_id": spec.campaign_id,
        "plan": plan.to_dict(),
        "state": "failed",
        "leftover": None,  # unknown until the clean-up has checked
        "code": code.record() if code else {"wheel_sha256": spec.wheel_sha256},
    } | ({"budget": shares} if shares else {})
    built = (cloud, remote_factory, launcher, harvester)
    pulses = overtime.pulsed(inputs.template.parent.parent)  # the manager's environment
    slot = _Slot(root, spec, built, pacing, begins, clock, outcome, pulses, ready)
    with lock(root / RUN_LOCK):  # alive while held: daily.dead_runs leaves the run alone
        error = await _bounded(slot, limit, outcome)
        await _remove_shielded(root, spec, cloud, clock, outcome)
    if error is not None:
        raise error
    return outcome
