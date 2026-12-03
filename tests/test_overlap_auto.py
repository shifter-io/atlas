"""The orchestrator's overlap_reference job (overlap/auto.py, OVERLAP-EST-8): when it runs, the
statement of scripts/db/overlap-combos.sql on a real database, and the reference it writes, or
the alert it raises instead, on hand-made combinations.

The hand-made combinations, with member net-l (limits our account) of group limit-2026-11-20:
- early (and its one day, 2026-11-15): net-x alone 6,000, with net-l 4,000, with net-c 2,000;
  net-c alone 20,000. net-x: U 10,000, V 4,000 (p 0.4); net-c: U 20,000, V 0.
- recent: net-c alone 100,000 (the catcher), net-x alone 50,000 and with net-c 10,000: net-x's
  recent part 1/6 equals its early part 2,000 / 12,000, so the back-test passes. FAILING moves
  20,000 of net-x's alone addresses to net-x with net-c: its recent part 0.5 fails it.
"""

from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from census_pulse_cases import product

from atlas.calculated import store
from atlas.errors import UserError
from atlas.overlap import auto, estimate
from atlas.overlap.reference import Combos, Row
from atlas.partitions import partition
from atlas.storage import connect, seed

pytest_plugins = ["test_storage"]

NOW = datetime(2026, 11, 25, 10, tzinfo=UTC)
MEMBER = {"provider": "net-l", "since": "2026-11-20T00:00:00+00:00", "until": None}
GROUP = {
    "id": "limit-2026-11-20",
    "kind": "residential",
    "members": [MEMBER],
    "early": {"since": "2026-11-14T00:00:00+00:00", "until": "2026-11-19T00:00:00+00:00"},
    "reference": {},
    "note": "opened by atlas overlap detect",
}
ALERTS = "SELECT kind,severity,message,data,dedupe_key FROM alerts ORDER BY alert_id"


def rows(spec: dict) -> list[Row]:
    return [Row(frozenset(nets.split(",")), frozenset(), ips) for nets, ips in spec.items()]


EARLY = rows({"net-x": 6000, "net-l,net-x": 4000, "net-c,net-x": 2000, "net-c": 20000})
DAY_TOTALS = {"net-x": 12000, "net-l": 4000, "net-c": 22000}
PASSING = rows({"net-c": 100_000, "net-x": 50_000, "net-c,net-x": 10_000})
FAILING = rows({"net-c": 100_000, "net-x": 30_000, "net-c,net-x": 30_000})


def combos(recent=PASSING) -> Combos:
    return Combos({"2026-11-15": EARLY}, EARLY, recent)


def D(text: str) -> date:
    return date.fromisoformat(text)


