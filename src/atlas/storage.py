"""Transactional, replay-safe PostgreSQL ingestion of durable measurement artifacts."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from itertools import accumulate
from pathlib import Path

import psycopg as psycopg  # re-exported: scripts catch storage.psycopg errors
from psycopg.types.json import Jsonb

from . import storage_batch, storage_ingest, storage_locks, storage_migrate, verdicts
from .partitions import RAW_DAYS as RAW_DAYS  # re-exported for the calculator
from .partitions import creation, holder, monthly
from .partitions import partition as partition
from .stats import Histogram
from .storage_batch import POOL
from .storage_ingest import ADAPTER as ADAPTER
from .storage_ingest import _profile, column
from .storage_locks import INGEST_LOCK, NETWORK_LOCK, RUN_LOCK
from .storage_migrate import MIGRATION_CHECKS as MIGRATION_CHECKS
from .storage_migrate import V6_CHECKS as V6_CHECKS
from .storage_read import ENRICHMENT_FIELDS as ENRICHMENT_FIELDS
from .storage_read import GEO_COUNTERS as GEO_COUNTERS
from .storage_read import OUTCOME_KEYS as OUTCOME_KEYS
from .storage_read import _bucket as _bucket
from .storage_read import _read_run, _steps
from .storage_read import connect as connect
from .storage_read import read_summary as read_summary
from .storage_seed import seed as seed
from .storage_seed import seed_targets as seed_targets
from .storage_status import status as status

SCHEMA_VERSION = 24
# Only an unmodified v4 to v23 schema (these checksums) is migrated in place; migrate().
V4_CHECKSUM = "0ec5b6579c67bf883dead3e64312899dc6665cdb684ac617f06edb6d9cf1fee5"
V5_CHECKSUM = "2e1d8e89ffcf0748a882e7c4cddfd3e33e86a0024cc757648a4cabb502e64e3b"
V6_CHECKSUM = "1a06ee59c45bcaaaf14b11db107890a94dfc41b9f3b823472f7c8a22c984bc10"
V7_CHECKSUM = "75eb7782f9700e6b57b42d59ef8ffd1f46976d9178432689131c0add5ae5f0a5"
V8_CHECKSUM = "5986ee1ea743a34bf42cb49d3a7d5ded4d0b884bb653cb090e3d4b7f679a4552"
# The v8 schema before the framework rename (one comment differs); databases made then have it.
V8_PRE_RENAME_CHECKSUM = "315af82775eb32324307b33c7f88b18a7fd1a9b443ee1b8cb15d42fa7b1945ca"
V9_CHECKSUM = "bf4c540376649ecf841e5207e2581cda29cba76473761b7e5c27e72cee98b0ee"
V10_CHECKSUM = "9e993488d6062b3a9082bdab5da44d5f1cf20ed849be641a6c6fd41a9ce9b9f9"
V11_CHECKSUM = "e35fda97a06d674a160f277f0807408cbd7435f4eca571ab70773dd20715452c"
V12_CHECKSUM = "f7c2e9be2e168ac30d0542a71ed1c243a398b0436c36a4e790c3ee8d38d6b7e2"
V13_CHECKSUM = "1a654b6ad447dccaf5f3ab03e0a96383d879e547ebcf4b10b24e98f74a5af1f9"
V14_CHECKSUM = "85f979d4205a96f10bc85f8a9c83c9fb3510329dcbc499b9ca9de79c6fb1ba53"
V15_CHECKSUM = "00712f3d9e24a7479290d23af2b624ee6c5769dd22b65ee99708283251343b09"
V16_CHECKSUM = "d3a26963fe5fee1bf01fdfee0e671d2619d28a571df07a58dd4ec7212efb034c"
V17_CHECKSUM = "dfd4f0b4391aa9d016c7a865136761eb6eb17a165b4bb48f8757366318e0c130"
V18_CHECKSUM = "e8b08502ddb83310c918c81aca53d5647d2aeac73fab22a45778c53bf43f378c"
V19_CHECKSUM = "83cbe32668e37b027c14ceb2935a93633b4624ae70c796e6c1f1799cc0c3ccc2"
V20_CHECKSUM = "36477ae0919c8ce90d8933d77c991b8b13bd2f334f9e71cd1c5baf318070004d"
V21_CHECKSUM = "a06b3364382a026ce6f553182959fa6c8f7e89fde6b348eb44d41f59cafdcf4e"
V22_CHECKSUM = "de4029ac1cd71305be62c1eff029ca8c168ae020b037da093c26e13426187cbf"
V23_CHECKSUM = "4d08468cdbd83445438beb41ca1c3d22be5b160b5d0adc71503392c49d6ff711"
MIGRATABLE = {(4, V4_CHECKSUM): 4, (5, V5_CHECKSUM): 5, (6, V6_CHECKSUM): 6, (7, V7_CHECKSUM): 7}
MIGRATABLE |= {(8, V8_CHECKSUM): 8, (8, V8_PRE_RENAME_CHECKSUM): 8, (9, V9_CHECKSUM): 9}
MIGRATABLE |= {(10, V10_CHECKSUM): 10, (11, V11_CHECKSUM): 11, (12, V12_CHECKSUM): 12}
MIGRATABLE |= {(13, V13_CHECKSUM): 13, (14, V14_CHECKSUM): 14, (15, V15_CHECKSUM): 15}
MIGRATABLE |= {(16, V16_CHECKSUM): 16, (17, V17_CHECKSUM): 17, (18, V18_CHECKSUM): 18}
MIGRATABLE |= {(19, V19_CHECKSUM): 19, (20, V20_CHECKSUM): 20, (21, V21_CHECKSUM): 21}
MIGRATABLE |= {(22, V22_CHECKSUM): 22, (23, V23_CHECKSUM): 23}
PERFORMANCE = ("concurrency", "timeout_seconds", "requests_per_second")
# Imports hold the ingest lock shared, so they run side by side (INGEST-PARALLEL-1) while a purge,
# seed, migration, rebuild, partition creation or IP-RETENTION's sweep, which holds it
# exclusively, waits for them and they for it. An import holds it for its session, from before
# its first statement to after its COMMIT (IMPORT-LOCK-SCOPE-1): it commits the batch's shared
# rows (addresses, releases, names, per-IP enrichment) in transactions of their own first
# (_share), and no sweep may delete one before its writes join it. Imports of one network go one
# at a time: each takes its networks' locks before any other write of its own (so its network's
# counts, _network, see every earlier import of it). No import takes the
# global overlap lock (storage_locks.OVERLAP_LOCK) any more: the lifetime provider_overlap counter
# is frozen (INGEST-OVERLAP-OFF-1; storage_status).
# 817452902 is the calculation's lock, 817452903 detect's (detect.LOCK) and 817452907 the
# planners' (orchestrator.batches.PLAN_LOCK). INGEST_LOCK is one number;
# RUN_LOCK and NETWORK_LOCK (storage_locks) the first of two integers (never equal to a one-number
# key), taken in this order after the shared rows, each set sorted: the batch's networks'
# (providers'), then its runs' (two imports of one run go one after the other).
NETWORK_LOCKS = (
    f"SELECT pg_advisory_xact_lock({NETWORK_LOCK},h) FROM (SELECT DISTINCT hashtext(p) h "
    "FROM unnest(%s::text[]) p ORDER BY h) s"
)
RUN_LOCKS = (
    f"SELECT pg_advisory_xact_lock({RUN_LOCK},h) FROM (SELECT DISTINCT hashtext(r::text) h "
    "FROM unnest(%s::uuid[]) r ORDER BY h) s"
)


def _schema():
    schema = Path(__file__).with_name("schema.sql").read_text()
    return schema, hashlib.sha256(schema.encode()).hexdigest()


def initialize(credentials_file):
    schema, checksum = _schema()
    with connect(credentials_file) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(817452901)")
        if conn.execute("SELECT to_regclass(current_schema||'.schema_versions')").fetchone()[0]:
            versions = conn.execute("SELECT version,checksum FROM schema_versions").fetchall()
            if versions != [(SCHEMA_VERSION, checksum)]:
                raise ValueError(
                    "Schema differs; run db-migrate (v4 to v7) or rebuild into a new database"
                )
        conn.execute(schema)
        conn.execute(
            "INSERT INTO schema_versions(version,checksum) VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (SCHEMA_VERSION, checksum),
        )
    return {"schema_version": SCHEMA_VERSION}


def _add_run_metrics(metrics, summary, attempted, new_ips, histogram):
    """Add one run to a scope's cached metrics; histogram is the merged lifetime one."""
    for name in (
        "requested",
        "started",
        "completed",
        "successes",
        "total_errors",
        "cancelled",
        "not_started",
        "response_body_bytes",
        "duration_seconds",
    ):
        value = attempted if name == "requested" else summary[name]
        metrics[name] = metrics.get(name, 0) + value
    metrics["runs"] = metrics.get("runs", 0) + 1
    metrics["unique_ips"] = (
        metrics.get("unique_ips", 0) + new_ips if summary["pool_eligible"] else None
    )
    for name in ("errors", "status_codes"):
        counts = Counter(metrics.get(name, {}))
        counts.update(summary[name])
        metrics[name] = dict(counts)
    metrics["latency_ms"] = histogram.percentiles()
    metrics["latency_mean_ms"] = histogram.mean()
    metrics["success_rate"] = (
        metrics["successes"] / metrics["completed"] if metrics["completed"] else None
    )


