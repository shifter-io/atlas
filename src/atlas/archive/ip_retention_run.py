"""IP-RETENTION-3: running the sweep of ip_retention.py (the job, and ip_retention_cli.py's
`atlas db ip-retention`).

- The orchestrator's daily `ip_retention` job (run_day): from 01:30 UTC, gap after gap (each
  HH:30-HH:55) until the sweep is done, its budget of work is spent, `ip_retention.enabled` goes
  off or the UTC day's last gap ends; the next day's run goes on where it stopped (an owed address
  walk, ip_retention.OWED, included). On the 1st of a month it owes a walk of every address.
  One summary line per run, with each step's batch figures; the runs in a row stopped at their
  budget, and those ending with no completed scan (IP-RETENTION-4), are counted in the settings
  `ip_retention.budget_runs` and `ip_retention.unscanned_runs` (the stall alert).
- `atlas db ip-retention --dry-run`: the cutoff and the rows a full sweep would delete per table,
  read only, in a gap, each statement under a timeout up to its end and never paused (a statement
  that did not finish is named and its count is null). `--apply`: one gap's run by hand
  (staging's rehearsal, a watched first production run), with the job's checks, locks, pace and
  budget; refused outside a gap (exit 2, nothing changed); an invariant failure exits 1.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from ..storage import connect
from .ip_retention import (
    APPLICATION,
    BUDGET_RUNS,
    OWED_FROM,
    STALL,
    STALL_ANYWAY,
    UNSEEN,
    USED,
    InvariantBroken,
    Pace,
    Stalled,
    Sweep,
    bounded,
    cutoff,
    gap_end,
    iso,
    next_gap,
    scan_keys,
    utc_now,
    violations,
)

log = logging.getLogger(__name__)
FINAL = ("done", "budget", "disabled")  # a run ends; any other stop waits for the next gap
DUTY = 0.5  # orchestrator.db.DEFAULTS' ip_retention.duty
STREAK = (  # a run in a row more (n=1) or none (n=0)
    "INSERT INTO settings AS s(key,value) VALUES (%(key)s,to_jsonb(%(n)s)) "
    "ON CONFLICT(key) DO UPDATE SET value=to_jsonb(CASE WHEN %(n)s=1 THEN "
    "(s.value#>>'{}')::int+1 ELSE 0 END),updated_at=now() RETURNING (value#>>'{}')::int"
)
CANDIDATES = (
    "INSERT INTO ipr_candidates SELECT DISTINCT ip_id FROM ipr_keys k WHERE NOT EXISTS (SELECT "
    "1 FROM product_ips m WHERE m.ip_id=k.ip_id AND m.last_seen>=%s)"
)
ORPHANS = (  # the addresses a walk deletes beyond the candidates: no product_ips row (E2 first)
    "FROM ip_addresses a WHERE " + UNSEEN.format("a") + " AND NOT EXISTS "
    "(SELECT 1 FROM ipr_candidates c WHERE c.ip_id=a.ip_id)"
)
E2_ROWS = f"FROM ip_enrichment e {{}} WHERE e.release_id>={USED} OR {USED} IS NULL"
# The dry run's counts: (name, the statement it needs, query).
COUNTS = (
    ("product_ips", "scan_keys", "SELECT count(*) FROM ipr_keys"),
    ("ip_enrichment_e1", None, f"SELECT count(*) FROM ip_enrichment WHERE release_id<{USED}"),
    (
        "ip_enrichment_e2",
        "candidates",
        "SELECT count(*) " + E2_ROWS.format("JOIN ipr_candidates USING(ip_id)"),
    ),
    ("ip_addresses", "candidates", "SELECT count(*) FROM ipr_candidates"),
    ("ip_addresses_walk", "candidates", "SELECT count(*) " + ORPHANS),
    (
        "ip_enrichment_e2_walk",
        "candidates",
        "SELECT count(*) " + E2_ROWS.format(f"JOIN (SELECT a.ip_id {ORPHANS}) w USING(ip_id)"),
    ),
)
WALK = (
    "ip_addresses_walk and ip_enrichment_e2_walk: what a walk of every address (the 1st of a "
    "month, or an owed one) deletes too: the addresses with no product_ips row, with their "
    "enrichment"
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
        "check_completed": sweep.checked,
        "scan_completed": sweep.scanned is not None,
        "work_seconds": round(sweep.pace.spent.total_seconds(), 1),
        "batches": sweep.pace.batches,
        "longest_batch_seconds": round(sweep.pace.longest, 2),
        **sweep.pace.figures(),
        "beside_build": sweep.beside_build,
        "networks_skipped": sorted(sweep.skipped),
        "ingest_busy": sweep.busy,
    }


def stall(sweep: Sweep, budget_runs: int = 0, unscanned_runs: int = 0) -> None:
    """Raise Stalled when old rows are left (STALL unless the run stopped at its budget,
    STALL_ANYWAY), after BUDGET_RUNS runs in a row ended with no completed scan (naming what
    stopped this one), or as many stopped at the budget. Never after the operator switched the
    job off."""
    if sweep.stopped == "disabled":
        return
    oldest, now = sweep.oldest_left(), sweep.pace.clock()
    late = oldest is not None and oldest < now - STALL and sweep.stopped != "budget"
    if late or (oldest is not None and oldest < now - STALL_ANYWAY):
        raise Stalled(f"product_ips rows last seen {oldest} are left ({sweep.stopped})")
    if unscanned_runs >= BUDGET_RUNS:
        cancelled = max(sweep.pace.cancelled, key=lambda c: c["seconds"], default=None)
        longest = f"{cancelled['statement']} {cancelled['seconds']} s" if cancelled else "none"
        raise Stalled(
            f"the sweep's scan did not complete in {unscanned_runs} runs in a row "
            f"({sweep.stopped}, the longest cancelled statement {longest})"
        )
    if budget_runs >= BUDGET_RUNS:
        raise Stalled(f"{budget_runs} runs in a row stopped at their budget")


def owed_from(conn) -> int | None:
    """Where an owed address walk starts (ip_retention.OWED), or None."""
    row = conn.execute(OWED_FROM).fetchone()
    return row[0] if row else None


def _not_finished(name: str, needs: str | None, missing: list[dict[str, str]], end, clock):
    """Why the dry run's statement `name` cannot run, or None."""
    if needs in {m["statement"] for m in missing}:
        return f"needs:{needs}"
    return "gap_ended" if clock() >= end else None


