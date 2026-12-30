"""`db-server check|analyze` on a PostgreSQL 17 database with an admin-owned schema.

The schema belongs to a non-superuser admin role; the run-time and API roles own nothing. The
check must report every gap without changing anything, and the statements it prints, run as
it says (admin config or superuser), must close them: the run-time role can then create, drop
and ANALYZE partitions, the API role can read what the API reads and nothing else, and the
admin role can still migrate. The test server's other databases are other tests': their
`connect` statements are never run, and that gap is left out where gaps must be closed.
"""

import json
import secrets
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql

from atlas import dbserver
from atlas.calculated import hour_totals
from atlas.calculated.store import V24_CHECKSUM
from atlas.calculated.store import initialize as initialize_calculated
from atlas.cli import main
from atlas.dbserver import Roles
from atlas.dbserver.analyze import analyze
from atlas.dbserver.check import check
from atlas.dbserver.limits import api_tables
from atlas.partitions import partition
from atlas.providers.credentials import read_credentials
from atlas.storage import initialize, migrate

pytest_plugins = ["test_storage"]

PARENTS = {"ip_observations", "run_buckets", "run_geo_buckets", "test_events"}
FUNCTIONS = {"artifact_time", "histogram", "histogram_bins", "run_bucket_counters"}
FUNCTIONS |= {"stored_run_summary", "test_event_buckets_add"}
API_TABLES = api_tables()
MIGRATIONS = Path(__file__).resolve().parents[1] / "api" / "internal" / "store" / "migrations"
SITE_SCHEMA = MIGRATIONS / "0001_site_schema.sql"
JAN, FEB = datetime(2026, 1, 15, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)


def toml(path, credentials):
    path.write_text(
        "[postgres]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in credentials.items())
    )
    path.chmod(0o600)
    return path


@pytest.fixture
def server(databases, tmp_path):
    superuser = read_credentials(databases(), "postgres") | {"sslmode": "disable"}
    tag = uuid.uuid4().hex[:8]
    roles = Roles(runtime=f"rt_{tag}", api=f"api_{tag}", admin=f"adm_{tag}", ingest=f"ing_{tag}")
    files = {"superuser": toml(tmp_path / "superuser.toml", superuser)}
    with psycopg.connect(**superuser, autocommit=True) as conn:
        for role in roles:
            password = secrets.token_hex(16)
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOCREATEDB PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
            files[role] = toml(
                tmp_path / f"{role}.toml", superuser | {"user": role, "password": password}
            )
        conn.execute(sql.SQL("ALTER SCHEMA public OWNER TO {}").format(sql.Identifier(roles.admin)))
    initialize(files[roles.admin])
    initialize_calculated(files[roles.admin])
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:
        partition(conn, "run_buckets", JAN)  # an admin-owned partition, made before the fix
    try:
        yield SimpleNamespace(roles=roles, files=files, superuser=superuser)
    finally:
        names = [sql.Identifier(role) for role in roles]
        with psycopg.connect(**superuser, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(sql.SQL(", ").join(names)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.SQL(", ").join(names)))


def apply(server, gaps):
    """Run each gap's statements the way it says: the admin config, or a superuser; all but
    `connect`'s, which name the test server's other databases."""
    for gap in gaps:
        file = server.files[server.roles.admin if gap["run_as"] == "admin" else "superuser"]
        if gap["kind"] == "connect":
            continue
        with dbserver.connect(file, autocommit=True) as conn:
            for statement in gap["statements"]:
                conn.execute(statement)


def own(report):
    """The gaps but `connect`, which names the test server's other databases."""
    return [g for g in report["gaps"] if g["kind"] != "connect"]


def refused(file, statement, match):
    with dbserver.connect(file, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match=match):
            conn.execute(statement)


