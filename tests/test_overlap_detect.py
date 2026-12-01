"""The daily mark of a network that limits our account (overlap/detect.py): the rule on hand-made
days, the replay of an anonymised day series of 15-30 Nov, and the command and the orchestrator
job on a real database."""

import csv
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

from atlas.cli import main
from atlas.overlap import detect, estimate
from atlas.storage import connect

pytest_plugins = ["test_storage", "calculated_template"]

FIXTURE = Path(__file__).parent / "fixtures/overlap/days-2026-11.csv"
D = date.fromisoformat
ONE = timedelta(days=1)
NORMAL, LOW = (1000, 100), (100, 10)
ALERTS = "SELECT kind,severity,message,data,dedupe_key,occurrences FROM alerts ORDER BY alert_id"


@pytest.fixture
def database(calculated_database):
    return calculated_database


def series() -> dict:
    """The fixture's days as read_history() gives them: a day without a distinct row is left out,
    one without a build of the evening has new None."""
    history: dict = {}
    with FIXTURE.open() as stream:
        for row in csv.DictReader(stream):
            if row["distinct"]:
                new = int(row["new"]) if row["new"] else None
                history.setdefault(row["network"], {})[D(row["day"])] = (int(row["distinct"]), new)
    return history


def days(start: date, values: list) -> dict:
    """Consecutive days from start; None leaves a day out."""
    return {start + n * ONE: v for n, v in enumerate(values) if v is not None}


def opened_groups(history: dict, day: date, groups=()) -> tuple[list[dict], list[tuple]]:
    groups, alerts, _, _ = detect.change(groups, detect.judge(history, groups, day))
    return groups, alerts


# --- the rule ------------------------------------------------------------------------------------


def test_the_november_replay_opens_exactly_the_two_limited_networks_on_the_22nd():
    replayed = detect.simulate(series(), D("2026-11-15"), D("2026-11-30"))
    opened = [
        (d["day"], o["provider"], o["since"], o["group"]) for d in replayed for o in d["open"]
    ]
    assert opened == [
        ("2026-11-22", "net-c", "2026-11-20", "limit-2026-11-20"),
        ("2026-11-22", "net-k", "2026-11-20", "limit-2026-11-20"),
    ]
    assert [d["close"] for d in replayed] == [[]] * 16


def test_the_series_has_a_single_one_percent_day_and_days_without_data():
    """What the replay above proves: net-o's paused day and net-f's missing days open nothing."""
    history = series()
    assert history["net-o"][D("2026-11-18")][0] < 0.02 * history["net-o"][D("2026-11-17")][0]
    assert {D("2026-11-25"), D("2026-11-26")}.isdisjoint(history["net-f"])
    report = detect.judge(history, (), D("2026-11-20"))
    assert report["net-o"]["decision"] is None
    assert report["net-c"]["decision"] is None  # low from the 20th: one day of three
    assert report["net-c"]["distinct"] < detect.DAY_LOW and report["net-c"]["new"] < detect.NEW_LOW


def test_a_single_low_day_opens_nothing():
    history = {"net-x": days(D("2026-11-01"), [NORMAL] * 10 + [(10, 1)] + [NORMAL] * 3)}
    for n in range(10, 14):
        report = detect.judge(history, (), D("2026-11-01") + n * ONE)
        assert report["net-x"]["decision"] is None


def test_days_not_measured_neither_count_nor_break_a_run():
    """11-12 has no row and 11-14 no new addresses: the run is 11-11, 11-13 and 11-15."""
    values = [NORMAL] * 10 + [LOW, None, LOW, (100, None), LOW]
    history = {"net-x": days(D("2026-11-01"), values)}
    assert detect.judge(history, (), D("2026-11-13"))["net-x"]["decision"] is None
    assert detect.judge(history, (), D("2026-11-14"))["net-x"] == {"skipped": "not measured"}
    assert detect.judge(history, (), D("2026-11-12"))["net-x"] == {"skipped": "not measured"}
    report = detect.judge(history, (), D("2026-11-15"))["net-x"]
    assert report == {"distinct": 0.1, "new": 0.1, "decision": "open", "since": "2026-11-11"}


def test_a_low_distinct_with_normal_new_addresses_is_not_low():
    history = {"net-x": days(D("2026-11-01"), [NORMAL] * 10 + [(100, 50)] * 3)}
    assert detect.judge(history, (), D("2026-11-13"))["net-x"]["decision"] is None


