"""IP-RETENTION-4: the sweep's guards (archive/ip_retention.py, ip_retention_run.py,
ip_retention_cli.py) on a throwaway PostgreSQL: `--apply` needs the database's name; runs with no
completed scan are counted and the third alerts; the dry run counts the address walk, keeps to the
gap and never pauses; each step's batch figures. The world is test_ip_retention.py's.
"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from test_import_lock_scope import one
from test_ip_retention import (
    ENABLED,
    NOW,
    SWEPT,
    WALKS,
    Clock,
    Recorded,
    counts,
    day_run,
    dry,
    ip,
    sweep_of,
    world,
)

from atlas.archive import ip_retention, ip_retention_run
from atlas.archive.ip_retention import Pace, Stalled, Sweep, Timings
from atlas.cli import main
from atlas.storage import connect

pytest_plugins = ["test_storage"]

SETTINGS = "SELECT coalesce(json_agg(json_build_array(key,value) ORDER BY key),'[]') FROM settings"
UNSCANNED = "SELECT (value#>>'{}')::int FROM settings WHERE key='ip_retention.unscanned_runs'"
LATE = NOW.replace(hour=23, minute=54, second=59)  # the day's last gap: a 1 s statement_timeout
REAL_SCAN = ip_retention.scan_keys


def slow_scan(seconds):
    """scan_keys after a pg_sleep of `seconds`, under the same statement_timeout."""

    def scan(conn, *args):
        conn.execute("SELECT pg_sleep(%s)", (seconds,))
        return REAL_SCAN(conn, *args)

    return scan


def test_apply_needs_the_database_name_and_a_wrong_one_changes_nothing(
    database, tmp_path, capsys, monkeypatch
):
    world(database, tmp_path)
    before, settings = counts(database), one(database, SETTINGS)
    monkeypatch.setattr(ip_retention_run, "utc_now", lambda: NOW)

    def never(*args):
        raise AssertionError("ran past the name check")

    monkeypatch.setattr(ip_retention_run, "apply_gap", never)
    monkeypatch.setattr(ip_retention_run, "dry_run", never)
    command = ["db", "ip-retention", "--database-file", str(database)]
    assert main([*command, "--apply"]) == 2
    assert "--apply needs --expect-dbname" in capsys.readouterr().err
    name = one(database, "SELECT current_database()")
    for mode in ("--apply", "--dry-run"):
        assert main([*command, mode, "--expect-dbname", "proxy_reviews_staging"]) == 2
        refused = f"connected to {name}, expected proxy_reviews_staging; nothing changed"
        assert f"ip-retention refused: {refused}" in capsys.readouterr().err
    assert counts(database) == before and one(database, SETTINGS) == settings


@pytest.mark.parametrize("stopped", ["gap_end", "network_busy", "budget"])
def test_the_third_run_without_a_scan_alerts_and_names_what_stopped_it(stopped):
    pace = Pace(timedelta(hours=10), clock=Clock(NOW))
    pace.cancelled += [{"statement": "invariant_check", "seconds": 9.0}]
    pace.cancelled += [{"statement": "scan_keys", "seconds": 1500.0}]
    sweep = Sweep(None, pace, stopped=stopped)
    ip_retention_run.stall(sweep, unscanned_runs=2)
    named = rf"in 3 runs in a row \({stopped}, the longest cancelled statement scan_keys 1500.0 s\)"
    with pytest.raises(Stalled, match=named):
        ip_retention_run.stall(sweep, unscanned_runs=3)
    sweep.stopped = "disabled"
    ip_retention_run.stall(sweep, unscanned_runs=9)  # never after the operator switched it off


async def test_runs_without_a_completed_scan_are_counted_and_a_completed_one_resets(
    database, tmp_path, monkeypatch
):
    """scan_keys never finishes inside the day's last gap (its statement_timeout cancels it): a
    run with a budget above the day's gaps (gap_end), one stopped at its budget, a third: Stalled,
    though the budget streak never reached 3. A switched-off run leaves the counter as it is; a
    run whose scan completes sets it back to 0."""
    world(database, tmp_path)
    before = counts(database)
    with connect(database) as conn:
        conn.execute(ENABLED)
    monkeypatch.setattr(ip_retention, "scan_keys", slow_scan(3))
    big = timedelta(hours=10)
    first = await day_run(database, Clock(LATE), big)
    assert first["stopped"] == "gap_end" and first["unscanned_runs"] == 1
    assert first["check_completed"] and not first["scan_completed"]
    assert [c["statement"] for c in first["cancelled"]] == ["scan_keys"]
    assert "scan_keys" not in first["batch_seconds"]
    second = await day_run(database, Clock(LATE + timedelta(days=1)), timedelta(0))
    assert second["stopped"] == "budget" and second["unscanned_runs"] == 2
    assert second["budget_runs"] == 1
    third = r"scan did not complete in 3 runs in a row \(gap_end, the longest cancelled statement"
    with pytest.raises(Stalled, match=third + r" scan_keys 0\.0 s\)"):  # the fake clock
        await day_run(database, Clock(LATE + timedelta(days=2)), big)
    assert one(database, UNSCANNED) == 3 and counts(database) == before
    with connect(database) as conn:
        conn.execute("DELETE FROM settings WHERE key='ip_retention.enabled'")
    off = await day_run(database, Clock(LATE + timedelta(days=3)), big)
    assert off["stopped"] == "disabled" and off["unscanned_runs"] is None
    assert one(database, UNSCANNED) == 3
    with connect(database) as conn:
        conn.execute(ENABLED)
    monkeypatch.setattr(ip_retention, "scan_keys", REAL_SCAN)
    done = await day_run(database, Clock(NOW + timedelta(days=4)), big)
    assert done["stopped"] == "done" and done["scan_completed"] and done["unscanned_runs"] == 0
    assert one(database, UNSCANNED) == 0 and done["deleted"] == SWEPT


def test_the_dry_run_counts_the_address_walk_once(database, tmp_path):
    """Two orphan addresses (no product_ips row): 200 bare, 201 with IP 20's two enrichment rows
    (R1, which E1 counts, and R2). The walk's figures add them, never the candidates again, and
    a monthly run deletes exactly the dry run's sums."""
    world(database, tmp_path)
    with connect(database) as conn:
        conn.execute("INSERT INTO ip_addresses(ip) VALUES (%s),(%s)", (ip(200), ip(201)))
        conn.execute(
            "INSERT INTO ip_enrichment SELECT o.ip_id,e.release_id,e.location_id,e.network_id,"
            "e.matched,e.extra_attributes FROM ip_enrichment e JOIN ip_addresses a USING(ip_id),"
            "ip_addresses o WHERE a.ip=%s::inet AND o.ip=%s::inet",
            (ip(20), ip(201)),
        )
    walk = {"ip_addresses_walk": 2, "ip_enrichment_e2_walk": 1}
    found = dry(database)
    assert found["would_delete"] == SWEPT | {"ip_enrichment_e1": 12} | walk
    assert "1st of a month" in found["walk"]
    sweep = sweep_of(database, Clock(NOW), all_addresses=True)
    assert sweep.gap() == "done"
    assert sweep.deleted == SWEPT | {
        "ip_enrichment_e1": 12,
        "ip_enrichment_e2": 3,
        "ip_addresses": 9,
    }


