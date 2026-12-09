"""How a node's run ends: finish_run, fail_run and refuse_run (nodework.py re-exports them), with
the run lookup and the counters that nodework.py's other transitions share. The lock order is
batches.py's.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg

from .. import proxy_login
from ..browser.contracts import BROWSER_KIND, CHROME_OUTDATED
from .batches import (
    _moment,
    census_down,
    census_recovered,
    census_retry,
    close_batch,
    run_finished,
)
from .browser_hosts import REASONS, chrome_outdated, finished
from .db import Database
from .sqlrows import _now, _row

COUNTERS = (
    "requests",
    "successes",
    "unique_ips",
    "challenges",
    "blocks",
    "timeouts",
    "proxy_errors",
    "bytes_up",
    "bytes_down",
)

# The run's end in one statement. The self-join (`was`) reads the row as it was before this update:
# `reaped` is whether a browser run the reaper abandoned (browser_hosts.REASONS) ends now, so
# an ordinary finish runs no other statement for it (ALERT-ABANDONED-1).
FINISH_SQL = (
    "UPDATE batch_runs br SET status=%(status)s,run_key=%(run_key)s,finished_at=%(now)s,"
    "last_progress_at=%(now)s,started_at=coalesce(br.started_at,%(started)s),"
    "stop_reason=%(stop_reason)s,error=%(error)s,"
    + ",".join(f"{key}=%({key})s" for key in COUNTERS)
    + " FROM batch_runs was JOIN test_batches b USING(batch_id) "
    "WHERE br.batch_id=%(batch)s AND br.node_id=%(node)s AND was.batch_id=br.batch_id "
    "AND was.product_id=br.product_id AND br.status IN ('running','uploading') "
    f"RETURNING br.status,br.product_id,(b.kind='{BROWSER_KIND}' AND was.error IN "
    f"({','.join(repr(reason) for reason in REASONS)})) AS reaped"
)


# A run whose upload was mostly refused for our account (refuse_run): failed, with its counters
# and refusal counts, and its start (its own, else its batch's) for its not-measured hour.
REFUSE_SQL = (
    "UPDATE batch_runs br SET status='failed',finished_at=%(now)s,last_progress_at=%(now)s,"
    "started_at=coalesce(br.started_at,%(now)s),stop_reason=coalesce(%(stop_reason)s,'error'),"
    "error=%(error)s,refused_count=%(refused)s,payment_count=%(payment)s,"
    + ",".join(f"{key}=%({key})s" for key in COUNTERS)
    + " FROM test_batches b WHERE b.batch_id=br.batch_id AND br.batch_id=%(batch)s "
    "AND br.node_id=%(node)s AND br.status IN ('running','uploading') "
    "RETURNING br.product_id,coalesce(br.start_at,b.start_at) AS start_at"
)
NOT_MEASURED_SQL = (
    "INSERT INTO not_measured_hours(product_id,hour,reason) VALUES (%s,%s,%s) "
    "ON CONFLICT DO NOTHING"
)
NOT_MEASURED_REASON = "account refused (PULSE-REFUSED-SKIP-1)"


def _counters(summary: dict[str, Any]) -> dict[str, int]:
    """A run's final COUNTERS from its summary."""
    return {
        "requests": summary.get("completed") or 0,
        "successes": summary.get("successes") or 0,
        "unique_ips": summary.get("unique_ips") or 0,
        **{key: summary.get(key) or 0 for key in COUNTERS[3:]},
    }


async def _run(conn: psycopg.AsyncConnection, node: dict, batch_id: int) -> dict | None:
    return await _row(
        conn,
        "SELECT br.*,b.status AS batch_status,b.kind,b.target_id,b.start_at AS batch_start_at "
        "FROM batch_runs br "
        "JOIN test_batches b USING(batch_id) WHERE br.batch_id=%s AND br.node_id=%s",
        (batch_id, node["node_id"]),
    )


