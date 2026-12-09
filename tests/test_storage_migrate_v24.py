"""In-place v23 → v24 migration (batch_runs.refused_count and payment_count,
PULSE-REFUSED-SKIP-1): every stored batch run kept with both columns NULL, the columns missing in
v23 and written by v24, the catalog compared with a fresh v24, and a v23 build refusing v24.

fixtures/schema_v23.sql is the exact v23 schema (storage.V23_CHECKSUM); load_v23 builds the v23
release's database from test_storage_migrate_v23's v22 database the way the v23 release migrated
it.
"""

import hashlib
from pathlib import Path

import psycopg
import pytest
from migration_cases import SOURCE, catalog
from test_storage_migrate_v13 import rows
from test_storage_migrate_v23 import load_v22

from atlas import storage
from atlas.calculated import store
from atlas.storage import SCHEMA_VERSION, V23_CHECKSUM, connect, initialize, migrate

pytest_plugins = ["test_storage"]

SCHEMA_V23 = Path(__file__).parent / "fixtures/schema_v23.sql"
ORDER = " FROM batch_runs ORDER BY batch_id,product_id"
BATCH_RUNS = "SELECT batch_id,product_id,status,requests,run_key" + ORDER
COUNTS = "SELECT refused_count,payment_count" + ORDER


def load_v23(database):
    """The v23 release's database (its exact schema), with v22's stored batches and a run of
    each product in them."""
    load_v22(database)
    schema = SCHEMA_V23.read_text()
    assert hashlib.sha256(schema.encode()).hexdigest() == V23_CHECKSUM
    with connect(database) as conn:
        conn.execute((SOURCE / "migrate_v22_v23.sql").read_text())
        conn.execute(schema)
        conn.execute("UPDATE schema_versions SET version=23,checksum=%s", (V23_CHECKSUM,))
        conn.execute(
            "INSERT INTO batch_runs(batch_id,product_id,status,requests) SELECT b.batch_id,"
            "p.product_id,'done',250 FROM test_batches b CROSS JOIN products p "
            "ON CONFLICT DO NOTHING"
        )


def test_v23_database_adds_the_refusal_counts(databases):
    database = databases()
    load_v23(database)
    runs = rows(database, BATCH_RUNS)
    assert runs
    with connect(database) as conn, pytest.raises(psycopg.errors.UndefinedColumn):
        conn.execute(COUNTS)
    with pytest.raises(ValueError, match="db-migrate"):
        initialize(database)
    result = migrate(database)
    assert (result["from_schema_version"], result["schema_version"]) == (23, SCHEMA_VERSION)
    assert result["verified"] == [] and migrate(database)["migrated"] is False
    initialize(database)
    store.initialize(database)
    assert rows(database, BATCH_RUNS) == runs
    assert rows(database, COUNTS) == [(None, None)] * len(runs)
    with connect(database) as conn:
        conn.execute("UPDATE batch_runs SET refused_count=250,payment_count=0")
    assert set(rows(database, COUNTS)) == {(250, 0)}
    reference = databases()
    store.initialize(reference)
    assert catalog(database) == catalog(reference)


def test_v24_database_is_refused_by_a_v23_build(databases, monkeypatch):
    """The v23 release's guards (its version, schema and migratable list) refuse a v24 database."""
    database = databases()
    load_v23(database)
    migrate(database)
    monkeypatch.setattr(storage, "SCHEMA_VERSION", 23)
    monkeypatch.setattr(storage, "_schema", lambda: (SCHEMA_V23.read_text(), V23_CHECKSUM))
    monkeypatch.delitem(storage.MIGRATABLE, (23, V23_CHECKSUM))
    with pytest.raises(ValueError, match="rebuild"):
        initialize(database)
    with pytest.raises(ValueError, match="unmodified"):
        migrate(database)
