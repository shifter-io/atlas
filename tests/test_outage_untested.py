"""OUTAGE-STALE-1 (#1443): an open per-country outage of a country its network is no longer
tested in closes as 'not_measured' at its last test there once pulse.untested_close_hours (48)
have passed without one (orchestrator/pulse_stale.close_untested()); the backfill script
(scripts/close_untested_outages.py) applies the same rule, with a CSV and an undo. Fixtures only;
the database is the test's own."""

from __future__ import annotations

import argparse
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

from calculated_pulse_cases import SETTINGS, T0, after, pulses
from census_pulse_cases import batch, batch_run, product
from orchestrator_cases import prepare, query

from atlas.detect import detect
from atlas.orchestrator import pulse, pulse_stale
from atlas.orchestrator.db import put_setting
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "close_untested_outages.py"
_spec = importlib.util.spec_from_file_location("close_untested_outages", SCRIPT)
backfill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backfill)

S0 = datetime(2026, 10, 5, 18, tzinfo=UTC)  # the outage's slot: its last test ends at 18:06
LAST = S0 + timedelta(minutes=6)
OUTAGES = "SELECT outage_id,ended_at,end_reason FROM outages ORDER BY outage_id"


def _pulse(conn, products, at, successes=0, country="DE", kind="pulse", **counters):
    """One finished test of each network (a product id or a list) in the country: a batch of
    slot `at` with their runs ending 6 minutes in; the batch id."""
    b = batch(conn, kind, at, country=country)
    for product_id in products if isinstance(products, list) else [products]:
        end = at + timedelta(minutes=6)
        batch_run(conn, b, product_id, end, successes=successes, **counters)
    return b


def _outage(conn, product_id, batch_id, source="pulse"):
    """An open per-country outage opened by the batch, from its slot."""
    return conn.execute(
        "INSERT INTO outages(product_id,country_code,region_id,source,batch_id,started_at) "
        "SELECT %s,country_code,region_id,%s,batch_id,scheduled_for FROM test_batches "
        "WHERE batch_id=%s RETURNING outage_id",
        (product_id, source, batch_id),
    ).fetchone()[0]


async def _close(db, now, hours=48):
    async with db.transaction() as conn:
        return await pulse_stale.close_untested(conn, now, hours)


async def test_an_outage_without_a_test_for_72_hours_closes_at_its_last_test(database, db):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        stale = _outage(conn, alpha, _pulse(conn, alpha, S0))
    assert await _close(db, S0 + timedelta(hours=72)) == 1
    assert query(database, OUTAGES) == [(stale, LAST, "not_measured")]
    assert await _close(db, S0 + timedelta(hours=73)) == 0  # idempotent


async def test_an_outage_still_being_tested_stays_open_even_after_48_hours(database, db):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        open_ = _outage(conn, alpha, _pulse(conn, alpha, S0))
        for hour in range(1, 72):  # every later hourly pulse fails too
            _pulse(conn, alpha, S0 + timedelta(hours=hour))
    assert await _close(db, S0 + timedelta(hours=72)) == 0
    assert query(database, OUTAGES) == [(open_, None, None)]


async def test_one_failing_test_an_hour_ago_keeps_it_open_after_a_long_gap(database, db):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        open_ = _outage(conn, alpha, _pulse(conn, alpha, S0))
        _pulse(conn, alpha, S0 + timedelta(hours=71))
    assert await _close(db, S0 + timedelta(hours=72)) == 0
    assert query(database, OUTAGES) == [(open_, None, None)]


async def test_a_test_too_small_to_judge_or_of_another_network_is_no_test(database, db):
    """A run under min_requests (20) is not judged, so it does not keep the outage open; nor
    does another network's test of the same country."""
    prepare(database)
    with connect(database) as conn:
        alpha, beta = product(conn, "alpha"), product(conn, "beta")
        stale = _outage(conn, alpha, _pulse(conn, alpha, S0))
        _pulse(conn, alpha, S0 + timedelta(hours=60), requests=5)
        _pulse(conn, beta, S0 + timedelta(hours=61))
    assert await _close(db, S0 + timedelta(hours=72)) == 1
    assert query(database, OUTAGES) == [(stale, LAST, "not_measured")]


async def test_two_networks_alike_get_the_same_result(database, db):
    prepare(database, ("DE", "GB"))
    with connect(database) as conn:
        alpha, beta = product(conn, "alpha"), product(conn, "beta")
        gb, de = _pulse(conn, [alpha, beta], S0, country="GB"), _pulse(conn, [alpha, beta], S0)
        stale = [_outage(conn, p, gb) for p in (alpha, beta)]
        tested = [_outage(conn, p, de) for p in (alpha, beta)]
        _pulse(conn, [alpha, beta], S0 + timedelta(hours=71))
    assert await _close(db, S0 + timedelta(hours=72)) == 2
    expected = [(o, LAST, "not_measured") for o in stale] + [(o, None, None) for o in tested]
    assert query(database, OUTAGES) == expected


