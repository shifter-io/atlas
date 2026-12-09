"""REFUSED-FIX-1 (#1544): scripts/db/refused-runs-correction.sql on PostgreSQL 17, run with psql
as the operator runs it.

The fixture: network alpha's pulses in [from, until): three mostly refused at login (proxy_auth
30 of 40 requests), one partly refused (5 of 40) and one clean, and a mostly refused load run;
a refused pulse before the span;
a success_drop event of the partly refused run, an outage the first refused run opened with the
'recovered' event of the clean run that ended it, and a pulse_finished event of the clean run.
The removed runs' observations are on IPs no other run saw. An incremental build before the
correction leaves rollup marks and IP memos of every hour.

The script refuses while a calculation holds its lock, while an outage it would remove is open
or began before the span, and an apply with another run count than the dry run's; its dry run
changes nothing. Applied, it leaves the clean run and the run before the span untouched, the
others failed with no test_runs row or child, the events and the outage gone (and off the tape's
counts), the four hours in not_measured_hours and their rollup marks gone. The fleet IP memos
still hold the removed runs' IPs and differ from a fold from scratch by exactly those; once
emptied, the incremental build equals the full one exactly; with ip_refresh=1 it does at once,
and the printed undo brings every row back.

REFUSED-FIX-2 (#1547): as a role without CREATE on the database, like production's operator role,
the default backup schema is refused at the start with the hint, and -v backup=temp without a CSV
or without TEMP, and a CSV file that exists already (a dry run deletes its own). With both, the
backups are temp tables named like the tables: the search path rule keeps every unqualified name on
the tables (the real rows change; the backups keep the old ones and outlive the COMMIT in that
session). The CSV is read back before the COMMIT, and refused-runs-restore.sql brings every row
back from it in a new session.
"""

import csv
import os
import re
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from calculated_cases import lenient_policy
from psycopg import sql
from test_calculated_hourly_reads import BUCKET, HOUR, PRODUCT_IPS, History, floor_hour
from test_calculated_incremental import assert_equal

from atlas.calculated import fleet_verdicts
from atlas.calculated.calculator import calculate
from atlas.partitions import partition
from atlas.providers.credentials import read_credentials
from atlas.storage import connect

pytest_plugins = ["test_storage"]

SCRIPT = Path(__file__).parents[1] / "scripts/db/refused-runs-correction.sql"
RESTORE = SCRIPT.with_name("refused-runs-restore.sql")
GRANTS = (
    "GRANT USAGE ON SCHEMA public TO {}",
    "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO {}",
    "GRANT USAGE,SELECT,UPDATE ON ALL SEQUENCES IN SCHEMA public TO {}",
)
REASON = "proxy-cheap traffic usage exhausted"
CHILDREN = ("ip_observations", "run_buckets", "run_geo_buckets", "run_enrichments")
CHILDREN += ("estimated_hours", "calculation_roles")
MARKS = ("calculated_geo_rollups", "calculated_pulse_rollups")
EVENT = (
    "INSERT INTO test_events(at,kind,batch_id,product_id,country_code,target_id,signal,"
    "severity) VALUES (%s,%s,%s,%s,'DE','generic_http',%s,%s) RETURNING event_id"
)
BUCKETS = (
    "SELECT bucket_start,product_id,category,events,good,bad FROM {} "
    "WHERE events<>0 OR good<>0 OR bad<>0 ORDER BY 1,2,3"
)


def psql(database, args, text=None, login=None):
    """psql as the operator runs it, with the database's credentials or login's user and
    password (not checked: refusals are expected)."""
    binary = Path(os.environ["PG_BIN"], "psql") if os.environ.get("PG_BIN") else None
    binary = binary or shutil.which("psql")
    assert binary, "psql is needed: set PG_BIN (CI does) or put psql on PATH"
    credentials = read_credentials(database, "postgres")
    names = {"host": "PGHOST", "port": "PGPORT", "user": "PGUSER", "dbname": "PGDATABASE"}
    env = os.environ | {variable: str(credentials[key]) for key, variable in names.items()}
    env |= {"PGPASSWORD": credentials["password"], "PGSSLMODE": "disable"}
    if login:
        env |= {"PGUSER": login["user"], "PGPASSWORD": login["password"]}
    command = [str(binary), "-X", *args]
    return subprocess.run(command, input=text, env=env, capture_output=True, text=True)


