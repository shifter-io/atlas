"""API-DATA-FINGERPRINT-1: scripts/api/data_fingerprint.py counts and hashes every row the API can
read (api_tables.txt and schema site; of the build tables the served build, its rank history and
its network lists), on a throwaway PostgreSQL. Two builds of one fixture at the same T give equal
fingerprints, read by a login granted only those tables; a changed, added or deleted row differs
in its own table only; a volatile or unserved change does not; the session is read-only and
refuses another database.
"""

from __future__ import annotations

import itertools
import json
import re
import secrets
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest
from calculated_cases import benchmark_scenario
from psycopg import sql

from atlas.calculated.calculator import calculate, published
from atlas.providers.credentials import read_credentials
from atlas.storage import connect

pytest_plugins = ["test_storage", "calculated_template"]

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "api"))
import data_fingerprint as df  # noqa: E402

SITE_SCHEMA = ROOT / "api" / "internal" / "store" / "migrations" / "0001_site_schema.sql"
CATALOG_SQL = ROOT / "api" / "scripts" / "catalog-targets.sql"
RANKS_GO = ROOT / "api" / "internal" / "store" / "ranks.go"
IDENTITIES = (("calculation_builds", "build_id"), ("calculated_lists", "list_id"))


def dbname(database) -> str:
    return read_credentials(database, "postgres")["dbname"]


def take(database, tmp_path, label):
    """The fingerprint of database (its own name expected), read back."""
    out = tmp_path / f"{label}.json"
    args = ["fingerprint", "--database-file", str(database), "--out", str(out), "--any-time"]
    assert df.main([*args, "--expect-dbname", dbname(database)]) == 0
    assert out.stat().st_mode & 0o777 == 0o600
    return json.loads(out.read_text())


def differing(a: dict, b: dict) -> set[str]:
    """The tables whose count or hash differ (both fingerprints hold the same tables)."""
    assert a["tables"].keys() == b["tables"].keys()
    x, y = a["tables"], b["tables"]
    return {t for t in x if (x[t]["rows"], x[t]["hash"]) != (y[t]["rows"], y[t]["hash"])}


def served_lists(database) -> list[int]:
    with df.connect(database, 30) as conn:
        return df.scope(conn)["params"]["lists"]


def publish_at(database, policy, as_of):
    """A build at as_of, published without expiring the older builds (the rank history)."""
    calculate(database, policy, as_of=as_of, publish=lambda c, p: published(c, p, None, as_of))


@pytest.fixture
async def builds(database, databases, tmp_path):
    """Two copies of one fixture (two networks, a published build and schema site), the second
    with its build and list ids moved on, each with a build at the same T published."""
    policy, last, _ = await benchmark_scenario(database, tmp_path)
    with connect(database) as conn:
        conn.execute(SITE_SCHEMA.read_text())
        conn.execute(CATALOG_SQL.read_text())
    a, b = databases(template=dbname(database)), databases(template=dbname(database))
    with connect(b) as conn:
        for table, column in IDENTITIES:
            conn.execute(
                f"SELECT setval(pg_get_serial_sequence('{table}','{column}'),"
                f"(SELECT max({column}) FROM {table}) + 1000)"
            )
    for db in (a, b):
        publish_at(db, policy, last + timedelta(hours=1))
    return a, b


