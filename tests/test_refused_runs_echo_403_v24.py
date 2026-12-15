"""PORT-1578 (#1584): refused-runs-correction.sql -v cause=echo_403 on schema 24 (release/v24),
the schema production runs. Main ran its tests on schema 25, which has no pool_ips or scope_ips.

The script deletes every foreign-key child of test_runs that it finds in the catalog. On schema 24
its own catalog query finds exactly the six children the tests know (CHILDREN), plus batch_runs,
which the script updates rather than deletes from. None of the six has a key the script refuses.
pool_ips and scope_ips exist on 24 but reference pool_stats, scope_stats and ip_addresses, never
test_runs. So the apply and its undo leave them as they are, and the lifetime unique_ips counters
too, the way the proxy_auth correction already behaves on 24. On 25 the tables are gone and the
counters are frozen, so main has nothing to change there either.
"""

import re

import pytest
from test_refused_runs_correction import CHILDREN, SCRIPT, psql, undo
from test_refused_runs_echo_403 import ECHO, REMOVED, correction, fixture

from atlas.calculated import store
from atlas.storage import SCHEMA_VERSION, connect

pytest_plugins = ["test_storage"]

LOOP = re.compile(r"FOR c IN (SELECT .*?)\n LOOP", re.S)
MEMBERSHIP = (
    "SELECT * FROM pool_ips ORDER BY 1,2",
    "SELECT * FROM scope_ips ORDER BY 1,2",
    "SELECT pool_id,unique_ips FROM pool_stats ORDER BY 1",
    "SELECT scope_id,metrics FROM scope_stats ORDER BY 1",
)


def script_children(conn):
    """The children the script's own FK loop selects, each with its refusal test: a key of more
    than one column, or a foreign key into the child (the loop raises on either)."""
    query = LOOP.search(SCRIPT.read_text()).group(1)
    return conn.execute(
        f"SELECT q.relname,cardinality(q.conkey)=1 AND NOT EXISTS (SELECT FROM pg_constraint "
        f"WHERE contype='f' AND confrelid=q.child) FROM ({query}) q"
    ).fetchall()


def membership(conn):
    return [conn.execute(query).fetchall() for query in MEMBERSHIP]


def test_on_schema_24_the_fk_loop_finds_exactly_the_known_children(database):
    """With the calculated layer too (calculation_roles), as production has it."""
    store.initialize(database)
    with connect(database) as conn:
        assert SCHEMA_VERSION == 24
        assert conn.execute("SELECT max(version) FROM schema_versions").fetchone()[0] == 24
        both = conn.execute("SELECT to_regclass('pool_ips'),to_regclass('scope_ips')").fetchone()
        assert all(both), both
        assert sorted(script_children(conn)) == sorted((c, True) for c in CHILDREN)
        every = conn.execute(
            "SELECT conrelid::regclass::text FROM pg_constraint WHERE contype='f' "
            "AND confrelid='test_runs'::regclass AND conparentid=0"
        ).fetchall()
    assert sorted(t for (t,) in every) == sorted((*CHILDREN, "batch_runs"))


@pytest.mark.asyncio
async def test_on_schema_24_pool_and_scope_ips_stay_through_the_apply_and_its_undo(
    database, tmp_path
):
    """Membership rows for the IPs the removed runs saw, and the lifetime counters, are the same
    after the apply and after the printed undo."""
    fx = await fixture(database, tmp_path)
    removed = [fx["runs"][name] for name in REMOVED]
    with connect(database) as conn:
        for table, key in (("pool_ips", "s.pool_id"), ("scope_ips", "s.scope_id")):
            conn.execute(
                f"INSERT INTO {table} SELECT DISTINCT {key},o.ip_id FROM ip_observations o "
                "JOIN test_runs r USING(run_key) JOIN scope_stats s USING(scope_id) "
                "WHERE o.run_key=ANY(%s) ON CONFLICT DO NOTHING",
                (removed,),
            )
        assert conn.execute("SELECT count(*) FROM scope_ips").fetchone()[0] > 0
        before = membership(conn)
    done = correction(database, fx, apply=1, expect=6, **ECHO)
    assert done.returncode == 0, done.stderr
    with connect(database) as conn:
        gone = "SELECT count(*) FROM ip_observations WHERE run_key=ANY(%s)"
        assert conn.execute(gone, (removed,)).fetchone()[0] == 0
        assert membership(conn) == before
    restored = psql(database, ["-v", "ON_ERROR_STOP=1", "-f", "-"], undo(done.stdout))
    assert restored.returncode == 0, restored.stderr
    with connect(database) as conn:
        assert membership(conn) == before