def correction(database, fx, login=None, session="", **more):
    """The script over the fixture's span (its dry run unless apply=1 is among more), as login;
    with session, run by \\i from one psql session that then runs session's lines."""
    names = {"product": fx["product"], "from": fx["from"].isoformat()}
    names |= {"until": fx["until"].isoformat(), "reason": REASON} | more
    flags = [arg for key, value in names.items() for arg in ("-v", f"{key}={value}")]
    if session:
        return psql(database, [*flags, "-f", "-"], f"\\i '{SCRIPT}'\n{session}", login)
    return psql(database, [*flags, "-f", str(SCRIPT)], login=login)


@contextmanager
def operator_role(database):
    """A login like production's operator role (proxy_reviews): rights on the tables, no CREATE
    on the database; dropped afterwards."""
    name, password = f"refused_fix_{uuid.uuid4().hex[:12]}", uuid.uuid4().hex
    role = sql.Identifier(name)
    with connect(database) as conn:
        create = sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}")
        conn.execute(create.format(role, sql.Literal(password)))
        for grant in GRANTS:
            conn.execute(sql.SQL(grant).format(role))
        found = conn.execute(
            "SELECT has_database_privilege(%s,current_database(),'CREATE'),"
            "has_database_privilege(%s,current_database(),'TEMP')",
            (name, name),
        ).fetchone()
    assert found == (False, True)
    try:
        yield {"user": name, "password": password}
    finally:
        with connect(database) as conn:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(role))
            conn.execute(sql.SQL("DROP ROLE {}").format(role))


def temp_privilege(database, verb):
    """GRANT or REVOKE the TEMP privilege on the database to or from PUBLIC."""
    with connect(database) as conn:
        name = sql.Identifier(conn.execute("SELECT current_database()").fetchone()[0])
        word = "FROM" if verb == "REVOKE" else "TO"
        conn.execute(sql.SQL(f"{verb} TEMP ON DATABASE {{}} {word} PUBLIC").format(name))


def refuse(conn, run_key, refused):
    """Mark refused of the run's 40 requests as refused at login (its summary's proxy_auth)."""
    conn.execute(
        "UPDATE test_runs SET summary=jsonb_set(summary,'{errors}',coalesce(summary->'errors',"
        "'{}')||jsonb_build_object('proxy_auth',%s::int)) WHERE run_key=%s",
        (refused, run_key),
    )


def exclusive(conn, run_keys):
    """Move the runs' observations onto IPs no other run saw (labelled as the old ones); the
    new IPs."""
    fresh = []
    pairs = conn.execute(
        "SELECT DISTINCT run_key,ip_id FROM ip_observations WHERE run_key=ANY(%s) ORDER BY 1,2",
        (run_keys,),
    ).fetchall()
    for n, (run_key, old) in enumerate(pairs, start=1):
        new = conn.execute(
            "INSERT INTO ip_addresses(ip) VALUES (%s) RETURNING ip_id", (f"203.0.113.{n}",)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO ip_enrichment SELECT %s,release_id,location_id,network_id,matched,"
            "extra_attributes FROM ip_enrichment WHERE ip_id=%s",
            (new, old),
        )
        conn.execute(
            "UPDATE ip_observations SET ip_id=%s WHERE run_key=%s AND ip_id=%s", (new, run_key, old)
        )
        fresh.append(new)
    conn.execute(PRODUCT_IPS)
    return set(fresh)


def batch_of(conn, run_key):
    return conn.execute(
        "SELECT b.batch_id,b.start_at FROM batch_runs br JOIN test_batches b USING(batch_id) "
        "WHERE br.run_key=%s",
        (run_key,),
    ).fetchone()


