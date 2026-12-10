"""IP-RETENTION-3: running the sweep of ip_retention.py (the job, and ip_retention_cli.py's
`atlas db ip-retention`).

- The orchestrator's daily `ip_retention` job (run_day): from 01:30 UTC, gap after gap (each
  HH:30-HH:55) until the sweep is done, its budget of work is spent, `ip_retention.enabled` goes
  off or the UTC day's last gap ends; the next day's run goes on where it stopped (an owed address
  walk, ip_retention.OWED, included). On the 1st of a month it owes a walk of every address.
  One summary line per run; the runs stopped at their
  budget in a row are counted in the setting `ip_retention.budget_runs` (the stall alert).
- `atlas db ip-retention --dry-run`: the cutoff and the rows a full sweep would delete per table,
  read only, at any time. `--apply`: one gap's run by hand (staging's rehearsal, a watched first
  production run), with the job's checks, locks, pace and budget; refused outside a gap (exit 2,
  nothing changed); an invariant failure exits 1.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any

from ..storage import connect
from .ip_retention import (
    APPLICATION,
    BUDGET_RUNS,
    OWED_FROM,
    STALL,
    STALL_ANYWAY,
    USED,
    InvariantBroken,
    Pace,
    Stalled,
    Sweep,
    cutoff,
    iso,
    next_gap,
    scan_keys,
    utc_now,
    violations,
)

log = logging.getLogger(__name__)
FINAL = ("done", "budget", "disabled")  # a run ends; any other stop waits for the next gap
DUTY = 0.5  # orchestrator.db.DEFAULTS' ip_retention.duty
COUNT_BUDGET_RUNS = (
    "INSERT INTO settings AS s(key,value) VALUES ('ip_retention.budget_runs',to_jsonb(%(n)s)) "
    "ON CONFLICT(key) DO UPDATE SET value=to_jsonb(CASE WHEN %(n)s=1 THEN "
    "(s.value#>>'{}')::int+1 ELSE 0 END),updated_at=now() RETURNING (value#>>'{}')::int"
)


def summary(sweep: Sweep) -> dict[str, Any]:
    """The run's summary, logged once."""
    scanned = sweep.scanned or {}
    return {
        "cutoff": iso(sweep.found),
        "held_by_archive": sweep.held,
        "stopped": sweep.stopped,
        "deleted": sweep.deleted,
        "oldest_last_seen": iso(scanned.get("oldest")),
        "oldest_left": iso(sweep.oldest_left()),
        "older_than_31d": scanned.get("older_than_31d"),
        "held_rows": scanned.get("held"),
        "address_walk_owed_from": owed_from(sweep.conn),
        "work_seconds": round(sweep.pace.spent.total_seconds(), 1),
        "batches": sweep.pace.batches,
        "longest_batch_seconds": round(sweep.pace.longest, 2),
        "beside_build": sweep.beside_build,
        "networks_skipped": sorted(sweep.skipped),
        "ingest_busy": sweep.busy,
    }


def stall(sweep: Sweep, budget_runs: int = 0) -> None:
    """Raise Stalled when old rows are left (STALL unless the run stopped at its budget,
    STALL_ANYWAY), or after BUDGET_RUNS runs in a row stopped at the budget. Never after the
    operator switched the job off."""
    if sweep.stopped == "disabled":
        return
    oldest, now = sweep.oldest_left(), sweep.pace.clock()
    late = oldest is not None and oldest < now - STALL and sweep.stopped != "budget"
    if late or (oldest is not None and oldest < now - STALL_ANYWAY):
        raise Stalled(f"product_ips rows last seen {oldest} are left ({sweep.stopped})")
    if budget_runs >= BUDGET_RUNS:
        raise Stalled(f"{budget_runs} runs in a row stopped at their budget")


def owed_from(conn) -> int | None:
    """Where an owed address walk starts (ip_retention.OWED), or None."""
    row = conn.execute(OWED_FROM).fetchone()
    return row[0] if row else None