@pytest.fixture
def api_login(builds, tmp_path):
    """A login of database a granted SELECT on api_tables.txt and schema site only, as
    `db-server check` grants the API's role."""
    a = builds[0]
    admin = read_credentials(a, "postgres") | {"sslmode": "disable"}
    role, password = f"fp_{uuid.uuid4().hex[:8]}", secrets.token_hex(16)
    name = sql.Identifier(role)
    with psycopg.connect(**admin, autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(name, sql.Literal(password))
        )
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public, site TO {}").format(name))
        conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA site TO {}").format(name))
        for table in df.api_tables():
            conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.SQL(table), name))
    path = tmp_path / "api.toml"
    login = admin | {"user": role, "password": password}
    path.write_text("[postgres]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in login.items()))
    path.chmod(0o600)
    try:
        yield path
    finally:
        with psycopg.connect(**admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(name))
            conn.execute(sql.SQL("DROP ROLE {}").format(name))


def test_two_builds_at_the_same_t_are_equal_read_by_the_api_login(
    builds, api_login, tmp_path, capsys
):
    a, b = builds
    first = take(api_login, tmp_path, "a")  # no other table is readable
    second = take(b, tmp_path, "b")
    assert first["build"]["id"] != second["build"]["id"]
    assert set(served_lists(a)).isdisjoint(served_lists(b))  # the ids really moved
    assert first["scope"] == second["scope"]
    assert first["scope"]["builds"] == 2  # the served build and the published one before it
    assert first["scope"]["lists"] > 0
    assert differing(first, second) == set()
    assert df.main(["compare", str(tmp_path / "a.json"), str(tmp_path / "b.json")]) == 0
    assert "0 differ" in capsys.readouterr().out
    # Every table of api_tables.txt (the file read here, not the tool's list) and of site.
    listed = re.findall(r"^(public\.\w+)", df.API_TABLES.read_text(), re.M)
    assert len(listed) >= 15 and set(listed) <= set(first["tables"])
    assert {t for t in first["tables"] if t.startswith("site.")} >= {
        "site.targets",
        "site.revision",
    }
    assert set(first["tables"]) == set(listed) | {t for t in first["tables"] if t[:5] == "site."}
    assert first["session"]["TimeZone"] == "UTC" and first["session"]["server_version_num"]
    assert first["columns"]["public.current_calculation"] == [
        "singleton:boolean",
        "build_id:bigint",
    ]


def test_list_rows_are_read_by_the_primary_key(builds, capsys):
    """EXPLAIN of the list rows' statement: the served lists by the primary key, never every row
    (seq scans off: the fixture's table is a few pages, which a scan reads cheaper)."""
    with df.connect(builds[0], 30) as conn:
        found, table = df.scope(conn), "public.calculated_list_rows"
        paths = df.load_volatile(df.VOLATILE)[table]
        conn.execute("SET enable_seqscan = off")
        plan = conn.execute(
            "EXPLAIN " + df.statement(table, df.columns(conn, table), paths), found["params"]
        ).fetchall()
    text = "\n".join(line for (line,) in plan)
    print(text)
    assert "calculated_list_rows_pkey" in text and "Seq Scan on calculated_list_rows" not in text


def test_changed_added_and_deleted_rows_differ_volatile_and_unserved_ones_do_not(
    builds, databases, tmp_path, capsys
):
    a = builds[0]
    before = take(a, tmp_path, "before")
    copy = databases(template=dbname(a))
    served = served_lists(copy)
    with connect(copy) as conn:
        conn.execute("UPDATE calculation_builds SET created_at = created_at - interval '1 day'")
        conn.execute("UPDATE calculated_lists SET created_at = created_at - interval '1 day'")
        stamp = "'{generated_at}', '\"2000-01-01T00:00:00+00:00\"'"
        conn.execute(f"UPDATE calculated_snapshots SET payload = jsonb_set(payload, {stamp})")
        conn.execute(
            f"UPDATE calculated_snapshots SET api_head = jsonb_set(api_head::jsonb, {stamp})::text "
            "WHERE api_head IS NOT NULL"
        )
        unserved = "list_id = (SELECT min(list_id) FROM calculated_lists WHERE list_id <> ALL(%s))"
        cur = conn.execute(
            f"UPDATE calculated_list_rows SET ips = ips + 1 WHERE {unserved}", (served,)
        )
        assert cur.rowcount > 0  # a group list's rows: no v4 answer reads them
    same = take(copy, tmp_path, "volatile")
    assert differing(before, same) == set()
    with connect(copy) as conn:
        conn.execute(
            "UPDATE calculated_list_rows SET ips = ips + 1 WHERE ctid = (SELECT ctid FROM "
            "calculated_list_rows WHERE list_id = ANY(%s) LIMIT 1)",
            (served,),
        )
        conn.execute("INSERT INTO providers VALUES ('zeta')")
        conn.execute("DELETE FROM site.targets WHERE target_id = 'x_web'")  # bumps site.revision
    after = take(copy, tmp_path, "after")
    changed = {"public.calculated_list_rows", "public.providers", "site.targets", "site.revision"}
    assert differing(before, after) == changed
    capsys.readouterr()
    assert df.main(["compare", str(tmp_path / "before.json"), str(tmp_path / "after.json")]) == 1
    out = capsys.readouterr().out
    assert "DIFF  public.providers  rows" in out and ": 4 differ or are in one only" in out


def test_a_wrong_database_name_refuses_and_reads_nothing(calculated_database, tmp_path, capsys):
    out = tmp_path / "f.json"
    args = ["fingerprint", "--database-file", str(calculated_database), "--out", str(out)]
    assert df.main([*args, "--expect-dbname", "elsewhere"]) == 2
    assert "expected elsewhere; nothing read" in capsys.readouterr().err
    assert not out.exists()


def test_the_session_is_read_only_with_its_settings(calculated_database):
    with df.connect(calculated_database, 5) as conn:
        settings = df.session(conn)
        assert conn.execute("SHOW application_name").fetchone()[0] == df.APPLICATION
        assert conn.execute("SHOW statement_timeout").fetchone()[0] == "5s"
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("INSERT INTO providers VALUES ('zeta')")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("CREATE TEMP TABLE t (x int)")
    assert {k: settings[k] for k in df.SETTINGS} == df.SETTINGS


def test_a_listed_table_that_is_missing_is_an_error(
    calculated_database, tmp_path, capsys, monkeypatch
):
    listed = tmp_path / "api_tables.txt"
    listed.write_text(df.API_TABLES.read_text() + "public.no_such_table\n")
    monkeypatch.setattr(df, "API_TABLES", listed)
    args = [
        "fingerprint",
        "--database-file",
        str(calculated_database),
        "--out",
        str(tmp_path / "f"),
    ]
    assert df.main([*args, "--expect-dbname", dbname(calculated_database)]) == 2
    assert "public.no_such_table: listed but missing" in capsys.readouterr().err


def test_no_served_build_refuses(calculated_database, tmp_path, capsys):
    args = [
        "fingerprint",
        "--database-file",
        str(calculated_database),
        "--out",
        str(tmp_path / "f"),
    ]
    assert df.main([*args, "--expect-dbname", dbname(calculated_database)]) == 2
    assert "no served build" in capsys.readouterr().err


def test_the_rank_history_scope_is_the_apis():
    """scope() reads the builds ranks.go's rankHistorySQL reads: the same days and predicate."""
    text = RANKS_GO.read_text()
    assert int(re.search(r"const RankHistoryDays = (\d+)", text).group(1)) == 30
    assert df.RANK_HISTORY_DAYS == 30
    for part in (
        "b.published AND b.as_of < cur.as_of",
        "b.as_of >= cur.as_of - make_interval(days",
    ):
        assert part in text and part in df.HISTORY


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ("public.providers id", "no reason"),
        ("public.providers id extra  # why", "want"),
        ("public.providers payload.[]  # why", "want"),
        ("public.providers payload.a-b  # why", "a key is"),
    ],
)
def test_the_volatile_loader_refuses_a_bad_line(tmp_path, line, error):
    path = tmp_path / "v.txt"
    path.write_text("# header\n\n" + line + "\n")
    with pytest.raises(ValueError, match=error):
        df.load_volatile(path)


