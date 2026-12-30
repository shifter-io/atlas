"""HOUR-TOTALS-1b (#1621): scripts/db/down-calc-v25-to-v24.sql, the down step of the calculated
layer from v25 (HOUR-TOTALS-1's three tables) back to v24, run with psql as the operator runs it,
then the v25 step again (up → down → up).

From a fresh v24 layer (fixtures/calculated_v24.sql, the exact v24 schema), storage.migrate() goes
up to v25 and the three tables get rows. The dry run changes nothing. The apply drops the tables,
records v24 and leaves a database whose catalog equals a fresh v24 layer's, which the v24 build's
guard accepts and the v25 build's refuses, its settings and base schema as they were. Migrating it
again gives a fresh v25 layer, the tables empty. A database without the layer, a v24 layer, a v26,
a v25 with another checksum, two records, a missing table, a held calculation lock and a table in
use (within lock_timeout) are refused with nothing changed.
"""

import hashlib
from pathlib import Path

import pytest
from migration_cases import catalog
from test_refused_runs_correction import psql
from test_storage_migrate_v13 import rows

from atlas.calculated import store
from atlas.calculated.hour_totals import CELLS, COUNTRIES, MARKS, SETTING
from atlas.orchestrator.control import write_settings
from atlas.storage import connect, migrate

pytest_plugins = ["test_storage"]

SCRIPT = Path(__file__).parents[1] / "scripts/db/down-calc-v25-to-v24.sql"
SCHEMA_V24 = Path(__file__).parent / "fixtures/calculated_v24.sql"
TABLES = (CELLS, COUNTRIES, MARKS)
LAYER = "SELECT version,checksum FROM calculation_schema ORDER BY 1,2"
KEPT = (
    "SELECT key,value::text FROM settings ORDER BY 1",
    "SELECT version,checksum FROM schema_versions ORDER BY 1",
    "SELECT methodology_id,definition::text FROM methodologies ORDER BY 1",
)
HOUR = "2026-12-01 10:00+00"
FILL = (
    f"INSERT INTO {CELLS} VALUES ('{HOUR}',1,'{HOUR}','generic_http','pulse','monitor',true,false,"
    f"true,'{{}}',1,'{HOUR}',2,2,18,0,0,0,0,1,1,'{{}}','{{100}}','{{2}}')",
    f"INSERT INTO {COUNTRIES} VALUES ('{HOUR}',1,'{HOUR}','DE','fra1',25,'pulse',true,false,false,"
    "2,'{100}','{2}')",
    f"INSERT INTO {MARKS} VALUES ('{HOUR}','state','digest','{{1}}','{{1}}','{{0}}')",
)


def down(database, *flags):
    """The down step (its dry run unless apply=1 is among flags)."""
    return psql(database, [*(arg for flag in flags for arg in ("-v", flag)), "-f", str(SCRIPT)])


def execute(database, *statements):
    with connect(database) as conn:
        for statement in statements:
            conn.execute(statement)


def as_v24_layer(patch):
    """From here on store.initialize() is the v24 release's: its version, schema and checksum."""
    patch.setattr(store, "SCHEMA_VERSION", 24)
    patch.setattr(store, "schema", lambda: (SCHEMA_V24.read_text(), store.V24_CHECKSUM))


def load_v24(database, monkeypatch):
    """A fresh v24 layer, as that release's store.initialize() makes it."""
    assert hashlib.sha256(SCHEMA_V24.read_bytes()).hexdigest() == store.V24_CHECKSUM
    with monkeypatch.context() as patch:
        as_v24_layer(patch)
        store.initialize(database)


def load_v25(database, monkeypatch):
    """A v24 layer migrated to v25, its three tables filled and the shadow on."""
    load_v24(database, monkeypatch)
    execute(database, "INSERT INTO methodologies VALUES ('m','{}')")
    with connect(database) as conn:
        write_settings(conn, {SETTING: "shadow"})
    assert migrate(database)["calculated_schema_version"] == 25
    execute(database, *FILL)