def test_check_reports_the_gaps_and_its_statements_close_them(server):
    roles, files = server.roles, server.files
    report = check(files["superuser"], roles)
    assert report["server"]["read_only"] == "on" and report["server"]["ssl"] is False
    assert report["server"]["version"].startswith("17")
    assert {"shared_buffers", "work_mem"} <= set(report["settings"])
    assert report["pg_stat_statements_preloaded"] is False
    assert {r["name"] for r in report["roles"]} >= set(roles)
    # PostgreSQL's default: PUBLIC creates temporary tables, so no `temporary` gap.
    assert report["access"]["runtime_temporary"] is True
    owners = {t["name"]: t["owner"] for t in report["partitioned"]}
    calculated = {"calculated_snapshot_parts"}
    assert owners == {f"public.{name}": roles.admin for name in PARENTS | calculated}
    kinds = [g["kind"] for g in own(report)]
    assert kinds == [
        "admin_createdb",
        "schema",
        "temporary",
        "temporary_public",
        "api_select",
        "runtime_write",
        "default_privileges",
        "ingest_grant",
        "admin_membership",
        "partition_owner",
        "api_role",
        "large_objects",
    ]
    gaps = {g["kind"]: g for g in report["gaps"]}
    runtime, api, admin, ingest = (f'"{role}"' for role in roles)
    assert gaps["schema"]["statements"] == [f'GRANT CREATE ON SCHEMA "public" TO {runtime};']
    assert (
        f"ALTER TABLE public.run_buckets_2026_01_15 OWNER TO {runtime};"
        in (gaps["partition_owner"]["statements"])
    )
    # The API role is granted exactly the tables and views it reads.
    assert gaps["api_select"]["statements"] == [
        f"GRANT SELECT ON {name} TO {api};" for name in sorted(API_TABLES)
    ]
    database = f'"{server.superuser["dbname"]}"'
    assert gaps["temporary"]["statements"] == [
        f"GRANT TEMPORARY ON DATABASE {database} TO {runtime}, {admin}, {ingest};"
    ]
    assert gaps["temporary_public"]["statements"] == [
        f"REVOKE TEMPORARY ON DATABASE {database} FROM PUBLIC;"
    ]
    assert gaps["api_role"] == {
        "kind": "api_role",
        "detail": "the API role's own limits",
        "run_as": "superuser",
        "statements": [
            f"ALTER ROLE {api} CONNECTION LIMIT 20;",
            f"ALTER ROLE {api} SET default_transaction_read_only = 'on';",
            f"ALTER ROLE {api} SET statement_timeout = '30s';",
            f"ALTER ROLE {api} SET idle_in_transaction_session_timeout = '60s';",
            f"ALTER ROLE {api} SET temp_file_limit = '1GB';",
        ],
    }
    assert gaps["large_objects"]["statements"] == [
        f"REVOKE EXECUTE ON FUNCTION pg_catalog.{name} FROM PUBLIC;"
        for name in ("lo_creat(integer)", "lo_create(oid)", "lo_from_bytea(oid, bytea)")
    ]
    # PostgreSQL's built-in default: PUBLIC runs every function, now and new ones.
    assert report["functions"] == []
    assert report["default_privileges_missing"]["FUNCTIONS"] == {"api": [], "runtime": []}

    # Before the fix: the run-time role can neither partition nor ANALYZE.
    with dbserver.connect(files[roles.runtime]) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            partition(conn, "run_buckets", FEB)
    before = analyze(files[roles.runtime])
    assert before["db_server_analyze"] == "failed"
    assert {before["tables"][name]["status"] for name in PARENTS} == {"warning"}
    # The check changed nothing: the same gaps a second time.
    assert own(check(files["superuser"], roles)) == own(report)

    apply(server, report["gaps"])
    assert own(check(files["superuser"], roles)) == []
    with dbserver.connect(files[roles.runtime], autocommit=True) as conn:
        partition(conn, "run_buckets", FEB)
        partition(conn, "test_events", FEB)
        conn.execute("DROP TABLE run_buckets_2026_01_15")  # the archive drops old days
    after = analyze(files[roles.runtime])
    assert after["db_server_analyze"] == "ok", after
    # Calculated v8 creates the snapshot parts, so the optional parent is analyzed too.
    assert after["tables"]["calculated_snapshot_parts"]["status"] == "ok"
    assert after["list_row_labels"]["status"] == "ok" and after["list_row_labels"]["orphans"] == 0
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:
        conn.execute("ALTER TABLE run_buckets ADD COLUMN dbcheck_probe integer")
        conn.execute("CREATE TABLE dbcheck_new (x integer)")
    with dbserver.connect(files[roles.runtime], autocommit=True) as conn:
        conn.execute("INSERT INTO dbcheck_new VALUES (1)")
    with dbserver.connect(files[roles.api]) as conn:
        assert conn.execute("SELECT count(*) FROM test_events").fetchone() == (0,)
        assert conn.execute("SHOW statement_timeout").fetchone() == ("30s",)
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
    # The API role reads neither a table off its list nor the admin role's new tables, and,
    # with read-only switched off, makes neither temporary tables nor large objects.
    api_file = files[roles.api]
    refused(api_file, "SELECT count(*) FROM run_buckets", "table run_buckets")
    refused(api_file, "SELECT x FROM dbcheck_new", "table dbcheck_new")
    refused(api_file, "CREATE TEMP TABLE scratch (x integer)", "temporary tables")
    refused(api_file, "SELECT lo_create(0)", "function lo_create")
    with dbserver.connect(files[roles.runtime], autocommit=True) as conn:
        conn.execute("CREATE TEMP TABLE incoming_ips (ip text)")


