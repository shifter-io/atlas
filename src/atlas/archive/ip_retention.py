"""IP-RETENTION-3: the per-IP tables keep 30 days (docs/plans/ip-retention.md, sections 2 and 4).

Cutoff: the earliest of now - KEEP, the start of the oldest UTC day still holding raw rows (a
stalled archive holds the sweep back) and the oldest ip_observations bucket. Every batch is a
transaction of its own and re-checks its rule, so a stopped run is restarted by the next one:
1. product_ips last seen before the cutoff (keys from one scan into a TEMP table), PRODUCT_BATCH
   per network in key order, under the ingest lock shared then the network's lock (the imports'
   order, NETWORK_WAIT; a network whose lock stays held waits for the next gap);
2. ip_enrichment E1: the releases older than the oldest one a stored run uses;
3. for the addresses whose product_ips rows went, E2 (ip_enrichment of ids without product_ips),
   then ip_addresses without either. Each step-1 batch also lowers the setting OWED (an address
   walk is owed from that id) in its transaction; a later run (or the 1st of a month, from 0)
   walks every address from it, keeping its place there, and it goes once nothing is left.
   2 and 3 take the ingest lock exclusively, only tried: an import holds it shared for its whole
   session (IMPORT-LOCK-SCOPE-1), so no address it found goes before its writes join it.
The invariant behind the dropped ip_observations key (every observed IP keeps its product_ips
row): before its first delete a run checks the observations older than RAW_DAYS (a held or a
restored day; newer ones were imported with their row), and before each step the cutoff must not
move earlier; else InvariantBroken, nothing more deleted. Work happens only in the GAP minutes of
each UTC hour, beside a build if one runs (counted), paced to `duty` of the time, within a budget of
work; never inside a transaction while it pauses or waits (autocommit). ip_retention_run.py runs it.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from ..calculated.run_lock import KEY as CALCULATION_KEY
from ..orchestrator.partitions_ahead import CALCULATING
from ..partitions import RAW_DAYS
from ..storage_locks import INGEST_LOCK, NETWORK_LOCK
from .job import OLDEST

KEEP = timedelta(days=31)
# Stalled: rows older than STALL left by a run not stopped at its budget, older than STALL_ANYWAY
# whatever stopped it, or BUDGET_RUNS runs in a row stopped at the budget (never catching up).
STALL, STALL_ANYWAY, BUDGET_RUNS = timedelta(days=33), timedelta(days=38), 3
GAP = (30, 55)  # HH:30 to HH:55 UTC, away from the hour starts' uploads
PRODUCT_BATCH, RELEASE_BATCH, ADDRESS_CHUNK = 10_000, 50_000, 5_000
NETWORK_WAIT, BUSY_PAUSE_S = "5s", 1.0
SAMPLE = 4096  # batch durations kept per step for p50/p99 (a uniform sample past it)
APPLICATION = "application_name=atlas-ip-retention"
DELETED = ("product_ips", "ip_enrichment_e1", "ip_enrichment_e2", "ip_addresses")
CUTOFF = f"SELECT {OLDEST},(SELECT min(bucket_start) FROM ip_observations)"
SLICE = (
    "SELECT count(*) FROM (SELECT DISTINCT s.product_id,o.ip_id FROM ip_observations o "
    "JOIN test_runs t USING(run_key) JOIN scope_stats s USING(scope_id) "
    "WHERE o.bucket_start<%(edge)s) x WHERE NOT EXISTS (SELECT 1 FROM product_ips m "
    "WHERE (m.product_id,m.ip_id)=(x.product_id,x.ip_id) AND m.last_seen>=%(cutoff)s)"
)
GO_ON = f"SELECT ({CALCULATING}),(SELECT value FROM settings WHERE key='ip_retention.enabled')"
TRY_EXCLUSIVE = f"SELECT pg_try_advisory_xact_lock({INGEST_LOCK})"
TEMP = (
    "CREATE TEMP TABLE IF NOT EXISTS ipr_keys(provider text,product_id integer,ip_id bigint,"
    "last_seen timestamptz) ON COMMIT PRESERVE ROWS",
    "CREATE TEMP TABLE IF NOT EXISTS ipr_candidates(ip_id bigint PRIMARY KEY) "
    "ON COMMIT PRESERVE ROWS",
    "TRUNCATE ipr_keys,ipr_candidates",
)
SCAN = (
    "INSERT INTO ipr_keys SELECT p.provider,m.product_id,m.ip_id,m.last_seen FROM product_ips m "
    "JOIN products p USING(product_id) WHERE m.last_seen<%s"
)
HELD = "SELECT count(*),min(last_seen) FROM ipr_keys WHERE last_seen>=%s"
PRODUCTS = (
    "WITH k AS (DELETE FROM ipr_keys WHERE ctid=ANY(ARRAY(SELECT ctid FROM ipr_keys WHERE "
    "provider=%(p)s ORDER BY product_id,ip_id LIMIT %(n)s)) RETURNING product_id,ip_id),"
    "d AS (DELETE FROM product_ips m USING k WHERE (m.product_id,m.ip_id)=(k.product_id,k.ip_id) "
    "AND m.last_seen<%(cutoff)s RETURNING m.ip_id),c AS (INSERT INTO ipr_candidates "
    "SELECT DISTINCT ip_id FROM d ON CONFLICT DO NOTHING) "
    "SELECT (SELECT count(*) FROM k),(SELECT count(*) FROM d),(SELECT min(ip_id) FROM d)"
)
OWED = "ip_retention.address_after"
OWE = (  # an address walk is owed from id (the lowest wins)
    f"INSERT INTO settings AS s(key,value) VALUES ('{OWED}',to_jsonb(%(id)s::bigint)) ON CONFLICT"
    "(key) DO UPDATE SET value=to_jsonb(least((s.value#>>'{}')::bigint,%(id)s::bigint)),"
    "updated_at=now()"
)
OWED_FROM = f"SELECT (value#>>'{{}}')::bigint FROM settings WHERE key='{OWED}'"
# The walk's place, saved with each chunk. A lower id a step-1 batch owed meanwhile is overwritten:
# that batch's candidates are all cleaned before the walk goes on (_addresses), and a run stopped
# before then never gets here, so its owed id stays.
WALKED = f"UPDATE settings SET value=to_jsonb(%(last)s::bigint),updated_at=now() WHERE key='{OWED}'"
USED = "(SELECT min(release_id) FROM run_enrichments)"
OLD_RELEASES = (  # those still holding rows (ip_enrichment_location starts with release_id)
    f"SELECT release_id FROM dbip_releases r WHERE release_id<{USED} AND EXISTS "
    "(SELECT 1 FROM ip_enrichment e WHERE e.release_id=r.release_id) ORDER BY 1"
)
E1 = (
    "DELETE FROM ip_enrichment WHERE ctid=ANY(ARRAY(SELECT ctid FROM ip_enrichment WHERE "
    f"release_id=%(r)s LIMIT %(n)s)) AND release_id=%(r)s AND %(r)s<{USED}"
)
UNSEEN = "NOT EXISTS (SELECT 1 FROM product_ips m WHERE m.ip_id={}.ip_id)"
E2 = "DELETE FROM ip_enrichment e WHERE e.ip_id=ANY(%(ids)s) AND " + UNSEEN.format("e")
ADDRESSES = (
    "DELETE FROM ip_addresses a WHERE a.ip_id=ANY(%(ids)s) AND " + UNSEEN.format("a") + " AND "
    "NOT EXISTS (SELECT 1 FROM ip_enrichment e WHERE e.ip_id=a.ip_id)"
)
PROCESSED = "DELETE FROM ipr_candidates WHERE ip_id=ANY(%(ids)s)"
NEXT_CANDIDATES = "SELECT ip_id FROM ipr_candidates ORDER BY ip_id LIMIT %s"
NEXT_ADDRESSES = "SELECT ip_id FROM ip_addresses WHERE ip_id>%s ORDER BY ip_id LIMIT %s"


class IpRetentionError(RuntimeError):
    """The sweep stopped for a reason the operator must see (job_failed:ip_retention)."""

    kind = "ip_retention"


class InvariantBroken(IpRetentionError):
    """An observation would lose its product_ips row or its address: nothing more is deleted."""

    kind = "invariant"


class Stalled(IpRetentionError):
    """Old product_ips rows are left behind (STALL, STALL_ANYWAY, BUDGET_RUNS)."""

    kind = "stalled"


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def cutoff(conn, now: datetime) -> tuple[datetime, bool]:
    """(the cutoff, whether the archive or an old observation holds it before now - KEEP)."""
    raw, bucket = conn.execute(CUTOFF).fetchone()
    day = raw.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) if raw else None
    found = min(moment for moment in (now - KEEP, day, bucket) if moment is not None)
    return found, found < now - KEEP


def gap_end(now: datetime) -> datetime | None:
    """The end of the gap now is in, or None outside one."""
    if GAP[0] <= now.minute < GAP[1]:
        return now.replace(minute=GAP[1], second=0, microsecond=0)
    return None


def next_gap(now: datetime) -> datetime:
    """The start of the next gap after now."""
    start = now.replace(minute=GAP[0], second=0, microsecond=0)
    return start if start > now else start + timedelta(hours=1)


def violations(conn, now: datetime, found: datetime) -> int:
    """The observations older than RAW_DAYS whose network's product_ips row is missing or would
    be deleted at the cutoff `found` (SLICE)."""
    edge = now - timedelta(days=RAW_DAYS)
    return conn.execute(SLICE, {"edge": edge, "cutoff": found}).fetchone()[0]


def scan_keys(conn, now: datetime, found: datetime) -> dict[str, Any]:
    """Fill ipr_keys with the keys last seen before now - KEEP; keep those before the cutoff and
    return what the scan saw: their count, the oldest last_seen, and the rows held back."""
    for statement in TEMP:
        conn.execute(statement)
    conn.execute(SCAN, (now - KEEP,))
    count, oldest = conn.execute("SELECT count(*),min(last_seen) FROM ipr_keys").fetchone()
    held, held_oldest = conn.execute(HELD, (found,)).fetchone()
    conn.execute("DELETE FROM ipr_keys WHERE last_seen>=%s", (found,))
    conn.execute("CREATE INDEX IF NOT EXISTS ipr_keys_order ON ipr_keys(provider,product_id,ip_id)")
    return {"older_than_31d": count, "oldest": oldest, "held": held, "held_oldest": held_oldest}


def bounded(conn, end: datetime, clock, call, *args) -> tuple[Any, datetime]:
    """(call(*args), or None when its statement_timeout up to end cancelled it; when it began).
    call never returns None."""
    began = clock()
    seconds = max(1, int((end - began).total_seconds()))
    conn.execute("SELECT set_config('statement_timeout',%s,false)", (f"{seconds}s",))
    try:
        return call(*args), began
    except psycopg.errors.QueryCanceled:
        return None, began
    finally:
        conn.execute("SELECT set_config('statement_timeout','0',false)")


@dataclass
class Timings:
    """One step's batch durations (IP-RETENTION-4): the count, the longest and a bounded sample."""

    count: int = 0
    longest: float = 0.0
    sample: list[float] = field(default_factory=list)

    def add(self, seconds: float) -> None:
        self.count += 1
        self.longest = max(self.longest, seconds)
        if len(self.sample) < SAMPLE:
            self.sample.append(seconds)
        elif (slot := random.randrange(self.count)) < SAMPLE:
            self.sample[slot] = seconds

    def figures(self) -> dict[str, float]:
        ordered = sorted(self.sample)

        def rank(share: float) -> float:  # the nearest rank
            return round(ordered[max(0, math.ceil(share * len(ordered)) - 1)], 3)

        return {
            "batches": self.count,
            "p50": rank(0.5),
            "p99": rank(0.99),
            "longest": round(self.longest, 3),
        }