def T(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# --- the statement and the ranges -----------------------------------------------------------------


def test_the_statement_is_the_files_one_query_with_psycopg_parameters():
    query = auto.statement(auto.SQL_FILE.read_text())
    assert query.startswith("WITH net AS")
    assert ":'" not in query and "SET " not in query
    for name in ("label", "since", "until", "age_nets", "old_before"):
        assert f"%({name})s" in query


@pytest.mark.parametrize("text", ["SELECT 1; SELECT 2;", "SET x = 1;", "SELECT 5 % 2;"])
def test_a_file_without_exactly_one_plain_query_is_refused(text):
    with pytest.raises(UserError, match="does not hold exactly one query"):
        auto.statement(text)


def test_full_days_leave_out_a_partial_first_and_last_day():
    assert auto.full_days(T("2026-11-14T18:00"), T("2026-11-17T12:00")) == [
        D("2026-11-15"),
        D("2026-11-16"),
    ]
    assert auto.full_days(T("2026-11-15T00:00"), T("2026-11-17T00:00")) == [
        D("2026-11-15"),
        D("2026-11-16"),
    ]
    assert auto.full_days(T("2026-11-15T01:00"), T("2026-11-15T23:00")) == []


def test_the_recent_range_is_at_most_four_days_after_the_early_period_and_at_least_two():
    assert auto.recent_range(GROUP, D("2026-11-25")) == (T("2026-11-21"), T("2026-11-25"))
    assert auto.recent_range(GROUP, D("2026-11-22")) == (T("2026-11-19"), T("2026-11-22"))
    assert auto.recent_range(GROUP, D("2026-11-21")) == (T("2026-11-19"), T("2026-11-21"))
    assert auto.recent_range(GROUP, D("2026-11-20")) is None  # one day only: wait


def test_only_open_residential_groups_without_a_reference_and_with_a_recent_range_are_pending():
    closed = GROUP | {"id": "closed", "members": [MEMBER | {"until": "2026-11-23T00:00:00+00:00"}]}
    done = GROUP | {"id": "done", "reference": {"net-x": {"p24": 0.1, "plong": 0.1, "age": 1.0}}}
    other = GROUP | {"id": "other", "kind": "datacenter"}
    groups = [GROUP, closed, done, other]
    assert [g["id"] for g in auto.pending(groups, D("2026-11-25"))] == [GROUP["id"]]
    assert auto.pending(groups, D("2026-11-20")) == []


# --- the reference and the back-test --------------------------------------------------------------


def test_a_passing_back_test_gives_the_reference_with_age_one():
    found = auto.judge(combos(), GROUP, frozenset({"net-l"}))
    assert (found["catcher"], found["tested"]) == ("net-c", 1)
    shares = {"ours24": 0.333333, "theirs24": 1.0, "ourslong": 0.333333, "theirslong": 1.0}
    pairs = {"net-l": shares}
    assert found["reference"] == {
        "net-c": {"p24": 0.0, "plong": 0.0, "age": 1.0},
        "net-x": {"p24": 0.4, "plong": 0.4, "age": 1.0, "pairs": pairs},
    }


def test_a_failing_back_test_gives_its_failing_rows_and_no_reference():
    found = auto.judge(combos(FAILING), GROUP, frozenset({"net-l"}))
    assert "reference" not in found
    assert found["problem"] == "the back-test failed (catcher net-c)"
    [row] = found["rows"]
    assert (row["network"], row["p_early"], row["p_recent"]) == ("net-x", 0.166667, 0.5)


def test_the_catcher_is_the_largest_network_not_limited_in_any_group():
    assert auto.catcher(combos(), frozenset({"net-l"})) == "net-c"
    assert auto.catcher(combos(), frozenset({"net-l", "net-c"})) == "net-x"
    assert auto.catcher(Combos({}, [], rows({"net-a": 5, "net-b": 5})), frozenset()) == "net-a"
    assert auto.catcher(Combos({}, [], rows({"net-l": 5})), frozenset({"net-l"})) is None


@pytest.mark.parametrize(
    ("given", "problem"),
    [
        (Combos({}, rows({"net-x": 9_999}), PASSING), "no network has enough early addresses"),
        (Combos({}, EARLY, rows({"net-l": 1})), "no network to test with in the recent range"),
        (
            Combos({}, EARLY, rows({"net-c": 100_000, "net-x": 49_999})),
            "the back-test has no large network (catcher net-c)",
        ),
    ],
)
def test_nothing_to_compute_or_test_is_a_problem(given, problem):
    assert auto.judge(given, GROUP, frozenset({"net-l"}))["problem"] == problem


# --- the database ---------------------------------------------------------------------------------


@pytest.fixture
def calculated(database):
    store.initialize(database)
    return database


def prepare(database, *, totals=DAY_TOTALS, build_age=timedelta(minutes=6), groups=(GROUP,)):
    """The stored group, the day rows of 2026-11-15 and a calculate run started build_age ago,
    with the scheduler's 'skipped' rows (still running) of each later minute after it."""
    with connect(database) as conn:
        estimate.write_limits(conn, list(groups), apply=True)
        for provider, ips in totals.items():
            conn.execute(
                "INSERT INTO calculated_unique_ips(provider,kind,period,starts,unique_ips) "
                "VALUES (%s,'residential','day',%s,%s)",
                (provider, T("2026-11-15"), ips),
            )
        if build_age is not None:
            conn.execute(
                "INSERT INTO job_runs(job,started_at,status) VALUES ('calculate',%s,'running')",
                (NOW - build_age,),
            )
            for minutes in range(int(build_age.total_seconds() // 60)):
                conn.execute(
                    "INSERT INTO job_runs(job,started_at,finished_at,status,error) "
                    "VALUES ('calculate',%s,%s,'skipped','still running')",
                    (NOW - timedelta(minutes=minutes), NOW - timedelta(minutes=minutes)),
                )


def stored(database) -> dict:
    with connect(database) as conn:
        return {g["id"]: g for g in estimate.read(conn).groups}


def alerts(database) -> list:
    with connect(database) as conn:
        return conn.execute(ALERTS).fetchall()


@pytest.fixture
def reads(monkeypatch):
    """auto.read returns the hand-made combinations; each call's connection is kept."""
    found = {"recent": PASSING, "connections": [], "hook": None}

    def read(conn, query, group, recent):
        found["connections"].append(conn)
        found["range"] = recent
        if found["hook"]:
            found["hook"](conn)
        return combos(found["recent"])

    monkeypatch.setattr(auto, "read", read)
    return found


def test_the_job_writes_the_reference_and_raises_no_alert(calculated, reads):
    prepare(calculated)
    assert auto.run(calculated, NOW) == {"groups": [{"group": GROUP["id"], "written": True}]}
    group = stored(calculated)[GROUP["id"]]
    assert group == GROUP | {"reference": group["reference"], "computed_at": NOW.isoformat()}
    assert group["reference"]["net-x"]["plong"] == 0.4
    assert reads["range"] == (T("2026-11-21"), T("2026-11-25"))
    assert alerts(calculated) == []


def test_the_reads_run_on_a_read_only_session(calculated, reads):
    prepare(calculated)
    errors = []

    def write(conn):
        try:
            conn.execute("INSERT INTO settings(key,value) VALUES ('x','1')")
        except psycopg.errors.ReadOnlySqlTransaction as exc:
            errors.append(exc)

    reads["hook"] = write
    auto.run(calculated, NOW)
    assert len(errors) == 1 and reads["connections"][0].closed


def test_a_failed_back_test_writes_nothing_and_raises_one_major_alert(calculated, reads):
    prepare(calculated)
    reads["recent"] = FAILING
    [result] = auto.run(calculated, NOW)["groups"]
    assert result == {
        "group": GROUP["id"],
        "written": False,
        "problem": "the back-test failed (catcher net-c)",
    }
    assert stored(calculated)[GROUP["id"]] == GROUP
    [(kind, severity, message, data, key)] = alerts(calculated)
    assert (kind, severity) == ("overlap_reference", "major")
    assert key == "overlap_reference-" + GROUP["id"]
    assert message.startswith(f"no reference written for group {GROUP['id']}: the back-test")
    assert [row["network"] for row in data["rows"]] == ["net-x"]


def test_a_failed_day_check_writes_nothing(calculated, reads):
    prepare(calculated, totals=DAY_TOTALS | {"net-x": 12200})
    [result] = auto.run(calculated, NOW)["groups"]
    assert (result["written"], result["problem"]) == (False, "the day check failed")
    assert stored(calculated)[GROUP["id"]] == GROUP
    [alert] = alerts(calculated)
    assert alert[3]["rows"] == [
        {"day": "2026-11-15", "network": "net-x", "file": 12000, "stored": 12200}
    ]


def test_a_group_changed_during_the_reads_is_not_overwritten(calculated, reads):
    prepare(calculated)
    changed = GROUP | {"note": "changed by the operator"}

    def change(_conn):
        with connect(calculated) as conn:
            estimate.write_limits(conn, [changed], apply=True)

    reads["hook"] = change
    [result] = auto.run(calculated, NOW)["groups"]
    assert result["problem"] == "the group changed during the run"
    assert stored(calculated)[GROUP["id"]] == changed


def test_a_statement_timeout_stops_the_run_with_nothing_written(calculated, monkeypatch):
    second = GROUP | {"id": "limit-2026-11-21", "members": [MEMBER | {"provider": "net-m"}]}
    prepare(calculated, groups=(GROUP, second))

    def read(conn, query, group, recent):
        raise auto.StatementTimeout("the early statement ran past 10min")

    monkeypatch.setattr(auto, "read", read)
    assert auto.run(calculated, NOW)["groups"] == [
        {"group": GROUP["id"], "written": False, "problem": "the early statement ran past 10min"}
    ]
    assert stored(calculated)[GROUP["id"]] == GROUP
    assert [a[4] for a in alerts(calculated)] == ["overlap_reference-" + GROUP["id"]]


@pytest.mark.parametrize(
    ("now", "build_age", "tried", "reason"),
    [
        (NOW.replace(hour=1, minute=59), timedelta(minutes=6), None, "outside 02:00-22:00 UTC"),
        (NOW.replace(hour=22), timedelta(minutes=6), None, "outside 02:00-22:00 UTC"),
        (NOW, timedelta(minutes=4), None, "no build running for 5 minutes"),
        (NOW, None, None, "no build running for 5 minutes"),
        (NOW, timedelta(minutes=6), ("ok", NOW.replace(hour=2)), "already tried today"),
        (NOW, timedelta(minutes=6), ("failed", NOW.replace(hour=2)), "already tried today"),
    ],
)
def test_a_fire_outside_its_window_or_without_a_long_build_or_tried_today_skips(
    calculated, reads, now, build_age, tried, reason
):
    prepare(calculated, build_age=build_age)
    if tried:
        with connect(calculated) as conn:
            conn.execute(
                "INSERT INTO job_runs(job,started_at,status) VALUES ('overlap_reference',%s,%s)",
                (tried[1], tried[0]),
            )
    assert auto.run(calculated, now) == {"skipped": reason}
    assert reads["connections"] == [] and stored(calculated)[GROUP["id"]] == GROUP


def test_a_skipped_fire_or_yesterdays_try_does_not_count_and_a_finished_build_waits(
    calculated, reads
):
    prepare(calculated)
    with connect(calculated) as conn:
        for at, status in ((NOW - timedelta(days=1), "ok"), (NOW.replace(hour=3), "skipped")):
            conn.execute(
                "INSERT INTO job_runs(job,started_at,status) VALUES ('overlap_reference',%s,%s)",
                (at, status),
            )
        conn.execute(
            "UPDATE job_runs SET status='ok',finished_at=%s WHERE job='calculate' "
            "AND status='running'",
            (NOW - timedelta(minutes=1),),
        )
    assert auto.run(calculated, NOW) == {"skipped": "no build running for 5 minutes"}
    with connect(calculated) as conn:
        conn.execute(
            "UPDATE job_runs SET status='running',finished_at=NULL WHERE job='calculate' "
            "AND status='ok'"
        )
    assert auto.run(calculated, NOW)["groups"][0]["written"] is True


async def test_the_job_skips_without_a_group_waiting(calculated):
    assert await auto.job(str(calculated), now=NOW) == {"skipped": "no group waits for a reference"}


# --- the statement on a real database -------------------------------------------------------------


class Observations:
    """Residential runs of a network, each with its addresses in one 5-minute bucket."""

    def __init__(self, conn):
        self.conn, self.ips = conn, {}

    def add(self, provider: str, at: datetime, addresses: list[int]) -> None:
        conn, product_id = self.conn, product(self.conn, provider)
        pool = conn.execute(
            "INSERT INTO pool_stats(product_id,pool_hash,target_id,requested_country) "
            "VALUES (%s,gen_random_uuid()::text,'generic_http','de') RETURNING pool_id",
            (product_id,),
        ).fetchone()[0]
        scope = conn.execute(
            "INSERT INTO scope_stats(pool_id,product_id,target,scope_hash,concurrency,"
            "timeout_seconds) VALUES (%s,%s,'generic_http',gen_random_uuid()::text,1,10) "
            "RETURNING scope_id",
            (pool, product_id),
        ).fetchone()[0]
        run_key = conn.execute(
            "INSERT INTO test_runs(run_id,scope_id,started_at,finished_at,status,summary_sha256,"
            "summary) VALUES (gen_random_uuid(),%s,%s,%s,'completed','0','{}') RETURNING run_key",
            (scope, at, at + timedelta(minutes=5)),
        ).fetchone()[0]
        partition(conn, "ip_observations", at)
        for n in addresses:
            conn.execute(
                "INSERT INTO ip_observations VALUES (%s,%s,%s,1,%s,%s)",
                (at, run_key, self.ip(n), at, at),
            )

    def ip(self, n: int) -> int:
        if n not in self.ips:
            self.ips[n] = self.conn.execute(
                "INSERT INTO ip_addresses(ip) VALUES (%s) RETURNING ip_id", (f"198.51.100.{n}",)
            ).fetchone()[0]
        return self.ips[n]


def test_the_statement_reads_each_day_the_early_period_and_the_recent_range(database):
    seed(database)
    early = {"since": "2026-11-14T18:00:00+00:00", "until": "2026-11-17T00:00:00+00:00"}
    group = GROUP | {"early": early}
    with connect(database) as conn:
        seen = Observations(conn)
        seen.add("net-x", T("2026-11-14T20:00"), [1])  # in the early period, in no full day
        seen.add("net-x", T("2026-11-15T10:00"), [1, 2])
        seen.add("net-l", T("2026-11-15T10:05"), [2])
        seen.add("net-c", T("2026-11-16T10:00"), [3])
        seen.add("net-x", T("2026-11-18T10:00"), [4])
        seen.add("net-c", T("2026-11-18T10:00"), [4])
        seen.add("net-c", T("2026-11-20T10:00"), [5])  # today: after the recent range
    query = auto.statement(auto.SQL_FILE.read_text())
    recent = auto.recent_range(group, D("2026-11-20"))
    assert recent == (T("2026-11-17"), T("2026-11-20"))
    with connect(database, "default_transaction_read_only=on") as conn:
        conn.autocommit = True
        found = auto.read(conn, query, group, recent)
    assert {day: set(r) for day, r in found.days.items()} == {
        "2026-11-15": set(rows({"net-x": 1, "net-l,net-x": 1})),
        "2026-11-16": set(rows({"net-c": 1})),
    }
    assert set(found.early) == set(rows({"net-x": 1, "net-l,net-x": 1, "net-c": 1}))
    assert found.recent == rows({"net-c,net-x": 1})


def test_a_statement_past_its_timeout_raises_statement_timeout(database):
    with connect(database, "statement_timeout=1") as conn, pytest.raises(auto.StatementTimeout):
        auto.combos(conn, "SELECT pg_sleep(1)", "early", T("2026-11-15"), T("2026-11-16"))