def test_fewer_than_three_normal_days_give_no_decision():
    history = {"net-x": days(D("2026-11-01"), [NORMAL, NORMAL, LOW, LOW, LOW])}
    assert detect.judge(history, (), D("2026-11-05"))["net-x"] == {"skipped": "no normal level"}


def test_the_normal_level_is_the_mean_of_the_seven_best_days_outside_own_periods():
    values = [(n * 100, n * 10) for n in range(1, 11)]  # 11-01: 100 ... 11-10: 1000
    history = days(D("2026-11-01"), values)
    assert detect.level(history, [], D("2026-11-11")) == (700.0, 70.0)  # 1000 ... 400
    own = [(D("2026-11-08"), D("2026-11-10"))]  # 800 and 900 left out: 1000, 700 ... 200
    assert detect.level(history, own, D("2026-11-11")) == pytest.approx((3700 / 7, 370 / 7))
    assert detect.level(history, [], D("2026-11-03")) is None
    assert detect.level(days(D("2026-11-01"), [(0, 0)] * 3), [], D("2026-11-04")) is None


def test_two_networks_with_the_same_since_share_one_new_group_and_one_alert():
    history = {
        name: days(D("2026-11-01"), [NORMAL] * 10 + [LOW] * 3) for name in ("net-y", "net-x")
    }
    groups, alerts = opened_groups(history, D("2026-11-13"))
    member = {"since": "2026-11-11T00:00:00+00:00", "until": None}
    assert groups == [
        {
            "id": "limit-2026-11-11",
            "kind": "residential",
            "members": [{"provider": p} | member for p in ("net-x", "net-y")],
            "early": {"since": "2026-11-05T00:00:00+00:00", "until": "2026-11-10T00:00:00+00:00"},
            "reference": {},
            "note": "opened by atlas overlap detect",
        }
    ]
    assert estimate.check({"version": 1, "groups": groups}) == tuple(groups)
    [(kind, severity, message, data, key)] = alerts
    assert (kind, severity, key) == ("overlap_limited", "major", "overlap-limit-limit-2026-11-11")
    assert message.startswith("net-x, net-y limit our account since 2026-11-11")
    providers = ["net-x", "net-y"]
    assert data.obj == {"group": "limit-2026-11-11", "providers": providers, "since": "2026-11-11"}


def test_an_existing_group_of_that_since_gains_the_member():
    history = {"net-x": days(D("2026-11-01"), [NORMAL] * 10 + [LOW] * 3)}
    operator = {
        "id": "limit-2026-11-11",
        "kind": "residential",
        "members": [{"provider": "net-a", "since": "2026-11-11T00:00:00+00:00", "until": None}],
        "early": {"since": "2026-11-04T18:00:00+00:00", "until": "2026-11-10T00:00:00+00:00"},
        "reference": {"net-b": {"p24": 0.1, "plong": 0.2, "age": 1.0}},
    }
    groups, alerts = opened_groups(history, D("2026-11-13"), [operator])
    assert [g["id"] for g in groups] == ["limit-2026-11-11"]
    assert [m["provider"] for m in groups[0]["members"]] == ["net-a", "net-x"]
    assert groups[0]["reference"] == operator["reference"]
    assert [a[4] for a in alerts] == ["overlap-limit-limit-2026-11-11"]
    other_kind = operator | {"kind": "mobile"}
    groups, _ = opened_groups(history, D("2026-11-13"), [other_kind])
    assert [g["id"] for g in groups] == ["limit-2026-11-11", "limit-residential-2026-11-11"]


