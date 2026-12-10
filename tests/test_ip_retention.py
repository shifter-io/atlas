"""IP-RETENTION-3: the 30-day sweep of product_ips, ip_enrichment and ip_addresses (archive/
ip_retention.py, ip_retention_run.py, ip_retention_cli.py) on a throwaway PostgreSQL.

The world: five runs ingested as uploads are, the three of OLD (40 days before NOW) then purged by
the archive's own export and purge, as the daily archive does. Release R1 is used only by OLD runs;
R2 by an OLD run and the RECENT ones. A fake clock drives the gaps, the pace and the budget.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from ingest_cases import attributes, bucket, config, gzip_rows, ip_row, summary
from test_import_lock_scope import NETWORK_WAITS, network_held, one, until

from atlas.archive import ip_retention, ip_retention_run
from atlas.archive.export import export_day
from atlas.archive.ip_retention import InvariantBroken, Pace, Stalled, Sweep
from atlas.archive.purge import purge_day
from atlas.cli import main
from atlas.orchestrator import jobs
from atlas.orchestrator.db import Database
from atlas.storage import INGEST_LOCK, NETWORK_LOCK, connect, ingest, ingest_many

pytest_plugins = ["test_storage"]

OLD, RECENT = datetime(2026, 10, 1, 10, tzinfo=UTC), datetime(2026, 11, 5, 10, tzinfo=UTC)
NOW = datetime(2026, 11, 10, 2, 35, tzinfo=UTC)  # in the 02:30-02:55 gap; now - 31 d is Oct 10
R1, R2 = (hashlib.sha256(f"ip-retention {n}".encode()).hexdigest() for n in (1, 2))
# name, start, IP numbers, network, release; ingested in this order, so R1's id is below R2's.
RUNS = (
    ("a", OLD, [*range(10), 20], "net-a", R1),
    ("c", OLD, [0, 1, 2], "net-b", R1),
    ("e", OLD, [30, 31], "net-c", R2),
    ("b", RECENT, list(range(5, 15)), "net-a", R2),
    ("d", RECENT, [20], "net-b", R2),
)
# A full sweep of the purged world: the rows last seen on OLD (net-a 0-4 and 20, net-b 0-2, net-c
# 30-31), R1 whole (E1: 0-9 and 20), the R2 rows of 30-31 (E2), the addresses 0-4 and 30-31.
SWEPT = {"product_ips": 11, "ip_enrichment_e1": 11, "ip_enrichment_e2": 2, "ip_addresses": 7}
WALKS = {"ip_addresses_walk": 0, "ip_enrichment_e2_walk": 0}  # the dry run's monthly-walk figures
NOTHING = dict.fromkeys(SWEPT | WALKS, 0)
TABLES = ("product_ips", "ip_enrichment", "ip_addresses", "ip_observations")
UNADDRESSED = (
    "SELECT count(*) FROM ip_observations o WHERE NOT EXISTS "
    "(SELECT 1 FROM ip_addresses a WHERE a.ip_id=o.ip_id)"
)
ADDRESS = "SELECT ip_id FROM ip_addresses WHERE ip=%s::inet"
ENRICHED = (
    "SELECT count(*) FROM ip_enrichment JOIN ip_addresses USING(ip_id) JOIN dbip_releases "
    "USING(release_id) WHERE ip=%s::inet AND sha256=%s"
)
FIRST_SEEN = (
    "SELECT m.first_seen FROM product_ips m JOIN products p USING(product_id) "
    "JOIN ip_addresses a USING(ip_id) WHERE p.provider=%s AND a.ip=%s::inet"
)
ENABLED = "INSERT INTO settings(key,value) VALUES ('ip_retention.enabled','true')"
OWED = f"SELECT count(*) FROM settings WHERE key='{ip_retention.OWED}'"


class Clock:
    """A fake clock: each read moves it by `tick` seconds; pause and sleep move it on."""

    def __init__(self, now: datetime, tick: float = 0.0):
        self.now, self.tick = now, timedelta(seconds=tick)

    def __call__(self) -> datetime:
        self.now += self.tick
        return self.now

    def pause(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    async def sleep(self, seconds: float) -> None:
        self.pause(seconds)


class Recorded:
    """The sweep's connection, keeping every statement it sends."""

    def __init__(self, conn):
        self.conn, self.sent = conn, []

    def execute(self, query, params=None):
        self.sent.append(str(query))
        return self.conn.execute(query, params)

    def transaction(self):
        return self.conn.transaction()


