"""TAPE-NOTMEASURED-1 (#1450): an outage closed as 'not_measured' ends on the tape with a neutral
event of its own (signal 0, severity info, no recovery claimed), written once by the rule that
closes it (orchestrator/tape_unmeasured.py): pulse_end_not_measured for a network outage
(OUTAGE-NOT-MEASURED-1), end_not_measured for a per-country one whose 'down' the tape still
shows (OUTAGE-STALE-1). A recovery is unchanged. The backfill script
(scripts/tape_end_not_measured.py) writes older ends with a CSV and an undo. Fixtures only."""

from __future__ import annotations

import argparse
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

from census_pulse_cases import product
from orchestrator_cases import prepare, query
from pulse_cases import WINDOW, evaluated, products, tape, window
from test_outage_untested import LAST, S0, _outage, _pulse
from test_pulse_unmeasured import REGIONS, pulses

from atlas.orchestrator import pulse
from atlas.storage import connect, partition

pytest_plugins = ["test_storage", "orchestrator_cases"]

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "tape_end_not_measured.py"
_spec = importlib.util.spec_from_file_location("tape_end_not_measured", SCRIPT)
backfill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backfill)

ENDS = (
    "SELECT kind,at,product_id,country_code,signal,severity,data FROM test_events "
    "WHERE kind IN ('pulse_end_not_measured','end_not_measured') ORDER BY event_id"
)
OUTAGE_IDS = "SELECT outage_id FROM outages WHERE end_reason='not_measured' ORDER BY 1"


def _series(conn, product_id, at, kind="down", country="DE"):
    """A per-country series event of the network on the tape (detect's 'down' or 'recovered')."""
    partition(conn, "test_events", at)
    conn.execute(
        "INSERT INTO test_events(at,kind,product_id,country_code,signal) VALUES (%s,%s,%s,%s,%s)",
        (at, kind, product_id, country, -1 if kind == "down" else 1),
    )


async def test_a_network_outage_closed_as_not_measured_ends_on_the_tape_once(
    database, db, tmp_path
):
    prepare(database, REGIONS)
    (alpha,) = products(database, "alpha")
    await pulses(tmp_path, database, alpha, 0, errors=100)
    await evaluated(db, 0)
    assert query(database, ENDS) == []  # still open: no end yet
    assert (await evaluated(db, 11))["closed"] == 1  # window 1 has no pulse data
    ids = [row[0] for row in query(database, OUTAGE_IDS)]
    assert len(ids) == len(REGIONS)
    data = {"down_since": window(0).isoformat(), "duration_s": 300.0, "outage_ids": ids}
    assert query(database, ENDS) == [
        ("pulse_end_not_measured", window(1), alpha, None, 0, "info", data)
    ]
    await evaluated(db, 14)  # later ticks never write it again
    assert len(query(database, ENDS)) == 1
    assert tape(database, "pulse_recovered") == []


async def test_a_recovery_is_unchanged_and_writes_no_end_not_measured(database, db, tmp_path):
    """Down in windows 0 and 1, no data in 2 (not measured), down in 3, healthy in 4."""
    prepare(database, REGIONS)
    (alpha,) = products(database, "alpha")
    for k, errors in ((0, 100), (1, 100), (3, 100), (4, 0)):
        await pulses(tmp_path, database, alpha, k, errors)
    await evaluated(db, 0)
    await evaluated(db, 4)
    ((_, up),) = tape(database, "pulse_recovered")
    assert (up["down_since"], up["duration_s"]) == (window(3).isoformat(), 300.0)
    ((kind, at, *_, data),) = query(database, ENDS)
    assert (kind, at, data["down_since"], data["duration_s"]) == (
        "pulse_end_not_measured",
        window(2),
        window(0).isoformat(),
        600.0,
    )
    assert set(data["outage_ids"]).isdisjoint(up["outage_ids"])


async def test_an_untested_outage_the_tape_shows_down_ends_there_once(database, db):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        stale = _outage(conn, alpha, _pulse(conn, alpha, S0))
        _series(conn, alpha, S0)
    now = S0 + timedelta(hours=72)
    assert (await pulse.evaluate(db, now))["closed"] == 1
    data = {"down_since": S0.isoformat(), "duration_s": 360.0, "outage_ids": [stale]}
    expected = [("end_not_measured", LAST, alpha, "DE", 0, "info", data | {"source": "pulse"})]
    assert query(database, ENDS) == expected
    sql = "SELECT region_id IS NOT NULL FROM test_events WHERE kind='end_not_measured'"
    assert query(database, sql) == [(True,)]
    await pulse.evaluate(db, now + timedelta(hours=1))
    assert query(database, ENDS) == expected


