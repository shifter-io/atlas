"""IP-RETENTION-2 (#1564): scripts/db/down-v25-to-v24.sql, the down step from schema v25 back to
v24, run with psql as the operator runs it, then the v25 migration again (up → down → up).

From the v24 release's database (v24_cases.load_v24), storage.migrate() goes up to v25. The dry
run changes nothing. The apply recreates pool_ips and scope_ips empty, puts the
ip_observations → ip_addresses key back NOT VALID (on every leaf partition on PostgreSQL 17, on the
parent on 18 or newer), removes the frozen setting, the comments and the autovacuum factors, and
records v24. That leaves a database whose catalog equals a fresh v24 one but for the parent's key
on 17, which the v24 build's guards accept, and into which the v24 import adds memberships again
(the frozen counters jump). Migrating it again gives a fresh v25's catalog with no key left. A
v24 database, a v25 record with either table or a key, two records, a bad v24_checksum, a held
table lock (within lock_timeout), a held calculation, ingest or planner lock are refused with
nothing changed; a v25 record with another checksum is accepted, and v24_checksum chooses the v24
record.
"""

import uuid
from contextlib import contextmanager
from pathlib import Path

from ingest_cases import daily_test, dump
from migration_cases import catalog
from psycopg import sql
from test_refused_runs_correction import psql
from test_storage_migrate_v13 import rows
from test_storage_migrate_v25 import COMMENTS, DROPPED, KEYS, OPTIONS, PER_IP, SINCE, frozen
from v24_cases import COUNTERS, MEMBERS, as_v24_build, load_v24, v24_code

from atlas import storage
from atlas.calculated import store
from atlas.storage import SCHEMA_VERSION, V24_CHECKSUM, connect, migrate

pytest_plugins = ["test_storage"]

SCRIPT = Path(__file__).parents[1] / "scripts/db/down-v25-to-v24.sql"
VERSIONS = "SELECT version,checksum FROM schema_versions ORDER BY 1,2"
PARENT_KEY = "SELECT current_setting('server_version_num')::int >= 180000"
LEAVES = "SELECT relid::regclass::text FROM pg_partition_tree('ip_observations') WHERE isleaf"
PARENT_KEY_ROW = (
    "ip_observations",
    "ip_observations_ip_id_fkey",
    "FOREIGN KEY (ip_id) REFERENCES ip_addresses(ip_id)",
)


# Per role: SELECT on pool_ips, INSERT on pool_ips, SELECT on scope_ips, INSERT on scope_ips.
RIGHTS = (
    "SELECT has_table_privilege(%(r)s,'pool_ips','SELECT'),"
    "has_table_privilege(%(r)s,'pool_ips','INSERT'),"
    "has_table_privilege(%(r)s,'scope_ips','SELECT'),has_table_privilege(%(r)s,'scope_ips','INSERT')"
)


@contextmanager
def users(database):
    """An upload login (INSERT on ip_observations, as v24's ingest-role.sql grants) and a reader
    (SELECT), with names of their own (roles are the server's); dropped again at the end."""
    tag = uuid.uuid4().hex[:8]
    names = (f"down_ingest_{tag}", f"down_reader_{tag}")
    with connect(database) as conn:
        for name, right in zip(names, ("INSERT", "SELECT"), strict=True):
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(name)))
            grant = sql.SQL("GRANT {} ON ip_observations TO {}")
            conn.execute(grant.format(sql.SQL(right), sql.Identifier(name)))
    try:
        yield names
    finally:
        with connect(database) as conn:
            for name in names:
                conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
                conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def down(database, *flags):
    """The down step (its dry run unless apply=1 is among flags)."""
    return psql(database, [*(arg for flag in flags for arg in ("-v", flag)), "-f", str(SCRIPT)])


def load_v25(database, tmp_path, monkeypatch):
    """The v24 release's database migrated by the v25 code."""
    load_v24(database, tmp_path, monkeypatch)
    migrate(database)


def state(database):
    with connect(database) as conn:
        stored = dump(conn)
    extra = (rows(database, q) for q in (VERSIONS, KEYS, OPTIONS, SINCE, COMMENTS, DROPPED))
    return catalog(database), stored, *extra


def refused(database, reason, *flags):
    """The apply is refused for reason, and the database is unchanged."""
    before = state(database)
    done = down(database, "apply=1", *flags)
    assert done.returncode == 3 and reason in done.stderr, done.stdout + done.stderr
    assert "nothing was changed" in done.stderr and "applied" not in done.stdout
    assert state(database) == before


def keyed(database):
    """The key is back NOT VALID where this server takes it: the parent (18+), else each leaf."""
    ((parent,),) = rows(database, PARENT_KEY)
    leaves = sorted(name for (name,) in rows(database, LEAVES))
    found = sorted((name, ok) for name, _, ok in rows(database, KEYS))
    if parent:
        assert ("ip_observations", False) in found
    else:
        assert leaves and found == [(name, False) for name in leaves]
    return parent


