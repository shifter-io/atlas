"""CALC-TIME-1 (#1613): the read, build, store and prune steps of a build print the time of their
parts, one line each however many groups the build has, and one line for its windows; a build that
prints none gives the same payload and the same calculated rows."""

import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from calculated_cases import lenient_policy
from test_calc_parallel_reads import rows
from test_calculated_hourly_reads import HOUR, floor_hour
from test_calculated_incremental import history, without

from atlas import timing
from atlas.calculated import parallel_measure, store, window_line
from atlas.calculated.calculator import calculate
from atlas.orchestrator.control import write_settings
from atlas.providers.credentials import read_credentials
from atlas.storage import connect

pytest_plugins = ["test_storage"]

LINE = re.compile(r"timing: calculate (\S+) ([\d.]+) s(.*)")
# Each step's parts, one after another, and the lines inside a part.
PARTS = {
    "read": "scheduled runs buckets releases signatures hits stale slices points carried "
    "fingerprint",
    "build": "group measure fleet targets cohorts networks",
    "store": "estimates groups merge heads ranks attach parts fill",
    "prune": "lists",
}
INSIDE = {"build_lists": "build_measure", "build_kinds": "build_cohorts", "windows": "read"}
MADE = "SELECT count(*) FROM calculated_lists WHERE created_build=%s AND cohort<>'network'"
KINDS = ("hit", "missed", "carried")


def shown(err):
    """[(name, seconds, {field: value})] of the calculation's timing lines in err."""
    found = [LINE.fullmatch(line).groups() for line in timing.lines(err)]
    return [(n, float(s), dict(f.split("=") for f in rest.split())) for n, s, rest in found]


@pytest.mark.asyncio
@pytest.mark.parametrize("workers", [1, 3])
async def test_each_part_of_a_build_prints_one_line_and_changes_nothing(
    workers, database, databases, tmp_path, monkeypatch, capsys
):
    end = floor_hour(datetime.now(UTC)) + HOUR
    await history(database, tmp_path, end)
    with connect(database) as conn:
        write_settings(conn, {"calculate.workers": workers})
    silent = databases(template=read_credentials(database, "postgres")["dbname"])
    policy = lenient_policy(tmp_path)
    monkeypatch.setattr(parallel_measure.Measure, "FORK", False)
    for as_of in (end - HOUR, end):
        capsys.readouterr()
        a = calculate(database, policy, as_of=as_of, mode="incremental", publish=True)
        found = shown(capsys.readouterr().err)
        with monkeypatch.context() as patch:
            patch.setattr(timing, "line", lambda *args, **detail: None)
            b = calculate(silent, policy, as_of=as_of, mode="incremental", publish=True)
        assert timing.lines(capsys.readouterr().err) == []
        a, b = store.read(database, a["snapshot_id"]), store.read(silent, b["snapshot_id"])
        assert json.dumps(without(a)) == json.dumps(without(b))
        one, other = rows(database), rows(silent)
        assert [t for t in one if one[t] != other[t]] == []

        names, seconds = Counter(n for n, *_ in found), {n: s for n, s, _ in found}
        fields = {n: f for n, _, f in found}
        for step, parts in PARTS.items():
            parts = [f"{step}_{part}" for part in parts.split()]
            assert [names[p] for p in parts] == [1] * len(parts), names
            # They follow one another inside the step (each line rounds to 1 ms).
            assert sum(seconds[p] for p in parts) <= seconds[step] + 0.001 * len(parts)
        for part, whole in INSIDE.items():
            assert names[part] == 1 and seconds[part] <= seconds[whole] + 0.001
        with connect(database) as conn:
            made = conn.execute(MADE, (int(a["snapshot_id"]),)).fetchone()[0]
        assert int(fields["build_lists"]["lists"]) == made > 0
        windows = {k: int(v) for k, v in fields["windows"].items()}
        groups = [sum(windows[f"{k}_{w}"] for k in KINDS) for w in ("24h", "7d", "30d")]
        assert groups == [len(a["products"])] * 3
        assert 0 < windows["rows_24h"] <= windows["rows_7d"] <= windows["rows_30d"]
    assert windows["hit_30d"] > 0  # the second build reuses the first one's lists


def test_the_windows_line_counts_each_window_length(capsys):
    """A carried window is in the source's missed ones (its figures are counted), but the line
    counts it once; a bucket row at a window's start is one of its rows."""
    as_of = datetime(2026, 12, 30, 12, tzinfo=UTC)
    source = SimpleNamespace(
        as_of=as_of,
        hits={("a", 24): {}, ("a", 168): {}, ("b", 24): {}},
        missed={"a": [720], "pulse": [24, 168, 720]},
        carried={("pulse", 168): {}, ("pulse", 720): {}},
    )
    ages = (720, 700, 168, 100, 24, 23, 1)
    buckets = [{"bucket_start": as_of - timedelta(hours=h)} for h in ages]
    window_line.show(source, buckets, [720, 24, 168])
    [(name, _, fields)] = shown(capsys.readouterr().err)
    assert name == "windows"
    assert " ".join(f"{k}={v}" for k, v in fields.items()) == (
        "hit_24h=2 missed_24h=1 carried_24h=0 rows_24h=3 "
        "hit_7d=1 missed_7d=0 carried_7d=1 rows_7d=5 "
        "hit_30d=0 missed_30d=1 carried_30d=1 rows_30d=7"
    )