class IngestBatchError(Exception):
    """A batch rolled back (its cause stopped it); retry its runs (run_ids) one at a time."""

    def __init__(self, run_ids):
        super().__init__("Ingest batch rolled back: " + ", ".join(run_ids))
        self.run_ids = run_ids


def _lock(conn, action):
    """Take the ingestion lock and require the current schema before the action."""
    conn.execute("SELECT pg_advisory_xact_lock(817452901)")
    if conn.execute("SELECT max(version) FROM schema_versions").fetchone()[0] != SCHEMA_VERSION:
        raise ValueError(f"Database schema requires db-migrate or a rebuild before {action}")


def _pool(run):
    """The run's target url and engine (for a target nobody seeded), pool hash and pool columns."""
    summary, scope = run.summary, run.scope
    pool_definition = {
        "target": scope["target"],
        "config": {k: v for k, v in scope["config"].items() if k not in PERFORMANCE},
    }
    pool_hash = hashlib.sha256(json.dumps(pool_definition, sort_keys=True).encode()).hexdigest()
    profile = _profile(pool_definition, run.provider, run.product)
    target = summary["target"]
    return (
        target["url"] if type(target.get("url")) is str else "",
        target["engine"] if type(target.get("engine")) is str else "http",
        pool_hash,
        *(profile[name] for name in POOL),
    )


