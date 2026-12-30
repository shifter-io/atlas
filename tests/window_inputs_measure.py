"""WINDOW-RUNS-1's measurement of what the missed windows' counts (sqlwindow.window_inputs())
cost, by kind of group, on the synthetic data set of tests/calc_days_measure.py in a scratch
database proxy_scale. A census-pulse group's runs are every pulse of its window, which store no
ip_observations row (PULSE-COUNTERS-1); a daily group's are its daily tests.

At each of --days and --hours it runs the hourly build as calc_days_measure does and counts each
group's missed windows on the build's own snapshot over every run of the group (before_s, the
build before WINDOW-RUNS-1; twice, the second time with a warm cache) and as the build does, over
the runs with an observation (after_s). The two must be equal. With --full it only checks that the
incremental build equals the full calculation, whose memory follows the observations (a small
--scale). On a disposable server with PG_TEST_ADMIN_FILE set:
    python tests/window_inputs_measure.py [--days 3 10 30] [--hours 0 12] [--networks 2]
        [--countries 40] [--scale 1.0] [--full]
prints one JSON line per build.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from calc_days_measure import END, POLICY, TOTAL_DAYS, database, grow, hourly, rows
from psycopg.rows import dict_row
from test_calculated_incremental import assert_equal

from atlas.calculated import incremental, store
from atlas.calculated.calculator import calculate
from atlas.calculated.sqlwindow import window_inputs

MODE = {"release_mode": "per_run", "release_id": None}
KINDS = "SELECT batch_id IS NOT NULL AS batch FROM test_runs WHERE run_key=ANY(%s)"
SIZE = "SELECT count(*) AS n FROM ip_observations WHERE run_key=ANY(%s) AND bucket_start>=%s"
ONE = threading.Lock()  # the prefetcher's helpers count one group at a time


def timed(conn, specs):
    began = time.monotonic()
    found = window_inputs(conn, specs, **MODE)
    return found, time.monotonic() - began


class Counts:
    """window_inputs()'s cost by kind of group, measured in place of the build's own reads."""

    def __init__(self, patch):
        self.every = {}  # a window -> its spec over every run of the group
        self.found = defaultdict(lambda: defaultdict(float))
        specs = patch._specs

        def specs_of(source, key):
            made = specs(source, key)
            asked = source.runs[key]
            early = {k: at for s in made for k, at in s.early.items()}
            for s in made:
                own = early if s.early else {}
                self.every[s.key] = replace(s, runs=tuple(asked), asked=asked, early=own)
            return made

        patch._specs, patch._window_inputs = specs_of, staticmethod(self.read)

    def read(self, conn, specs):
        with ONE:
            return self.counted(conn, specs) if specs else {}

    def counted(self, conn, specs):
        every, since = [self.every[s.key] for s in specs], min(s.since for s in specs)
        keys, cur = list(every[0].runs), conn.cursor(row_factory=dict_row)
        first, cold = timed(conn, every)
        second, after = timed(conn, specs)
        third, warm = timed(conn, every)
        assert first == second == third, "the runs without an observation changed a window"
        batch = any(r["batch"] for r in cur.execute(KINDS, (keys,)))
        own = {"groups": 1, "windows": len(specs), "runs": len(keys)}
        own |= {"runs_counted": len(specs[0].runs), "before_cold_s": cold, "before_s": warm}
        own |= {"after_s": after, "rows": cur.execute(SIZE, (keys, since)).fetchone()["n"]}
        for name, value in own.items():
            self.found["pulse" if batch else "daily"][name] += value
        return second


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, nargs="+", default=[3, 10, 30])
    parser.add_argument("--hours", type=int, nargs="+", default=[0, 12])
    parser.add_argument("--networks", type=int, default=2)
    parser.add_argument("--countries", type=int, default=40)
    parser.add_argument("--scale", type=float, default=1.0)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("window-inputs"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    config = database(os.environ["PG_TEST_ADMIN_FILE"], args.out)
    done, source = 0, incremental.Incremental
    own = {name: source.__dict__[name] for name in ("_specs", "_window_inputs")}
    for days in sorted(args.days):
        grow(config, done + 1, days + 1, args)
        if not done:
            store.initialize(config)
        done = days + 1
        for hour in sorted(args.hours):
            end = END - timedelta(days=TOTAL_DAYS - days) + timedelta(hours=hour)
            before = end - timedelta(hours=1)
            if args.full:  # not published: a carried census-pulse list is its build's, not full's
                calculate(config, POLICY, as_of=before, mode="incremental")
            else:
                hourly(config, before, False)
            result = {"days": days, "hour": hour, "rows": rows(config)}
            if args.full:
                assert_equal(config, POLICY, end)
                result["incremental_equals_full"] = True
            else:
                counts = Counts(source)
                _, lines, _ = hourly(config, end, False)
                for name, value in own.items():
                    setattr(source, name, value)
                kinds = {k: {n: round(v, 2) for n, v in p.items()} for k, p in counts.found.items()}
                result |= {"groups": kinds, "timing": [x for x in lines if " windows " in x]}
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
