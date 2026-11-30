"""In-place v22 → v23 migration (not_measured_hours, FREEZE-FAULT-1): every stored batch kept, the
table missing in v22 and written by v23 (one row per product and whole UTC hour, with a reason),
the catalog compared with a fresh v23, and a v22 build refusing v23.

fixtures/schema_v22.sql is the exact v22 schema (storage.V22_CHECKSUM); load_v22 builds the v22
release's database from test_storage_migrate_v22's v21 database the way the v22 release migrated
it.
"""

import hashlib
from pathlib import Path

import psycopg
import pytest
from migration_cases import SOURCE, catalog
from test_storage_migrate_v13 import rows
from test_storage_migrate_v22 import load_v21

from atlas import storage
from atlas.calculated import store
from atlas.storage import SCHEMA_VERSION, V22_CHECKSUM, connect, initialize, migrate

pytest_plugins = ["test_storage"]

SCHEMA_V22 = Path(__file__).parent / "fixtures/schema_v22.sql"
BATCHES = "SELECT * FROM test_batches ORDER BY batch_id"
RECORD = (
    "INSERT INTO not_measured_hours(product_id,hour,reason) "
    "SELECT min(product_id),%s,%s FROM products"
)


def load_v22(database):
    """The v22 release's database (its exact schema), with v21's stored batch."""
    load_v21(database)
    schema = SCHEMA_V22.read_text()
    assert hashlib.sha256(schema.encode()).hexdigest() == V22_CHECKSUM
    with connect(database) as conn:
        conn.execute((SOURCE / "migrate_v21_v22.sql").read_text())
        conn.execute(schema)
        conn.execute("UPDATE schema_versions SET version=22,checksum=%s", (V22_CHECKSUM,))
        conn.execute("INSERT INTO providers VALUES ('example') ON CONFLICT DO NOTHING")
        conn.execute(
            "INSERT INTO products(provider,name) VALUES ('example','residential') "
            "ON CONFLICT DO NOTHING"
        )


def test_v22_database_adds_the_hours_removed_as_not_measured(databases):
    database = databases()
    load_v22(database)
    batches = rows(database, BATCHES)
    assert batches
    with connect(database) as conn, pytest.raises(psycopg.errors.UndefinedTable):
        conn.execute(RECORD, ("2026-11-24 15:00Z", "refused"))
    with pytest.raises(ValueError, match="db-migrate"):
        initialize(database)
    result = migrate(database)
    assert (result["from_schema_version"], result["schema_version"]) == (22, SCHEMA_VERSION)
    assert result["verified"] == [] and migrate(database)["migrated"] is False
    initialize(database)
    store.initialize(database)
    assert rows(database, BATCHES) == batches
    with connect(database) as conn:
        assert conn.execute(RECORD, ("2026-11-24 15:00Z", "refused")).rowcount == 1
        for hour, reason in (("2026-11-24 15:30Z", "refused"), ("2026-11-24 16:00Z", "")):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(RECORD, (hour, reason))
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(RECORD, ("2026-11-24 15:00Z", "again"))
    reference = databases()
    store.initialize(reference)
    assert catalog(database) == catalog(reference)


def test_v23_database_is_refused_by_a_v22_build(databases, monkeypatch):
    """The v22 release's guards (its version, schema and migratable list) refuse a v23 database."""
    database = databases()
    load_v22(database)
    migrate(database)
    monkeypatch.setattr(storage, "SCHEMA_VERSION", 22)
    monkeypatch.setattr(storage, "_schema", lambda: (SCHEMA_V22.read_text(), V22_CHECKSUM))
    monkeypatch.delitem(storage.MIGRATABLE, (22, V22_CHECKSUM))
    with pytest.raises(ValueError, match="rebuild"):
        initialize(database)
    with pytest.raises(ValueError, match="unmodified"):
        migrate(database)
