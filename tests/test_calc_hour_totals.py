"""HOUR-TOTALS-1: the closed hours' batch-run totals (calculated/hour_totals.py) equal the sums of
their buckets, are added up again when what they hold changes (a late run, a run linked to a batch,
a late verdict), and as a shadow never change a build: neither its figures nor its fingerprint."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from calculated_cases import lenient_policy
from test_calc_rollups import fixture, land_late, link
from test_calculated_country_verdicts import ruled_policy, verdict
from test_calculated_hourly_reads import DAY, HOUR, floor_hour
from test_calculated_incremental import assert_equal

from atlas.calculated import hour_totals, policy, store
from atlas.calculated.bins import Bins
from atlas.calculated.calculator import calculate
from atlas.calculated.hour_totals import CELLS, COUNTRIES, MARKS, SETTING, Window
from atlas.orchestrator.control import write_settings
from atlas.storage import connect, migrate

pytest_plugins = ["test_storage"]

METHODOLOGY = Path(__file__).resolve().parents[1] / "configs" / "methodology.toml"
T = datetime(2026, 12, 1, 10, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
# Per hour, the stored cells' sums, and the same of the batch HTTP runs' run_buckets: a timeout is
# a latency bin too (timeout_latency.py).
COLUMNS = (*hour_totals.COUNTERS, *hour_totals.OUTCOMES)
SUMS = (
    f"SELECT hour,{','.join(f'sum({c})::bigint' for c in COLUMNS)},"
    "sum((SELECT coalesce(sum(e.value::bigint),0) FROM jsonb_each_text(errors) e))::bigint "
    f"FROM {CELLS} GROUP BY 1 ORDER BY 1"
)
BATCHED = "FROM run_buckets b JOIN test_runs r USING(run_key) JOIN test_batches t USING(batch_id) "
BUCKETS = (
    "SELECT date_bin('1 hour',b.bucket_start,'2000-01-01 00:00+00'),"
    f"{','.join(f'sum(b.{c})::bigint' for c in COLUMNS)},"
    "sum((SELECT coalesce(sum(e.value::bigint),0) FROM jsonb_each_text(b.errors) e))::bigint "
    f"{BATCHED}WHERE t.kind<>'browser' GROUP BY 1 ORDER BY 1"
)
# The latency bins per hour and target the same way, and those of the latency target's countries.
BINS = (
    f"SELECT hour,target,x.ms,sum(x.n)::bigint FROM {CELLS} CROSS JOIN LATERAL unnest(ms,n) "
    "x(ms,n) GROUP BY 1,2,3 ORDER BY 1,2,3"
)
COUNTRY_BINS = (
    f"SELECT hour,'generic_http',x.ms,sum(x.n)::bigint FROM {COUNTRIES} CROSS JOIN LATERAL "
    "unnest(ms,n) x(ms,n) GROUP BY 1,2,3 ORDER BY 1,2,3"
)
BUCKET_BINS = (
    "SELECT date_bin('1 hour',u.at,'2000-01-01 00:00+00'),u.target_id,u.ms::int,sum(u.n)::bigint "
    f"FROM (SELECT b.bucket_start AS at,t.target_id,x.ms,x.n {BATCHED}"
    "CROSS JOIN LATERAL histogram(b.histogram_steps,b.histogram_counts::bigint[]) x "
    "WHERE t.kind<>'browser' UNION ALL SELECT b.bucket_start,t.target_id,"
    f"ceil(s.timeout_seconds*1000),(b.errors->>'timeout')::bigint {BATCHED}"
    "JOIN scope_stats s USING(scope_id) WHERE t.kind<>'browser' AND b.errors ? 'timeout') u "
    "GROUP BY 1,2,3 ORDER BY 1,2,3"
)


def config():
    return policy.load(METHODOLOGY)[0]


def shadow(database, value="shadow"):
    with connect(database) as conn:
        write_settings(conn, {SETTING: value})


def hourly(database, rules, as_of):
    return calculate(database, rules, as_of=as_of, mode="incremental", publish=True)


def line(capsys):
    """The last hour_totals timing line's values."""
    found = [x for x in capsys.readouterr().err.splitlines() if " hour_totals " in x]
    return dict(part.split("=") for part in found[-1].split(" s ")[1].split()) if found else None


