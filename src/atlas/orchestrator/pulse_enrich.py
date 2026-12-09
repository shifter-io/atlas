"""PULSE-ENRICH-1: the manager enriches each pulse upload with its own DB-IP release.

A pulse droplet's node enriches its runs with the release in its image. The manager replaces
that with the file `$DBIP_MMDB` names, the one the daily `dbip update` keeps current and daily
runs are enriched with, so a pulse run records the same release (`dbip_releases`) and its exit
IPs are labelled like a daily run's in the lifetime counters it updates (storage.ingest's
counters, PULSE-COUNTERS-1): one file on the manager, none to download per droplet. The
file is opened once (enrichment.SharedEnricher). Without it (none configured, or it cannot be
opened) the droplet's enrichment is imported as uploaded and an alert says so; a
run whose artifacts enrichment refuses goes on to the import, which refuses it too.

PROC-OFFLOAD-1: with the app's CPU pool (cpu_pool.py, `serve` sets it), the lookups and the
rewrite run in its worker processes, each with its own reader of the same file; its PoolBusy and
PoolFailed go to the upload (api._pool_errors). LOOP-IO-1: with ATLAS_UPLOAD_PREP_POOL=1 they are
part of the upload's one pool call (upload_prep.prepare), whose outcome `report` logs and alerts
as `enrich` does.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from aiohttp import web

from ..enrichment import MMDB_ENV, SharedEnricher, Unavailable
from .cpu_pool import CPU_POOL_KEY, CpuPool
from .db import Database
from .events import raise_alert

log = logging.getLogger(__name__)

ENRICHER_KEY: web.AppKey[SharedEnricher] = web.AppKey("enricher", SharedEnricher)


def configured() -> SharedEnricher | None:
    """The manager's enricher of the file `$DBIP_MMDB` names; None when it names none."""
    path = os.environ.get(MMDB_ENV)
    return SharedEnricher(path) if path else None


def for_app(app: web.Application) -> SharedEnricher | CpuPool | None:
    """The app's enricher, through its CPU pool when it has both; None without a file."""
    enricher = app.get(ENRICHER_KEY)
    return app.get(CPU_POOL_KEY, enricher) if enricher is not None else None


async def enrich(
    db: Database,
    enricher: SharedEnricher | CpuPool | None,
    batch_id: int,
    directory: Path,
    summary: dict,
) -> None:
    """Replace the pulse run's enrichment in `directory` with the manager's release."""
    if enricher is None or not summary.get("pool_eligible"):
        return
    try:
        if isinstance(enricher, CpuPool):
            await enricher.reenrich(directory, key=batch_id)
        else:
            await asyncio.to_thread(enricher.reenrich, directory)
    except Unavailable as exc:
        await report(db, batch_id, ("unavailable", str(exc)))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        await report(db, batch_id, ("failed", type(exc).__name__))


async def report(db: Database, batch_id: int, outcome: tuple[str, str] | None) -> None:
    """Log a re-enrichment that was not done (upload_prep.reenrich's outcome; None: done) and,
    when the file is unavailable, raise its alert: the run goes on with its node's."""
    if outcome is None:
        return
    kind, detail = outcome
    if kind != "unavailable":
        log.warning("batch %s not enriched here (%s)", batch_id, detail)
        return
    log.warning("DB-IP file unavailable (%s): batch %s keeps its node's", detail, batch_id)
    async with db.transaction() as conn:
        await raise_alert(
            conn,
            "dbip_unavailable",
            f"pulse runs keep their droplet's DB-IP enrichment: the manager's file ({detail})",
            severity="major",
            dedupe_key="dbip_unavailable:pulse",
            data={"batch_id": batch_id, "error": detail},
        )