def test_only_the_calculations_role_uses_the_hour_totals(server):
    """The three tables of calculated v25 (HOUR-TOTALS-1) come by the admin role's migration, as on
    a deploy: its default privileges give the run-time role, which calculates, their rows; the API
    and the ingest role get nothing."""
    roles, files = server.roles, server.files
    apply(server, check(files["superuser"], roles)["gaps"])
    tables = (*hour_totals.TABLES, hour_totals.MARKS)
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:  # a v24 layer again
        conn.execute(f"DROP TABLE {','.join(tables)}")
        conn.execute("UPDATE calculation_schema SET version=24,checksum=%s", (V24_CHECKSUM,))
    assert migrate(files[roles.admin])["from_calculated_schema_version"] == 24
    held = (
        "SELECT ARRAY(SELECT p FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE',"
        "'REFERENCES','TRIGGER','MAINTAIN']) p WHERE has_table_privilege(%s::name,%s,p))"
    )
    rights = {roles.runtime: ["SELECT", "INSERT", "UPDATE", "DELETE"], roles.api: []}
    rights |= {roles.ingest: []}
    with dbserver.connect(files["superuser"]) as conn:
        for role, expected in rights.items():
            for table in tables:
                assert conn.execute(held, (role, table)).fetchone() == (expected,), (role, table)
    assert own(check(files["superuser"], roles)) == []
    totals = hour_totals.Totals({}, {}, ("state", "digest", [1], [1], [0]))
    with dbserver.connect(files[roles.runtime]) as conn:  # what a build does with them
        cur = conn.cursor()
        hour_totals.write(cur, JAN, totals)
        assert hour_totals.read(cur, JAN) == totals
        hour_totals.forget(cur, [JAN])
        assert cur.execute(f"SELECT count(*) FROM {hour_totals.MARKS}").fetchone() == (0,)
    for role in (roles.api, roles.ingest):
        for table in tables:
            refused(files[role], f"SELECT count(*) FROM {table}", f"table {table}")
            refused(files[role], f"DELETE FROM {table}", f"table {table}")