def rows(database, query, params=()):
    with connect(database) as conn:
        return conn.execute(query, params).fetchall()


def run(key, country, **more):
    """A pulse of generic_http in its batch, as incremental.read() gives a run."""
    scope = {"target": {"id": more.pop("target", "generic_http")}}
    scope["config"] = {"timeout_seconds": 10, "concurrency": 25}
    fields = {"run_key": key, "product_id": 1, "batch_id": key, "scope_id": 1, "scope": scope}
    fields |= {"test": "pulse", "slot_at": T, "role": "monitor", "counted": True, "light": True}
    fields |= {"loaded": False, "batch_country": country, "batch_region": "fra1", "summary": None}
    return fields | {"finished_at": T + 20 * MINUTE} | more


def bucket(key, minutes, bins, **errors):
    n = sum(c for _, c in bins)
    counters = {"completed": n + sum(errors.values()), "successes": n, "response_body_bytes": 9 * n}
    counters |= dict.fromkeys(hour_totals.OUTCOMES, 1) | {"errors": errors}
    counters |= {"latency_histogram": {"bins": Bins.of(bins)}}
    found = {"bucket_start": T + minutes * MINUTE, "run_key": key, "outcome": True}
    return found | {"counters": counters}


def window(runs, buckets, left=None, census=(), minutes=60, rules=None):
    """A Window of made rows; buckets in the build's order."""
    overlaps = [{"run_key": k, "census": [7]} for k in census]
    buckets = sorted(buckets, key=lambda b: (b["bucket_start"], b["run_key"]))
    inputs = SimpleNamespace(runs=runs, buckets=buckets, left_out=left or {})
    inputs.scheduled = {"overlaps": overlaps, "pulse_minutes": minutes}
    return Window(inputs, rules or config())


def test_a_cell_adds_up_its_rows_and_the_latency_target_keeps_its_countries():
    runs = [run(1, "DE"), run(2, "FR"), run(3, "DE", target="generic_https", light=False)]
    runs += [run(4, "DE", batch_id=None), run(5, "DE", test="browser")]  # stay buckets
    buckets = [bucket(1, 0, [(100, 3), (200, 1)], timeout=2), bucket(1, 5, [(100, 1)])]
    buckets += [bucket(2, 55, [(100, 2), (300, 5)]), bucket(3, 0, [(50, 4)])]
    buckets += [bucket(4, 0, [(1, 1)]), bucket(5, 0, [(1, 1)]), bucket(1, 60, [(9, 9)])]
    found = window(runs, buckets, {(1, T): 4, (1, T + 5 * MINUTE): 2}).totals(T, [1, 2, 3, 5])
    assert [key[2] for key in found.cells] == ["generic_http", "generic_https"]
    cell, other = found.cells.values()
    assert (cell["completed"], cell["successes"], cell["errors"]) == (14, 12, {"timeout": 2})
    assert (cell["ms"], cell["n"]) == ([100, 200, 300], [6, 1, 5])
    assert cell["response_body_bytes"] == 9 * 12 and cell["bytes_up"] == 3
    assert cell["mask"] == 0b100000000011 and other["mask"] == 1
    assert cell["last_observed"] == T + 20 * MINUTE  # its run's end, before its bucket's
    countries = {key[2]: (own["successes"], own["ms"]) for key, own in found.countries.items()}
    assert countries == {"DE": (5, [100, 200]), "FR": (7, [100, 300])}
    _, _, keys, masks, left = found.mark
    assert (keys, masks, left) == ([1, 2, 3], [0b11, 0b100000000000, 1], [6, 0, 0])