@dataclass
class Pace:
    """The run's clock, pacing and work time: after a batch of s seconds it pauses
    s * (1 - duty) / duty; only the batches count as work (the budget). Each step's durations go
    to `steps`; a long statement cancelled at the gap's end goes to `cancelled` instead."""

    budget: timedelta
    duty: float = 0.5
    clock: Callable[[], datetime] = utc_now
    pause: Callable[[float], None] = time.sleep
    spent: timedelta = timedelta()
    batches: int = 0
    longest: float = 0.0
    steps: dict[str, Timings] = field(default_factory=dict)
    cancelled: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not 0 < self.duty <= 1:
            raise ValueError(f"ip_retention.duty must be above 0 and at most 1, not {self.duty}")

    def after(self, began: datetime, step: str, cancelled: bool = False) -> None:
        """Count the batch of `step` that began then and pause after it."""
        took = self.clock() - began
        seconds = took.total_seconds()
        self.spent += took
        self.batches += 1
        self.longest = max(self.longest, seconds)
        if cancelled:
            self.cancelled.append({"statement": step, "seconds": round(seconds, 1)})
        else:
            self.steps.setdefault(step, Timings()).add(seconds)
        self.pause(seconds * (1 - self.duty) / self.duty)

    def figures(self) -> dict[str, Any]:
        """Each step's batch count, p50, p99 and longest, in seconds, and the cancelled ones."""
        steps = {step: timings.figures() for step, timings in self.steps.items()}
        return {"batch_seconds": steps, "cancelled": self.cancelled}

    def over(self) -> bool:
        return self.spent >= self.budget