async def fixture(database, tmp_path):
    """The module docstring's history, and an incremental build of it at its end."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    runs = {"before": await h.scheduled("pulse", "alpha", 7 * HOUR)}
    runs["refused"] = [await h.scheduled("pulse", "alpha", k * HOUR) for k in (5, 4, 3)]
    runs["partly"] = await h.scheduled("pulse", "alpha", 2 * HOUR)
    runs["clean"] = await h.scheduled("pulse", "alpha", HOUR)
    runs["load"] = await h.scheduled("load", "alpha", 4 * HOUR)
    removed = [*runs["refused"], runs["partly"], runs["load"]]
    with connect(database) as conn:
        for key in (runs["before"], *runs["refused"], runs["load"]):
            refuse(conn, key, 30)
        refuse(conn, runs["partly"], 5)
        ips = exclusive(conn, removed)
        product = conn.execute("SELECT product_id FROM products WHERE provider='alpha'").fetchone()
        events = tape(conn, product[0], runs)
    policy = lenient_policy(tmp_path)
    calculate(database, policy, as_of=end, mode="incremental")
    fx = {"end": end, "product": product[0], "runs": runs, "removed": removed, "ips": ips}
    fx |= {"from": end - 5 * HOUR - HOUR / 2, "until": end, "policy": policy, "events": events}
    return fx


def tape(conn, product_id, runs):
    """The fixture's events and outage: {name: event_id} and the outage's id."""
    opened, opened_at = batch_of(conn, runs["refused"][0])
    partly, partly_at = batch_of(conn, runs["partly"])
    clean, clean_at = batch_of(conn, runs["clean"])
    partition(conn, "test_events", opened_at)
    partition(conn, "test_events", clean_at)
    found = {
        "drop": (partly_at, "success_drop", partly, product_id, -1, "major"),
        "recovered": (clean_at, "recovered", clean, product_id, 1, "info"),
        "finished": (clean_at, "pulse_finished", clean, product_id, 0, "info"),
    }
    found = {name: conn.execute(EVENT, row).fetchone()[0] for name, row in found.items()}
    found["outage"] = conn.execute(
        "INSERT INTO outages(product_id,country_code,source,batch_id,started_at,ended_at) "
        "VALUES (%s,'DE','pulse',%s,%s,%s) RETURNING outage_id",
        (product_id, opened, opened_at, clean_at),
    ).fetchone()[0]
    return found


def state(conn):
    """Every row the script may change, in a comparable form."""
    found = {"runs": conn.execute("SELECT run_key FROM test_runs ORDER BY 1").fetchall()}
    found["batch_runs"] = conn.execute(
        "SELECT batch_id,product_id,status,run_key,error,stop_reason FROM batch_runs ORDER BY 1,2"
    ).fetchall()
    for table in CHILDREN:
        found[table] = conn.execute(f"SELECT run_key,count(*) FROM {table} GROUP BY 1 ORDER BY 1")
        found[table] = found[table].fetchall()
    found["events"] = conn.execute("SELECT event_id FROM test_events ORDER BY 1").fetchall()
    found["outages"] = conn.execute("SELECT * FROM outages ORDER BY 1").fetchall()
    found["hours"] = conn.execute("SELECT product_id,hour FROM not_measured_hours ORDER BY 1,2")
    found["hours"] = found["hours"].fetchall()
    found["buckets"] = conn.execute(BUCKETS.format("test_event_buckets")).fetchall()
    for table in MARKS:
        found[table] = conn.execute(f"SELECT hour FROM {table} ORDER BY 1").fetchall()
    return found


def memos(database):
    """The fleet IP memo's rows and the IP state's sightings."""
    with connect(database) as conn:
        fleet = set(conn.execute("SELECT ip_id,last_seen FROM calculated_ip_last_seen"))
        scoped = set(conn.execute("SELECT * FROM calculated_scope_ip_last_seen"))
    return fleet, scoped


def assert_refusals(database, fx, before):
    """A held calculation lock, an outage open or begun before from, and a wrong run count
    each change nothing."""
    for key in (817452908, 817452902):  # run_lock.KEY, rollups.LOCK
        with connect(database) as holder:
            holder.autocommit = True
            holder.execute("SELECT pg_advisory_lock(%s)", (key,))
            done = correction(database, fx)
            holder.execute("SELECT pg_advisory_unlock(%s)", (key,))
        assert done.returncode == 3 and "nothing was changed" in done.stderr, done.stderr
        assert "817452908" in done.stderr and "817452902" in done.stderr
    # The outage its run opened: still open, or begun before from (a pulse outage starts at the
    # last healthy sighting, outages._outage_start()).
    outage = fx["events"]["outage"]
    for column, value, refusal in (
        ("ended_at", None, "is still open"),
        ("started_at", fx["from"] - HOUR, "outside [from, until)"),
    ):
        change = f"UPDATE outages SET {column}=%s WHERE outage_id=%s"
        with connect(database) as conn:
            kept = conn.execute(f"SELECT {column} FROM outages WHERE outage_id=%s", (outage,))
            kept = kept.fetchone()[0]
            conn.execute(change, (value, outage))
        done = correction(database, fx)
        assert done.returncode == 3 and refusal in done.stderr, done.stderr
        assert "nothing was changed" in done.stderr
        with connect(database) as conn:
            conn.execute(change, (kept, outage))
    for wrong in ({"apply": 1}, {"apply": 1, "expect": 3}):
        done = correction(database, fx, **wrong)
        assert done.returncode == 3, done.stderr
    with connect(database) as conn:
        assert state(conn) == before


def assert_applied(conn, fx, before):
    """The rows after the apply (module docstring)."""
    runs, removed = fx["runs"], set(fx["removed"])
    after = state(conn)
    assert {k for (k,) in after["runs"]} == {k for (k,) in before["runs"]} - removed
    for table in CHILDREN:
        assert not removed & {k for k, _ in after[table]}, table
        kept = [row for row in before[table] if row[0] not in removed]
        assert after[table] == kept, table
    linked = {r[3]: r for r in after["batch_runs"] if r[3] is not None}
    for key in (runs["before"], runs["clean"]):
        assert linked[key][2] == "done", key
    failed = [r for r in after["batch_runs"] if r[2] == "failed"]
    assert len(failed) == 5 and all(r[3] is None for r in failed)
    assert {r[4] for r in failed} == {f"account refused: {REASON}"}
    events = {k for (k,) in after["events"]}
    assert events == {fx["events"]["finished"]}
    assert after["outages"] == []
    assert after["buckets"] == conn.execute(BUCKETS.format("test_event_bucket_counts")).fetchall()
    hours = {fx["end"] - k * HOUR for k in (5, 4, 3, 2)}
    assert set(after["hours"]) == {(fx["product"], h) for h in hours}
    for table in MARKS:
        marked = {h for (h,) in before[table]}
        assert hours <= marked, table
        assert {h for (h,) in after[table]} == marked - hours, table


def undo(out):
    """The undo statements the script printed, from BEGIN; to COMMIT;."""
    lines = out.splitlines()
    return "\n".join(lines[lines.index("BEGIN;") : lines.index("COMMIT;") + 1]) + "\n"


@pytest.mark.asyncio
async def test_a_correction_removes_the_refused_runs_and_their_hours_are_counted_again(
    database, tmp_path
):
    """The module docstring's case, by default: no IP refresh."""
    fx = await fixture(database, tmp_path)
    with connect(database) as conn:
        before = state(conn)
    assert_refusals(database, fx, before)
    dry = correction(database, fx)
    assert dry.returncode == 0, dry.stderr
    assert re.search(r"pulse\s*\|\s*3\s*\|\s*1\s*\|\s*\d+\s*\|\s*1\s*$", dry.stdout, re.M)
    assert re.search(r"load\s*\|\s*1\s*\|\s*0\s*\|\s*0\s*\|\s*0\s*$", dry.stdout, re.M)
    assert "runs to remove: 5" in dry.stdout and "dry run: rolled back" in dry.stdout
    with connect(database) as conn:
        assert state(conn) == before
    backup = tmp_path / "backup.csv"
    done = correction(database, fx, apply=1, expect=5, csv=backup)
    assert done.returncode == 0, done.stderr
    assert "applied: backup schema refused_fix_" in done.stdout
    assert re.search(rf"\|\s*{len(fx['ips'])}\s*\|\s*f\s*$", done.stdout, re.M), done.stdout
    with backup.open() as stream:
        saved = [row[0] for row in csv.reader(stream)]
    assert saved.count("test_runs") == 5 and saved.count("test_events") == 2
    with connect(database) as conn:
        assert_applied(conn, fx, before)
    calculate(database, fx["policy"], as_of=fx["end"], mode="incremental")
    stale = memos(database)
    assert fx["ips"] <= {ip for ip, _ in stale[0]}
    with connect(database) as conn:  # what ip_refresh=1 does: the next build folds from scratch
        for statement in fleet_verdicts.EMPTY:
            conn.execute(statement)
    later = fx["end"] + BUCKET  # a new build: the same inputs at the same cutoff reuse the last
    calculate(database, fx["policy"], as_of=later, mode="incremental")
    fresh = memos(database)
    assert {ip for ip, _ in stale[0] - fresh[0]} == fx["ips"] and fresh[0] <= stale[0]
    assert {ip for ip, *_ in stale[1] ^ fresh[1]} <= fx["ips"]
    assert_equal(database, fx["policy"], later)


