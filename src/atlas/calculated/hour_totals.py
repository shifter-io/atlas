"""HOUR-TOTALS-1 (CALC-SCALE-3): each closed hour's batch-run buckets added up once, as a shadow.

The hourly build reads, hashes and adds up every bucket row of the 30-day window again, though a
closed hour's rows hardly ever change. A bucket's counters are sums, so an hour's are the sum of its
buckets'. A pulse is one run with one bucket, so totals per run would save nothing: they are kept
per network product and hour, for the runs of a batch over HTTP (pulse, census, load). Daily tests
(few rows, their lists read each bucket) and browser runs (they count whole) stay buckets.

- calculated_hour_cells: the counters, errors and latency bins of the rows alike in CELL, every
  field a reader of a batch run's row tells rows apart by, with the 5-minute buckets that hold
  one (mask: bit n is the hour's n-th) and the newest last_observed.
- calculated_hour_countries: the latency target's bins and successes also per COUNTRY field, which
  the country basket, the latency block and the latency change read.
- calculated_hour_marks: per hour its runs (every batch run over HTTP with a bucket in it, also one
  that does not count), each one's buckets that count (masks) and its answers left out as no try
  (left_out: no_exit_answers.py, which the pulse slots need), and two digests: `digest` of its rows
  as the build's fingerprint hashes them (fingerprints.items()), so a changed row changes it, and
  `state` of what decided the sums (Window.state()).

The rows are added up after the rules that read single rows (no_exit_answers.py,
timeout_latency.py), from the rows the build holds, so no rule is written twice. An hour is added
up again when it has no mark or another state (a late verdict, a census found later, a changed
role, methodology rule or code()). rollups.refresh_buckets() deletes the mark of an hour it copies
again: a late run, a run linked to a batch and a correction of stored buckets reach the totals as
they do the copies. At most FILL_HOURS hours a build, the newest first, so the first fill is spread
over several builds; an hour that waits has no totals. Hours over a day older than the window are
deleted.

calculate.hour_totals: "off" (the default), or "shadow": a published incremental build keeps the
totals up to date after its own work, in a savepoint, and no figure and no fingerprint reads them.
The first build of a UTC day also adds up every kept hour afresh and compares: it prints how many
hours differ and the first ones, and forgets those, so they are added up again. A failure, a
refused setting included, is printed and the build goes on.
"""

from __future__ import annotations

import inspect
import sys
import time
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from functools import cache

from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb

from .. import no_exit_answers, timing
from ..orchestrator.control import read_setting
from ..storage import RAW_DAYS
from . import (
    browser,
    calculator,
    fingerprints,
    implementation,
    inputs,
    rollups,
    timeout_latency,
)
from .policy import digest, latency_target
from .window_scoring import slot_length

SETTING = "calculate.hour_totals"
HOUR, BUCKET = timedelta(hours=1), timedelta(minutes=5)
FILL_HOURS = 120  # the hours a build adds up at most: five days of the first fill
SHOWN = 5  # the differing hours the timing line names
CELL = ("product_id", "slot", "target", "test", "role", "light", "loaded", "outcome", "census")
COUNTRY = ("product_id", "slot", "country", "region", "concurrency", "test", "light", "loaded")
COUNTRY += ("during_census",)  # test, role, light ... as calculator._run_fields() gives them
COUNTERS = ("completed", "successes", "response_body_bytes")
OUTCOMES = rollups.OUTCOMES
CELLS, COUNTRIES = "calculated_hour_cells", "calculated_hour_countries"
MARKS = "calculated_hour_marks"
# Each table's key and all its columns after hour.
TABLES = {
    CELLS: (CELL, (*CELL, "mask", "last_observed", *COUNTERS, *OUTCOMES, "errors", "ms", "n")),
    COUNTRIES: (COUNTRY, (*COUNTRY, "successes", "ms", "n")),
}
MARK = ("state", "digest", "runs", "masks", "left_out")
RUNS = "SELECT DISTINCT run_key FROM calculated_pulse_buckets WHERE hour=%s ORDER BY 1"
WRITE_MARK = f"INSERT INTO {MARKS}(hour,{','.join(MARK)}) VALUES (%s,%s,%s,%s,%s,%s)"
# The UTC day last compared: a calculated_distinct row (a memo no collection deletes).
COMPARED = "hour-totals-compared"


@cache
def code():
    """The digest of the code that makes the sums: a change adds every hour up again."""
    made = (sys.modules[__name__], no_exit_answers, timeout_latency, inputs)
    made += (rollups._bucket, calculator._run_fields)
    return digest([implementation.code(inspect.getsource(m)) for m in made])


