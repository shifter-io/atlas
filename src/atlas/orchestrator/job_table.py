"""The job table: every scheduled job of the orchestrator, with its schedule (jobs.py lists them).

The job functions live in jobs.py, which re-exports register_jobs; it is imported when the jobs
are registered, so either module can be imported first.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import batches, db_restart, lock_sampler, nodework, pulse, results_watch
from .browser import browser_plan
from .db import Database
from .node_hearing import Hearing
from .scheduler import Scheduler

# Kept out of the hour-start window (scheduler.py, HOURSTART-QUIET-1), firing at its end in this
# order: raw_upload and reap first, whose delay matters most. "memory" is app.py's gauge job.
# Never here: calculate, the upload path, heartbeats, offline, pulse_evaluate, results_watch,
# lock_sampler (it samples that window).
QUIET_JOBS = (
    "raw_upload",
    "reap",
    "dead_runs",
    "coverage",
    "memory",
    "archive",
    "overlap_limits",
    "overlap_reference",
)


def register_jobs(
    scheduler: Scheduler, db: Database, credentials_file: str, methodology: Path | None = None
) -> None:
    from . import jobs

    methodology = methodology or jobs.METHODOLOGY
    jobs.install_reports(db)
    _register_planners(scheduler, db)
    _register_data_jobs(scheduler, db, credentials_file, methodology)

    async def browser_plan_job() -> dict[str, Any]:
        return await browser_plan(db)

    scheduler.add("browser_plan", browser_plan_job, every_s=60, aligned=True)

    async def overlap_limits_job() -> dict[str, Any]:
        from ..overlap.detect import job

        return await job(credentials_file)

    scheduler.add("overlap_limits", overlap_limits_job, at_utc_minute=50)  # 00:50 UTC

    async def ip_retention_job() -> dict[str, Any]:
        return await jobs.ip_retention(db, credentials_file)

    # 01:30 UTC, after the archive (00:40) and overlap_limits; it works in the HH:30-HH:55 gaps.
    scheduler.add("ip_retention", ip_retention_job, at_utc_minute=90)

    async def overlap_reference_job() -> dict[str, Any]:
        from ..overlap.auto import job

        return await job(credentials_file)

    # Every minute, but it reads at most once a UTC day, 02:00-22:00, beside a running build.
    scheduler.add("overlap_reference", overlap_reference_job, every_s=60)

    started = datetime.now(UTC)  # no node could heartbeat before (DEAD-RUN-SWEEP-2)

    async def dead_runs_job() -> dict[str, Any]:
        from ..campaign.collector import MANAGER_ROOT
        from ..daily.dead_runs import job

        return await job(db, MANAGER_ROOT, started=started)

    # At the start (after a reset of the manager) and each hour: a dead run's droplets go.
    scheduler.add("dead_runs", dead_runs_job, at_minute=2, at_start=True)


def _register_planners(scheduler: Scheduler, db: Database) -> None:
    async def census_plan() -> dict[str, Any]:
        return await batches.census_plan(db)

    async def pulse_plan() -> dict[str, Any]:
        return await batches.pulse_plan(db)

    async def pulse_evaluate() -> dict[str, Any]:
        return await pulse.evaluate(db)

    async def reap() -> dict[str, Any]:
        return await nodework.reap(db)

    # Heard from the process's start; the gaps in the job's own ticks move it (RESET-EVENTS-1).
    hearing = Hearing(since=datetime.now(UTC))

    async def offline() -> dict[str, Any]:
        return await nodework.mark_offline(db, hearing=hearing)

    async def results_stalled() -> dict[str, Any]:
        return await results_watch.check(db)

    async def db_restarted() -> dict[str, Any]:
        return await db_restart.check(db)

    async def lock_sampled() -> dict[str, Any]:
        return await lock_sampler.job(db)

    scheduler.add("census_plan", census_plan, every_s=60, aligned=True)
    scheduler.add("pulse_plan", pulse_plan, every_s=60, aligned=True)
    scheduler.add("pulse_evaluate", pulse_evaluate, every_s=60)
    scheduler.add("reap", reap, every_s=60)
    scheduler.add("offline", offline, every_s=15)
    scheduler.add("results_watch", results_stalled, every_s=60)
    scheduler.add("db_restart", db_restarted, every_s=300)
    scheduler.add("lock_sampler", lock_sampled, at_minute=0)  # runs until HH:10


def _register_data_jobs(
    scheduler: Scheduler, db: Database, credentials_file: str, methodology: Path
) -> None:
    from . import jobs

    async def calculate_job() -> dict[str, Any]:
        return await jobs.calculate(db, credentials_file, methodology)

    async def estimates_release_job() -> dict[str, Any]:
        from ..estimates.release import release_due

        return {"released": len(await release_due(db))}

    async def detect_job() -> dict[str, Any]:
        return await jobs.detect(credentials_file)

    async def retention_job() -> dict[str, Any]:
        return await jobs.retention(db)

    async def archive_job() -> dict[str, Any]:
        return await jobs.archive(db, credentials_file)

    async def raw_upload_job() -> dict[str, Any]:
        return await jobs.raw_upload(db)

    async def reports_job() -> dict[str, Any]:
        return await jobs.live_reports(db)

    async def dbip_job() -> dict[str, Any]:
        return await jobs.dbip_update(db, credentials_file)

    async def coverage_job() -> dict[str, Any]:
        from ..calculated import policy
        from ..campaign.collector import MANAGER_ROOT
        from .coverage import coverage

        config, _ = policy.load(methodology)  # (settings, methodology id)
        return await coverage(db, MANAGER_ROOT, verdicts=policy.country_verdicts(config))

    async def login_pause_job() -> dict[str, Any]:
        from ..campaign.collector import MANAGER_ROOT
        from . import pause_parts
        from .login_pause import login_pause

        done = await login_pause(db, MANAGER_ROOT)
        return done | {"parts": await pause_parts.check(db, MANAGER_ROOT)}  # PAUSE-PARTS-1

    calculate = scheduler.add("calculate", calculate_job, every_s=60)
    calculate.stuck_after_s = jobs.CALCULATE_STUCK_S
    scheduler.add("estimates_release", estimates_release_job, every_s=jobs.RELEASE_EVERY_S)
    scheduler.add("detect", detect_job, every_s=60)
    scheduler.add("retention", retention_job, at_utc_minute=3 * 60 + 17)
    scheduler.add("archive", archive_job, at_utc_minute=40)
    raw_upload = scheduler.add("raw_upload", raw_upload_job, every_s=300)
    raw_upload.stuck_after_s = jobs.RAW_UPLOAD_STUCK_S
    scheduler.add("reports", reports_job, every_s=30)
    scheduler.add("dbip_update", dbip_job, at_utc_minute=5 * 60 + 23)
    scheduler.add("coverage", coverage_job, every_s=1800)
    scheduler.add("login_pause", login_pause_job, every_s=60)