def test_check_reports_missing_function_rights_and_its_statements_close_them(server):
    """The production state: EXECUTE revoked from PUBLIC on the functions and on new ones."""
    roles, files = server.roles, server.files
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:
        conn.execute("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC")
        conn.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
            ).format(sql.Identifier(roles.admin))
        )
    report = check(files["superuser"], roles)
    lacking = {f["name"]: f["missing"] for f in report["functions"]}
    assert lacking == {f"public.{name}": [roles.runtime, roles.api] for name in FUNCTIONS}
    kinds = [g["kind"] for g in report["gaps"]]
    assert kinds.index("schema") < kinds.index("execute") < kinds.index("default_privileges")
    gaps = {g["kind"]: g for g in report["gaps"]}
    runtime, api = f'"{roles.runtime}"', f'"{roles.api}"'
    histogram = "public.histogram(steps integer[], counts bigint[])"
    execute = gaps["execute"]["statements"]
    assert len(execute) == 6 and gaps["execute"]["run_as"] == "admin"
    assert f"GRANT EXECUTE ON FUNCTION {histogram} TO {runtime}, {api};" in execute
    defaults = f'ALTER DEFAULT PRIVILEGES FOR ROLE "{roles.admin}" IN SCHEMA "public" '
    assert [s for s in gaps["default_privileges"]["statements"] if "FUNCTIONS" in s] == [
        f"{defaults}GRANT EXECUTE ON FUNCTIONS TO {who};" for who in (api, runtime)
    ]
    with dbserver.connect(files[roles.runtime]) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="function histogram"):
            conn.execute("SELECT * FROM histogram(ARRAY[1], ARRAY[1]::bigint[])")

    apply(server, report["gaps"])
    assert own(check(files["superuser"], roles)) == []
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:
        conn.execute("CREATE FUNCTION dbcheck_new() RETURNS integer LANGUAGE SQL AS 'SELECT 7'")
    with dbserver.connect(files[roles.runtime]) as conn:
        bins = conn.execute("SELECT ms, n FROM histogram(ARRAY[2, 3], ARRAY[5, 6]::bigint[])")
        assert bins.fetchall() == [(2, 5), (5, 6)]
        assert conn.execute("SELECT dbcheck_new()").fetchone() == (7,)
        assert conn.execute("SELECT summary FROM test_run_details").fetchall() == []
        assert conn.execute("SELECT metrics FROM scope_details").fetchall() == []
    with dbserver.connect(files[roles.api]) as conn:
        assert conn.execute("SELECT dbcheck_new()").fetchone() == (7,)


@pytest.mark.parametrize("granted_by", ["superuser", "admin"])
def test_check_reports_a_missing_temporary_privilege_and_its_statement_closes_it(
    server, granted_by
):
    """The production state: TEMPORARY revoked from PUBLIC, so ingest cannot make its tables."""
    roles, files = server.roles, server.files
    database = sql.Identifier(server.superuser["dbname"])
    runtime, admin = sql.Identifier(roles.runtime), sql.Identifier(roles.admin)
    with dbserver.connect(files["superuser"], autocommit=True) as conn:
        for grantee in (sql.SQL("PUBLIC"), runtime):
            conn.execute(
                sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM {}").format(database, grantee)
            )
        if granted_by == "admin":
            conn.execute(
                sql.SQL("GRANT TEMPORARY ON DATABASE {} TO {} WITH GRANT OPTION").format(
                    database, admin
                )
            )
    with dbserver.connect(files[roles.runtime]) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="temporary tables"):
            conn.execute("CREATE TEMP TABLE incoming_ips (ip text)")
    report = check(files["superuser"], roles)
    assert report["access"]["runtime_temporary"] is False
    kinds = [g["kind"] for g in report["gaps"]]
    assert kinds.index("schema") + 1 == kinds.index("temporary")
    gap = {g["kind"]: g for g in report["gaps"]}["temporary"]
    name = server.superuser["dbname"]
    # Holding TEMPORARY with grant option, the admin role holds it; else it needs it too.
    who = [roles.runtime] + ([] if granted_by == "admin" else [roles.admin]) + [roles.ingest]
    grantees = ", ".join(f'"{role}"' for role in who)
    assert gap["statements"] == [f'GRANT TEMPORARY ON DATABASE "{name}" TO {grantees};']
    assert gap["run_as"] == granted_by
    assert "temporary_public" not in kinds  # PUBLIC no longer has it

    apply(server, report["gaps"])
    assert own(check(files["superuser"], roles)) == []
    with dbserver.connect(files[roles.runtime], autocommit=True) as conn:
        conn.execute("CREATE TEMP TABLE incoming_ips (ip text)")