def ip(n: int) -> str:
    return f"10.0.0.{n}"


def made(directory, name, moment, numbers, network, release):
    """A daily test of `numbers` (ingest_cases' IP numbers) in one bucket, enriched with release."""
    directory.mkdir(parents=True)
    rid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ip-retention:{name}"))
    rows = [ip_row(rid, n, moment, 1) for n in numbers]
    files = {"ips": gzip_rows(directory / "ips.jsonl.gz", rows)}
    enriched = [
        row | {"dbip_release": release, "enrichment": attributes(n)}
        for row, n in zip(rows, numbers, strict=True)
    ]
    report = gzip_rows(directory / f"enriched-{release}.jsonl.gz", enriched)
    manifest = {"run_id": rid, "release": {"sha256": release, "synthetic": True}}
    (directory / f"enrichment-{release}.json").write_text(json.dumps(report | manifest))
    buckets = [bucket(moment, len(rows) + 2, 2, Counter({100: len(rows)}))]
    run = {"requests": None, "stop_rule": "unique_ratio", "min_sample": 1000}
    found = config(network, "residential", "US", concurrency=1000) | run
    body = summary(rid, moment, buckets, found, requested=None)
    body |= {"unique_ips": len(rows), "artifacts": files, "stop_reason": "unique_ratio"}
    (directory / "summary.json").write_text(json.dumps(body))
    return directory


def world(database, tmp_path, purged=True):
    for name, moment, numbers, network, release in RUNS:
        run = made(tmp_path / name, name, moment, numbers, network, release)
        assert ingest(run, database)["imported"]
    if purged:  # the archive's daily job, without the bucket
        _, manifest = export_day(database, OLD.date(), tmp_path / "archive")
        purge_day(database, OLD.date(), manifest, NOW)


def counts(database):
    with connect(database) as conn:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


def sweep_of(database, clock, budget=timedelta(hours=1), **options):
    conn = connect(database, ip_retention.APPLICATION)
    conn.autocommit = True
    return Sweep(conn, Pace(budget, clock=clock, pause=clock.pause), **options)


def dry(database, now=NOW):
    with connect(database) as conn:
        conn.autocommit = True
        return ip_retention_run.dry_run(conn, lambda: now)


async def day_run(database, clock, budget=timedelta(hours=1)):
    pace = Pace(budget, clock=clock, pause=clock.pause)
    return await ip_retention_run.run_day(database, pace, clock.sleep)


def test_the_gap_and_the_pace():
    assert ip_retention.gap_end(NOW) == NOW.replace(minute=55)
    assert ip_retention.gap_end(NOW.replace(minute=55)) is None
    assert ip_retention.next_gap(NOW) == NOW.replace(hour=3, minute=30)
    assert ip_retention.next_gap(NOW.replace(minute=10)) == NOW.replace(minute=30)
    paused, clock = [], Clock(NOW)
    pace = Pace(timedelta(seconds=10), duty=0.25, clock=clock, pause=paused.append)
    clock.now += timedelta(seconds=3)
    pace.after(NOW, "product_ips")
    assert paused == [9.0] and pace.batches == 1 and pace.longest == 3 and not pace.over()
    pace.after(clock.now, "scan_keys", cancelled=True)  # counts as work, not in the figures
    figures = {"batches": 1, "p50": 3.0, "p99": 3.0, "longest": 3.0}
    assert pace.figures() == {
        "batch_seconds": {"product_ips": figures},
        "cancelled": [{"statement": "scan_keys", "seconds": 0.0}],
    }
    assert pace.batches == 2 and paused[-1] == 0
    with pytest.raises(ValueError, match="ip_retention.duty"):
        Pace(timedelta(seconds=1), duty=0)


