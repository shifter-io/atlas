"""ECHO-REFUSED-FIX-1 (#1578): scripts/db/refused-runs-correction.sql with -v cause=echo_403 on
PostgreSQL 17, run with psql as the operator runs it (test_refused_runs_correction.py's helpers).

The fixture: network alpha's runs in [from, until), each with its gateway 403s as the run summary
records them (status_codes "403", with errors http_status on the plain leg or proxy_connect on
CONNECT): echo pulses all 403 (generic_http and generic_https), half 403 (0.5: mostly), 11 of 100
(partly), 10 of 100 (exactly min_share: left) and clean; a load run all 403; a daily run all 403
(DE, with its zero-IP country_verdicts row and estimated hours) and a clean daily run (FR); a pulse
on a site target and an echo batch of kind browser, both all 403 (never selected); an all-403
pulse before the span. The outages: one the first pulse opened (with the 'recovered' of the clean
run), a network outage with no batch link that started in the span (its pulse_down and
pulse_recovered name it in data.outage_ids), one that started before from and ended in the span
(cut at from, its pulse_recovered removed, its pulse_down kept), and one that ended before from.

The script refuses an unknown cause, browser=1, a min_share out of (0, 1), an open outage, and an
event that also names a kept outage. Its dry run prints the share histogram and the per-kind
counts and changes nothing. Applied, it removes exactly the selected runs (daily included) with
their children and verdicts, the outages started in the span, and their events; the cut outage
ends at from as not measured; the hours are recorded and their rollup marks gone. The printed
undo brings every row back; in temp mode the restore from the CSV does.
"""

import re
from datetime import UTC, datetime

import pytest
from calculated_cases import lenient_policy
from test_calculated_hourly_reads import HOUR, History, floor_hour
from test_refused_runs_correction import (
    CHILDREN,
    MARKS,
    correction,
    operator_role,
    psql,
    restore,
    state,
    undo,
)

from atlas.calculated.calculator import calculate
from atlas.partitions import partition
from atlas.storage import connect

pytest_plugins = ["test_storage"]

REASON = "the gateway refused the IP-check host (bare 403)"
ECHO = {"cause": "echo_403", "reason": REASON}
OUTAGE = (
    "INSERT INTO outages(product_id,country_code,source,batch_id,started_at,ended_at) "
    "VALUES (%s,%s,'pulse',%s,%s,%s) RETURNING outage_id"
)
EVENT = (
    "INSERT INTO test_events(at,kind,batch_id,product_id,country_code,signal,data) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING event_id"
)
# Each run: (kind, back, 403s, requests, how), how: plain, connect, site, browser.
RUNS = {
    "before": ("pulse", 7 * HOUR, 40, 40, "plain"),
    "mostly": ("pulse", 5 * HOUR, 40, 40, "plain"),
    "https": ("pulse", 4 * HOUR, 40, 40, "connect"),
    "half": ("pulse", 3 * HOUR, 20, 40, "plain"),
    "partly": ("pulse", 2 * HOUR, 11, 100, "plain"),
    "ten": ("pulse", HOUR, 10, 100, "plain"),
    "clean": ("pulse", HOUR / 2, 0, 40, "plain"),
    "site": ("pulse", 150 * HOUR / 60, 40, 40, "site"),
    "browser": ("pulse", 210 * HOUR / 60, 40, 40, "browser"),
    "load": ("load", 4 * HOUR, 40, 40, "plain"),
}
REMOVED = ("mostly", "https", "half", "partly", "load", "daily")


def bare_403(conn, run_key, count, how):
    """The run's summary as a gateway's bare 403 to count of its requests records it."""
    error = "proxy_connect" if how == "connect" else "http_status"
    conn.execute(
        "UPDATE test_runs SET summary=summary||jsonb_build_object('errors',"
        "jsonb_build_object(%s::text,%s::int),'status_codes',jsonb_build_object('403',%s::int)) "
        "WHERE run_key=%s AND %s::int>0",
        (error, count, count, run_key, count),
    )