@pytest.mark.asyncio
async def test_with_the_ip_refresh_the_next_build_equals_the_full_one_and_the_undo_restores(
    database, tmp_path
):
    """ip_refresh=1 empties the IP memos: the next incremental build equals the full one at
    once. The printed undo brings back every row and the tape's counts."""
    fx = await fixture(database, tmp_path)
    with connect(database) as conn:
        before = state(conn)
    done = correction(database, fx, apply=1, expect=5, ip_refresh=1)
    assert done.returncode == 0, done.stderr
    with connect(database) as conn:
        assert_applied(conn, fx, before)
        for table in fleet_verdicts.STATE_TABLES:
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
    assert_equal(database, fx["policy"], fx["end"])
    restored = psql(database, ["-v", "ON_ERROR_STOP=1", "-f", "-"], undo(done.stdout))
    assert restored.returncode == 0, restored.stderr
    with connect(database) as conn:
        after = state(conn)
    for key in ("runs", "batch_runs", *CHILDREN, "events", "outages", "hours", "buckets"):
        assert after[key] == before[key], key
    assert_equal(database, fx["policy"], fx["end"] + BUCKET)  # a new build, not the first one


# After the COMMIT, in the apply's session: an unqualified name finds the temp backup (the
# collision is real), and the search path rule finds the table; the backups keep the old rows;
# the header's checks by hand, named with the tables' schema (0 runs left, 5 failed batch runs).
PROBE = """\\pset format unaligned
\\pset tuples_only on
SELECT 'probe', to_regclass('batch_runs') = to_regclass('pg_temp.batch_runs'),
 (SELECT count(*) FROM pg_temp.batch_runs WHERE run_key IS NOT NULL AND status = 'done'),
 (SELECT count(*) FROM pg_temp.test_runs);
SELECT 'check', (SELECT count(*) FROM public.test_runs
 WHERE run_key IN (SELECT run_key FROM pg_temp.test_runs)),
 (SELECT count(*) FROM public.batch_runs br JOIN pg_temp.batch_runs k USING(batch_id, product_id)
  WHERE br.status = 'failed' AND br.run_key IS NULL);
SET search_path = public, pg_temp;
SELECT 'rule', to_regclass('batch_runs') = 'public.batch_runs'::regclass;
"""