def test_the_dry_run_counts_what_the_sweep_deletes_and_deletes_nothing(database, tmp_path):
    world(database, tmp_path)
    before = {"product_ips": 22, "ip_enrichment": 24, "ip_addresses": 18, "ip_observations": 11}
    found = dry(database)
    assert counts(database) == before
    assert found["cutoff"] == (NOW - timedelta(days=31)).isoformat()
    assert not found["held_by_archive"] and found["invariant_violations"] == 0
    assert found["would_delete"] == SWEPT | WALKS and found["not_finished"] == []
    assert set(found["statement_seconds"]) == {
        "invariant_check",
        "scan_keys",
        "candidates",
        *NOTHING,
    }
    sweep = sweep_of(database, Clock(NOW))
    assert sweep.gap() == "done" and sweep.deleted == SWEPT
    steps = ("invariant_check", "scan_keys", "product_ips", "ip_enrichment_e1", "candidates")
    found = ip_retention_run.summary(sweep)
    assert set(found["batch_seconds"]) == set(steps) and found["cancelled"] == []
    assert found["batch_seconds"]["product_ips"] == {"batches": 3} | dict.fromkeys(
        ("p50", "p99", "longest"), 0.0
    )
    assert found["check_completed"] and found["scan_completed"]
    after = {"product_ips": 11, "ip_enrichment": 11, "ip_addresses": 11, "ip_observations": 11}
    assert counts(database) == after
    assert one(database, ADDRESS, ip(20)) and one(database, UNADDRESSED) == 0
    with connect(database) as conn:  # 20 stays: net-b saw it on RECENT
        assert conn.execute(ADDRESS, (ip(3),)).fetchone() is None
    again = dry(database)
    assert again["would_delete"] == NOTHING
    assert again["address_walk_owed_from"] is None and one(database, OWED) == 0
    assert sweep.gap() == "done" and sweep.deleted == SWEPT  # a rerun finds nothing more
    assert counts(database) == after


async def test_the_archive_holds_the_sweep_back_and_the_stall_alert_names_it(database, tmp_path):
    """The OLD day is not archived: its first moment is the cutoff, nothing goes, and the rows
    last seen 40 days ago fail the daily job (STALL_ANYWAY)."""
    world(database, tmp_path, purged=False)
    before = counts(database)
    found = dry(database)
    assert found["cutoff"] == OLD.replace(hour=0).isoformat() and found["held_by_archive"]
    assert found["would_delete"] == NOTHING and found["held_rows"] == 11
    with connect(database) as conn:
        conn.execute(ENABLED)
    with pytest.raises(Stalled, match="last seen 2026-10-01"):
        await day_run(database, Clock(NOW))
    assert counts(database) == before


def test_an_observation_without_its_row_stops_the_run_before_any_delete(
    database, tmp_path, capsys, monkeypatch
):
    """As a restored day leaves (no product_ips rows in a day file): IP 0's rows are gone while
    OLD's observations of it are kept. A full address walk would delete its address; the slice
    check stops the run first, and the CLI exits 1."""
    world(database, tmp_path, purged=False)
    with connect(database) as conn:
        conn.execute(f"DELETE FROM product_ips WHERE ip_id=({ADDRESS})", (ip(0),))
    before = counts(database)
    assert dry(database)["invariant_violations"] == 2  # net-a's and net-b's observations
    with pytest.raises(InvariantBroken, match="2 observed IPs"):
        sweep_of(database, Clock(NOW), all_addresses=True).gap()
    monkeypatch.setattr(ip_retention_run, "utc_now", lambda: NOW)
    command = ["db", "ip-retention", "--database-file", str(database), "--apply"]
    command += ["--expect-dbname", one(database, "SELECT current_database()")]
    assert main([*command, "--all-addresses"]) == 1
    assert "2 observed IPs" in capsys.readouterr().err
    assert counts(database) == before