def batch_of(conn, run_key):
    return conn.execute(
        "SELECT b.batch_id,b.start_at FROM batch_runs br JOIN test_batches b USING(batch_id) "
        "WHERE br.run_key=%s",
        (run_key,),
    ).fetchone()


async def runs_of(h, conn_of):
    """The fixture's runs: {name: run_key}."""
    runs = {}
    for name, (kind, back, count, requests, how) in RUNS.items():
        runs[name] = await h.scheduled(kind, "alpha", back)
        with conn_of() as conn:
            bare_403(conn, runs[name], count, how)
            conn.execute(
                "UPDATE batch_runs SET requests=%s WHERE run_key=%s", (requests, runs[name])
            )
    runs["daily"] = await h.daily("alpha", "de", 270 * HOUR / 60)
    runs["daily_clean"] = await h.daily("alpha", "fr", 330 * HOUR / 60)
    with conn_of() as conn:
        for name, count in (("daily", 40), ("daily_clean", 0)):
            conn.execute(
                'UPDATE test_runs SET summary=summary||\'{"test_kind":"daily"}\' WHERE run_key=%s',
                (runs[name],),
            )
            bare_403(conn, runs[name], count, "plain")
            conn.execute(
                "INSERT INTO country_verdicts(product_id,country_code,decided_at,run_key,"
                "unique_ips) SELECT s.product_id,%s,r.started_at,r.run_key,%s "
                "FROM test_runs r JOIN scope_stats s USING(scope_id) WHERE r.run_key=%s "
                "ON CONFLICT DO NOTHING",
                ("DE" if count else "FR", 0 if count else 5, runs[name]),
            )
    return runs


def retarget(conn, runs):
    """The https run's batch on generic_https, the site run's on a site target, the browser
    run's of kind browser (after the build, which reads them as the echo pulses they were)."""
    change = {"connect": "target_id='generic_https'", "site": "target_id='amazon_pdp'"}
    change["browser"] = "kind='browser'"
    for name, (*_, how) in RUNS.items():
        if how in change:
            batch_id = batch_of(conn, runs[name])[0]
            conn.execute(f"UPDATE test_batches SET {change[how]} WHERE batch_id=%s", (batch_id,))


def outages(conn, product_id, runs, start):
    """The module docstring's outages and events: {name: id}."""
    opened, opened_at = batch_of(conn, runs["mostly"])
    partly, partly_at = batch_of(conn, runs["partly"])
    clean, clean_at = batch_of(conn, runs["clean"])
    spans = {
        "linked": ("DE", opened, opened_at, clean_at),
        "unlinked": ("FR", None, opened_at + HOUR, opened_at + 2 * HOUR),
        "cut": ("IT", None, start - HOUR, opened_at),
        "old": ("ES", None, start - 3 * HOUR, start - 2 * HOUR),
    }
    found = {}
    for name, (country, batch_id, began, ended) in spans.items():
        partition(conn, "test_events", began)
        partition(conn, "test_events", ended)
        found[name] = conn.execute(OUTAGE, (product_id, country, batch_id, began, ended)).fetchone()
        found[name] = found[name][0]
        ids = f'{{"outage_ids":[{found[name]}]}}'
        if batch_id is None:
            for kind, at, signal in (("pulse_down", began, -1), ("pulse_recovered", ended, 1)):
                row = (at, kind, None, product_id, None, signal, ids)
                found[f"{name}_{kind}"] = conn.execute(EVENT, row).fetchone()[0]
    events = {
        "drop": (partly_at, "success_drop", partly, product_id, "DE", -1, "{}"),
        "recovered": (clean_at, "recovered", clean, product_id, "DE", 1, "{}"),
        "finished": (clean_at, "pulse_finished", clean, product_id, "DE", 0, "{}"),
    }
    found |= {name: conn.execute(EVENT, row).fetchone()[0] for name, row in events.items()}
    return found