def _performance(scope):
    """The scope's concurrency, timeout and rate columns; concurrency and timeout are required."""
    try:
        performance = [
            column(kind, scope["config"][key])
            for key, kind in zip(PERFORMANCE, ("integer", "number", "number"), strict=True)
        ]
        if None in performance[:2]:
            raise TypeError
    except (KeyError, TypeError):
        raise ValueError("Unsupported concurrency, timeout or rate setting") from None
    return performance


def _rows(runs):
    """The temp tables' rows: new runs with their buckets and IPs, every run's reports to add."""
    rows = {table: [] for table in storage_batch.TABLES}
    for idx, run in enumerate(runs):
        for release, metadata, checksum, enriched in run.added:
            rows["incoming_releases"].append((idx, release, metadata, checksum, run.run_key))
            rows["incoming_enrichment"] += [(idx, release, *row) for row in enriched]
        if run.counted:
            rows["incoming_ips"] += [(idx, *row) for row in run.ips]
        if run.stored:
            continue
        run_row = storage_ingest.run_row(run, run.batch_id)
        named = (run.provider, run.product, run.scope_hash, *run.performance)
        rows["incoming_runs"].append((idx, *run_row, *named, *_pool(run)))
        rows["incoming_buckets"] += [(idx, b, *values) for b, values in run.bucket_rows.items()]
    return rows


def _store_runs(conn, runs, fresh, existing, marks):
    """Queue the batch's statements over its staged rows (_share) after the first round trip under
    the locks, its runs' own rows first, then each network's counts, with the marks timing the
    step's STATEMENTS (storage_locks); the cursors to read after it."""
    # A stored run without a batch joins the one it is imported with.
    unlinked = [r for r in runs if r.stored and r.stored.get("batch_id") is None]
    links = [(r.run_key, r.batch_id) for r in unlinked if r.batch_id is not None]
    storage_batch.link(conn, links)
    storage_batch.upsert_scopes(conn)
    storage_ingest.insert_runs(conn)
    verdicts.record(conn, fresh)  # each daily test's (COUNTRY-MIN-IPS-1)
    storage_ingest.insert_buckets(conn, fresh, existing)
    storage_ingest.store_geo(conn, fresh)
    counted = [run for run in runs if run.counted]
    if counted:
        stored = [(r.idx, r.run_key) for r in counted if r.stored]
        _add_observations(conn, stored, runs[0].counters, marks)
    if any(run.added for run in runs):
        storage_ingest.enrich(conn)
    summaries = conn.execute(storage_batch.SUMMARIES)
    new_ips = _network(conn, runs[0].counters, marks) if counted else None
    scopes = conn.execute(storage_batch.SCOPES)
    return summaries, scopes, new_ips