def test_up_down_and_up_again(databases, tmp_path, monkeypatch):
    database = databases()
    load_v25(database, tmp_path, monkeypatch)
    counters = rows(database, COUNTERS)
    before = state(database)
    dry = down(database)
    assert dry.returncode == 0, dry.stderr
    assert "dry run: rolled back" in dry.stdout and state(database) == before
    with users(database) as (ingest, reader):
        done = down(database, "apply=1")
        assert done.returncode == 0, done.stderr
        # The v24 upload login writes the recreated tables again; a reader only reads them.
        assert rows(database, RIGHTS % {"r": f"'{ingest}'"}) == [(True,) * 4]
        assert rows(database, RIGHTS % {"r": f"'{reader}'"}) == [(True, False, True, False)]
        assert f"SELECT, INSERT to {ingest}" in done.stderr
    assert "applied: the schema is v24" in done.stdout
    assert f"schema_versions holds: 25 {before[2][0][1]}" in done.stdout
    assert rows(database, VERSIONS) == [(24, V24_CHECKSUM)]
    assert rows(database, MEMBERS) == [(0, 0)] and rows(database, COUNTERS) == counters
    assert rows(database, SINCE) == [] and rows(database, COMMENTS) == [(None, None)]
    assert rows(database, OPTIONS) == [(t, None) for t in PER_IP]
    parent = keyed(database)
    with monkeypatch.context() as patch:
        as_v24_build(patch)
        storage.initialize(database)
        store.initialize(database)
        assert migrate(database)["migrated"] is False
        reference = databases()
        store.initialize(reference)
        expected = catalog(reference)
        # On PostgreSQL 17 the key is on the leaves (not in the catalog compared), on 18 NOT VALID.
        unchecked = (*PARENT_KEY_ROW[:2], PARENT_KEY_ROW[2] + " NOT VALID")
        expected[1] = [
            unchecked if row == PARENT_KEY_ROW else row
            for row in expected[1]
            if parent or row != PARENT_KEY_ROW
        ]
        assert catalog(database) == expected
        v24_code(patch)  # the v24 import counts every IP as new to its pool and scope again
        back = daily_test(tmp_path / "back", 7, ips=60, repeats=20, provider="net-c")
        storage.ingest(back, database)
        ((pools, scopes),) = rows(database, MEMBERS)
        assert pools > 0 and scopes > 0
    up = migrate(database)
    assert (up["from_schema_version"], up["schema_version"]) == (24, SCHEMA_VERSION)
    assert rows(database, DROPPED) == [(None, None)] and rows(database, KEYS) == []
    frozen(database)
    reference = databases()
    store.initialize(reference)
    assert catalog(database) == catalog(reference)
    assert rows(database, OPTIONS) == rows(reference, OPTIONS)


def test_only_a_quiet_v25_database_goes_down(databases, tmp_path, monkeypatch):
    database = databases()
    load_v24(database, tmp_path, monkeypatch)
    refused(database, "not a v25 database")
    migrate(database)
    for change, undo in (
        (
            "CREATE TABLE pool_ips (pool_id bigint, ip_id bigint)",
            "DROP TABLE pool_ips",
        ),
        (
            "ALTER TABLE ip_observations ADD FOREIGN KEY (ip_id) REFERENCES ip_addresses(ip_id)",
            "ALTER TABLE ip_observations DROP CONSTRAINT ip_observations_ip_id_fkey",
        ),
        ("UPDATE schema_versions SET version=26", "UPDATE schema_versions SET version=25"),
        (
            f"INSERT INTO schema_versions VALUES (24,'{V24_CHECKSUM}')",
            "DELETE FROM schema_versions WHERE version=24",
        ),
    ):
        with connect(database) as conn:
            conn.execute(change)
        refused(database, "not a v25 database")
        with connect(database) as conn:
            conn.execute(undo)
    refused(database, "v24_checksum must be 64 lowercase hex digits", "v24_checksum=12AF")
    with connect(database) as holder:  # an import's insert, its transaction open
        holder.execute("LOCK TABLE ip_addresses IN ROW EXCLUSIVE MODE")
        refused(database, "is in use (not locked within lock_timeout 5s")
    for key, reason in (
        (817452908, "a calculation holds its lock"),  # run_lock.KEY
        (817452902, "a calculation holds its lock"),  # rollups.LOCK
        (817452901, "the ingest lock (advisory 817452901) is held"),
        (817452907, "the planner lock (advisory 817452907, batches.PLAN_LOCK) is held"),
    ):
        with connect(database) as holder:
            holder.autocommit = True
            holder.execute("SELECT pg_advisory_lock_shared(%s)", (key,))
            refused(database, reason)
            holder.execute("SELECT pg_advisory_unlock_shared(%s)", (key,))
    other = "0" * 64  # a v25 record from a later, comment-only edit of schema.sql
    with connect(database) as conn:
        conn.execute("UPDATE schema_versions SET checksum=%s", (other,))
    done = down(database, "apply=1", f"v24_checksum={'a' * 64}")
    assert done.returncode == 0, done.stderr
    assert f"schema_versions holds: 25 {other}" in done.stdout
    assert rows(database, VERSIONS) == [(24, "a" * 64)]