async def fixture(database, tmp_path):
    """The module docstring's history, and an incremental build of it at its end."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    runs = await runs_of(h, lambda: connect(database))
    start = end - 6 * HOUR - HOUR / 2
    with connect(database) as conn:
        product = conn.execute("SELECT product_id FROM products WHERE provider='alpha'").fetchone()
        ids = outages(conn, product[0], runs, start)
    policy = lenient_policy(tmp_path)
    calculate(database, policy, as_of=end, mode="incremental")
    with connect(database) as conn:
        retarget(conn, runs)
    fx = {"end": end, "product": product[0], "runs": runs, "ids": ids, "policy": policy}
    return fx | {"from": start, "until": end}


def echo_state(conn):
    """state() and the country verdicts."""
    found = state(conn)
    found["verdicts"] = conn.execute("SELECT * FROM country_verdicts ORDER BY 1,2,3").fetchall()
    return found


def assert_echo_refusals(database, fx, before):
    """An unknown cause, browser=1, a min_share out of range, an open outage and an event that
    names a kept outage each change nothing."""
    for more, refusal in (
        ({"cause": "echo"}, "cause must be"),
        ({"browser": 1}, "never selects browser runs"),
        ({"min_share": "1.5"}, "min_share must be"),
        ({"min_share": "0"}, "min_share must be"),
        ({"min_share": "ten"}, "min_share must be"),
    ):
        done = correction(database, fx, **(ECHO | more))
        assert done.returncode == 3 and refusal in done.stderr, done.stderr
    ids = fx["ids"]
    unlinked, down = ids["unlinked"], ids["unlinked_pulse_down"]
    named = (
        "UPDATE test_events SET data=jsonb_build_object('outage_ids',%s::jsonb) WHERE event_id=%s"
    )
    ended = "UPDATE outages SET ended_at=%s WHERE outage_id=%s"
    for change, values, kept, refusal in (
        (ended, (None, unlinked), (before["ends"][unlinked], unlinked), "still open"),
        (
            named,
            (f"[{unlinked},{ids['old']}]", down),
            (f"[{unlinked}]", down),
            "neither removed nor cut",
        ),
    ):
        with connect(database) as conn:
            conn.execute(change, values)
        done = correction(database, fx, **ECHO)
        assert done.returncode == 3 and refusal in done.stderr, done.stderr
        with connect(database) as conn:
            conn.execute(change, kept)
    with connect(database) as conn:
        assert echo_state(conn) == before["state"]


def assert_dry_run(done):
    """The share histogram and the per-kind counts."""
    assert done.returncode == 0, done.stderr
    out = done.stdout
    for kind, share, runs in (
        ("pulse", "0-10%", 1),
        ("pulse", "10-20%", 2),
        ("pulse", "50-60%", 1),
        ("pulse", "90-100%", 2),
        ("daily", "0-10%", 1),
        ("daily", "90-100%", 1),
    ):
        assert re.search(rf"^ *{kind} *\| *{share} *\| *{runs}$", out, re.M), (kind, share, out)
    # mostly, partly, partly_successes_removed, low_403_left_out, clean_left_out
    assert re.search(r"^ *pulse *\| *3 *\| *1 *\| *\d+ *\| *1 *\| *1$", out, re.M), out
    assert re.search(r"^ *load *\| *1 *\| *0 *\| *0 *\| *0 *\| *0$", out, re.M), out
    assert re.search(r"^ *daily *\| *1 *\| *0 *\| *0 *\| *0 *\| *1$", out, re.M), out
    assert re.search(r"^ *1 *\| *1 *\| *1$", out, re.M), out  # linked, unlinked, cut
    assert "runs to remove: 6" in out and "dry run: rolled back" in out


def assert_echo_applied(conn, fx, before):
    """The rows after the apply (module docstring)."""
    runs, ids = fx["runs"], fx["ids"]
    removed = {runs[name] for name in REMOVED}
    after = echo_state(conn)
    assert {k for (k,) in after["runs"]} == {k for (k,) in before["runs"]} - removed
    for table in CHILDREN:
        assert after[table] == [row for row in before[table] if row[0] not in removed], table
    failed = {r[3] for r in before["batch_runs"] if r[2] == "done"} - {
        r[3] for r in after["batch_runs"] if r[3] is not None
    }
    assert failed == removed - {runs["daily"]}
    assert {r[1] for r in after["verdicts"]} == {"FR"}
    events = {k for (k,) in after["events"]}
    kept = {ids[n] for n in ("finished", "cut_pulse_down", "old_pulse_down", "old_pulse_recovered")}
    assert events == kept, events
    rows = {row[0]: row for row in after["outages"]}
    assert set(rows) == {ids["cut"], ids["old"]}
    assert rows[ids["cut"]][-2:] == (fx["from"], "not_measured")
    assert rows[ids["old"]] == next(r for r in before["outages"] if r[0] == ids["old"])
    hours = {fx["end"] - k * HOUR for k in (5, 4, 3, 2)}
    assert set(after["hours"]) == {(fx["product"], h) for h in hours}
    for table in MARKS:
        marked = {h for (h,) in before[table]}
        assert {h for (h,) in after[table]} == marked - hours, table


def snapshot(database):
    with connect(database) as conn:
        found = echo_state(conn)
    return {"state": found, "ends": {row[0]: row[-2] for row in found["outages"]}}


@pytest.mark.asyncio
async def test_echo_403_removes_the_refused_runs_and_outages_and_the_undo_restores(
    database, tmp_path
):
    """The module docstring's case, in a backup schema, undone by the printed statements."""
    fx = await fixture(database, tmp_path)
    before = snapshot(database)
    assert_echo_refusals(database, fx, before)
    assert_dry_run(correction(database, fx, **ECHO))
    with connect(database) as conn:
        assert echo_state(conn) == before["state"]
    done = correction(database, fx, apply=1, expect=6, **ECHO)
    assert done.returncode == 0, done.stderr
    assert "applied: backup schema refused_fix_" in done.stdout
    with connect(database) as conn:
        assert_echo_applied(conn, fx, before["state"])
    restored = psql(database, ["-v", "ON_ERROR_STOP=1", "-f", "-"], undo(done.stdout))
    assert restored.returncode == 0, restored.stderr
    with connect(database) as conn:
        after = echo_state(conn)
    for key in ("runs", "batch_runs", *CHILDREN, "events", "outages", "hours", "buckets"):
        assert after[key] == before["state"][key], key
    assert after["verdicts"] == before["state"]["verdicts"]