def _scope_totals(runs, scopes, new_ips):
    """(scope_id, metrics, histogram_steps, histogram_counts) after the new runs, in batch order."""
    totals = {}
    for idx, scope_id, metrics, histogram_steps, histogram_counts in scopes:
        run, histogram = runs[idx], runs[idx].histogram
        metrics, steps, counts = totals.get(scope_id, (metrics, histogram_steps, histogram_counts))
        lifetime = zip(accumulate(steps), counts, strict=True)
        histogram.merge(Histogram(Counter(dict(lifetime))))
        _add_run_metrics(metrics, run.summary, run.attempted, new_ips.get(idx, 0), histogram)
        totals[scope_id] = (metrics, *_steps(histogram.export()["bins"]))
    return [(scope_id, Jsonb(m), *bins) for scope_id, (m, *bins) in totals.items()]


def _read(idx, directory, batch_id, ip_rows, counters):
    """Read and check a run directory with its IP rows and enrichment reports: no file I/O later."""
    run = _read_run(Path(directory))
    run.performance = _performance(run.scope)
    run.ips = storage_ingest.read_ips(run, ip_rows or counters)
    run.reports = storage_ingest.read_enrichments(run) if ip_rows or counters else []
    run.idx, run.batch_id, run.counters = idx, batch_id, counters
    return run


def _share(conn, runs, marks):
    """The shared step: stage the batch's rows once into session temp tables (storage_batch.load),
    which the import's own transaction reads too, then add its shared rows in two transactions of
    their own, committed before the network's lock: the addresses (IMPORT-LOCK-SCOPE-1), its
    releases and name lists, then its per-IP enrichment (IMPORT-LOCK-SCOPE-2, after both checks,
    only when they are clean). Another network's import of the same IPs or (IP, release) pairs
    then never waits on them while this one holds its locks, and the dictionary rows are never
    held uncommitted through the checks. Each insert in key order with ON CONFLICT DO NOTHING;
    the addresses those of every run that may be counted (one stored already has its own), only
    into the current schema. The COMMITs wait for no WAL flush (synchronous_commit off): the
    import's own COMMIT, later in the WAL, flushes them too, and a crash before that loses only
    rows nothing refers to, as a failed import leaves (IP-RETENTION's sweep removes them).

    A batch whose reports conflict commits no enrichment row; the cursor of the checks (or None)
    raises it later, where it did before. Two concurrent imports with different values for a new
    (IP, release) pair, each one's check run before the other's row committed, both succeed and
    the first value is kept: so it was across networks before, with the first one's whole locked
    transaction as the window; it is now the milliseconds of the second transaction, and two
    imports of one network (no longer kept apart there by its lock) may meet in it too. A batch
    failing after the shared step keeps its per-IP enrichment, so a later report of other values
    for those pairs conflicts with it, as with any stored row."""
    ips = {row[1] for run in runs if run.reports or not run.counters for row in run.ips}
    marks.mark(conn, "shared")
    _shared_begin(conn)
    storage_batch.load(conn, _rows(runs))
    marks.mark(conn, "staging")
    if ips:
        conn.execute(
            "INSERT INTO ip_addresses(ip) SELECT ip FROM unnest(%s::text[]::inet[]) ip WHERE "
            "(SELECT max(version) FROM schema_versions)=%s ORDER BY ip ON CONFLICT(ip) DO NOTHING",
            (sorted(ips), SCHEMA_VERSION),
        )
        marks.mark(conn, "ip_addresses")
    checks = None
    if any(run.added for run in runs):
        storage_ingest.share_names(conn, marks)
        conn.execute("COMMIT")
        _shared_begin(conn)
        checks = storage_ingest.share_enrichment(conn, marks)
    conn.execute("COMMIT")
    marks.mark(conn, "shared")
    return checks


def _shared_begin(conn):
    conn.execute("BEGIN")
    conn.execute("SET LOCAL jit=off")
    conn.execute("SET LOCAL synchronous_commit=off")