APART = {  # what differs between two rows: whether it parts their cells, and their countries
    "product_id": ({"product_id": 2}, 2, 2),
    "slot": ({"slot_at": T - HOUR}, 2, 2),
    "test": ({"test": "load"}, 2, 2),
    "role": ({"role": "exploratory"}, 2, 1),
    "light": ({"light": False}, 2, 2),
    "loaded": ({"loaded": True}, 2, 2),
    "target": ({"target": "generic_https"}, 2, 1),
    "country": ({"batch_country": "FR"}, 1, 2),
    "region": ({"batch_region": "nyc1"}, 1, 2),
    "nothing": ({}, 1, 1),
}


@pytest.mark.parametrize("field", APART)
def test_what_a_reader_tells_rows_apart_by_has_totals_of_its_own(field):
    more, cells, countries = APART[field]
    other = run(2, "DE", **more)
    buckets = [bucket(1, 0, [(10, 1)]), bucket(2, 0, [(10, 1)])]
    found = window([run(1, "DE"), other], buckets).totals(T, [1, 2])
    assert (len(found.cells), len(found.countries)) == (cells, countries)


def test_outcome_counters_a_census_and_a_concurrency_part_the_totals_too():
    runs, buckets = [run(1, "DE"), run(2, "DE")], [bucket(k, 0, [(10, 1)]) for k in (1, 2)]
    old = [buckets[0], buckets[1] | {"outcome": False}]
    assert len(window(runs, old).totals(T, [1, 2]).cells) == 2
    during = window(runs, buckets, census=[2]).totals(T, [1, 2])
    assert (len(during.cells), len(during.countries)) == (2, 2)
    runs[1]["scope"]["config"]["concurrency"] = 50
    faster = window(runs, buckets).totals(T, [1, 2])
    assert (len(faster.cells), len(faster.countries)) == (1, 2)


def test_the_digests_change_with_a_row_and_with_what_decides_the_sums():
    runs, keys = [run(1, "DE"), run(2, "FR")], [1, 2]
    buckets = [bucket(1, 0, [(100, 3)]), bucket(2, 0, [(100, 3)])]
    state, rows_digest = window(runs, buckets).totals(T, keys).mark[:2]
    for changed in (
        bucket(2, 0, [(101, 3)]),
        bucket(2, 5, [(100, 3)]),
        bucket(2, 0, [(100, 3)], timeout=1),
    ):
        again = window(runs, [buckets[0], changed]).totals(T, keys).mark
        assert again[0] == state and again[1] != rows_digest, changed
    for other in ({"counted": False}, {"role": "x"}, {"batch_id": 9}, {"scope_id": 2}):
        assert window([runs[0], run(2, "FR", **other)], buckets).state(keys) != state, other
    assert window(runs, buckets, census=[2]).state(keys) != state
    assert window(runs[:1], buckets).state(keys) != state  # a run deleted since


def test_the_state_changes_with_the_methodology_the_slot_and_the_code(monkeypatch):
    runs, state = [run(1, "DE")], window([run(1, "DE")], []).state([1])
    assert window(runs, []).state([1]) == state
    assert window(runs, [], minutes=30).state([1]) != state
    for changed in (
        {"no_exit_answers": {"targets": ["generic_http"], "scope": "every"}},
        {"timeouts_in_latency": {"targets": ["generic_http"], "limit_ms": 5000}},
        {"latency_target": "generic_https"},
    ):
        assert window(runs, [], rules=config() | changed).state([1]) != state, changed
    monkeypatch.setattr(hour_totals, "code", lambda: "another")
    assert window(runs, []).state([1]) != state