def restore(database, login, backup, **more):
    """refused-runs-restore.sql from the CSV backup, as login (its dry run unless apply=1)."""
    names = {"csv": backup} | more
    flags = [arg for key, value in names.items() for arg in ("-v", f"{key}={value}")]
    return psql(database, [*flags, "-f", str(RESTORE)], login=login)


def assert_temp_refusals(database, fx, login, backup):
    """Without CREATE on the database the backup schema is refused with the hint; temp mode
    without a CSV, or without TEMP, is refused; the restore without a CSV or with one that is no
    backup is refused. Nothing changes."""
    refusals = (({}, "-v backup=temp -v csv=<file>"), ({"backup": "temp"}, "needs -v csv=<file>"))
    for more, refusal in refusals:
        done = correction(database, fx, login, apply=1, expect=5, **more)
        assert done.returncode == 3 and refusal in done.stderr, done.stderr
        assert "nothing was changed" in done.stderr
    temp_privilege(database, "REVOKE")
    done = correction(database, fx, login, backup="temp", csv=backup)
    temp_privilege(database, "GRANT")
    assert done.returncode == 3 and "no TEMP privilege" in done.stderr, done.stderr
    assert not backup.exists()
    done = psql(database, ["-f", str(RESTORE)], login=login)
    assert done.returncode == 3 and "needs -v csv=" in done.stderr, done.stderr
    empty = backup.with_name("empty.csv")
    empty.write_text("source_table,row\n")
    done = restore(database, login, empty, apply=1)
    assert done.returncode == 3 and "no batch_runs row" in done.stderr, done.stderr