def test_a_limited_member_closes_after_three_measured_days_back_at_sixty_percent():
    """The normal level before since reads the distinct rows alone: the days before it have no
    new addresses (their builds are gone)."""
    before = [(1000, None)] * 10
    values = before + [LOW] * 5 + [(700, 5), (650, 5), None, (600, 5), (590, 5)]
    history = {"net-x": days(D("2026-11-01"), values)}
    groups, _ = opened_groups(
        {"net-x": days(D("2026-11-01"), [NORMAL] * 10 + [LOW] * 3)}, D("2026-11-13")
    )
    assert detect.judge(history, groups, D("2026-11-17"))["net-x"]["decision"] is None
    report = detect.judge(history, groups, D("2026-11-19"))
    assert report["net-x"] == {
        "distinct": 0.6,
        "limited_since": "2026-11-11",
        "decision": "close",
        "until": "2026-11-16",
    }
    groups, alerts, _, closed = detect.change(groups, report)
    assert groups[0]["members"][0]["until"] == "2026-11-16T00:00:00+00:00"
    assert closed == [{"provider": "net-x", "group": "limit-2026-11-11", "until": "2026-11-16"}]
    [(kind, severity, message, _, key)] = alerts
    assert (kind, severity) == ("overlap_limited", "info")
    assert message == "net-x no longer limits our account from 2026-11-16 (group limit-2026-11-11)"
    assert key == "overlap-limit-limit-2026-11-11-net-x-until-2026-11-16"
    late = detect.judge(history, [_reopened(groups[0])], D("2026-11-20"))
    assert late["net-x"]["decision"] is None  # 11-20 at 590 ends the run below 60%


def _reopened(group: dict) -> dict:
    return group | {"members": [m | {"until": None} for m in group["members"]]}


# --- the database ---------------------------------------------------------------------------------


def seed(conn, history: dict) -> None:
    """Each day's distinct rows, and one published build at 23:10 with the day's new addresses."""
    conn.execute("INSERT INTO methodologies VALUES ('m',%s,now())", (Jsonb({}),))
    by_day: dict = {}
    for provider, values in history.items():
        for day, (distinct, new) in values.items():
            starts = datetime.combine(day, time(), UTC)
            conn.execute(
                "INSERT INTO calculated_unique_ips(provider,kind,period,starts,unique_ips,complete)"
                " VALUES (%s,'residential','day',%s,%s,true)",
                (provider, starts, distinct),
            )
            if new is not None:
                by_day.setdefault(day, []).append(network(provider, new))
    for day, networks in by_day.items():
        build(conn, datetime.combine(day, time(23, 10), UTC), networks)


def network(provider: str, new: int) -> dict:
    windows = {"24h": {"pool": {"new_ips": new}}}
    return {"provider": provider, "kind": "residential", "windows": windows}


def build(conn, as_of: datetime, networks: list, published: bool = True) -> None:
    build_id = conn.execute(
        "INSERT INTO calculation_builds(methodology_id,as_of,input_hash,published) "
        "VALUES ('m',%s,%s,%s) RETURNING build_id",
        (as_of, as_of.isoformat(), published),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO calculated_snapshots(build_id,content_hash,payload) VALUES (%s,'h',%s)",
        (build_id, Jsonb({"networks": networks})),
    )


def run(capsys, *argv):
    code = main(["overlap", "detect", *argv])
    out = capsys.readouterr()
    return code, json.loads(out.out) if code == 0 else out.err


def test_read_history_takes_the_newest_published_evening_build_and_drops_gap_days(database):
    day, other = D("2026-11-20"), D("2026-11-21")
    with connect(database) as conn:
        seed(conn, {"net-x": {day: (900, None), other: (800, None)}})
        build(conn, datetime(2026, 11, 20, 19, tzinfo=UTC), [network("net-x", 1)])
        build(conn, datetime(2026, 11, 20, 21, tzinfo=UTC), [network("net-x", 50)])
        build(conn, datetime(2026, 11, 20, 23, tzinfo=UTC), [network("net-x", 2)], published=False)
        build(conn, datetime(2026, 11, 21, 19, tzinfo=UTC), [network("net-x", 3)])
        conn.execute("INSERT INTO providers VALUES ('net-x')")
        conn.execute("INSERT INTO products(provider,name) VALUES ('net-x','residential')")
        hours = [datetime.combine(day, time(n), UTC) for n in range(5)]  # 5: still measured
        hours += [datetime.combine(other, time(n), UTC) for n in range(6)]  # 6: not measured
        for hour in hours:
            conn.execute(
                "INSERT INTO not_measured_hours(product_id,hour,reason) "
                "SELECT product_id,%s,'test' FROM products WHERE provider='net-x'",
                (hour,),
            )
        assert detect.read_history(conn, day, other) == {"net-x": {day: (900, 50)}}


