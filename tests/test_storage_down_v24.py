"""DB-DOWN-24-1 (#1551): scripts/db/down-v24-to-v23.sql, the down step from schema v24
(PULSE-REFUSED-SKIP-1: batch_runs.refused_count and payment_count) back to v23, run with psql as
the operator runs it.

From the v23 fixture (test_storage_migrate_v24.load_v23), storage.migrate() goes up to v24 and a
refused run is written as v24 writes it: failed, not imported, its counts, its hour in
not_measured_hours. The dry run changes nothing; the apply drops both columns, keeps that run and
hour, and leaves a database whose catalog equals a fresh v23 one and that the v23 build's guards
(its version, schema and calculated layer) accept. A v23 database, a v24 record without the
columns, a v25, two records, a bad v23_checksum, a held batch_runs lock (within lock_timeout) and
a held calculation lock are refused with nothing changed; a v24 record with another checksum (a
later comment-only edit of schema.sql) is accepted, and v23_checksum chooses the v23 record.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from migration_cases import catalog
from test_refused_runs_correction import psql
from test_storage_migrate_v13 import rows
from test_storage_migrate_v24 import SCHEMA_V23, load_v23
from v24_cases import as_v24_build

from atlas import storage
from atlas.calculated import store
from atlas.orchestrator.nodework_finish import NOT_MEASURED_REASON, NOT_MEASURED_SQL
from atlas.storage import V23_CHECKSUM, connect, migrate

pytest_plugins = ["test_storage"]

SCRIPT = Path(__file__).parents[1] / "scripts/db/down-v24-to-v23.sql"
VERSIONS = "SELECT version,checksum FROM schema_versions ORDER BY 1,2"
RUNS = "SELECT to_jsonb(b)::text FROM batch_runs b ORDER BY batch_id,product_id"
HOURS = "SELECT product_id,hour,reason FROM not_measured_hours ORDER BY 1,2"
REFUSED = (
    "UPDATE batch_runs SET status='failed',error='account refused: 30 of 40 (proxy_auth)',"
    "refused_count=30,payment_count=2 WHERE (batch_id,product_id)=(%s,%s)"
)
KEPT = RUNS.replace("to_jsonb(b)", "(to_jsonb(b)-'refused_count'-'payment_count')")
COUNTED = (
    "SELECT refused_count,payment_count FROM batch_runs "
    "WHERE refused_count IS NOT NULL OR payment_count IS NOT NULL"
)
HOUR = datetime(2026, 12, 9, 10, tzinfo=UTC)


def down(database, *flags):
    """The down step (its dry run unless apply=1 is among flags)."""
    return psql(database, [*(arg for flag in flags for arg in ("-v", flag)), "-f", str(SCRIPT)])


def load_v24(database):
    """The v23 release's database migrated by the v24 code, with one refused run: the batch run
    (batch, product) failed and not imported, with its counts, and its hour not measured."""
    load_v23(database)
    with pytest.MonkeyPatch.context() as patch:
        as_v24_build(patch)  # the v24 release's code (this one goes on to v25)
        migrate(database)
    with connect(database) as conn:
        run = conn.execute(
            "SELECT batch_id,product_id FROM batch_runs WHERE run_key IS NULL ORDER BY 1,2 LIMIT 1"
        ).fetchone()
        conn.execute(REFUSED, run)
        conn.execute(NOT_MEASURED_SQL, (run[1], HOUR, NOT_MEASURED_REASON))
    return run


def state(database):
    return catalog(database), rows(database, VERSIONS), rows(database, RUNS), rows(database, HOURS)


def as_v23_build(monkeypatch):
    """From here on the code is the v23 release's: its version, schema and migratable list."""
    monkeypatch.setattr(storage, "SCHEMA_VERSION", 23)
    monkeypatch.setattr(storage, "_schema", lambda: (SCHEMA_V23.read_text(), V23_CHECKSUM))
    monkeypatch.delitem(storage.MIGRATABLE, (23, V23_CHECKSUM))


def refused(database, reason, *flags):
    """The apply is refused for reason, and the database is unchanged."""
    before = state(database)
    done = down(database, "apply=1", *flags)
    assert done.returncode == 3 and reason in done.stderr, done.stdout + done.stderr
    assert "nothing was changed" in done.stderr and "applied" not in done.stdout
    assert state(database) == before


def test_v24_database_goes_down_to_a_v23_the_v23_build_accepts(databases, monkeypatch):
    database = databases()
    run = load_v24(database)
    assert rows(database, COUNTED) == [(30, 2)]
    before = state(database)
    dry = down(database)
    assert dry.returncode == 0, dry.stderr
    assert "is dropped: 1" in dry.stdout and "dry run: rolled back" in dry.stdout
    assert state(database) == before
    kept = rows(database, KEPT)
    done = down(database, "apply=1")
    assert done.returncode == 0, done.stderr
    assert "is dropped: 1" in done.stdout and "applied: the schema is v23" in done.stdout
    assert rows(database, VERSIONS) == [(23, V23_CHECKSUM)]
    assert rows(database, RUNS) == kept
    assert rows(database, HOURS) == [(run[1], HOUR, NOT_MEASURED_REASON)]
    failed = "SELECT status,run_key FROM batch_runs WHERE (batch_id,product_id)=(%s,%s)"
    with connect(database) as conn:
        assert conn.execute(failed, run).fetchone() == ("failed", None)
    as_v23_build(monkeypatch)
    storage.initialize(database)
    store.initialize(database)
    assert migrate(database)["migrated"] is False
    reference = databases()
    store.initialize(reference)
    assert catalog(database) == catalog(reference)
    refused(database, "not a v24 database")


def test_only_a_v24_database_no_calculation_and_a_free_batch_runs_go_down(databases):
    database = databases()
    load_v23(database)
    refused(database, "not a v24 database")
    with connect(database) as conn:  # a v24 record without the columns
        conn.execute("UPDATE schema_versions SET version=24")
    refused(database, "not a v24 database")
    database = databases()
    load_v24(database)
    for change, undo in (
        ("UPDATE schema_versions SET version=25", "UPDATE schema_versions SET version=24"),
        (
            f"INSERT INTO schema_versions VALUES (23,'{V23_CHECKSUM}')",
            "DELETE FROM schema_versions WHERE version=23",
        ),
    ):
        with connect(database) as conn:
            conn.execute(change)
        refused(database, "not a v24 database")
        with connect(database) as conn:
            conn.execute(undo)
    refused(database, "v23_checksum must be 64 lowercase hex digits", "v23_checksum=4D08")
    with connect(database) as holder:  # a reader of batch_runs, its transaction open
        holder.execute("LOCK TABLE batch_runs IN ACCESS SHARE MODE")
        refused(database, "batch_runs is in use (not locked within lock_timeout 5s")
    for key in (817452908, 817452902):  # run_lock.KEY, rollups.LOCK
        with connect(database) as holder:
            holder.autocommit = True
            holder.execute("SELECT pg_advisory_lock(%s)", (key,))
            refused(database, "a calculation holds its lock")
            holder.execute("SELECT pg_advisory_unlock(%s)", (key,))
    other = "0" * 64  # a v24 record from a later, comment-only edit of schema.sql
    with connect(database) as conn:
        conn.execute("UPDATE schema_versions SET checksum=%s", (other,))
    done = down(database, "apply=1", f"v23_checksum={'a' * 64}")
    assert done.returncode == 0, done.stderr
    assert f"schema_versions holds: 24 {other}" in done.stdout
    assert rows(database, VERSIONS) == [(23, "a" * 64)]