@pytest.mark.asyncio
async def test_a_role_without_create_backs_up_to_temp_tables_and_restores_from_the_csv(
    database, tmp_path
):
    """The module docstring's REFUSED-FIX-2 case."""
    fx = await fixture(database, tmp_path)
    backup = tmp_path / "backup.csv"
    with connect(database) as conn:
        before = state(conn)
    with operator_role(database) as login:
        assert_temp_refusals(database, fx, login, backup)
        dry = correction(database, fx, login, backup="temp", csv=backup)
        assert dry.returncode == 0 and "dry run: rolled back" in dry.stdout, dry.stderr
        assert not backup.exists()  # a rolled-back run's CSV backs up nothing
        with connect(database) as conn:
            assert state(conn) == before
        more = {"backup": "temp", "csv": backup, "apply": 1, "expect": 5}
        done = correction(database, fx, login, session=PROBE, **more)
        assert done.returncode == 0, done.stderr
        assert "applied: the backups are the session temp tables" in done.stdout
        assert re.search(r"^ *0 *\| *5$", done.stdout, re.M), done.stdout  # runs_left, failed
        for line in ("probe|t|5|5", "check|0|5", "rule|t"):
            assert line in done.stdout.splitlines(), done.stdout
        for table, rows in (("batch_runs", 5), ("test_runs", 5), ("fix_runs", 5)):
            assert re.search(rf"^ *{table} *\| *{rows} *\| *{rows}$", done.stdout, re.M), table
        with backup.open() as stream:
            saved = [row[0] for row in csv.reader(stream)]
        assert saved.count("test_runs") == 5 and saved.count("test_events") == 2
        assert saved.count("batch_runs") == 5 and saved.count("fix_hours") == 4
        with connect(database) as conn:
            assert_applied(conn, fx, before)
            applied = state(conn)
        kept = backup.read_bytes()  # the only backup now: a later run on its name is refused
        again = correction(database, fx, login, backup="temp", csv=backup)
        assert again.returncode != 0 and "CSV file exists" in again.stderr, again.stderr
        assert backup.read_bytes() == kept
        dry = restore(database, login, backup)
        assert dry.returncode == 0 and "dry run: rolled back" in dry.stdout, dry.stderr
        with connect(database) as conn:
            assert state(conn) == applied
        restored = restore(database, login, backup, apply=1)
        assert restored.returncode == 0 and "restored from" in restored.stdout, restored.stderr
    with connect(database) as conn:
        after = state(conn)
    for key in ("runs", "batch_runs", *CHILDREN, "events", "outages", "hours", "buckets"):
        assert after[key] == before[key], key
    assert_equal(database, fx["policy"], fx["end"] + BUCKET)  # a new build, not the first one