def test_address_work_owed_by_a_stopped_run_is_done_by_the_next_and_a_monthly_walk_resumes(
    database, tmp_path
):
    """A run whose address step never gets the ingest lock (an import in flight) ends after its
    product_ips deletes, and its TEMP candidates go with its session; the setting OWED it wrote
    in those batches makes the next run, on a new connection, walk the addresses: the swept
    IPs' E2 rows and addresses go, then OWED does. The 1st of a month owes a walk from 0, kept
    across runs the same way: an address no row refers to (a failed import's) goes then."""
    world(database, tmp_path)
    holder = connect(database)
    holder.autocommit = True
    holder.execute(f"SELECT pg_advisory_lock_shared({INGEST_LOCK})")
    first = sweep_of(database, Clock(NOW.replace(minute=54, second=50)))
    assert first.gap() == "gap_end" and first.deleted["product_ips"] == 11
    first.conn.close()  # the run ends there: a budget stop, a restart, an --apply's one gap
    assert dry(database)["address_walk_owed_from"] == 0  # below the lowest swept id
    holder.close()
    second = sweep_of(database, Clock(NOW + timedelta(hours=1)))
    assert second.gap() == "done" and second.deleted == SWEPT | {"product_ips": 0}
    assert one(database, OWED) == 0 and one(database, UNADDRESSED) == 0
    with connect(database) as conn:
        conn.execute("INSERT INTO ip_addresses(ip) VALUES ('10.0.0.200')")
    holder = connect(database)
    holder.autocommit = True
    holder.execute(f"SELECT pg_advisory_lock_shared({INGEST_LOCK})")
    monthly = sweep_of(
        database, Clock(NOW.replace(hour=4, minute=54, second=50)), all_addresses=True
    )
    assert monthly.gap() == "gap_end" and monthly.busy > 0
    monthly.conn.close()
    holder.close()
    assert one(database, OWED) == 1
    third = sweep_of(database, Clock(NOW + timedelta(hours=3)))
    assert third.gap() == "done" and third.deleted["ip_addresses"] == 1
    assert one(database, OWED) == 0 and one(database, ADDRESS, ip(20))


def test_a_walk_longer_than_a_run_keeps_its_place_past_later_step_one_deletes(
    database, tmp_path, monkeypatch
):
    """Chunks of 3: a monthly walk stops after its first chunk and saves its place. The next run
    sweeps a row whose address lies below that place (its candidate, cleaned first), then walks
    one chunk and stops: the saved place moves on past it instead of back to it, so the walk is
    never restarted from the bottom. A third run finishes it: the orphans go, then the setting."""
    world(database, tmp_path)
    assert sweep_of(database, Clock(NOW)).gap() == "done"
    with connect(database) as conn:
        conn.execute(
            "INSERT INTO ip_addresses(ip) SELECT '10.0.0.200'::inet+n FROM generate_series(0,5) n"
        )
        ids = [i for (i,) in conn.execute("SELECT ip_id FROM ip_addresses ORDER BY ip_id")]
    monkeypatch.setattr(ip_retention, "ADDRESS_CHUNK", 3)
    place = (
        f"SELECT (SELECT (value#>>'{{}}')::bigint FROM settings WHERE key='{ip_retention.OWED}')"
    )

    def stopping(hour, past, **options):
        """A run whose clock jumps past the gap's end once the saved place is above `past`."""
        clock = Clock(NOW.replace(hour=hour))
        sweep = sweep_of(database, clock, **options)

        def pause(seconds):
            clock.pause(seconds)
            if (one(database, place) or -1) > past:
                clock.now = NOW.replace(hour=hour, minute=56)

        sweep.pace.pause = pause
        return sweep

    monthly = stopping(3, 0, all_addresses=True)
    assert monthly.gap() == "gap_end" and one(database, place) == ids[2]
    five = one(database, ADDRESS, ip(5))
    assert five < ids[2]
    with connect(database) as conn:  # IP 5, seen only by net-a, now last seen on OLD
        conn.execute(
            "UPDATE product_ips SET first_seen=%s,last_seen=%s WHERE ip_id=%s", (OLD, OLD, five)
        )
    later = stopping(4, ids[2])
    assert later.gap() == "gap_end" and later.deleted["product_ips"] == 1
    assert later.deleted["ip_addresses"] == 1 and one(database, place) == ids[5] > five
    last = sweep_of(database, Clock(NOW.replace(hour=5)))
    assert last.gap() == "done" and last.deleted["ip_addresses"] == 6  # the orphans
    assert one(database, OWED) == 0


def test_a_cutoff_moving_back_mid_run_stops_it(database, tmp_path):
    world(database, tmp_path)
    clock = Clock(NOW)
    sweep = sweep_of(database, clock)
    assert sweep.gap() == "done"
    with connect(database) as conn:  # older runs arrive (a restore): an older raw day
        conn.execute("UPDATE test_runs SET started_at=%s WHERE started_at=%s", (OLD, RECENT))
    clock.now = NOW + timedelta(hours=1)
    with pytest.raises(InvariantBroken, match="cutoff moved back"):
        sweep.gap()