def test_the_command_prints_and_writes_only_with_apply_and_never_twice(database, capsys):
    with connect(database) as conn:
        seed(conn, series())
    argv = ("--database-file", str(database), "--day", "2026-11-22")
    code, preview = run(capsys, *argv)
    assert code == 0, preview
    assert preview["applied"] is False
    assert [o["provider"] for o in preview["opened"]] == ["net-c", "net-k"]
    assert preview["networks"]["net-c"]["decision"] == "open"
    assert preview["networks"]["net-a"]["decision"] is None
    with connect(database) as conn:
        assert estimate.read(conn).groups == ()
        assert conn.execute(ALERTS).fetchall() == []
    code, done = run(capsys, *argv, "--apply")
    assert (code, done["applied"], done["open_groups"]) == (0, True, ["limit-2026-11-20"])
    code, again = run(capsys, *argv, "--apply")
    assert (code, again["opened"], again["applied"]) == (0, [], False)
    with connect(database) as conn:
        [group] = estimate.read(conn).groups
        alerts = conn.execute(ALERTS).fetchall()
    assert [m["provider"] for m in group["members"]] == ["net-c", "net-k"]
    assert [(a[0], a[1], a[4], a[5]) for a in alerts] == [
        ("overlap_limited", "major", "overlap-limit-limit-2026-11-20", 1)
    ]


def test_the_operators_group_is_recognised(database, capsys):
    operator = {
        "id": "limit-2026-11-20",
        "kind": "residential",
        "members": [
            {"provider": p, "since": "2026-11-20T00:00:00+00:00", "until": None}
            for p in ("net-c", "net-k")
        ],
        "early": {"since": "2026-11-14T18:00:00+00:00", "until": "2026-11-19T00:00:00+00:00"},
        "reference": {},
    }
    with connect(database) as conn:
        seed(conn, series())
        estimate.write_limits(conn, [operator], apply=True)
    code, done = run(capsys, "--database-file", str(database), "--day", "2026-11-22", "--apply")
    assert (code, done["opened"], done["closed"], done["applied"]) == (0, [], [], False)
    assert done["networks"]["net-c"]["limited_since"] == "2026-11-20"
    with connect(database) as conn:
        assert estimate.read(conn).groups == (operator,)
        assert conn.execute(ALERTS).fetchall() == []


def test_the_replay_reads_only(database, capsys):
    with connect(database) as conn:
        seed(conn, series())
    replay = ("--database-file", str(database), "--replay")
    code, replayed = run(capsys, *replay, "2026-11-15", "2026-11-30")
    assert code == 0, replayed
    assert {d["day"]: [o["provider"] for o in d["open"]] for d in replayed if d["open"]} == {
        "2026-11-22": ["net-c", "net-k"]
    }
    with connect(database) as conn:
        assert estimate.read(conn).groups == ()
    for argv in (("--apply",), ("--day", "2026-11-22")):
        code, err = run(capsys, *replay, "2026-11-15", "2026-11-30", *argv)
        assert code == 2 and "--replay only reads" in err
    code, err = run(capsys, *replay, "2026-11-30", "2026-11-15")
    assert code == 2 and "after TO" in err


def test_a_stored_value_that_fails_its_check_is_never_overwritten(database):
    bad = {"version": 1, "groups": [{"id": "x"}]}
    with connect(database) as conn:
        seed(conn, series())
        conn.execute("INSERT INTO settings(key,value) VALUES ('overlap_limits',%s)", (Jsonb(bad),))
        found = detect.detect(conn, D("2026-11-22"), apply=True)
        stored = conn.execute("SELECT value FROM settings WHERE key='overlap_limits'").fetchone()[0]
    assert found["applied"] is False and found["skipped"]["*"].startswith("overlap_limits:")
    assert stored == bad


async def test_the_job_judges_yesterday_and_applies_it(database):
    with connect(database) as conn:
        seed(conn, series())
    found = await detect.job(str(database), now=datetime(2026, 11, 23, 0, 50, tzinfo=UTC))
    assert set(found) == {"opened", "closed", "open_groups", "skipped"}
    assert [o["provider"] for o in found["opened"]] == ["net-c", "net-k"]
    assert found["open_groups"] == ["limit-2026-11-20"]
    with connect(database) as conn:
        assert [g["id"] for g in estimate.read(conn).groups] == ["limit-2026-11-20"]
