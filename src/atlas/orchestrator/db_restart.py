"""CALC-DBRESTART-2: an info alert, digest only, when the database server restarted.

The job `db_restart` (every 5 minutes) reads the server's start time
(`pg_postmaster_start_time()`) and keeps the last one seen in the settings table under
`db_postmaster_start`. The first read only stores it. A different start time raises the info alert
`db_restarted`, one row per restart (dedupe key `db_restarted:<new start, ISO>`, data `previous`
and `current`), and stores the new one. The server alerts read the open info rows of this kind
(server-alerts.sh, DIGEST_INFO_KINDS) and the policy sends `manager:db_restarted*` to the daily
digest only: it never pages. The job acknowledges its rows once they are an hour old, so the
digest lists a restart once and never as open for more than 24 hours; it does the same for the
other digest-only info rows, browser_chrome_updated (orchestrator/chrome_updates.py, CHROME-AUTO-
UPDATE-1). A read that fails (the
server is down) raises nothing and logs one line; the calculate job's own failure and retry cover
that moment.
"""

from __future__ import annotations

import logging
from datetime import UTC
from typing import Any

import psycopg

from .db import Database, put_setting
from .events import raise_alert

KIND = "db_restarted"
DIGEST_KINDS = [KIND, "browser_chrome_updated"]  # info rows acknowledged once an hour old
KEY = "db_postmaster_start"
ACKNOWLEDGE = (
    "UPDATE alerts SET acknowledged_at=now() WHERE kind=ANY(%s) AND acknowledged_at IS NULL "
    "AND first_at < now() - interval '1 hour'"
)

log = logging.getLogger(__name__)


async def check(db: Database) -> dict[str, Any]:
    """The job `db_restart`: alert once when the server's start time changed."""
    try:
        async with db.transaction() as conn:
            result = await _compare(conn)
            acknowledged = (await conn.execute(ACKNOWLEDGE, (DIGEST_KINDS,))).rowcount
    except psycopg.Error as error:
        log.warning("db_restart: the database server's start time cannot be read (%s)", error)
        return {"skipped": "the database server cannot be read"}
    return result | ({"acknowledged": acknowledged} if acknowledged else {})


async def _compare(conn: psycopg.AsyncConnection) -> dict[str, Any]:
    row = await (await conn.execute("SELECT pg_postmaster_start_time() AS start")).fetchone()
    current = row["start"].astimezone(UTC).isoformat()
    stored = await (
        await conn.execute("SELECT value FROM settings WHERE key=%s FOR UPDATE", (KEY,))
    ).fetchone()
    previous = stored["value"] if stored else None
    if previous == current:
        return {"start": current}
    if previous is not None:
        message = (
            f"the database server restarted at {current}; "
            "a build running then fails and its retry runs at once"
        )
        data = {"previous": previous, "current": current}
        await raise_alert(
            conn, KIND, message, severity="info", dedupe_key=f"{KIND}:{current}", data=data
        )
    await put_setting(conn, KEY, current)
    return {"start": current, "restarted": previous is not None}