async def test_a_census_outage_follows_the_rule_with_census_tests(database, db):
    """A census outage is kept open by the network's census tests, not by its pulses."""
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        census = _outage(conn, alpha, _pulse(conn, alpha, S0, kind="census"), "census")
        _pulse(conn, alpha, S0 + timedelta(hours=71))  # a pulse: no census test
    assert await _close(db, S0 + timedelta(hours=72)) == 1
    assert query(database, OUTAGES) == [(census, LAST, "not_measured")]


async def test_the_evaluator_applies_the_rule_with_its_setting(database, db):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        stale = _outage(conn, alpha, _pulse(conn, alpha, S0))
    now = S0 + timedelta(hours=30)
    assert (await pulse.evaluate(db, now))["closed"] == 0  # 48 h by default
    async with db.transaction() as conn:
        await put_setting(conn, "pulse.untested_close_hours", 24)
    assert (await pulse.evaluate(db, now))["closed"] == 1
    assert query(database, OUTAGES) == [(stale, LAST, "not_measured")]


async def test_a_failing_pulse_after_the_untested_time_never_counts_that_time_again(database, db):
    """The outage closed after the country went untested for 3 days; the network's first pulse
    when testing resumes fails again (its series' previous pulse failed, its baseline is still
    healthy): the new outage starts at that pulse, not back at the old one's start."""
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        for target in ("generic_http", "generic_https"):
            pulses(conn, alpha, [95] * 6 + [0, 0], target=target)
        detect(conn, after(7), config=SETTINGS)
    old = (T0 + timedelta(minutes=151), T0 + timedelta(minutes=211))  # to its last test
    assert await _close(db, T0 + timedelta(days=3)) == 1
    resumed = 8 + 6 * 24  # 3 days later
    with connect(database) as conn:
        for target in ("generic_http", "generic_https"):
            pulses(conn, alpha, [0], start=resumed, target=target)
        detect(conn, after(resumed), config=SETTINGS)
        rows = conn.execute("SELECT started_at,ended_at FROM outages ORDER BY 1").fetchall()
    assert rows == [old, (T0 + timedelta(minutes=30 * resumed), None)]


def _args(tmp_path, **values):
    fields = {"csv": tmp_path / "close.csv", "undo": None, "apply": False, "hours": None}
    return argparse.Namespace(**(fields | {"now": S0 + timedelta(hours=72)} | values))


def test_the_backfill_lists_then_applies_then_undoes(database, tmp_path):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        stale = _outage(conn, alpha, _pulse(conn, alpha, S0))
        report = backfill.run(conn, _args(tmp_path))  # a dry run: lists and writes the CSV
        assert conn.execute(OUTAGES).fetchall() == [(stale, None, None)]
    assert "1 outages without a test for 48 h" in report
    [row] = backfill.read_csv(tmp_path / "close.csv")
    assert row == {
        "outage_id": str(stale),
        "network": "alpha / residential",
        "country": "DE",
        "source": "pulse",
        "since": S0.isoformat(),
        "last_test": LAST.isoformat(),
        "ends_at": LAST.isoformat(),
        "minutes_counted": "6.0",
        "minutes_open_now": str(72 * 60.0),
    }
    with connect(database) as conn:
        assert "closed 1 outages" in backfill.run(conn, _args(tmp_path, apply=True))
    assert query(database, OUTAGES) == [(stale, LAST, "not_measured")]
    undo = _args(tmp_path, csv=None, undo=tmp_path / "close.csv")
    with connect(database) as conn:
        assert backfill.run(conn, undo) == "reopened 1 outages"
        assert backfill.run(conn, undo) == "reopened 0 outages"  # only once
    assert query(database, OUTAGES) == [(stale, None, None)]


def test_the_backfill_reads_its_hours_from_the_setting_and_parses_its_flags(database, tmp_path):
    prepare(database)
    with connect(database) as conn:
        conn.execute("INSERT INTO settings(key,value) VALUES ('pulse.untested_close_hours','100')")
        alpha = product(conn)
        _outage(conn, alpha, _pulse(conn, alpha, S0))
        assert "0 outages without a test for 100 h" in backfill.run(conn, _args(tmp_path))
    args = backfill.parse(["--database-file", "db.toml", "--csv", "x.csv", "--apply"])
    assert (args.apply, args.csv, args.hours) == (True, Path("x.csv"), None)