async def test_an_outage_the_tape_does_not_show_down_gets_no_end(database, db):
    """DE has no 'down' on the tape; GB's 'down' was followed by a 'recovered' before the end,
    NL's by one after it (a later test ended it on the tape), FR's by an earlier outage's
    end_not_measured."""
    prepare(database, ("DE", "GB", "NL", "FR"))
    ended = (
        ("GB", S0 + timedelta(minutes=1), "recovered"),
        ("NL", LAST + WINDOW, "recovered"),
        ("FR", S0 + timedelta(minutes=1), "end_not_measured"),
    )
    with connect(database) as conn:
        alpha = product(conn)
        _outage(conn, alpha, _pulse(conn, alpha, S0))
        for country, at, kind in ended:
            _outage(conn, alpha, _pulse(conn, alpha, S0, country=country))
            _series(conn, alpha, S0, country=country)
            _series(conn, alpha, at, kind, country=country)
    assert (await pulse.evaluate(db, S0 + timedelta(hours=72)))["closed"] == 4
    only_the_earlier_end = [("FR", S0 + timedelta(minutes=1))]
    assert [(row[3], row[1]) for row in query(database, ENDS)] == only_the_earlier_end


def _args(tmp_path, **values):
    fields = {"csv": tmp_path / "ends.csv", "undo": None, "apply": False, "since": None}
    return argparse.Namespace(**(fields | values))


BUCKET = "SELECT events FROM test_event_buckets WHERE category='incident' AND product_id=%s"


def test_the_backfill_lists_then_writes_then_undoes(database, tmp_path):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        stale = _outage(conn, alpha, _pulse(conn, alpha, S0))
        _series(conn, alpha, S0)
        conn.execute("UPDATE outages SET ended_at=%s,end_reason='not_measured'", (LAST,))
        report = backfill.run(conn, _args(tmp_path))  # a dry run: lists and writes the CSV
    assert query(database, ENDS) == [] and "1 ends not on the tape" in report
    line = {"kind": "end_not_measured", "network": "alpha / residential", "country": "DE"}
    line |= {"down_since": S0.isoformat(), "ends_at": LAST.isoformat(), "minutes_down": "6.0"}
    assert backfill.read_csv(tmp_path / "ends.csv") == [{"event_id": ""} | line]
    with connect(database) as conn:
        assert "wrote 1 events" in backfill.run(conn, _args(tmp_path, apply=True))
    sql = "SELECT event_id,data FROM test_events WHERE kind='end_not_measured'"
    ((event_id, data),) = query(database, sql)
    assert data["outage_ids"] == [stale]
    assert backfill.read_csv(tmp_path / "ends.csv") == [{"event_id": str(event_id)} | line]
    assert query(database, BUCKET, (alpha,)) == [(2,)]  # the 'down' and its end
    with connect(database) as conn:  # written: never listed again
        assert "0 ends" in backfill.run(conn, _args(tmp_path, csv=tmp_path / "again.csv"))
    undo = _args(tmp_path, csv=None, undo=tmp_path / "ends.csv")
    with connect(database) as conn:
        assert backfill.run(conn, undo) == "removed 1 events (1 tape count buckets corrected)"
        assert backfill.run(conn, undo) == "removed 0 events (0 tape count buckets corrected)"
    assert query(database, ENDS) == [] and query(database, BUCKET, (alpha,)) == [(1,)]


def test_an_end_in_a_month_the_tape_does_not_keep_is_not_written(database, tmp_path):
    """Its 'down' is in a month with a test_events partition, its end in one without."""
    prepare(database)
    start, end = datetime(2024, 12, 31, 23, tzinfo=UTC), datetime(2025, 1, 1, 0, 30, tzinfo=UTC)
    with connect(database) as conn:
        alpha = product(conn)
        _outage(conn, alpha, _pulse(conn, alpha, start))
        _series(conn, alpha, start)
        conn.execute("UPDATE outages SET ended_at=%s,end_reason='not_measured'", (end,))
        assert "0 ends not on the tape" in backfill.run(conn, _args(tmp_path))


def test_the_backfill_keeps_to_since_and_parses_its_flags(database, tmp_path):
    prepare(database)
    with connect(database) as conn:
        alpha = product(conn)
        _outage(conn, alpha, _pulse(conn, alpha, S0))
        _series(conn, alpha, S0)
        conn.execute("UPDATE outages SET ended_at=%s,end_reason='not_measured'", (LAST,))
        later = _args(tmp_path, since=LAST + timedelta(seconds=1))
        assert "0 ends not on the tape" in backfill.run(conn, later)
    args = backfill.parse(["--database-file", "db.toml", "--csv", "x.csv", "--apply"])
    assert (args.apply, args.csv, args.since) == (True, Path("x.csv"), None)