def _restage(conn, runs, marks):
    """A run of the batch stored (or given a release) by another import between the first read
    and the read under the locks: stage the batch again and add its enrichment in the import's
    transaction, as before IMPORT-LOCK-SCOPE-2; the cursor of the checks, or None."""
    marks.mark(conn, "write")  # its statements count in the write step
    storage_batch.drop(conn)
    storage_batch.load(conn, _rows(runs))
    if not any(run.added for run in runs):
        return None
    storage_ingest.share_names(conn, marks)
    return storage_ingest.share_enrichment(conn, marks)


def _release(conn):
    """Queue the release of the ingest lock _begin took for the session."""
    conn.execute(f"SELECT pg_advisory_unlock_shared({INGEST_LOCK})")


def _take(conn, marks):
    """Queue taking the ingest lock shared for the session."""
    marks.mark(conn, "start")  # each mark closes its stage (storage_locks)
    conn.execute(f"SELECT pg_advisory_lock_shared({INGEST_LOCK})")
    marks.mark(conn, "ingest_shared")


def _begin(conn, pipeline, runs, marks):
    """Take the ingest lock shared for the session, then read under it alone, in one round trip,
    the batch's stored runs (STORED rows) and the names of the partitions found: what the shared
    step (_share) stages."""
    _take(conn, marks)
    version = conn.execute("SELECT max(version) FROM schema_versions")
    stored = conn.execute(storage_batch.STORED, ([run.run_id for run in runs],))
    # The names partition() looks for: the month's partition, then the day's.
    wanted = storage_ingest.partitions(runs)
    names = sorted({n for t, m in wanted for n in (monthly(t, m)[0], holder(t, m, ())[0])})
    found = conn.execute(
        "SELECT n FROM unnest(%s::text[]) n WHERE to_regclass(n) IS NOT NULL", (names,)
    )
    storage_batch.sync(conn, pipeline)
    if version.fetchone()[0] != SCHEMA_VERSION:
        raise ValueError("Database schema requires db-migrate or a rebuild before import")
    return stored.fetchall(), {n for (n,) in found}


def _locked(conn, pipeline, runs, marks):
    """Open the import's transaction under its networks' locks and its runs', in one order, and
    read the stored runs again under them, in the shared step's round trip, with the schema's
    version (a new day's partitions let the ingest lock go); every read after the locks (READ
    COMMITTED) sees every import of the networks committed before. JIT is off for it: compiling
    took as long as the enrichment insert itself, while the network's lock is held (CALC-PERF-1).
    """
    conn.execute("BEGIN")
    conn.execute("SET LOCAL jit=off")
    conn.execute(NETWORK_LOCKS, (sorted({run.provider for run in runs}),))
    marks.mark(conn, "network")
    conn.execute(RUN_LOCKS, ([run.run_id for run in runs],))
    marks.mark(conn, "run")
    version = conn.execute("SELECT max(version) FROM schema_versions")
    stored = conn.execute(storage_batch.STORED, ([run.run_id for run in runs],))
    storage_batch.sync(conn, pipeline)
    if version.fetchone()[0] != SCHEMA_VERSION:
        raise ValueError("Database schema requires db-migrate or a rebuild before import")
    return stored.fetchall()


def _create_partitions(conn, pipeline, missing, owner_file=None):
    """Let the import's shared ingest lock go and queue the missing partitions' creation in a
    transaction of their own, under the ingest lock held exclusively: creating one locks its
    parent, then the tables its foreign keys reference (partitions.creation), so no import may
    hold locks on them meanwhile (it would deadlock), and two imports needing one day would wait
    for each other's shared lock. With owner_file, over a connection of that file's login, the
    partitions' owner, for an import whose own login may only add rows (SEC-INGEST-ROLE-1); the
    shared lock goes first, so the exclusive lock never waits for it. _take takes it again, and
    the read under the locks (_locked) finds any run stored and any migration meanwhile."""
    _release(conn)
    if owner_file is None:
        _exclusively(conn, missing)  # sent with the shared step
        return
    storage_batch.sync(conn, pipeline)
    with connect(owner_file) as owner:
        owner.autocommit = True  # _exclusively's BEGIN and COMMIT
        _exclusively(owner, missing)


def _exclusively(conn, missing):
    conn.execute("BEGIN")
    conn.execute(f"SELECT pg_advisory_xact_lock({INGEST_LOCK})")
    for table, name, start, end in missing:
        for query in creation(table, name, start, end):
            conn.execute(query)
    conn.execute("COMMIT")