async def finish_run(
    db: Database,
    node: dict,
    batch_id: int,
    summary: dict[str, Any],
    run_key: int,
    now: datetime | None = None,
) -> str:
    """Link the ingested run and take its final counters from the summary; then the barrier.

    Its tape events carry the run's own times (TAPE-TIME-1): census_finished its reported
    finish (never after `now`), a census outage's down and recovered the outage's start and end.
    A browser run done after the reaper abandoned it closes its alert (browser_hosts.finished).
    """
    now = _now(now)
    ended = min(_moment(summary.get("finished_at")) or now, now)
    completed = summary.get("status") == "completed"
    values = _counters(summary)
    for moment in {_moment(summary.get("started_at")) or now, now}:  # its events' months
        await db.ensure_partition("test_events", moment)
    async with db.transaction() as conn:
        await _row(conn, "SELECT 1 FROM test_batches WHERE batch_id=%s FOR UPDATE", (batch_id,))
        updated = await _row(
            conn,
            FINISH_SQL,
            values
            | {
                "status": "done" if completed else "failed",
                "run_key": run_key,
                "now": now,
                "started": now,
                "stop_reason": summary.get("stop_reason"),
                "error": None if completed else f"run {summary.get('status')}",
                "batch": batch_id,
                "node": node["node_id"],
            },
        )
        if updated is None:
            run = await _run(conn, node, batch_id)
            return run["status"] if run else "missing"
        product_id = updated["product_id"]
        await census_recovered(conn, batch_id, product_id, summary)
        await run_finished(conn, batch_id, product_id, ended)
        await census_down(conn, batch_id, product_id, summary)
        await close_batch(conn, batch_id, now)
        await census_retry(conn, batch_id, product_id, now)
        if updated["reaped"] and updated["status"] == "done":
            await finished(conn, batch_id)  # a run abandoned earlier closes its alert
        return updated["status"]


async def refuse_run(
    db: Database, node: dict, batch_id: int, summary: dict[str, Any], error: str
) -> str | None:
    """Fail a run whose upload was mostly refused for our account and not imported
    (upload_refused.py): its summary's counters and refusal counts (refused_count and
    payment_count, which the pulse evaluator reads), and the UTC hour it started in as not
    measured (not_measured_hours), so a window held through the refusal lifts once it is
    measured again.
    No census outage, recovery or rerun: the refusal is ours, not the network's."""
    now = _now(None)
    values = _counters(summary) | {
        "refused": (summary.get("errors") or {}).get(proxy_login.ERROR) or 0,
        "payment": proxy_login.payments(summary.get("status_codes")),
        "error": error[:500],
        "stop_reason": summary.get("stop_reason"),
        "now": now,
        "batch": batch_id,
        "node": node["node_id"],
    }
    await db.ensure_partition("test_events", now)
    async with db.transaction() as conn:
        await _row(conn, "SELECT 1 FROM test_batches WHERE batch_id=%s FOR UPDATE", (batch_id,))
        run = await _row(conn, REFUSE_SQL, values)
        if run is None:
            existing = await _run(conn, node, batch_id)
            return existing["status"] if existing else None
        start = run["start_at"].astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        await conn.execute(NOT_MEASURED_SQL, (run["product_id"], start, NOT_MEASURED_REASON))
        await run_finished(conn, batch_id, run["product_id"], now)
        await close_batch(conn, batch_id, now)
        return "failed"


async def fail_run(
    db: Database, node: dict, batch_id: int, error: str, now: datetime | None = None
) -> str | None:
    now = _now(now)
    await db.ensure_partition("test_events", now)
    async with db.transaction() as conn:
        await _row(conn, "SELECT 1 FROM test_batches WHERE batch_id=%s FOR UPDATE", (batch_id,))
        run = await _row(
            conn,
            "UPDATE batch_runs SET status='failed',error=%s,finished_at=%s,"
            "stop_reason=coalesce(stop_reason,'error') WHERE batch_id=%s AND node_id=%s "
            "AND status NOT IN ('done','failed','skipped','killed') RETURNING product_id",
            (error[:500], now, batch_id, node["node_id"]),
        )
        if run is None:
            existing = await _run(conn, node, batch_id)
            return existing["status"] if existing else None
        await run_finished(conn, batch_id, run["product_id"], now)
        await close_batch(conn, batch_id, now)
        if error.startswith(CHROME_OUTDATED):
            await chrome_outdated(conn, node, batch_id, error[:500], now)
        return "failed"