def dry_run(conn, now: datetime | None = None) -> dict[str, Any]:
    """What a full sweep would delete now, per table, and the cutoff; deletes nothing from the
    per-IP tables (over a connection of its own: its TEMP tables)."""
    now = now or utc_now()
    found, held = cutoff(conn, now)
    scanned = scan_keys(conn, now, found)
    conn.execute(
        "INSERT INTO ipr_candidates SELECT DISTINCT ip_id FROM ipr_keys k WHERE NOT EXISTS (SELECT "
        "1 FROM product_ips m WHERE m.ip_id=k.ip_id AND m.last_seen>=%s)",
        (found,),
    )

    def one(query: str) -> int:
        return conn.execute(query).fetchone()[0]

    return {
        "cutoff": iso(found),
        "held_by_archive": held,
        "oldest_last_seen": iso(scanned["oldest"]),
        "held_rows": scanned["held"],
        "invariant_violations": violations(conn, now, found),
        "address_walk_owed_from": owed_from(conn),
        "would_delete": {
            "product_ips": one("SELECT count(*) FROM ipr_keys"),
            "ip_enrichment_e1": one(f"SELECT count(*) FROM ip_enrichment WHERE release_id<{USED}"),
            "ip_enrichment_e2": one(
                "SELECT count(*) FROM ip_enrichment JOIN ipr_candidates USING(ip_id) "
                f"WHERE release_id>={USED} OR {USED} IS NULL"
            ),
            "ip_addresses": one("SELECT count(*) FROM ipr_candidates"),
        },
    }


def budget_runs(conn, stopped: str | None) -> int:
    """The runs in a row stopped at their budget, this one included (0 after any other stop)."""
    return conn.execute(COUNT_BUDGET_RUNS, {"n": int(stopped == "budget")}).fetchone()[0]


def _finish(sweep: Sweep, runs: int | None) -> dict[str, Any]:
    found = summary(sweep) | ({} if runs is None else {"budget_runs": runs})
    log.info("ip_retention: %s", json.dumps(found))
    return found


async def _day(sweep: Sweep, sleep) -> None:
    """The day's gaps, each in a thread; between them the connection is idle, outside any
    transaction, while this waits with sleep."""
    day = sweep.pace.clock().date()
    while await asyncio.to_thread(sweep.gap) not in FINAL:
        start = next_gap(sweep.pace.clock())
        if start.date() != day:
            return
        await sleep((start - sweep.pace.clock()).total_seconds())


def _end(sweep: Sweep) -> dict[str, Any]:
    runs = budget_runs(sweep.conn, sweep.stopped)
    summary = _finish(sweep, runs)
    stall(sweep, runs)
    return summary


async def run_day(credentials_file, pace: Pace, sleep=asyncio.sleep) -> dict[str, Any]:
    """The orchestrator's daily run over a connection of its login; its summary. Raises
    InvariantBroken or Stalled, which the scheduler alerts as job_failed:ip_retention."""
    conn = await asyncio.to_thread(connect, credentials_file, APPLICATION)
    try:
        conn.autocommit = True
        sweep = Sweep(conn, pace, job=True, all_addresses=pace.clock().day == 1)
        try:
            await _day(sweep, sleep)
        except InvariantBroken:
            await asyncio.to_thread(_finish, sweep, None)
            raise
        return await asyncio.to_thread(_end, sweep)
    finally:
        await asyncio.to_thread(conn.close)


def _setting(conn, key: str, default: Any) -> Any:
    row = conn.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
    return default if row is None else row[0]


def apply_gap(conn, budget_minutes: float, all_addresses: bool = False) -> dict[str, Any] | None:
    """One gap's run by hand (ip_retention.duty's pace, or DUTY); its summary, or None outside
    a gap (nothing done)."""
    duty = float(_setting(conn, "ip_retention.duty", DUTY))
    pace = Pace(timedelta(minutes=budget_minutes), duty, clock=utc_now)
    sweep = Sweep(conn, pace, all_addresses=all_addresses)
    return None if sweep.gap() == "outside_gap" else _finish(sweep, None)