def _store(runs, conn, partitions_file=None):
    """_stored, naming the lock stage of a failure on its error and logging a slow import's
    timing (storage_locks), both quietly: the error itself is raised unchanged. A failed import
    closes conn, so neither the ingest lock its session holds nor its staged tables outlive it."""
    marks, stored = storage_locks.Marks(), False
    try:
        result = _stored(runs, conn, partitions_file, marks)
        stored = True
        return result
    except psycopg.Error as error:
        storage_locks.quietly(storage_locks.attach, error, marks, runs)
        raise
    finally:
        storage_locks.quietly(marks.log_slow, runs)
        if not stored:
            conn.close()


def _stored(runs, conn, partitions_file, marks):
    """Store read runs in one transaction under the locks and four round trips on conn: the shared
    lock with the reads under it; the shared step (_share) with the locks and the reads under
    them; every statement of the batch; the scope totals with COMMIT. A batch that needs a new
    day's partitions creates them first, in the shared step's round trip (with partitions_file,
    over a connection of that file's login, after one more round trip)."""
    conn.autocommit = True  # BEGIN below: psycopg's own would take a round trip in pipeline mode
    with conn.pipeline() as pipeline:
        stored, existing = _begin(conn, pipeline, runs, marks)
        missing = storage_ingest.missing(storage_batch.existing(runs, stored), existing)
        if missing:
            _create_partitions(conn, pipeline, missing, partitions_file)
            marks.mark(conn, "partition")
            _take(conn, marks)
            existing |= {name for _, name, _, _ in missing}
        fresh = storage_batch.existing(runs, stored)
        checks = _share(conn, runs, marks)
        again = _locked(conn, pipeline, runs, marks)
        if again != stored:
            fresh = storage_batch.existing(runs, again)
            checks = _restage(conn, runs, marks)
        # The entire history/enrichment/cache update commits together.
        summaries, scopes, new_ips = _store_runs(conn, runs, fresh, existing, marks)
        marks.mark(conn, "write")  # the batch's statements; the scope totals' below
        storage_batch.sync(conn, pipeline)
        for idx, run_key, summary in summaries.fetchall():
            storage_ingest.check_stored(runs[idx], summary)
            runs[idx].run_key = run_key
        inside, conflicting = checks.fetchone() if checks else (False, False)
        if inside:
            raise ValueError("Conflicting enrichment for the same IP")
        if conflicting:
            raise ValueError("Enrichment release conflicts with prior data")
        new_ips = dict(new_ips.fetchall()) if new_ips else {}
        storage_batch.update_scopes(conn, _scope_totals(runs, scopes.fetchall(), new_ips))
        marks.mark(conn, "counters")
        conn.execute("COMMIT")  # sent with the scope totals; the pipeline's end waits for all
        marks.mark(conn, "commit")
        storage_batch.drop(conn)
        _release(conn)
    return [
        {"run_id": run.run_id, "run_key": run.run_key, "imported": not run.stored}
        | {"observation_rows": 0 if run.counters else len(run.ips)}
        | {"counted_ip_rows": len(run.ips) if run.counters and run.counted else 0}
        | {"enrichment_releases_added": len(run.added)}
        | {"scope_hash": run.scope_hash}
        for run in runs
    ]


def _read_all(directories, batch_ids, ip_rows, counters=False):
    directories = list(directories)
    batch_ids = [None] * len(directories) if batch_ids is None else list(batch_ids)
    if len(batch_ids) != len(directories):
        raise ValueError("Give one batch id per run directory")
    pairs = enumerate(zip(directories, batch_ids, strict=True))
    return [_read(n, directory, batch_id, ip_rows, counters) for n, (directory, batch_id) in pairs]


def _connected(runs, credentials_file, partitions_file=None, settings=()):
    with connect(credentials_file, *settings) as conn:
        return _store(runs, conn, partitions_file)


