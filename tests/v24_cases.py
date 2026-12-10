"""The v24 release for the schema v25 tests (IP-RETENTION-2): its exact schema, its guards, and its
import, which this build is plus the pool and scope memberships v25 removed.

fixtures/schema_v24.sql is the exact v24 schema (storage.V24_CHECKSUM). v24_code puts back v24's
two membership statements, word for word, and the scope counts they gave (storage._scope_totals
added each run's IPs new to its scope to metrics.unique_ips, unless None). load_v24 builds the v24
release's database from test_storage_migrate_v24's v23 one the way the v24 release migrated it,
then imports daily tests with the v24 code, so both tables and both counters hold rows.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from ingest_cases import daily_test
from migration_cases import SOURCE
from test_storage_migrate_v24 import load_v23

from atlas import storage
from atlas.storage import V24_CHECKSUM, connect

SCHEMA_V24 = Path(__file__).parent / "fixtures/schema_v24.sql"
# v24's storage_ingest.add_pool_ips and add_scope_ips.
POOL_IPS = (
    "WITH added AS (INSERT INTO pool_ips SELECT DISTINCT pool_id,ip_id FROM "
    "incoming_observations ORDER BY pool_id,ip_id ON CONFLICT DO NOTHING RETURNING pool_id) "
    "UPDATE pool_stats p SET unique_ips=p.unique_ips+a.n FROM (SELECT pool_id,count(*) AS n "
    "FROM added GROUP BY pool_id) a WHERE p.pool_id=a.pool_id"
)
SCOPE_IPS = (
    "WITH added AS (INSERT INTO scope_ips SELECT scope_id,ip_id FROM (SELECT DISTINCT "
    "scope_id,ip_id FROM incoming_observations) s ORDER BY scope_id,ip_id "
    "ON CONFLICT DO NOTHING RETURNING scope_id,ip_id) SELECT f.idx,count(*) FROM added "
    "JOIN (SELECT scope_id,ip_id,min(idx) AS idx FROM incoming_observations "
    "GROUP BY scope_id,ip_id) f USING(scope_id,ip_id) GROUP BY f.idx"
)
# v24's two tables, as fixtures/schema_v24.sql creates them.
TABLES = (
    "CREATE TABLE pool_ips (pool_id bigint REFERENCES pool_stats(pool_id), "
    "ip_id bigint REFERENCES ip_addresses(ip_id), PRIMARY KEY(pool_id,ip_id));"
    "CREATE TABLE scope_ips (scope_id bigint REFERENCES scope_stats(scope_id), "
    "ip_id bigint REFERENCES ip_addresses(ip_id), PRIMARY KEY(scope_id,ip_id))"
)
MEMBERS = "SELECT (SELECT count(*) FROM pool_ips),(SELECT count(*) FROM scope_ips)"
COUNTERS = (
    "SELECT (SELECT array_agg(unique_ips ORDER BY pool_id) FROM pool_stats),"
    "(SELECT array_agg(metrics->'unique_ips' ORDER BY scope_id) FROM scope_stats)"
)


def as_v24_build(patch):
    """From here on the code is the v24 release's: its version, schema and migratable list."""
    patch.setattr(storage, "SCHEMA_VERSION", 24)
    patch.setattr(storage, "_schema", lambda: (SCHEMA_V24.read_text(), V24_CHECKSUM))
    patch.delitem(storage.MIGRATABLE, (24, V24_CHECKSUM))


def v24_code(patch):
    """The import adds the pool and scope memberships again, as v24 did: under the network's lock,
    the pools' before and the scopes' after the product memberships, only for runs counted with
    observations (not counters), and the scopes' new IPs go into their metrics."""
    state = {}
    observations, network, totals = (
        storage._add_observations,
        storage._network,
        storage._scope_totals,
    )

    def observed(conn, stored, counters, marks):
        state["counters"] = counters
        observations(conn, stored, counters, marks)

    def counted(conn, marks):
        if not state["counters"]:
            conn.execute(POOL_IPS)
        network(conn, marks)
        if not state["counters"]:
            state["new"] = conn.execute(SCOPE_IPS)

    def scope_totals(runs, scopes):
        new = dict(state.pop("new").fetchall()) if "new" in state else {}
        added = {}
        for idx, scope_id, *_ in scopes:
            added[scope_id] = added.get(scope_id, 0) + new.get(idx, 0)
        found = totals(runs, scopes)
        for scope_id, metrics, *_ in found:
            if metrics.obj["unique_ips"] is not None:
                metrics.obj["unique_ips"] += added[scope_id]
        return found

    patch.setattr(storage, "_add_observations", observed)
    patch.setattr(storage, "_network", counted)
    patch.setattr(storage, "_scope_totals", scope_totals)


def load_v24(database, tmp_path, monkeypatch):
    """The v24 release's database (its exact schema), with daily tests of two networks it imported
    (partitions of their own, the parent's key on each)."""
    load_v23(database)
    schema = SCHEMA_V24.read_text()
    assert hashlib.sha256(schema.encode()).hexdigest() == V24_CHECKSUM
    with connect(database) as conn:
        conn.execute((SOURCE / "migrate_v23_v24.sql").read_text())
        conn.execute(schema)
        conn.execute("UPDATE schema_versions SET version=24,checksum=%s", (V24_CHECKSUM,))
    with monkeypatch.context() as patch:
        as_v24_build(patch)
        v24_code(patch)
        for n, provider in ((0, "net-a"), (1, "net-a"), (2, "net-b")):
            directory = daily_test(tmp_path / f"v24-{n}", n, ips=60, repeats=20, provider=provider)
            storage.ingest(directory, database)