@pytest.mark.asyncio
async def test_echo_403_in_temp_mode_restores_from_the_csv(database, tmp_path):
    """As a role without CREATE: temp backups and the CSV, then refused-runs-restore.sql brings
    back every row, the cut outage's end and the verdicts included."""
    fx = await fixture(database, tmp_path)
    before = snapshot(database)["state"]
    backup = tmp_path / "echo.csv"
    with operator_role(database) as login:
        more = {"backup": "temp", "csv": backup, "apply": 1, "expect": 6}
        done = correction(database, fx, login, **(ECHO | more))
        assert done.returncode == 0, done.stderr
        for table, rows in (("outages_cut", 1), ("country_verdicts", 1), ("test_runs", 6)):
            assert re.search(rf"^ *{table} *\| *{rows} *\| *{rows}$", done.stdout, re.M), table
        with connect(database) as conn:
            assert_echo_applied(conn, fx, before)
        restored = restore(database, login, backup, apply=1)
        assert restored.returncode == 0 and "restored from" in restored.stdout, restored.stderr
    with connect(database) as conn:
        after = echo_state(conn)
    for key in ("runs", "batch_runs", *CHILDREN, "events", "outages", "hours", "buckets"):
        assert after[key] == before[key], key
    assert after["verdicts"] == before["verdicts"]