def ingest_many(
    directories, credentials_file, *, batch_ids=None, ip_rows=True, counters=False, conn=None
):
    """Import run directories in one transaction and a fixed number of round trips, storing what
    importing them one at a time in this order does; per directory, what ingest returns.

    batch_ids holds one batch id (or None) per directory. Each directory is checked first and
    raises its own error; any error in the transaction rolls the batch back and raises
    IngestBatchError naming its run ids, to retry one at a time with ingest. With conn (an open
    connection, idle) the batch goes over it and credentials_file is not read; a failed batch
    closes it (_store). counters is ingest's.
    """
    runs = _read_all(directories, batch_ids, ip_rows, counters)
    try:
        return _store(runs, conn) if conn else _connected(runs, credentials_file)
    except (psycopg.Error, ValueError) as error:
        raise IngestBatchError([run.run_id for run in runs]) from error


def ingest(
    directory,
    credentials_file,
    *,
    batch_id=None,
    ip_rows=True,
    counters=False,
    partitions_file=None,
    lock_wait=None,
):
    """Import one finished run directory; replaying the same artifacts is a no-op.

    batch_id links the run to its test_batches row; ip_rows=False (browser) stores no per-IP rows.
    counters=True (pulse, PULSE-COUNTERS-1) keeps the run's IPs only in the lifetime counters
    (ip_addresses, product_ips) with its enrichment, no ip_observations, pool_ips
    or scope_ips rows; they are counted with the run's first enrichment, in its transaction, and
    only then (storage_batch.existing): a run stored without one is counted by the import that
    adds it (a replay of its upload, daily.pulse_backfill), never twice.
    A census may have requested=null (unbounded); geo.jsonl.gz, if listed, fills run_geo_buckets.
    partitions_file is the login that owns the partitions, for a credentials_file whose login
    may only add rows (the upload path's, SEC-INGEST-ROLE-1): a missing day's partitions are
    created over it. lock_wait (a PostgreSQL interval, "60s") bounds each lock wait of the import:
    past it psycopg.errors.LockNotAvailable, an OperationalError, and nothing is stored (the
    upload path's, INGEST-HANG-1: an import holding a network's locks never parks every upload).
    It is ingest_many of one directory, raising the run's own error, not IngestBatchError.
    """
    runs = _read_all([directory], [batch_id], ip_rows, counters)
    settings = () if lock_wait is None else (f"lock_timeout={lock_wait}",)
    return _connected(runs, credentials_file, partitions_file, settings)[0]


def _add_observations(conn, stored, counters, marks):
    """Stage the observations with their address ids (added before, _share) and, unless
    counters, add them: the runs' own rows. stored holds the (idx, run_key) of the stored runs
    counted with their first enrichment (counters)."""
    marks.mark(conn, "write")
    conn.execute(
        "CREATE TEMP TABLE incoming_observations ON COMMIT DROP AS SELECT i.idx,i.bucket,a.ip_id,"
        "i.count,i.first_seen,i.last_seen,r.run_key,r.provider,r.product_id,r.pool_id,r.scope_id "
        "FROM incoming_ips i JOIN (SELECT idx,run_key,provider,product_id,pool_id,scope_id FROM "
        "incoming_runs UNION ALL " + storage_batch.STORED_IDS + ") r USING(idx) "
        "JOIN ip_addresses a USING(ip)",
        ([idx for idx, _ in stored], [run_key for _, run_key in stored]),
    )
    conn.execute("ANALYZE incoming_observations")
    if not counters:
        storage_ingest.add_observations(conn)
    marks.mark(conn, "observations")


def _network(conn, counters, marks):
    """The network's counts (under its lock): the IPs new to each pool, the product memberships
    and the IPs new to each scope; the cursor of (idx, IPs new to its scope). counters (pulse)
    adds only the product memberships: no pool or scope memberships, so no cursor. The IPs new
    to each provider (the lifetime provider_overlap) are no longer counted: that statement held
    the network's lock for tens of seconds on a big import (INGEST-OVERLAP-OFF-1)."""
    marks.mark(conn, "write")
    if not counters:
        storage_ingest.add_pool_ips(conn)
        marks.mark(conn, "memberships")
    conn.execute(
        "INSERT INTO product_ips SELECT product_id,ip_id,min(first_seen),max(last_seen),"
        "sum(count),count(DISTINCT idx) FROM incoming_observations GROUP BY product_id,ip_id "
        "ORDER BY product_id,ip_id ON CONFLICT(product_id,ip_id) DO UPDATE SET "
        "first_seen=least(product_ips.first_seen,excluded.first_seen),"
        "last_seen=greatest(product_ips.last_seen,excluded.last_seen),"
        "observation_count=product_ips.observation_count+excluded.observation_count,"
        "run_count=product_ips.run_count+excluded.run_count"
    )
    marks.mark(conn, "product_ips")
    if counters:
        return None
    scope_ips = storage_ingest.add_scope_ips(conn)
    marks.mark(conn, "memberships")
    return scope_ips