@pytest.mark.asyncio
async def test_the_totals_are_the_buckets_sums_and_follow_late_and_linked_runs(
    database, tmp_path, capsys
):
    end = floor_hour(datetime.now(UTC)) + HOUR
    h, rng, loose = await fixture(database, tmp_path, end)
    rules = lenient_policy(tmp_path)
    before = store.read(database, hourly(database, rules, end)["snapshot_id"])
    assert line(capsys) is None and rows(database, f"SELECT count(*) FROM {MARKS}") == [(0,)]
    shadow(database)
    for waiting in (600, 480, 360, 240, 120, 0):  # five days a build; no build is made again
        same = hourly(database, rules, end)
        assert same["snapshot_id"] == before["snapshot_id"]
        found = line(capsys)
        assert (found["folded"], found["waiting"]) == ("120", str(waiting)), found
        assert found.get("differ", "0") == "0"
    assert rows(database, SUMS) == rows(database, BUCKETS) != []
    bins = rows(database, BUCKET_BINS)
    assert rows(database, BINS) == bins and rows(database, COUNTRY_BINS) == bins != []
    await land_late(database, h, rng)
    link(database, loose)
    hourly(database, rules, end)
    assert line(capsys)["folded"] == "2"  # 60 hours back the late run's, 70 the linked one's
    found = rows(database, SUMS)
    assert found == rows(database, BUCKETS)
    assert {end - 60 * HOUR, end - 70 * HOUR} <= {row[0] for row in found}
    # A correction of stored buckets deletes the copies' marks: the totals follow.
    fixed = end - 26 * HOUR
    with connect(database) as conn:
        conn.execute("UPDATE run_buckets SET blocks=blocks+3 WHERE bucket_start=%s", (fixed,))
        conn.execute("DELETE FROM calculated_pulse_rollups WHERE hour=%s", (fixed,))
    hourly(database, rules, end)
    assert line(capsys)["folded"] == "1" and rows(database, SUMS) == rows(database, BUCKETS)
    assert_equal(database, rules, end - 25 * MINUTE)  # and the build is still the full one's


@pytest.mark.asyncio
async def test_the_window_moves_and_the_days_first_build_compares(database, tmp_path, capsys):
    end = floor_hour(datetime.now(UTC)).replace(hour=0) + 5 * MINUTE
    await fixture(database, tmp_path, end - 5 * MINUTE)
    rules = lenient_policy(tmp_path)
    shadow(database)
    with connect(database) as conn:  # the first fill at once
        conn.execute(f"SELECT count(*) FROM {MARKS}")
    fill = pytest.MonkeyPatch()
    fill.setattr(hour_totals, "FILL_HOURS", 720)
    try:
        hourly(database, rules, end - 2 * HOUR)
        assert line(capsys) == {"folded": "719", "waiting": "0"}  # the whole hours
        hourly(database, rules, end - HOUR)
        found = line(capsys)
        assert (found["folded"], found["compared"], found["differ"]) == ("1", "718", "0")
        spoilt = rows(database, f"SELECT max(hour) FROM {CELLS}")[0][0]
        with connect(database) as conn:
            conn.execute(f"UPDATE {CELLS} SET completed=completed+1 WHERE hour=%s", (spoilt,))
        hourly(database, rules, end)  # a new UTC day
        found = line(capsys)
        assert found["differ"] == "1" and found["first"] == spoilt.strftime("%Y-%m-%dT%H")
        hourly(database, rules, end + 5 * MINUTE)  # forgotten, added up again; the day is done
        assert line(capsys) == {"folded": "1", "waiting": "0"}
        assert rows(database, SUMS) == rows(database, BUCKETS)
        hourly(database, rules, end + 29 * DAY)  # every hour a day older than the window goes
        oldest = rows(database, f"SELECT min(hour) FROM {MARKS}")[0][0]
        assert oldest >= end - 5 * MINUTE + 29 * DAY - 31 * DAY
        for table in (CELLS, COUNTRIES):
            assert rows(database, f"SELECT count(*) FROM {table} WHERE hour<%s", (oldest,)) == [
                (0,)
            ]
    finally:
        fill.undo()


@pytest.mark.asyncio
async def test_an_answer_left_out_is_in_no_total_and_kept_for_its_pulse_slot(database, tmp_path):
    end = floor_hour(datetime.now(UTC)) + HOUR
    await fixture(database, tmp_path, end)
    at = end - 26 * HOUR  # beta's pulse: 5 of its 40 requests a gateway's "no exit" 404
    with connect(database) as conn:
        key, successes = conn.execute(
            "UPDATE run_buckets b SET successes=30,errors=jsonb_build_object('no_exit',5,"
            "'timeout',5),proxy_errors=5,timeouts=5,completed=40,"
            "status_codes=jsonb_build_object('200',30,'404',5) "
            "FROM test_runs r WHERE r.run_key=b.run_key AND r.batch_id IS NOT NULL "
            "AND b.bucket_start=%s RETURNING b.run_key,b.successes",
            (at,),
        ).fetchone()
    shadow(database)
    hourly(database, lenient_policy(tmp_path), end)
    cell = f"SELECT completed,successes,errors,proxy_errors FROM {CELLS} WHERE hour=%s"
    assert rows(database, cell, (at,)) == [(35, successes, {"timeout": 5}, 0)]
    mark = f"SELECT runs,masks,left_out FROM {MARKS} WHERE hour=%s"
    assert rows(database, mark, (at,)) == [([key], [1], [5])]