def test_the_dry_run_is_refused_outside_a_gap_and_runs_nothing(database):
    with connect(database) as conn:
        recorded = Recorded(conn)
        assert ip_retention_run.dry_run(recorded, lambda: NOW.replace(minute=20)) is None
        assert ip_retention_run.dry_run(recorded, lambda: NOW.replace(minute=55)) is None
    assert recorded.sent == []


def test_a_cancelled_scan_leaves_its_counts_null_and_names_why(database, tmp_path, monkeypatch):
    """scan_keys runs into the gap's end (its statement_timeout): it is cancelled; what needs it
    is not run and stays null; the counts that do not need it are still made."""
    world(database, tmp_path)
    before = counts(database)
    monkeypatch.setattr(ip_retention_run, "scan_keys", slow_scan(3))
    found = dry(database, NOW.replace(minute=54, second=59))
    needs_candidates = ("ip_enrichment_e2", "ip_addresses", *WALKS)
    assert found["not_finished"] == [
        {"statement": "scan_keys", "reason": "cancelled"},
        {"statement": "candidates", "reason": "needs:scan_keys"},
        {"statement": "product_ips", "reason": "needs:scan_keys"},
        *({"statement": name, "reason": "needs:candidates"} for name in needs_candidates),
    ]
    assert found["would_delete"] == dict.fromkeys(SWEPT | WALKS) | {"ip_enrichment_e1": 11}
    assert found["oldest_last_seen"] is None and found["held_rows"] is None
    assert found["invariant_violations"] == 0
    assert set(found["statement_seconds"]) == {"invariant_check", "scan_keys", "ip_enrichment_e1"}
    assert counts(database) == before


def test_a_statement_after_the_gap_ends_is_not_started(database, tmp_path):
    """Each clock read moves on by 0.5 s from 02:54:58: the invariant check runs and finishes,
    then the gap is over: nothing more starts, each named with its reason."""
    world(database, tmp_path)
    with connect(database) as conn:
        conn.autocommit = True
        found = ip_retention_run.dry_run(conn, Clock(NOW.replace(minute=54, second=58), 0.5))
    assert found["invariant_violations"] == 0 and found["statement_seconds"] == {
        "invariant_check": 0.5
    }
    reasons = {m["statement"]: m["reason"] for m in found["not_finished"]}
    assert reasons["scan_keys"] == reasons["ip_enrichment_e1"] == "gap_ended"
    assert reasons["candidates"] == reasons["product_ips"] == "needs:scan_keys"
    assert reasons["ip_addresses_walk"] == "needs:candidates"
    assert set(found["would_delete"].values()) == {None}


def test_the_dry_run_never_pauses(database, tmp_path, monkeypatch):
    """On a real clock 3.5 s before the gap's end, a scan of 2 s: the sweep's pause after it (as
    long again, at duty 0.5) would end past the gap and leave every count after it unstarted.
    The dry run goes straight on and finishes them all."""
    world(database, tmp_path)
    monkeypatch.setattr(ip_retention_run, "scan_keys", slow_scan(2))
    start, began = NOW.replace(minute=54, second=56, microsecond=500_000), time.monotonic()
    with connect(database) as conn:
        conn.autocommit = True
        found = ip_retention_run.dry_run(
            conn, lambda: start + timedelta(seconds=time.monotonic() - began)
        )
    assert found["not_finished"] == [] and found["would_delete"] == SWEPT | WALKS
    assert found["statement_seconds"]["scan_keys"] >= 2


def test_timings_keep_a_bounded_sample_and_nearest_rank_figures(monkeypatch):
    timings = Timings()
    for n in range(1, 201):
        timings.add(n / 100)
    assert timings.figures() == {"batches": 200, "p50": 1.0, "p99": 1.98, "longest": 2.0}
    monkeypatch.setattr(ip_retention, "SAMPLE", 10)
    small = Timings()
    for n in range(1000):
        small.add(float(n))
    assert len(small.sample) == 10 and small.count == 1000 and small.longest == 999