def _migration_start(versions, checksum, layer_stale):
    """The base schema version to migrate from; None when base and calculated layer are current."""
    if versions == [(SCHEMA_VERSION, checksum)]:
        return SCHEMA_VERSION if layer_stale else None
    return storage_migrate.migratable_start(versions, MIGRATABLE)


def _compact(credentials_file, tables):
    """VACUUM FULL the rebuilt tables, after and outside the migration's transaction."""
    if tables:
        with connect(credentials_file) as conn:
            conn.autocommit = True
            conn.execute("VACUUM (FULL, ANALYZE) " + ",".join(tables))


def migrate(credentials_file):
    """Migrate an unmodified v4 to v23 database, and its calculated layer, in one transaction.

    v4 runs migrate_v4_v5.sql (and calculated v1 → v2), then migrate_v5_v6.sql to v23_v24.sql in
    turn; v5 to v23 start at the step for their version (v7 and v9 only add a table, v8 moves
    names into the shared lists, v10 adds the batch kind browser, v11 swaps an index, v12 adds
    the live tape's bucket counts, filled from the stored events, and their trigger; v13 adds
    scope_ips, filled from the stored observations; v14 adds three partial test_events indexes; v15
    adds country_verdicts, filled from the stored daily tests, and outages.end_reason; v16 adds
    the nodes' host pressure columns; v17 adds batch_runs.start_at; v18 sets country_verdicts.counts
    by the two-days-in-a-row rule, a stored column now; v19 drops it: readers decide it; v20 lets
    an outage end not measured; v21 adds test_batches.paused_network; v22
    adds not_measured_hours; v23 adds batch_runs.refused_count and payment_count). A
    calculated v2 layer then runs calculated/migrate_v2_v3.sql, then calculated v3 → v4
    (availability), v4 → v5 (city/network evidence), v5 → v6 (breakdowns partitioned by build),
    v6 → v7 (names), v7 → v8 (parts), v8 → v9 (lists), v9 → v10 (memo tables), v10 → v11 and
    v11 → v12 (rollups), v12 → v13 (list rows without their foreign key), v13 → v14 (the API
    head), v14 → v15 (the network list rows' IP ranks), v15 → v16 (the per-scope IP state),
    v16 → v17 (the networks' unique IPs per period), v17 → v18 (the networks' latency per day),
    v18 → v19 (the networks' Atlas Score history), v19 → v20 (the per-day geo rollups) and
    v20 → v21 (the Atlas Score history's source); each is verified.
    A v6 or later database with an older calculated layer starts at its step. Every rebuilt pool,
    scope, bucket and run summary, every test batch, location, network and per-IP enrichment, and
    every calculated window, breakdown and score, must equal its original.
    """
    from .calculated import store

    schema, checksum = _schema()
    calculated, calculated_checksum = store.schema()
    with connect(credentials_file) as conn:
        versions, layered, layers = storage_migrate.read_versions(conn)
        current_layer = [(store.SCHEMA_VERSION, calculated_checksum)]
        start = _migration_start(versions, checksum, layered and layers != current_layer)
        if start is None:
            return {"schema_version": SCHEMA_VERSION, "migrated": False}
        upgraded, later = storage_migrate.layer_start(start, layered, layers, current_layer)
        stale = layered and not upgraded
        checks = storage_migrate.migrate_base(
            conn, start, layered, stale and not later, SCHEMA_VERSION
        )
        steps = storage_migrate.migrate_calculated(conn, start, stale, later)
        conn.execute(schema)
        if layered:
            conn.execute(calculated)
        verified = [*storage_migrate.verify(conn, checks, start), *steps]
        storage_migrate.record(
            conn,
            (SCHEMA_VERSION, checksum) if start < SCHEMA_VERSION else None,
            (store.SCHEMA_VERSION, calculated_checksum) if stale else None,
        )
    _compact(credentials_file, storage_migrate.compacted(start, layered, upgraded))
    return {
        "schema_version": SCHEMA_VERSION,
        "from_schema_version": start,
        "calculated_schema_version": store.SCHEMA_VERSION if layered else None,
        "from_calculated_schema_version": layers[0][0] if layered else None,
        "migrated": True,
        "verified": verified,
    }