@pytest.mark.asyncio
@pytest.mark.country_verdicts
async def test_a_late_verdict_takes_its_runs_out_of_the_hour(database, tmp_path, capsys):
    end = floor_hour(datetime.now(UTC)) + HOUR
    await fixture(database, tmp_path, end)
    verdict(database, "alpha", "DE", end - 90 * HOUR, 45, -1)
    verdict(database, "beta", "DE", end - 90 * HOUR, 45, -2)
    rules, at = ruled_policy(tmp_path), end - 26 * HOUR
    shadow(database)
    hourly(database, rules, end)
    mark = f"SELECT runs,masks FROM {MARKS} WHERE hour=%s"
    [(keys, masks)] = rows(database, mark, (at,))
    assert len(keys) == 1 and masks == [1]
    assert line(capsys) == {"folded": "120", "waiting": "600"}
    verdict(database, "beta", "DE", end - 27 * HOUR, 3)  # imported now: beta's pulse is out
    hourly(database, rules, end)
    found = line(capsys)  # this hour again and 119 more of the fill
    assert (found["folded"], found["waiting"]) == ("120", "481")
    assert rows(database, mark, (at,)) == [(keys, [0])]
    assert rows(database, f"SELECT count(*) FROM {CELLS} WHERE hour=%s", (at,)) == [(0,)]


@pytest.mark.asyncio
async def test_a_failure_is_printed_and_the_build_goes_on(database, tmp_path, monkeypatch, capsys):
    end = floor_hour(datetime.now(UTC)) + HOUR
    await fixture(database, tmp_path, end)
    rules = lenient_policy(tmp_path)
    shadow(database)
    monkeypatch.setattr(hour_totals, "WRITE_MARK", "SELECT 1/0")
    payload = hourly(database, rules, end)
    err = capsys.readouterr().err
    assert "hour totals failed" in err and "failed=1" in err
    current = rows(database, "SELECT build_id FROM current_calculation")
    assert current == [(int(payload["snapshot_id"]),)]
    for table in (CELLS, COUNTRIES, MARKS):  # the savepoint took its writes back
        assert rows(database, f"SELECT count(*) FROM {table}") == [(0,)]


@pytest.mark.parametrize(("value", "message"), [("on", "cannot be on yet"), ("yes", "must be")])
def test_a_refused_setting_is_printed_and_stops_no_build(database, capsys, value, message):
    store.initialize(database)
    shadow(database, value)
    with connect(database) as conn:
        with pytest.raises(ValueError, match=message):
            hour_totals.setting(conn)
        hour_totals.shadow(conn, None, None)
        assert conn.execute("SELECT 1").fetchone() == (1,)  # the build's transaction goes on
    assert message in capsys.readouterr().err


def test_a_v24_layer_gains_the_empty_totals(database):
    store.initialize(database)
    with connect(database) as conn:
        assert hour_totals.setting(conn) == "off"
        conn.execute(f"DROP TABLE {CELLS},{COUNTRIES},{MARKS}")
        conn.execute("UPDATE calculation_schema SET version=24,checksum=%s", (store.V24_CHECKSUM,))
    result = migrate(database)
    assert result["calculated_schema_version"] == store.SCHEMA_VERSION == 25
    assert result["verified"] == list(store.V24_CHECKS)
    store.initialize(database)  # the layer is the release's
    assert Counter(rows(database, f"SELECT count(*) FROM {MARKS}")) == {(0,): 1}