def test_the_gap_the_budget_and_the_setting_stop_the_run_and_the_next_gap_goes_on(
    database, tmp_path
):
    world(database, tmp_path)
    before = counts(database)
    assert sweep_of(database, Clock(NOW.replace(minute=20))).gap() == "outside_gap"
    budget = sweep_of(database, Clock(NOW, tick=1), budget=timedelta(seconds=1))
    assert budget.gap() == "budget" and budget.pace.batches == 1  # the slice check only
    off = sweep_of(database, Clock(NOW), job=True)  # ip_retention.enabled is not set
    assert off.gap() == "disabled"
    ip_retention_run.stall(off)  # never after the operator switched it off
    assert counts(database) == before
    clock = Clock(NOW.replace(minute=54, second=50), tick=1)
    sweep = sweep_of(database, clock)
    assert sweep.gap() == "gap_end" and sweep.pace.batches > 0
    clock.now, clock.tick = NOW + timedelta(hours=1), timedelta()
    assert sweep.gap() == "done" and sweep.deleted == SWEPT


def test_locks_go_in_the_imports_order_a_held_network_waits_and_no_pause_is_in_a_transaction(
    database, tmp_path, monkeypatch
):
    world(database, tmp_path)
    monkeypatch.setattr(ip_retention, "NETWORK_WAIT", "200ms")
    clock, states = Clock(NOW), []
    sweep = sweep_of(database, clock)
    pid, monitor = sweep.conn.info.backend_pid, connect(database)
    monitor.autocommit = True
    state = "SELECT state FROM pg_stat_activity WHERE pid=%s"

    def pause(seconds):
        states.append(monitor.execute(state, (pid,)).fetchone()[0])
        clock.pause(seconds)

    sweep.pace.pause, sweep.conn = pause, Recorded(sweep.conn)
    blocker = network_held(database, "net-b")
    try:
        assert sweep.gap() == "network_busy" and sweep.skipped == {"net-b"}
    finally:
        blocker.close()
    assert set(states) == {"idle"} and len(states) == sweep.pace.batches
    assert one(database, ADDRESS, ip(1))  # net-b's row of 1 is still there
    sent = sweep.conn.sent
    for i, query in enumerate(sent):
        if query.startswith("WITH k AS"):
            assert sent[i - 3 : i] == [
                "SET LOCAL lock_timeout='200ms'",
                f"SELECT pg_advisory_xact_lock_shared({INGEST_LOCK})",
                f"SELECT pg_advisory_xact_lock({NETWORK_LOCK},hashtext(%s))",
            ]
        if query.startswith(("DELETE FROM ip_enrichment", "DELETE FROM ip_addresses")):
            locks = [s for s in sent[:i] if "advisory_xact_lock" in s]
            assert locks[-1] == ip_retention.TRY_EXCLUSIVE
    clock.now = NOW + timedelta(hours=1)
    assert sweep.gap() == "done" and sweep.deleted == SWEPT
    monitor.close()


