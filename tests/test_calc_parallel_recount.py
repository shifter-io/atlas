"""CALC-PAR-2 (#1606): a run committed between rollups.fill() and the build's snapshot makes the
build count its geo hour again in its own transaction, where a measure worker's snapshot cannot
see the rollup. The workers read that hour from run_geo_buckets instead (ProductGeo.committed()),
so the build forks as usual, and every row and figure equals the one-process read's and the full
mode's. Above parallel_measure.RAW_HOURS such hours the build still measures in one process.
"""

import random
import re
from copy import copy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from calculated_cases import lenient_policy
from census_pulse_cases import batch, batch_run, product
from psycopg.rows import dict_row
from test_calc_parallel_measure import equal_to_full
from test_calc_rollups import MINUTES, bounds, fixture, link, seed_geo
from test_calculated_country_verdicts import verdict
from test_calculated_hourly_reads import DAY, HOUR, floor_hour
from test_calculated_incremental import history
from test_storage import measurement

from atlas import verdicts
from atlas.calculated import parallel_measure, parallel_reads, rollup_days, rollups, scheduled
from atlas.orchestrator.control import write_settings
from atlas.storage import connect, ingest

pytest_plugins = ["test_storage"]
RULE = 10  # the country rule's minimum unique IPs


def older_days(hours, as_of):
    """The UTC days of the hours, besides the window's last day."""
    return {rollup_days.day_of(t) for t in hours} - {rollup_days.day_of(as_of - MINUTES)}


