"""The daily archive: every due day goes into its file, into Spaces (verified), then out of the
database.

A day is archived only when it is due (purge.pending) and its object `raw/YYYY/YYYY-MM-DD.tar.gz`
is in the bucket with the local file's size, MD5 and sha256. The object also carries the
sha256 of the day's fact entries (`x-amz-meta-facts`): a rerun after a crash between the upload
and the deletion finds the object already there and deletes the rows when the facts are the
same (dimension rows, such as a product added since, may differ); different facts leave the
day alone and fail the run (`archive_changed`). Objects are never overwritten or deleted.
Days are taken oldest first, at most `max_days` per run, stopping at the first that is not due.
Only days that still hold rows are archived: a day without any batch or run gets no file.
The run fails (`archive stalled`) while the oldest day still holding rows is more than
RAW_DAYS + STALL_DAYS old, whatever the reason (an open batch, an unreachable bucket).
A purge stopped by a lock or statement timeout or a deadlock is tried again with the same
manifest, at most ATTEMPTS times, PAUSE_S apart, while the run's detach budget lasts
(detach.BUDGET_S: 04:00Z for the 00:40Z job); every step continues what the last one left.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from ..partitions import RAW_DAYS
from ..storage import connect
from . import ArchiveError, detach
from .export import export_day, file_digests
from .purge import pending, purge_day
from .spaces import Spaces
from .tables import day_range, select_day

log = logging.getLogger(__name__)
MAX_DAYS = 3
ATTEMPTS = 3
PAUSE_S = 600
RETRIED = (
    psycopg.errors.LockNotAvailable,
    psycopg.errors.QueryCanceled,
    psycopg.errors.DeadlockDetected,
)
# The job fails (job_failed:archive) while the oldest day holding rows is older than this:
# normally that day is about RAW_DAYS + 1 old, so a stall shows within a few days.
STALL_DAYS = 3
# The moment of the oldest batch, or of the oldest run without a batch (IP-RETENTION's cutoff too).
OLDEST = (
    "least((SELECT min(scheduled_for) FROM test_batches),"
    "(SELECT min(started_at) FROM test_runs WHERE batch_id IS NULL))"
)


def object_key(day: date) -> str:
    return f"raw/{day:%Y}/{day.isoformat()}.tar.gz"


def facts_digest(manifest: dict) -> str:
    entries = [
        [t["name"], t["rows"], t["sha256"]] for t in manifest["tables"] if t["role"] == "fact"
    ]
    return hashlib.sha256(json.dumps([manifest["day"], entries]).encode()).hexdigest()


def oldest_day(database) -> date | None:
    """The UTC day of the oldest batch, or of the oldest run without a batch."""
    with connect(database) as conn:
        first = conn.execute(f"SELECT {OLDEST}").fetchone()[0]
    return first.astimezone(UTC).date() if first else None


def waiting(database, day: date, now: datetime) -> str | None:
    """Why the day is not due yet (read-only), or None."""
    with connect(database) as conn:
        select_day(conn, day)
        return pending(conn, day, now)


def store(spaces: Spaces, path: Path, manifest: dict) -> dict[str, Any]:
    """Upload the day file unless its facts are already stored; return the verified object."""
    key = object_key(date.fromisoformat(manifest["day"]))
    meta = {"facts": facts_digest(manifest)}
    # A rerun after a crash finds the object: only the day's facts must still be the same.
    return spaces.put_verified(
        key, path, file_digests(path), meta, existing=("facts",), what="the day's rows"
    )


def purge_retried(database, day: date, manifest: dict, now: datetime, until: float) -> dict:
    """purge_day, tried again after a lock or statement timeout or a deadlock while time lasts."""
    attempt = 1
    while True:
        log.info("archive: purge of %s, attempt %d of %d", day, attempt, ATTEMPTS)
        try:
            return purge_day(database, day, manifest, now, until=until) | {"attempts": attempt}
        except RETRIED as exc:
            stopped = f"attempt {attempt} of {ATTEMPTS}: {type(exc).__name__}: {exc}"
            log.warning("archive: purge of %s stopped at %s", day, stopped)
            if attempt == ATTEMPTS or until - time.monotonic() < PAUSE_S:
                raise ArchiveError(f"{day}: purge stopped at {stopped}") from exc
        time.sleep(PAUSE_S)
        attempt += 1


def archive_day(
    database, spaces: Spaces, day: date, workdir: Path, now: datetime, until: float
) -> dict:
    path, manifest = export_day(database, day, workdir)
    try:
        stored = store(spaces, path, manifest)
        purged = purge_retried(database, day, manifest, now, until)
    finally:
        path.unlink(missing_ok=True)
    return {"day": day.isoformat(), "object": stored, **purged}


def run_due(database, spaces: Spaces, workdir: Path, now: datetime, max_days: int = MAX_DAYS):
    """Archive the due days, oldest first; a summary for the job log."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    archived, reason, until = [], None, detach.deadline()
    while len(archived) < max_days:
        day = oldest_day(database)
        if day is None:
            reason = "no raw rows"
            break
        if archived and day.isoformat() <= archived[-1]["day"]:
            raise ArchiveError(f"{day} still holds rows after it was archived")
        reason = waiting(database, day, now)
        if reason:
            reason = f"{day}: {reason}"
            break
        archived.append(archive_day(database, spaces, day, workdir, now, until))
    summary = {"archived": [a["day"] for a in archived], "waiting": reason}
    summary["deleted_rows"] = sum(sum(a["deleted"].values()) for a in archived)
    oldest = oldest_day(database)
    if oldest and day_range(oldest)[0] < now - timedelta(days=RAW_DAYS + STALL_DAYS):
        raise ArchiveError(f"archive stalled: {oldest} still holds rows ({summary})")
    return summary