def test_check_reports_the_site_read_grants_and_its_statements_close_them(server):
    """Schema site, made by `siteapi migrate` as the admin role: the API and run-time roles read."""
    roles, files = server.roles, server.files
    before = check(files["superuser"], roles)  # a database before `siteapi migrate`
    assert before["site"] is None and "site_read" not in [g["kind"] for g in before["gaps"]]
    with dbserver.connect(files["superuser"], autocommit=True) as conn:
        admin = sql.Identifier(roles.admin)
        conn.execute(sql.SQL("CREATE SCHEMA site AUTHORIZATION {}").format(admin))
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:
        conn.execute("CREATE TABLE site.providers (name text)")
        conn.execute("INSERT INTO site.providers VALUES ('nimbus')")
    report = check(files["superuser"], roles)
    assert report["site"]["api"]["unreadable"] == ["site.providers"]
    gap = {g["kind"]: g for g in report["gaps"]}["site_read"]
    assert gap["run_as"] == "admin"
    defaults = f'ALTER DEFAULT PRIVILEGES FOR ROLE "{roles.admin}" IN SCHEMA "site" '
    assert gap["statements"] == [
        statement
        for who in (f'"{roles.api}"', f'"{roles.runtime}"')
        for statement in (
            f'GRANT USAGE ON SCHEMA "site" TO {who};',
            f'GRANT SELECT ON ALL TABLES IN SCHEMA "site" TO {who};',
            f"{defaults}GRANT SELECT ON TABLES TO {who};",
        )
    ]
    for role in (roles.api, roles.runtime):
        with dbserver.connect(files[role]) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="schema site"):
                conn.execute("SELECT name FROM site.providers")

    apply(server, report["gaps"])
    assert own(check(files["superuser"], roles)) == []
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:
        conn.execute("CREATE TABLE site.products (name text)")  # a later `siteapi migrate`
        conn.execute("INSERT INTO site.products VALUES ('residential')")
    for role in (roles.api, roles.runtime):
        with dbserver.connect(files[role]) as conn:
            assert conn.execute("SELECT name FROM site.providers").fetchall() == [("nimbus",)]
            assert conn.execute("SELECT name FROM site.products").fetchall() == [("residential",)]


def test_check_reports_what_the_api_role_reads_beyond_its_list_and_its_statements_close_it(
    server,
):
    """The state an older check left: the API role reads every framework table, new ones too,
    and may make temporary tables and connect to another database of the server."""
    roles, files = server.roles, server.files
    api, admin = sql.Identifier(roles.api), sql.Identifier(roles.admin)
    other = f"dbcheck_{uuid.uuid4().hex[:8]}"
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(api))
        conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(api))
        defaults = "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT SELECT ON TABLES"
        conn.execute(sql.SQL(defaults + " TO {}").format(admin, api))
    with dbserver.connect(files["superuser"], autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(other)))
        grant = sql.SQL("GRANT {} ON DATABASE {} TO {}")
        conn.execute(grant.format(sql.SQL("CONNECT"), sql.Identifier(other), api))
        database = sql.Identifier(server.superuser["dbname"])
        conn.execute(grant.format(sql.SQL("TEMPORARY"), database, api))
    try:
        report = check(files["superuser"], roles)
        gaps = {g["kind"]: g for g in report["gaps"]}
        assert "api_select" not in gaps
        excess = gaps["api_excess"]["statements"]
        assert all(s.endswith(f' FROM "{roles.api}";') for s in excess)
        revoked = {s.split(" ")[3] for s in excess}
        assert revoked.isdisjoint(API_TABLES)
        assert {"ip_observations", "nodes", "settings", "test_runs", "run_buckets_2026_01_15"} <= {
            name.removeprefix("public.") for name in revoked
        }
        assert gaps["api_defaults"] == {
            "kind": "api_defaults",
            "detail": "new tables would be readable by the API role",
            "run_as": "admin",
            "statements": [
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{roles.admin}" IN SCHEMA "public" '
                f'REVOKE SELECT ON TABLES FROM "{roles.api}";'
            ],
        }
        name = server.superuser["dbname"]
        assert gaps["temporary_public"]["statements"] == [
            f'REVOKE TEMPORARY ON DATABASE "{name}" FROM PUBLIC;',
            f'REVOKE TEMPORARY ON DATABASE "{name}" FROM "{roles.api}";',
        ]
        connect = [s for s in gaps["connect"]["statements"] if s.split(" ")[4] == other]
        assert connect[0].startswith(f"GRANT CONNECT ON DATABASE {other} TO ")
        assert {roles.runtime, roles.admin} <= set(connect[0][:-1].split(" TO ")[1].split(", "))
        assert roles.api not in connect[0]
        assert connect[1:] == [
            f"REVOKE CONNECT ON DATABASE {other} FROM PUBLIC;",
            f'REVOKE CONNECT ON DATABASE {other} FROM "{roles.api}";',
        ]
        with dbserver.connect(files[roles.api]) as conn:
            assert conn.execute("SELECT count(*) FROM ip_observations").fetchone() == (0,)
        elsewhere = {r: read_credentials(files[r], "postgres") | {"dbname": other} for r in roles}
        psycopg.connect(**elsewhere[roles.api]).close()

        # The GRANT names every login of the shared test server: grant this test's own only.
        apply(server, report["gaps"])
        with dbserver.connect(files["superuser"], autocommit=True) as conn:
            mine = sql.SQL(", ").join(map(sql.Identifier, (roles.runtime, roles.admin)))
            conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.SQL(other), mine))
            for statement in connect[1:]:
                conn.execute(statement)
        after = check(files["superuser"], roles)
        assert own(after) == []
        assert not any(other in s.split(" ") for g in after["gaps"] for s in g["statements"])
        refused(files[roles.api], "SELECT count(*) FROM ip_observations", "ip_observations")
        refused(files[roles.api], "CREATE TEMP TABLE scratch (x integer)", "temporary tables")
        with dbserver.connect(files[roles.admin], autocommit=True) as conn:
            conn.execute("CREATE TABLE dbcheck_new (x integer)")
        refused(files[roles.api], "SELECT x FROM dbcheck_new", "table dbcheck_new")
        with dbserver.connect(files[roles.api]) as conn:
            assert conn.execute("SELECT count(*) FROM test_events").fetchone() == (0,)
        with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
            psycopg.connect(**elsewhere[roles.api])
        psycopg.connect(**elsewhere[roles.runtime]).close()
    finally:
        with dbserver.connect(files["superuser"], autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(other)))