def setting(conn):
    """calculate.hour_totals, checked: "on" is refused until a build can read the totals."""
    value = read_setting(conn, SETTING)
    if value == "on":
        raise ValueError(f"{SETTING} cannot be on yet: no figure reads the hour totals")
    if value not in ("off", "shadow"):
        raise ValueError(f"{SETTING} must be 'off' or 'shadow', not {value!r}")
    return value


@dataclass(frozen=True)
class Totals:
    """An hour's totals: {CELL values: the other columns}, {COUNTRY values: ...} and its MARK."""

    cells: dict
    countries: dict
    mark: tuple


class Window:
    """The rows a build holds (incremental.Inputs) by hour, with what decides how they add up."""

    def __init__(self, held, config):
        scheduled = held.scheduled
        self.buckets, self.left = held.buckets, held.left_out
        found = scheduled["overlaps"]
        self.census = {o["run_key"]: o["census"] for o in found if o["run_key"] is not None}
        self.runs = {
            r["run_key"]: r
            for r in held.runs
            if r["batch_id"] is not None and not browser.is_browser_run(r)
        }
        self.seconds = slot_length(scheduled["pulse_minutes"]) * 60
        self.target = latency_target(config)
        rules = [code(), self.seconds, self.target]
        for names, choice in (no_exit_answers.rule(config), timeout_latency.rule(config)):
            rules.append([sorted(names), choice])
        self.rules = digest(rules)

    def state(self, keys):
        """The digest of what decided an hour's sums: the rules, and of each of its runs whether
        it counts, its censuses, role, batch (its test, slot, country, region) and scope."""
        known, get, census = [self.rules], self.runs.get, self.census.get
        for k in keys:
            r = get(k)  # None: the run is gone, or no batch run over HTTP
            own = r and (r["counted"], census(k), r["role"], r["batch_id"], r["scope_id"])
            known.append((k, own))
        return fingerprints.items(known)

    def rows(self, hour):
        """The hour's rows of batch runs over HTTP that count."""
        lo = bisect_left(self.buckets, hour, key=_at)
        hi = bisect_left(self.buckets, hour + HOUR, lo, key=_at)
        return [b for b in self.buckets[lo:hi] if b["run_key"] in self.runs]

    def totals(self, hour, keys):
        """The hour's Totals; keys: the runs with a bucket in it (RUNS), browser ones too."""
        rows, keys = self.rows(hour), [k for k in keys if k in self.runs]
        fields, masks, cells, countries = {}, Counter(), {}, {}
        for b in rows:
            key = b["run_key"]
            run = self.runs[key]
            if key not in fields:
                overlapped = self.census.get(key, [])
                fields[key] = calculator._run_fields(run, overlapped, self.seconds)
            row, bit = inputs.BucketRow(b, fields[key]), 1 << (b["bucket_start"] - hour) // BUCKET
            masks[key] |= bit
            _cell(cells, row, run["product_id"], bit)
            if row["target"] == self.target:
                _country(countries, row, run["product_id"])
        for found in (cells, countries):
            for own in found.values():
                bins = sorted(own.pop("bins").items())
                own |= {"ms": [ms for ms, _ in bins], "n": [n for _, n in bins]}
        left = [sum(self.left.get((k, hour + i * BUCKET), 0) for i in range(12)) for k in keys]
        mark = (self.state(keys), fingerprints.items(rows), keys, [masks[k] for k in keys], left)
        return Totals(cells, countries, mark)


def _at(row):
    return row["bucket_start"]


def _cell(cells, row, product, bit):
    """Add a row to its cell."""
    outcome, c = bool(row["outcome"]), row["counters"]
    key = (product, *(row[k] for k in CELL[1:7]), outcome, tuple(row["census_batches"]))
    cell = cells.get(key)
    if cell is None:
        cell = cells[key] = {"mask": 0, "last_observed": row["last_observed"]}
        cell |= dict.fromkeys((*COUNTERS, *OUTCOMES), 0) | {"errors": Counter(), "bins": Counter()}
    cell["mask"] |= bit
    cell["last_observed"] = max(cell["last_observed"], row["last_observed"])
    for name in (*COUNTERS, *OUTCOMES) if outcome else COUNTERS:  # typed since v6 buckets
        cell[name] += c[name]
    cell["errors"].update(c["errors"])
    cell["bins"].update(dict(c["latency_histogram"]["bins"]))


