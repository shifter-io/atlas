"""DB-PERF-1 (#1374): the merge of a build's network rows and their IP ranks, and only they, run at
calculate.rank_work_mem, which is put back after each, failed or not, and changes no value: the
rows, ranks and content hashes are the same with next to no memory and with the default, on lists
with ties in successes, NULL successes and percentiles, several lists per place and an empty one.
"""

import psycopg
import pytest
from test_calculated_netlists import ASN, CITY, DE, US, group, group_list, product

from atlas.calculated import netlists, store
from atlas.orchestrator.control import write_settings
from atlas.storage import connect

pytest_plugins = ["test_storage"]

OTHER = (64501, "Other Net", "hosting")
STORED = (
    "SELECT l.content_hash,l.entries,r.dimension::text,r.position,r.place_id,r.asn_label_id,r.ips,"
    "r.completed,r.successes,r.p50,r.p90,r.p99,r.ips_rank,r.ips_peers FROM calculated_lists l "
    "JOIN calculated_list_rows r USING(list_id) WHERE l.list_id=ANY(%s) "
    "ORDER BY l.list_id,r.dimension,r.position"
)
# Lists of (dimension, place, network, ips, completed, successes, p50).
LISTS = (
    [
        ("c", US, None, 5, 10, 8, 100),
        ("c", US, None, 6, 10, 8, 150),  # ties the row before it in one list: the first wins
        ("c", DE, None, 2, None, None, None),  # NULL successes, first by list id
        ("g", CITY, None, 3, 6, 5, None),  # the top row has no percentiles: they stay NULL
        ("a", None, ASN, 4, 8, None, 120),
        ("a", None, OTHER, 4, 8, 0, 125),
        ("y", CITY, ASN, 2, 4, 3, 130),
        ("x", US, ASN, 9, 9, 9, 140),
    ],
    [
        ("c", US, None, 2, 4, 8, 200),  # ties the first list's: the lower list id wins
        ("c", DE, None, 1, 2, 0, 205),  # 0 successes beat NULL
        ("g", CITY, None, 1, 2, 4, 210),
        ("a", None, ASN, 1, 1, None, 220),  # NULL in every list: the lower list id wins
        ("a", None, OTHER, 1, 1, None, 225),
        ("y", CITY, ASN, 1, 2, 4, 230),
    ],
    [
        ("c", US, None, 7, 30, 7, 300),
        ("g", CITY, None, 1, 1, 5, 310),  # ties the first list's row without percentiles
        ("y", CITY, ASN, 1, 1, 4, 330),
    ],
)


@pytest.fixture
def calculated(database):
    store.initialize(database)
    return database


def memory(conn):
    return conn.execute("SHOW work_mem").fetchone()[0]


def networks(conn):
    """write_network_lists()'s payload and group lists of two networks: LISTS and an empty list,
    and LISTS' second."""
    groups, members = [], {}
    for provider, lists in (("alpha", (*LISTS, [])), ("beta", LISTS[1:2])):
        p = product(conn, provider, "residential")
        for n, rows in enumerate(lists):
            groups.append(group(f"{provider}{n}", provider, "residential", p, 1))
            members[f"{provider}{n}", "24h"] = group_list(conn, p, rows)
    return {"products": groups}, members


def test_the_memory_changes_no_row_rank_or_hash(calculated):
    found = []
    with connect(calculated) as conn:
        payload, members = networks(conn)
        for build, size in enumerate(("64kB", "4GB"), 1):
            write_settings(conn, {"calculate.rank_work_mem": size})
            lists = netlists.write_network_lists(conn, build, payload, members)
            ids = [list_id for list_id, *_ in lists.values()]
            stored = conn.execute(STORED, (ids,)).fetchall()
            found.append((stored, {key: counts for key, (_, *counts) in lists.items()}))
    assert found[0] == found[1]
    rows, counts = found[0]
    alpha = rows[: sum(counts["alpha:residential:network", "24h"][0].values())]
    # (ips_rank, ips_peers): alpha holds beta's list and more, so it leads at every place.
    assert {r[-2:] for r in alpha} == {(1, 2)} and {r[-2:] for r in rows[len(alpha) :]} == {(2, 2)}
    # The p50 the ties and NULLs decide, by dimension.
    assert sorted((r[2], r[9] or 0) for r in alpha) == [
        ("a", 120),
        ("a", 125),
        ("c", 100),
        ("c", 205),
        ("g", 0),
        ("y", 230),
    ]


def test_only_the_merge_and_the_ranks_run_at_rank_work_mem(calculated, monkeypatch):
    seen, execute = {}, psycopg.Cursor.execute

    def spy(self, query, *args, **kwargs):
        for name in ("MERGED", "MERGE_ALL", "HEADS", "INSERT", "MERGED_RANKED"):
            if query == getattr(netlists, name):
                shown = execute(self.connection.cursor(), "SELECT current_setting('work_mem')")
                seen[name] = shown.fetchone()[0]
        return execute(self, query, *args, **kwargs)

    with connect(calculated) as conn:
        write_settings(conn, {"calculate.rank_work_mem": "96MB"})
        conn.execute("SET LOCAL work_mem TO '7MB'")
        found = networks(conn)
        monkeypatch.setattr(psycopg.Cursor, "execute", spy)
        assert netlists.write_network_lists(conn, 1, *found)
        assert seen == {
            "MERGED": "7MB",
            "MERGE_ALL": "96MB",
            "HEADS": "7MB",
            "INSERT": "7MB",
            "MERGED_RANKED": "96MB",
        }
        assert memory(conn) == "7MB"


@pytest.mark.parametrize(
    "statement, query",
    [
        ("MERGE_ALL", "SELECT 1/0 FROM unnest(%s::integer[],%s::bigint[]) x"),
        ("MERGED_RANKED", "SELECT 1/0 FROM unnest(%(ids)s::bigint[]) x"),
    ],
)
def test_a_failed_statement_leaves_the_previous_memory(calculated, monkeypatch, statement, query):
    monkeypatch.setattr(netlists, statement, query)
    with connect(calculated) as conn:
        conn.execute("SET LOCAL work_mem TO '7MB'")
        with pytest.raises(psycopg.errors.DivisionByZero), conn.transaction():
            netlists.write_network_lists(conn, 1, *networks(conn))
        assert memory(conn) == "7MB"


def test_an_error_outside_the_database_puts_the_memory_back_too(calculated):
    with connect(calculated) as conn:
        conn.execute("SET LOCAL work_mem TO '7MB'")
        with pytest.raises(KeyError), netlists._rank_memory(conn):
            assert memory(conn) == "4GB"
            raise KeyError
        assert memory(conn) == "7MB"


def test_a_lost_connection_raises_the_databases_own_error(calculated):
    """A database restart during the statement is named as such, not as a closed connection."""
    with pytest.raises(psycopg.errors.AdminShutdown), connect(calculated) as conn:
        with netlists._rank_memory(conn):
            conn.execute("SELECT pg_terminate_backend(pg_backend_pid())")