def test_an_import_in_flight_keeps_its_addresses_and_a_returning_ip_counts_as_new(
    database, tmp_path
):
    """IMPORT-LOCK-SCOPE-1's race: an import has committed the address of IP 0 (its product_ips
    rows just swept) and, IMPORT-LOCK-SCOPE-2, its R2 enrichment (an E2 candidate: no product_ips
    row), and waits for its network's lock. Its shared ingest lock keeps every address step out
    until it has joined them; then 0 and its enrichment stay and 1-4 go. An IP that comes back
    after its address went gets a new id and counts as new (first_seen of its return)."""
    world(database, tmp_path)
    holder = connect(database)  # an import in flight during the first gap
    holder.autocommit = True
    holder.execute(f"SELECT pg_advisory_lock_shared({INGEST_LOCK})")
    clock = Clock(NOW.replace(minute=54, second=50))
    sweep = sweep_of(database, clock)
    assert sweep.gap() == "gap_end" and sweep.busy > 0
    assert sweep.deleted == dict.fromkeys(SWEPT, 0) | {"product_ips": 11}
    zero = one(database, ADDRESS, ip(0))
    late = made(tmp_path / "f", "f", RECENT + timedelta(hours=2), [0, 99], "net-z", R2)
    blocker, conn = network_held(database, "net-z"), connect(database, "lock_timeout=60s")
    with ThreadPoolExecutor(1) as pool:
        try:
            imported = pool.submit(ingest_many, [late], None, conn=conn)
            assert until(lambda: one(database, NETWORK_WAITS) == 1)
            assert one(database, ENRICHED, ip(0), R2) == 1  # committed before the lock
            holder.close()
            clock.now, busy = NOW.replace(hour=3, minute=54, second=50), sweep.busy
            assert sweep.gap() == "gap_end" and sweep.busy > busy
            assert sweep.deleted["ip_addresses"] == 0 and one(database, ADDRESS, ip(0)) == zero
            assert sweep.deleted["ip_enrichment_e2"] == 0 and one(database, ENRICHED, ip(0), R2)
        finally:
            blocker.close()
        assert imported.result(30)[0]["imported"]
    conn.close()
    clock.now = NOW.replace(hour=4)
    assert sweep.gap() == "done" and sweep.deleted["ip_addresses"] == 6  # 1-4, 30, 31
    assert one(database, ADDRESS, ip(0)) == zero and one(database, UNADDRESSED) == 0
    assert one(database, ENRICHED, ip(0), R2) == 1
    assert one(database, FIRST_SEEN, "net-z", ip(0)) >= RECENT + timedelta(hours=2)
    back = RECENT + timedelta(hours=3)
    assert ingest(made(tmp_path / "g", "g", back, [3], "net-a", R2), database)["imported"]
    assert one(database, ADDRESS, ip(3)) > zero
    assert one(database, FIRST_SEEN, "net-a", ip(3)) >= back


async def test_the_daily_job_runs_gap_after_gap_and_alerts_a_sweep_that_cannot_finish(
    database, tmp_path, monkeypatch, caplog
):
    world(database, tmp_path)
    db = Database(database)
    try:
        assert await jobs.ip_retention(db, database) == {"skipped": "ip_retention.enabled is off"}
    finally:
        await db.close()
    with connect(database) as conn:
        conn.execute(ENABLED)
    monkeypatch.setattr(ip_retention, "NETWORK_WAIT", "100ms")
    clock = Clock(NOW.replace(hour=22))  # 22:35 and 23:30 find net-b's lock held; the day ends
    blocker = network_held(database, "net-b")
    try:
        with caplog.at_level(logging.INFO), pytest.raises(Stalled, match="network_busy"):
            await day_run(database, clock)
    finally:
        blocker.close()
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ip_retention:")]
    line = json.loads(logged[0].removeprefix("ip_retention: "))
    assert line["networks_skipped"] == ["net-b"] and line["budget_runs"] == 0
    assert line["deleted"]["product_ips"] == 8 and clock.now >= NOW.replace(hour=23, minute=30)
    clock.now = NOW + timedelta(days=1)
    done = await day_run(database, clock)
    assert done["stopped"] == "done" and done["deleted"]["product_ips"] == 3
    with connect(database) as conn:
        conn.execute("UPDATE settings SET value='2' WHERE key='ip_retention.budget_runs'")
    with pytest.raises(Stalled, match="3 runs in a row"):
        await day_run(database, clock, budget=timedelta(0))


def test_the_cli_dry_run_and_apply(database, tmp_path, capsys, monkeypatch):
    world(database, tmp_path)
    name = one(database, "SELECT current_database()")
    command = ["db", "ip-retention", "--database-file", str(database)]
    apply = [*command, "--apply", "--expect-dbname", name]
    monkeypatch.setattr(ip_retention_run, "utc_now", lambda: NOW)
    assert main([*command, "--dry-run"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["database"] == name and found["not_finished"] == []
    assert found["would_delete"] == SWEPT | WALKS
    monkeypatch.setattr(ip_retention_run, "utc_now", lambda: NOW.replace(minute=20))
    for refused in ([*command, "--dry-run"], apply):
        assert main(refused) == 2
        assert "outside the HH:30-HH:55 gap" in capsys.readouterr().err
    monkeypatch.setattr(ip_retention_run, "utc_now", lambda: NOW)
    assert main([*apply, "--budget-minutes", "5"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["stopped"] == "done" and found["deleted"] == SWEPT and found["database"] == name
    assert found["batch_seconds"]["product_ips"]["batches"] == 3
