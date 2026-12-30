"""HOUR-TOTALS-1's measurement (calculated/hour_totals.py) on the synthetic data set of
tests/calc_days_measure.py, in a scratch database proxy_scale. On a disposable server with
PG_TEST_ADMIN_FILE set:
    python tests/hour_totals_measure.py [--networks 4] [--countries 20] [--scale 0.02]
At 3, 10 and 30 days, at a midnight and a noon cutoff, the shadow's totals must equal the sums of
run_buckets, with every country counted (the small synthetic tests find too few IPs for the
methodology's country_verdicts, which tests/test_calc_hour_totals.py covers). Then every latency
histogram is widened to production's ~80 bins and the first fill (FILL_HOURS a build) and a day's
comparison are measured: seconds, the process's memory above what the build held, and the tables'
size, each also scaled to production's rows (--production).
Prints one JSON line per part.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import psycopg
from calc_days_measure import END, TOTAL_DAYS, database, grow, hourly
from test_calc_hour_totals import BINS, BUCKET_BINS, BUCKETS, COUNTRY_BINS, SUMS

from atlas.calculated import hour_totals, policy, store
from atlas.calculated.hour_totals import CELLS, COUNTRIES, MARKS
from atlas.orchestrator.control import write_settings
from atlas.providers.credentials import read_credentials

WIDE = 80  # bins
STATUS = Path("/proc/self/status")
WIDEN = (
    "UPDATE run_buckets b SET histogram_steps=array_fill(7,ARRAY[%(bins)s]),"
    "histogram_counts=array_fill(1,ARRAY[%(bins)s]) FROM test_runs r "
    "WHERE r.run_key=b.run_key AND r.batch_id IS NOT NULL"
)


def ask(config, *queries):
    with psycopg.connect(**read_credentials(config, "postgres")) as conn:
        for query in queries:
            cursor = conn.execute(*query) if isinstance(query, tuple) else conn.execute(query)
        return cursor.fetchall() if cursor.description else []


def memory(name):
    line = next(x for x in STATUS.read_text().splitlines() if x.startswith(name))
    return int(line.split()[1]) / 1024


def build(config, as_of, held):
    """An hourly build with the shadow's timing line's values; held gets its memory (MB)."""
    seconds, lines, _ = hourly(config, as_of, False)
    own = next(x for x in lines if " hour_totals " in x)
    found = dict(part.split("=") for part in own.split(" s ")[1].split())
    return {"build_s": round(seconds, 1), "totals_s": float(own.split()[3])} | found | held


def watched(held):
    """hour_totals.shadow() with the peak memory it adds to the process."""
    original = hour_totals.shadow

    def shadow(*args):
        Path("/proc/self/clear_refs").write_text("5")  # VmHWM starts again
        before = memory("VmRSS")
        original(*args)
        held["added_mb"] = round(memory("VmHWM") - before, 1)

    hour_totals.shadow = shadow


def check(config, days, held):
    """The totals of the 30 days before each cutoff against run_buckets' sums."""
    for hour in (0, 12):
        as_of = END - timedelta(days=TOTAL_DAYS - days) + timedelta(hours=hour)
        found = build(config, as_of, held)
        while int(found.get("waiting", 0)):
            as_of += timedelta(minutes=5)
            found = build(config, as_of, held)
        hours = {row[0] for row in ask(config, f"SELECT hour FROM {MARKS}")}
        for kept, stored in ((SUMS, BUCKETS), (BINS, BUCKET_BINS), (COUNTRY_BINS, BUCKET_BINS)):
            totals = ask(config, kept)
            buckets = [row for row in ask(config, stored) if row[0] in hours]
            if found.get("failed") or not totals or totals != buckets:
                wrong = sorted(set(totals) ^ set(buckets), key=str)
                raise SystemExit(f"{days} days, {hour}h, {found}: {len(wrong)} differ: {wrong[:6]}")
        equal = len({row[0] for row in totals})
        print(json.dumps({"days": days, "hour": hour, "hours_equal": equal}), flush=True)


def wide(config, args, held):
    """The fill and the comparison with production-sized histograms."""
    copies = ("DELETE FROM calculated_pulse_buckets", "DELETE FROM calculated_pulse_rollups")
    tables = [f"TRUNCATE {CELLS},{COUNTRIES},{MARKS}"]
    ask(config, (WIDEN, {"bins": WIDE}), *copies, *tables)
    # The day's comparison is recorded: the next UTC day's first build compares again.
    ask(config, ("DELETE FROM calculated_distinct WHERE digest=%s", (hour_totals.COMPARED,)))
    hour_totals.FILL_HOURS = 120
    as_of = END - timedelta(hours=11)  # after check()'s last build: no older one is published
    fill = build(config, as_of, held)
    print(json.dumps({"part": "fill", "bins": WIDE} | fill), flush=True)
    hour_totals.FILL_HOURS = 720
    build(config, as_of + timedelta(minutes=5), held)
    ask(config, ("DELETE FROM calculated_distinct WHERE digest=%s", (hour_totals.COMPARED,)))
    compared = build(config, as_of + timedelta(minutes=10), held)
    print(json.dumps({"part": "compare"} | compared), flush=True)
    query = "SELECT count(*),pg_total_relation_size('{0}')::bigint FROM {0}"
    sizes = {t: ask(config, query.format(t))[0] for t in (CELLS, COUNTRIES, MARKS)}
    rows = ask(config, "SELECT count(*) FROM calculated_pulse_buckets")[0][0]
    times = args.production / rows
    scaled = {"pulse_rows": rows, "times": round(times, 1), "tables": sizes}
    # The cells grow with the networks (18 against --networks), the rest with the pulses.
    cells = sizes[CELLS][1] * 18 / args.networks
    scaled["gb"] = round((cells + (sizes[COUNTRIES][1] + sizes[MARKS][1]) * times) / 1e9, 2)
    scaled["fill_min"] = round(fill["totals_s"] * times / 60, 1)
    scaled["compare_min"] = round(compared["totals_s"] * times / 60, 1)
    scaled["runs_dict_mb"] = round(sys.getsizeof(dict.fromkeys(range(args.production))) / 1e6)
    print(json.dumps({"part": "production"} | scaled), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--networks", type=int, default=4)
    parser.add_argument("--countries", type=int, default=20)
    parser.add_argument("--scale", type=float, default=0.02)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--production", type=int, default=5_541_120, help="pulse rows in 30 days")
    args = parser.parse_args()
    out = Path("hour-totals")
    out.mkdir(exist_ok=True)
    config, held, done = database(os.environ["PG_TEST_ADMIN_FILE"], out), {}, 0
    watched(held)
    policy.country_verdicts = lambda config: None  # every country counts, as in tests/conftest.py
    hour_totals.FILL_HOURS = 720
    for days in (3, 10, 30):
        grow(config, done + 1, days + 1, args)
        if not done:
            store.initialize(config)
            with psycopg.connect(**read_credentials(config, "postgres")) as conn:
                write_settings(conn, {hour_totals.SETTING: "shadow"})
        done = days + 1
        check(config, days, held)
    wide(config, args, held)


if __name__ == "__main__":
    main()