@dataclass
class Sweep:
    """One run of the sweep over its own connection (autocommit; its TEMP tables), gap by gap.
    `job`: the orchestrator's run, which stops once ip_retention.enabled is off."""

    conn: psycopg.Connection
    pace: Pace
    job: bool = False
    all_addresses: bool = False
    found: datetime | None = None
    held: bool = False
    scanned: dict[str, Any] | None = None
    checked: bool = False
    end: datetime | None = None
    after: int | None = None  # the address walk's place, while one is owed
    busy: int = 0
    beside_build: int = 0
    skipped: set[str] = field(default_factory=set)
    deleted: dict[str, int] = field(default_factory=lambda: dict.fromkeys(DELETED, 0))
    stopped: str | None = None

    def gap(self) -> str:
        """Work in the current gap until done or stopped; the stop reason, also in `stopped`:
        done, network_busy (a network's lock stayed held), budget, gap_end, disabled or
        outside_gap."""
        self.end = gap_end(self.pace.clock())
        self.skipped.clear()
        self.stopped = "outside_gap" if self.end is None else self._steps()
        return self.stopped

    def _halt(self) -> str | None:
        """Why the work must stop before its next batch, or None. Counts a batch beside a build."""
        if self.pace.clock() >= self.end:
            return "gap_end"
        if self.pace.over():
            return "budget"
        calculating, enabled = self.conn.execute(GO_ON, (CALCULATION_KEY,)).fetchone()
        self.beside_build += bool(calculating)
        return "disabled" if self.job and enabled is not True else None

    def _guard(self) -> None:
        """The cutoff again: an earlier one means older raw rows arrived (a restore)."""
        found, held = cutoff(self.conn, self.pace.clock())
        if self.found is None:
            self.found, self.held = found, held
            if self.all_addresses:
                self.conn.execute(OWE, {"id": 0})
            owed = self.conn.execute(OWED_FROM).fetchone()
            self.after = owed[0] if owed else None
        elif found < self.found:
            raise InvariantBroken(f"the cutoff moved back to {found} from {self.found}")

    def _long(self, name: str, call, *args):
        """call(*args), the long statement `name`, under a statement_timeout up to the gap's end,
        as a paced batch; None on the timeout."""
        found, began = bounded(self.conn, self.end, self.pace.clock, call, *args)
        self.pace.after(began, name, cancelled=found is None)
        return found

    def _steps(self) -> str:
        for step in (self._check, self._products, self._releases, self._addresses):
            reason = self._halt()
            if reason:
                return reason
            self._guard()
            reason = step()
            if reason:
                return reason
        return "network_busy" if self.skipped else "done"

    def _check(self) -> str | None:
        if self.checked:
            return None
        found = self._long("invariant_check", violations, self.conn, self.pace.clock(), self.found)
        if found is None:
            return "gap_end"
        if found:
            raise InvariantBroken(f"{found} observed IPs older than {RAW_DAYS} days lack a row")
        self.checked = True
        return None

    def _products(self) -> str | None:
        if self.scanned is None:
            self.scanned = self._long(
                "scan_keys", scan_keys, self.conn, self.pace.clock(), self.found
            )
            if self.scanned is None:
                return "gap_end"
        networks = self.conn.execute("SELECT DISTINCT provider FROM ipr_keys ORDER BY 1")
        for (network,) in networks.fetchall():
            reason = self._network(network)
            if reason:
                return reason
        return None

    def _product_batch(self, network: str) -> int | None:
        """One batch of the network's keys under its lock: the keys taken, or None when the lock
        stayed held."""
        began = self.pace.clock()
        try:
            with self.conn.transaction():
                self.conn.execute(f"SET LOCAL lock_timeout='{NETWORK_WAIT}'")
                self.conn.execute(f"SELECT pg_advisory_xact_lock_shared({INGEST_LOCK})")
                lock = f"SELECT pg_advisory_xact_lock({NETWORK_LOCK},hashtext(%s))"
                self.conn.execute(lock, (network,))
                params = {"p": network, "n": PRODUCT_BATCH, "cutoff": self.found}
                keys, deleted, low = self.conn.execute(PRODUCTS, params).fetchone()
                if low is not None:
                    self.conn.execute(OWE, {"id": low - 1})
        except psycopg.errors.LockNotAvailable:
            return None
        finally:
            self.pace.after(began, "product_ips")
        self.deleted["product_ips"] += deleted
        return keys

    def _network(self, network: str) -> str | None:
        """The network's keys, batch by batch, until none is left or its lock stays held."""
        while (reason := self._halt()) is None:
            keys = self._product_batch(network)
            if keys is None:
                self.skipped.add(network)
                return None
            if keys < PRODUCT_BATCH:
                return None
        return reason

    def _exclusive(self, step: str, statements) -> tuple[str | None, list[int]]:
        """The statements in one transaction under the ingest lock held exclusively, tried until
        no import holds it: (a stop reason, their row counts)."""
        while (reason := self._halt()) is None:
            began, counts = self.pace.clock(), None
            with self.conn.transaction():
                if self.conn.execute(TRY_EXCLUSIVE).fetchone()[0]:
                    counts = [self.conn.execute(q, p).rowcount for q, p in statements]
            if counts is not None:
                self.pace.after(began, step)
                return None, counts
            self.busy += 1
            self.pace.pause(BUSY_PAUSE_S)
        return reason, []

    def _releases(self) -> str | None:
        for (release,) in self.conn.execute(OLD_RELEASES).fetchall():
            counts = [RELEASE_BATCH]
            while counts[0] == RELEASE_BATCH:
                reason, counts = self._exclusive(
                    "ip_enrichment_e1", [(E1, {"r": release, "n": RELEASE_BATCH})]
                )
                if reason:
                    return reason
                self.deleted["ip_enrichment_e1"] += counts[0]
        return None

    def _ids(self, query: str, *params) -> list[int]:
        return [i for (i,) in self.conn.execute(query, params).fetchall()]

    def _clean(self, ids: list[int], step: str, *more) -> str | None:
        work = [(E2, {"ids": ids}), (ADDRESSES, {"ids": ids}), (PROCESSED, {"ids": ids}), *more]
        reason, counts = self._exclusive(step, work)
        if not reason:
            self.deleted["ip_enrichment_e2"] += counts[0]
            self.deleted["ip_addresses"] += counts[1]
        return reason

    def _addresses(self) -> str | None:
        """The candidates, then the owed walk; OWED goes once no step-1 work is left."""
        while ids := self._ids(NEXT_CANDIDATES, ADDRESS_CHUNK):
            if reason := self._clean(ids, "candidates"):
                return reason
        while self.after is not None and (
            ids := self._ids(NEXT_ADDRESSES, self.after, ADDRESS_CHUNK)
        ):
            if reason := self._clean(ids, "address_walk", (WALKED, {"last": ids[-1]})):
                return reason
            self.after = ids[-1]
        self.after = None
        if (
            not self.skipped
            and not self.conn.execute("SELECT EXISTS (SELECT FROM ipr_keys)").fetchone()[0]
        ):
            self.conn.execute(f"DELETE FROM settings WHERE key='{OWED}'")
        return None

    def oldest_left(self) -> datetime | None:
        """The oldest last_seen of the rows the run left older than now - KEEP."""
        if self.scanned is None:
            return None
        left = self.conn.execute("SELECT min(last_seen) FROM ipr_keys").fetchone()[0]
        found = [m for m in (left, self.scanned["held_oldest"]) if m is not None]
        return min(found) if found else None
