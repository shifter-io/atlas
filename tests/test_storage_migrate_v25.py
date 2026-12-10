"""In-place v24 → v25 migration (IP-RETENTION-2): pool_ips and scope_ips dropped, the
ip_observations → ip_addresses key dropped (the parent's, and one a down step left on a
partition), autovacuum at 1% on product_ips, ip_enrichment and ip_addresses, the lifetime counters
frozen (the setting lifetime_counters.frozen_at, the views' column comments, db-status), every
other stored row kept, the catalog compared with a fresh v25, and a v24 build refusing v25.

On a throwaway PostgreSQL (test_storage's fixtures); the v24 release is v24_cases'.
"""

import re

import pytest
from ingest_cases import daily_test, dump
from migration_cases import catalog
from test_storage_migrate_v13 import rows
from v24_cases import COUNTERS, MEMBERS, as_v24_build, load_v24

from atlas import storage
from atlas.calculated import store
from atlas.storage import SCHEMA_VERSION, connect, initialize, migrate, status

pytest_plugins = ["test_storage"]

PER_IP = ("ip_addresses", "ip_enrichment", "product_ips")
DROPPED = "SELECT to_regclass('pool_ips'),to_regclass('scope_ips')"
KEYS = (
    "SELECT o.conrelid::regclass::text,o.conname,o.convalidated FROM pg_constraint o "
    "JOIN pg_partition_tree('ip_observations') t ON t.relid=o.conrelid "
    "WHERE o.contype='f' AND o.confrelid='ip_addresses'::regclass ORDER BY 1,2"
)
OPTIONS = (
    "SELECT relname,reloptions FROM pg_class WHERE relnamespace='public'::regnamespace "
    "AND relname IN ('ip_addresses','ip_enrichment','product_ips') ORDER BY 1"
)
SINCE = "SELECT value #>> '{}' FROM settings WHERE key='lifetime_counters.frozen_at'"
COMMENTS = (
    "SELECT col_description('pool_details'::regclass,(SELECT attnum FROM pg_attribute WHERE "
    "attrelid='pool_details'::regclass AND attname='unique_ips')),col_description("
    "'scope_details'::regclass,(SELECT attnum FROM pg_attribute WHERE "
    "attrelid='scope_details'::regclass AND attname='metrics'))"
)
FIRST_LEAF = (
    "SELECT relid::regclass::text FROM pg_partition_tree('ip_observations') WHERE isleaf "
    "ORDER BY relid LIMIT 1"
)


def frozen(database):
    """The setting's date (UTC, to the minute), checked against the two comments that name it."""
    ((since,),) = rows(database, SINCE)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\dZ", since), since
    assert rows(database, COMMENTS) == [
        (
            f"lifetime unique IPs, frozen since {since} (IP-RETENTION-2)",
            f"unique_ips: lifetime, frozen since {since} (IP-RETENTION-2); the rest live",
        )
    ]
    return since


def stored(database):
    with connect(database) as conn:
        return dump(conn)


def leftover(database):
    """A key a down step left on a partition (down-v25-to-v24.sql on PostgreSQL 17), beside the
    copy of the parent's that every partition holds."""
    ((leaf,),) = rows(database, FIRST_LEAF)
    with connect(database) as conn:
        conn.execute(
            f"ALTER TABLE {leaf} ADD CONSTRAINT ip_observations_down_fkey FOREIGN KEY (ip_id) "
            "REFERENCES ip_addresses(ip_id) NOT VALID"
        )
    return leaf


def kept(database, counters):
    """The counters as they were (counters), a pool or scope made since at 0."""
    ((pools, scopes),) = rows(database, COUNTERS)
    for now, then in ((pools, counters[0]), (scopes, counters[1])):
        assert now[: len(then)] == then and set(now[len(then) :]) <= {0}


def test_v24_database_drops_the_memberships_and_freezes_the_counters(
    databases, tmp_path, monkeypatch
):
    database = databases()
    load_v24(database, tmp_path, monkeypatch)
    leaf = leftover(database)
    ((pools, scopes),) = rows(database, MEMBERS)
    assert pools > 0 and scopes > 0
    ((pool_counts, scope_counts),) = counters = rows(database, COUNTERS)
    # The v24 imports counted (load_v23's scopes include one not pool-eligible: None).
    assert max(pool_counts) > 0 and max(n for n in scope_counts if n is not None) > 0
    assert {(name, ok) for name, _, ok in rows(database, KEYS)} >= {
        ("ip_observations", True),
        (leaf, False),
        (leaf, True),
    }
    before = stored(database)
    with pytest.raises(ValueError, match="db-migrate"):
        initialize(database)
    result = migrate(database)
    assert (result["from_schema_version"], result["schema_version"]) == (24, SCHEMA_VERSION)
    assert result["verified"] == [] and migrate(database)["migrated"] is False
    initialize(database)
    store.initialize(database)
    assert rows(database, DROPPED) == [(None, None)] and rows(database, KEYS) == []
    assert rows(database, OPTIONS) == [
        (table, ["autovacuum_vacuum_scale_factor=0.01"]) for table in PER_IP
    ]
    since = frozen(database)
    assert stored(database) == before and rows(database, COUNTERS) == counters
    reference = databases()
    store.initialize(reference)
    assert catalog(database) == catalog(reference)
    assert rows(reference, OPTIONS) == rows(database, OPTIONS) and rows(reference, KEYS) == []
    frozen(reference)
    # v25's import: product memberships move on, the frozen counters stay.
    product_ips = len(before["product_ips"])
    storage.ingest(daily_test(tmp_path / "v25", 3, ips=60, repeats=20, provider="net-a"), database)
    assert len(stored(database)["product_ips"]) > product_ips
    kept(database, counters[0])
    assert rows(database, SINCE) == [(since,)]


def test_db_status_labels_the_frozen_counters_with_the_switch(database, tmp_path):
    """A new database is frozen from its start (db-init writes the setting); each pool and scope
    row of db-status names the date, and without the setting (before v25) the version."""
    storage.ingest(daily_test(tmp_path / "d", 0, ips=60, repeats=20), database)
    since = frozen(database)
    label = f"lifetime, frozen since {since} (IP-RETENTION-2)"
    saved = status(database)
    assert saved["cached_pools"] and saved["cached_scopes"]
    assert {row["unique_ips_window"] for row in saved["cached_pools"]} == {label}
    assert {row["unique_ips_window"] for row in saved["cached_scopes"]} == {label}
    assert [row["unique_ips"] for row in saved["cached_pools"]] == [0]
    assert [row["metrics"]["unique_ips"] for row in saved["cached_scopes"]] == [0]
    with connect(database) as conn:
        conn.execute("DELETE FROM settings WHERE key='lifetime_counters.frozen_at'")
    unknown = "lifetime, frozen since schema v25 (IP-RETENTION-2)"
    assert status(database)["cached_pools"][0]["unique_ips_window"] == unknown


def test_v25_database_is_refused_by_a_v24_build(databases, tmp_path, monkeypatch):
    """The v24 release's guards (its version, schema and migratable list) refuse a v25 database."""
    database = databases()
    load_v24(database, tmp_path, monkeypatch)
    migrate(database)
    as_v24_build(monkeypatch)
    with pytest.raises(ValueError, match="rebuild"):
        initialize(database)
    with pytest.raises(ValueError, match="unmodified"):
        migrate(database)