@pytest.mark.asyncio
@pytest.mark.parametrize("inside", [0, 35], ids=["on-the-hour", "inside-an-hour"])
async def test_a_worker_reads_the_recounted_hours_as_the_build_does(database, tmp_path, inside):
    """Each product's rows: the build's own read, a worker's and the full mode's. Recounted: an
    hour of a census overlap with a late pulse in it, the hour of a run linked to a batch since,
    and the window's last hours (a late pulse, and a late verdict that stops alpha's DE)."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h, rng, loose = await fixture(database, tmp_path, end)
    pairs = [(provider, country) for provider in ("alpha", "beta") for country in ("US", "DE")]
    for n, (provider, country) in enumerate(pairs):
        verdict(database, provider, country, end - 75 * HOUR, 20, key=-1 - n)
    rollups.fill(database, end, RULE)
    late = [await h.scheduled("pulse", "alpha", 30 * HOUR)]
    late.append(await h.scheduled("pulse", "beta", 2 * HOUR - 10 * MINUTES))
    with connect(database) as conn:
        for key in late:
            seed_geo(conn, rng, key)
    link(database, loose)
    verdict(database, "alpha", "DE", end - 4 * HOUR, 0)
    as_of = end - inside * MINUTES
    with connect(database) as conn:
        conn.row_factory = dict_row
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        window = bounds(as_of)
        window |= verdicts.bounds(window["start"] - DAY, as_of, RULE)
        full = scheduled.scheduled_inputs(conn, as_of, rule=RULE)
        geo = rollups.ProductGeo(conn, window, full["overlaps"], "generic_http")
        back = [70, 30, 4, 3, 2] + ([] if inside else [1])
        assert geo.recounted == [end - n * HOUR for n in back]
        assert geo.raw_days() == len(older_days(geo.recounted, as_of)) >= 2
        assert late[0] in geo.params["flagged"]
        products = [r["product_id"] for r in conn.execute("SELECT product_id FROM products")]
        exported = parallel_reads.export(conn)
        with parallel_reads.snapshot_connection(conn, exported) as other:
            other.row_factory = dict_row
            worker, stale = geo.committed(other), copy(geo)
            stale.conn = other  # what a worker read before: the rollups the build replaced
            differing = 0
            for key in products:
                own = geo.product(key)
                assert own == [g for g in full["geo"] if g["product_id"] == key], key
                assert worker.product(key) == own, key
                differing += stale.product(key) != own
            assert differing == 2 and worker.rows() == full["geo"]
        assert geo.conn is conn and set(geo.recounted) <= set(geo.params["hours"])
        conn.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["forked", "in-this-process", "guard"])
async def test_a_run_committed_after_the_fill_leaves_the_build_parallel(
    database, tmp_path, monkeypatch, capsys, case
):
    """Two pulses committed between fill() and the build's transaction, one in the hour beside
    the cutoff's and one in an older day: the build forks and equals the full mode; so does the
    one-process build, kept for more hours than RAW_HOURS."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    as_of, rng = end - 35 * MINUTES, random.Random(1606)
    h = await history(database, tmp_path, end)
    options = {"requests": 40, "requested_country": "de"}
    late = [
        (provider, back * HOUR, await measurement(tmp_path, provider=provider, **options))
        for provider, back in (("alpha", 2), ("beta", 40))
    ]
    fill = rollups.fill

    def late_fill(database, as_of, rule=False):
        filled = fill(database, as_of, rule)
        for provider, back, directory in late:
            with connect(database) as conn:
                batch_id = batch(conn, "pulse", end - back - MINUTES)
            key = h.settle(ingest(directory, database, batch_id=batch_id)["run_key"], back)
            with connect(database) as conn:
                query = "SELECT finished_at FROM test_runs WHERE run_key=%s"
                finished = conn.execute(query, (key,)).fetchone()[0]
                product_id = product(conn, provider)
                batch_run(conn, batch_id, product_id, finished, run_key=key, requests=40)
                seed_geo(conn, rng, key)
        return filled

    monkeypatch.setattr(rollups, "fill", late_fill)
    monkeypatch.setattr(parallel_measure.Measure, "FORK", case == "forked")
    if case == "guard":
        monkeypatch.setattr(parallel_measure, "RAW_HOURS", 1)
    with connect(database) as conn:
        write_settings(conn, {"calculate.workers": 3})
    equal_to_full(database, lenient_policy(tmp_path), as_of)
    err = capsys.readouterr().err
    days = len(older_days([end - 2 * HOUR, end - 40 * HOUR], as_of))
    raw = r"step=measured workers=3 private_mb=\d+ private_total_mb=\d+ "
    raw += rf"raw_hours=2 raw_days={days}\n"
    fallback = r"timing: calculate measure_fallback [\d.]+ s hours=2 reason=over_1_hours\n"
    found = [len(re.findall(line, err)) for line in (raw, fallback)]
    assert found == ([0, 1] if case == "guard" else [1, 0]), err
    assert ("calculate: 1 process (" in err) == (case == "guard")
    assert "calculate: 3 workers for 4 networks" in err


def test_a_failed_share_puts_the_builds_readers_back(monkeypatch):
    """_measured() in the build's own process (FORK False): after an error too, the build reads
    its own rows over its own connection."""
    closed = []
    other = SimpleNamespace(close=lambda: closed.append(True))
    geo = SimpleNamespace(committed=lambda conn: SimpleNamespace(conn=conn))
    source = SimpleNamespace(conn="build", deferred={"kept": 1})
    step = SimpleNamespace(source=source, geo_groups=SimpleNamespace(geo=geo))

    def failing(step, key, p):
        assert step.geo_groups.geo.conn is step.source.conn is other
        raise ValueError("failed")

    monkeypatch.setattr(parallel_reads, "snapshot_connection", lambda *_: other)
    monkeypatch.setattr(parallel_measure.product_windows, "measure", failing)
    state = {"step": step, "groups": {"a": {}}, "snapshot": (None, None)}
    monkeypatch.setattr(parallel_measure, "_STATE", state)
    with pytest.raises(ValueError, match="failed"):
        parallel_measure._measured(["a"])
    assert step.geo_groups.geo is geo and closed == [True]
    assert (source.conn, source.deferred) == ("build", {"kept": 1})