def state(database):
    """The catalog, the layer's records and every row of the hour totals and of KEPT."""
    found = catalog(database)
    names = {row[0] for row in found[0]}
    queries = [LAYER] if "calculation_schema" in names else []
    queries += [f"SELECT * FROM {table} ORDER BY 1" for table in TABLES if table in names]
    queries += [query for query in KEPT if query.split()[3] in names]
    return found, [rows(database, query) for query in queries]


def refused(database, reason):
    """The apply is refused for reason, and the database is unchanged."""
    before = state(database)
    done = down(database, "apply=1")
    assert done.returncode == 3 and reason in done.stderr, done.stdout + done.stderr
    assert "nothing was changed" in done.stderr and "applied" not in done.stdout
    assert state(database) == before


def test_up_down_and_up_again(databases, database, database_template, monkeypatch):
    load_v25(database, monkeypatch)
    before, kept = state(database), [rows(database, query) for query in KEPT]
    dry = down(database)
    assert dry.returncode == 0, dry.stderr
    assert "dry run: rolled back" in dry.stdout and state(database) == before
    done = down(database, "apply=1")
    assert done.returncode == 0, done.stderr
    assert "applied: the calculated layer is v24" in done.stdout
    assert f"calculation_schema holds: 25 {store.schema()[1]}" in done.stdout
    assert "hours whose totals are dropped: 1 (" in done.stdout
    assert rows(database, LAYER) == [(24, store.V24_CHECKSUM)]
    assert [rows(database, query) for query in KEPT] == kept  # the setting stays "shadow"

    reference = databases(template=database_template)
    load_v24(reference, monkeypatch)
    assert catalog(database) == catalog(reference)
    with monkeypatch.context() as patch:
        as_v24_layer(patch)
        assert store.initialize(database) == {"calculated_schema_version": 24}
    with pytest.raises(ValueError, match="an explicit migration is required"):
        store.initialize(database)

    up = migrate(database)
    assert (up["from_calculated_schema_version"], up["calculated_schema_version"]) == (24, 25)
    store.initialize(database)
    fresh = databases(template=database_template)
    store.initialize(fresh)
    assert catalog(database) == catalog(fresh)
    assert rows(database, LAYER) == rows(fresh, LAYER)
    for table in TABLES:
        assert rows(database, f"SELECT count(*) FROM {table}") == [(0,)]


def test_only_a_quiet_v25_layer_goes_down(database, monkeypatch):
    refused(database, "no calculation_schema table on the search path")
    load_v24(database, monkeypatch)
    refused(database, "not the calculated v25 layer")
    migrate(database)
    execute(database, *FILL)
    checksum = store.schema()[1]
    for change, undo in (
        (
            "UPDATE calculation_schema SET version=26",
            "UPDATE calculation_schema SET version=25",
        ),
        (
            f"UPDATE calculation_schema SET checksum='{'0' * 64}'",
            f"UPDATE calculation_schema SET checksum='{checksum}'",
        ),
        (
            f"INSERT INTO calculation_schema VALUES (24,'{store.V24_CHECKSUM}')",
            "DELETE FROM calculation_schema WHERE version=24",
        ),
        (f"ALTER TABLE {MARKS} RENAME TO gone", f"ALTER TABLE gone RENAME TO {MARKS}"),
    ):
        execute(database, change)
        refused(database, "not the calculated v25 layer")
        execute(database, undo)
    for key in (817452908, 817452902):  # run_lock.KEY and rollups.LOCK
        with connect(database) as holder:
            holder.autocommit = True
            holder.execute("SELECT pg_advisory_lock_shared(%s)", (key,))
            refused(database, "a calculation holds its lock")
            holder.execute("SELECT pg_advisory_unlock_shared(%s)", (key,))
    with connect(database) as reader:  # its transaction stays open with the table's read lock
        reader.execute(f"SELECT count(*) FROM {CELLS}")
        refused(database, "is in use (not locked within lock_timeout 2s")
    done = down(database, "apply=1")  # every refusal left a layer that goes down
    assert done.returncode == 0, done.stderr
    assert rows(database, LAYER) == [(24, store.V24_CHECKSUM)]
