"""IP-RETENTION-2: an import stores what the v24 import stored, but for the pool and scope
memberships (pool_ips, scope_ips, dropped in schema v25) and the two lifetime counters they moved
(pool_stats.unique_ips, scope_stats.metrics.unique_ips), which stay as they were.

On a throwaway PostgreSQL (test_storage's fixtures): the same batches as IMPORT-LOCK-SCOPE-1's
order test (daily tests and pulses with geo rows, a replay with a new run, pulses counted), once
now and once with v24's statements put back (v24_cases) on a copy given v24's two tables.
"""

from __future__ import annotations

import json

from ingest_cases import dump
from test_import_lock_scope import batches
from test_ingest_overlap_off import statements
from v24_cases import COUNTERS, MEMBERS, TABLES, v24_code

from atlas.storage import connect, ingest_many

pytest_plugins = ["test_storage"]


def unfrozen(found):
    """The rows without the two lifetime counters."""
    pools = [json.loads(row) | {"unique_ips": None} for row in found["pool_stats"]]
    scopes = [json.loads(row) for row in found["scope_stats"]]
    for scope in scopes:
        scope["metrics"].pop("unique_ips")
    rewritten = {"pool_stats": pools, "scope_stats": scopes}
    return found | {
        k: sorted(json.dumps(r, sort_keys=True) for r in v) for k, v in rewritten.items()
    }


def test_the_stored_rows_are_v24_s_but_the_memberships_and_frozen_counters(
    databases, database_template, tmp_path, monkeypatch
):
    found, members, counters, given = {}, {}, {}, batches(tmp_path)
    for code in ("v24", "v25"):
        database = databases(template=database_template)
        with monkeypatch.context() as patch:
            if code == "v24":
                with connect(database) as conn:
                    conn.execute(TABLES)
                v24_code(patch)
            sent = statements(patch)
            for directories, options in given:
                ingest_many(directories, database, **options)
        with connect(database) as conn:
            found[code] = dump(conn)
            counters[code] = conn.execute(COUNTERS).fetchone()
            members[code] = conn.execute(MEMBERS).fetchone() if code == "v24" else None
    assert unfrozen(found["v25"]) == unfrozen(found["v24"])
    assert len(found["v25"]["run_geo_buckets"]) > 100 and len(found["v25"]["product_ips"]) > 100
    assert min(members["v24"]) > 0 and max(counters["v24"][0]) > 0
    pools, scopes = counters["v25"]
    assert set(pools) == {0} and 0 in set(scopes) <= {0, None}  # new ones start frozen at 0
    assert not [query for query in sent if "pool_ips" in query or "scope_ips" in query]
    assert not [query for query in sent if "UPDATE pool_stats" in query]