@pytest.mark.parametrize(
    "paths",
    [[("a",), ("a", "b")], [("a", "b"), ("a",)], [("a", "[]", "b"), ("a", "c")], [("a",), ("a",)]],
)
def test_overlapping_volatile_paths_are_refused(paths):
    with pytest.raises(ValueError, match="overlaps another|holds nothing else"):
        df.trie(paths)


def test_strip_removes_exactly_the_paths(calculated_database):
    """Keys, [] and * levels; a level of another type and a missing key are left as they are."""
    value = {
        "id": 1,
        "keep": {"id": 2},
        "head": {"at": 3, "nets": [{"w": {"24h": {"lists": {"id": 4, "n": 5}}, "7d": 6}}, 7]},
        "other": [1, "at"],
    }
    paths = [("id",), ("head", "at"), ("head", "nets", "[]", "w", "*", "lists", "id")]
    paths.append(("other", "at"))  # an array: its "at" string stays
    expr = df.strip("%s::jsonb", df.trie(paths), itertools.count())
    with df.connect(calculated_database, 5) as conn:
        got = conn.execute(f"SELECT {expr}", (json.dumps(value),)).fetchone()[0]
    assert got == {
        "keep": {"id": 2},
        "head": {"nets": [{"w": {"24h": {"lists": {"n": 5}}, "7d": 6}}, 7]},
        "other": [1, "at"],
    }