def _country(countries, row, product):
    """Add a row of the latency target to its country's."""
    c, key = row["counters"], (product, *(row[k] for k in COUNTRY[1:]))
    own = countries.setdefault(key, {"successes": 0, "bins": Counter()})
    own["successes"] += c["successes"]
    own["bins"].update(dict(c["latency_histogram"]["bins"]))


def shadow(conn, held, config):
    """Keep the hour totals after a build's own work (held: its incremental.Inputs) while the
    setting says so, in a savepoint: a failure is printed and the build goes on."""
    began = time.monotonic()
    try:
        with conn.transaction():
            if setting(conn) == "off":
                return
            detail = keep(conn, Window(held, config), held.as_of)
    except Exception as error:  # whatever it is, a shadow never fails the build
        print(f"calculate: hour totals failed: {error!r}", file=sys.stderr, flush=True)
        detail = {"failed": 1}
    timing.line("calculate", "hour_totals", time.monotonic() - began, **detail)


def keep(conn, window, as_of):
    """Add up the hours of the 30 days before as_of that have no totals or stale ones, delete the
    old ones and, once a UTC day, compare the kept ones; what the timing line says."""
    cur = conn.cursor(row_factory=tuple_row)
    hours, _ = rollups.spans((as_of - timedelta(days=RAW_DAYS), as_of))
    for table in (*TABLES, MARKS):
        cur.execute(rollups.COLLECT.format(table), (hours[0],))
    stale = set()
    for hour in hours:
        mark = _mark(cur, hour, "state,runs")
        if mark is None or mark[0] != window.state(mark[1]):
            stale.add(hour)
    forget(cur, stale)
    todo = sorted(stale, reverse=True)[:FILL_HOURS]
    for hour in todo:
        write(cur, hour, window.totals(hour, _runs(cur, hour)))
    detail = {"folded": len(todo), "waiting": len(stale) - len(todo)}
    kept = [hour for hour in hours if hour not in stale]
    return detail | (_daily(cur, window, kept, as_of) if kept else {})


def _daily(cur, window, kept, as_of):
    """Compare the kept hours at the first build of a UTC day: what the timing line says of it
    ({} at a later build), the hours that differ forgotten."""
    day = as_of.date().isoformat()
    found = cur.execute(rollups.RULED, (COMPARED,)).fetchone()
    if found and found[0]["day"] == day:
        return {}
    differ = []
    for hour in kept:
        if read(cur, hour) != window.totals(hour, _runs(cur, hour)):
            differ.append(hour)
    forget(cur, differ)
    cur.execute(rollups.RULE_MARK, (COMPARED, Jsonb({"day": day})))
    detail = {"compared": len(kept), "differ": len(differ)}
    first = ",".join(hour.strftime("%Y-%m-%dT%H") for hour in differ[:SHOWN])
    return detail | ({"first": first} if differ else {})


def _runs(cur, hour):
    return [key for (key,) in cur.execute(RUNS, (hour,))]


def _mark(cur, hour, columns):
    return cur.execute(f"SELECT {columns} FROM {MARKS} WHERE hour=%s", (hour,)).fetchone()


def forget(cur, hours):
    """Delete the hours' totals and marks."""
    for table in (*TABLES, MARKS):
        cur.execute(f"DELETE FROM {table} WHERE hour=ANY(%s)", (sorted(hours),))


def write(cur, hour, totals):
    """Store an hour's Totals."""
    for (table, (_, columns)), rows in zip(
        TABLES.items(), (totals.cells, totals.countries), strict=True
    ):
        with cur.copy(f"COPY {table}(hour,{','.join(columns)}) FROM STDIN") as copy:
            for key, own in rows.items():
                own = own | ({"errors": Jsonb(dict(own["errors"]))} if "errors" in own else {})
                key = [list(k) if isinstance(k, tuple) else k for k in key]
                copy.write_row((hour, *key, *(own[c] for c in columns[len(key) :])))
    cur.execute(WRITE_MARK, (hour, *totals.mark))


def read(cur, hour):
    """An hour's stored Totals."""
    found = []
    for table, (keys, columns) in TABLES.items():
        rows, n = {}, len(keys)
        for row in cur.execute(f"SELECT {','.join(columns)} FROM {table} WHERE hour=%s", (hour,)):
            key = tuple(tuple(k) if isinstance(k, list) else k for k in row[:n])
            rows[key] = dict(zip(columns[n:], row[n:], strict=True))
        found.append(rows)
    return Totals(*found, _mark(cur, hour, ",".join(MARK)))