def dry_run(conn, clock=None) -> dict[str, Any] | None:
    """What a full sweep would delete now, per table, and the cutoff; None outside a gap (nothing
    run). Deletes nothing from the per-IP tables (over a connection of its own: its TEMP tables).
    Each heavy statement runs under a statement_timeout up to the gap's end, never paused; one
    that did not finish is listed in not_finished with its reason and its figure is null."""
    clock = clock or utc_now
    now = clock()
    end = gap_end(now)
    if end is None:
        return None
    found, held = cutoff(conn, now)
    missing: list[dict[str, str]] = []
    seconds: dict[str, float] = {}

    def run(name: str, needs: str | None, call, *args):
        if reason := _not_finished(name, needs, missing, end, clock):
            missing.append({"statement": name, "reason": reason})
            return None
        result, began = bounded(conn, end, clock, call, *args)
        seconds[name] = round((clock() - began).total_seconds(), 3)
        if result is None:
            missing.append({"statement": name, "reason": "cancelled"})
        return result

    def one(query: str) -> int:
        return conn.execute(query).fetchone()[0]

    violated = run("invariant_check", None, violations, conn, now, found)
    scanned = run("scan_keys", None, scan_keys, conn, now, found) or {}
    run("candidates", "scan_keys", lambda: conn.execute(CANDIDATES, (found,)).rowcount)
    counts = {name: run(name, needs, one, query) for name, needs, query in COUNTS}
    return {
        "cutoff": iso(found),
        "held_by_archive": held,
        "oldest_last_seen": iso(scanned.get("oldest")),
        "held_rows": scanned.get("held"),
        "invariant_violations": violated,
        "address_walk_owed_from": owed_from(conn),
        "would_delete": counts,
        "walk": WALK,
        "statement_seconds": seconds,
        "not_finished": missing,
    }


def streak(conn, key: str, grows: bool) -> int:
    """The setting key's runs in a row, this one included when it grows (else 0)."""
    return conn.execute(STREAK, {"key": key, "n": int(grows)}).fetchone()[0]


def _finish(sweep: Sweep, runs: dict[str, int | None] | None = None) -> dict[str, Any]:
    found = summary(sweep) | (runs or {})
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
    runs = streak(sweep.conn, "ip_retention.budget_runs", sweep.stopped == "budget")
    unscanned = None  # disabled: neither read nor written
    if sweep.stopped != "disabled":
        unscanned = streak(sweep.conn, "ip_retention.unscanned_runs", sweep.scanned is None)
    summary = _finish(sweep, {"budget_runs": runs, "unscanned_runs": unscanned})
    stall(sweep, runs, unscanned or 0)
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
            await asyncio.to_thread(_finish, sweep)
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
    return None if sweep.gap() == "outside_gap" else _finish(sweep)