def test_analyze_reports_a_lock_timeout_and_a_database_without_the_tables(server, databases):
    files = server.files
    with dbserver.connect(files["superuser"]) as holder:
        holder.execute("LOCK TABLE test_events IN ACCESS EXCLUSIVE MODE")
        line = analyze(files["superuser"], lock_timeout="200ms")
    assert line["db_server_analyze"] == "failed"
    assert line["tables"]["test_events"]["status"] == "failed"
    assert "lock" in line["tables"]["test_events"]["error"]
    assert line["tables"]["run_buckets"]["status"] == "ok"
    credentials = read_credentials(databases(), "postgres") | {"sslmode": "disable"}
    empty = toml(files["superuser"].with_name("empty.toml"), credentials)
    line = analyze(empty)
    assert {line["tables"][name]["status"] for name in PARENTS} == {"missing"}
    assert line["list_row_labels"] == {"status": "absent"}


def test_analyze_fails_on_a_list_row_whose_place_is_missing(server):
    # Calculated v23 has no foreign key to refuse it (CALC-PERF-4): the nightly line counts it.
    with dbserver.connect(server.files["superuser"], autocommit=True) as conn:
        conn.execute(
            "INSERT INTO calculated_list_rows(list_id,dimension,position,place_id,ips,"
            "observations) VALUES (-1,'c',0,-5,1,1)"
        )
        try:
            line = analyze(server.files["superuser"])
        finally:
            conn.execute("DELETE FROM calculated_list_rows WHERE list_id=-1")
    assert line["db_server_analyze"] == "failed"
    assert line["list_row_labels"]["status"] == "failed"
    assert line["list_row_labels"]["orphans"] == 1