def test_the_volatile_file_loads():
    paths = df.load_volatile(df.VOLATILE)
    assert ("payload", "networks", "[]", "windows", "*", "lists", "id") in paths[
        "public.calculated_snapshots"
    ]
    assert set(paths) <= set(df.api_tables())


def test_tables_wait_outside_the_hour_start():
    slept = []
    clock = iter([20 * 60.0, 54 * 60.0, 54 * 60.0, 3600 + 15 * 60.0]).__next__
    df.wait_quiet(clock, slept.append)  # HH:20: at once
    assert slept == []
    df.wait_quiet(clock, slept.append)  # HH:54: until HH:15
    assert slept == [21 * 60.0]


def fake(tables, **over):
    doc = {
        "format": df.FORMAT,
        "build": {"id": 1, "asOf": "2026-12-10T00:00:00+00:00"},
        "session": dict(df.SETTINGS),
        "apiTables": "x",
        "volatile": "y",
        "columns": {t: ["a:int"] for t in tables},
        "tables": {t: {"rows": 1, "hash": h, "seconds": 0.1} for t, h in tables.items()},
        "partial": False,
    }
    return doc | over


def run_compare(tmp_path, a, b, *extra):
    pa, pb = tmp_path / "a.json", tmp_path / "b.json"
    pa.write_text(json.dumps(a))
    pb.write_text(json.dumps(b))
    return df.main(["compare", str(pa), str(pb), *extra])


def test_compare_exit_codes(tmp_path, capsys):
    same = fake({"public.providers": "5"})
    assert run_compare(tmp_path, same, same) == 0
    assert (tmp_path / "b-compare.json").stat().st_mode & 0o777 == 0o600
    assert run_compare(tmp_path, same, fake({"public.providers": "6"})) == 1
    assert run_compare(tmp_path, same, fake({})) == 1  # a table in one only
    later = fake({"public.providers": "5"}, build={"id": 2, "asOf": "2026-12-11T00:00:00+00:00"})
    assert run_compare(tmp_path, same, later) == 1
    assert run_compare(tmp_path, same, later, "--allow-asof-change") == 0
    out = capsys.readouterr().out
    assert "DIFF  public.providers  rows 1 -> 1, hash differs" in out and "ONLY  public" in out


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"session": dict(df.SETTINGS, TimeZone="Europe/Berlin")}, "different session"),
        ({"volatile": "z"}, "different volatile"),
        ({"columns": {"public.providers": ["a:numeric"]}}, "public.providers columns differ"),
        ({"format": "other"}, "not a data fingerprint"),
        ({"partial": True}, "a partial fingerprint"),
    ],
)
def test_compare_refuses_fingerprints_that_do_not_compare(tmp_path, capsys, over, error):
    a = fake({"public.providers": "5"})
    assert run_compare(tmp_path, a, a | over) == 2
    assert error in capsys.readouterr().err


def test_outputs_inside_the_repository_are_refused(capsys):
    with pytest.raises(SystemExit):
        df.parse_args(["compare", "a", "b", "--report", str(ROOT / "report.json")])
    assert "outside the repository" in capsys.readouterr().err