def test_the_command_line_prints_no_password(server, capsys):
    roles, files = server.roles, server.files
    password = server.superuser["password"]
    flags = ["--runtime-role", roles.runtime, "--api-role", roles.api, "--admin-role", roles.admin]
    flags += ["--ingest-role", roles.ingest]
    command = ["db-server", "check", "--database-file", str(files["superuser"]), *flags]
    assert main(command) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(own(report)) == 12
    assert main([*command, "--sql"]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("-- the admin role cannot create databases (run as superuser)\n")
    assert f'GRANT "{roles.runtime}" TO "{roles.admin}";' in printed.splitlines()
    assert main(["db-server", "analyze", "--database-file", str(files[roles.runtime])]) == 1
    line = capsys.readouterr().out
    assert line.count("\n") == 1 and json.loads(line)["db_server_analyze"] == "failed"
    assert main(["db-server", "analyze", "--database-file", str(files["superuser"])]) == 0
    assert json.loads(capsys.readouterr().out)["db_server_analyze"] == "ok"
    assert main([*command[:4], "--runtime-role", "nobody_dbcheck"]) == 2
    assert "No such role on this server: nobody_dbcheck" in capsys.readouterr().err
    wrong_password = server.superuser | {"password": password[::-1]}
    wrong = toml(files["superuser"].with_name("wrong.toml"), wrong_password)
    assert main(["db-server", "check", "--database-file", str(wrong)]) == 2
    out, err = capsys.readouterr()
    assert "Command failed (OperationalError)" in err
    for file in files.values():
        secret = read_credentials(file, "postgres")["password"]
        assert secret not in out + err + printed + line + json.dumps(report)


def test_a_file_without_sslmode_requires_ssl(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(psycopg, "connect", lambda **options: seen.append(options))
    base = {"host": "db.invalid", "dbname": "d", "user": "u", "password": "p"}
    dbserver.connect(toml(tmp_path / "a.toml", base))
    dbserver.connect(toml(tmp_path / "b.toml", base | {"sslmode": "verify-full"}))
    assert [options["sslmode"] for options in seen] == ["require", "verify-full"]
    with pytest.raises(ValueError, match="Unsupported database connection field"):
        dbserver.connect(toml(tmp_path / "c.toml", base | {"options": "-c x=y"}))


def test_check_reports_the_catalog_seed_grants_and_the_seed_then_writes(server):
    """SEED-ON-DEPLOY-1 (#1284): once `siteapi migrate` made site.targets, the run-time role (the
    deploy's seed login) lacks its writes and site.revision's bump; the statements close that."""
    roles, files = server.roles, server.files
    with dbserver.connect(files["superuser"], autocommit=True) as conn:
        admin = sql.Identifier(roles.admin)
        conn.execute(sql.SQL("CREATE SCHEMA site AUTHORIZATION {}").format(admin))
    with dbserver.connect(files[roles.admin], autocommit=True) as conn:  # the schema exists
        conn.execute(SITE_SCHEMA.read_text().replace("CREATE SCHEMA IF NOT EXISTS site;", ""))
    report = check(files["superuser"], roles)
    lacks = {"targets": ["SELECT", "INSERT", "UPDATE"], "revision": ["UPDATE"]}
    assert report["site_targets"] == lacks
    gap = {g["kind"]: g for g in report["gaps"]}["site_targets_write"]
    runtime = f'"{roles.runtime}"'
    assert gap["run_as"] == "admin" and gap["statements"] == [
        f'GRANT SELECT, INSERT, UPDATE ON "site"."targets" TO {runtime};',
        f'GRANT UPDATE ON "site"."revision" TO {runtime};',
    ]
    kinds = [g["kind"] for g in report["gaps"]]
    assert kinds.index("site_read") < kinds.index("site_targets_write")

    apply(server, report["gaps"])
    assert own(check(files["superuser"], roles)) == []
    seed = ["db-seed", "--only", "targets", "--require-catalog"]
    for _ in range(2):  # the second run writes nothing
        assert main([*seed, "--database-file", str(files[roles.runtime])]) == 0
        with dbserver.connect(files[roles.admin]) as conn:
            rows = conn.execute("SELECT count(*), max(difficulty) FROM site.targets").fetchone()
            assert rows == (13, 5)
            # One upsert statement: its INSERT and its UPDATE statement triggers bump it once each.
            assert conn.execute("SELECT value FROM site.revision").fetchone() == (2,)
