"""The early-days reference and the back-test (overlap/reference.py) on the small hand-made
combination files of tests/fixtures/overlap, and the day check and `--apply` on a real database.

The files, with members net-a and net-b (the networks that limit our account):
- early: net-c has U 10,000 (6,000 alone, 3,000 with net-a, 1,000 with net-b) and V 4,000;
  net-d has U 10,000 and V 1,000; net-e (200) and net-g (U 4,000) are too small;
- the two days: net-c U 4,000 + 4,000, V 1,000 + 2,000; net-d U 5,000 + 5,000, V 1,000 + 0;
- recent: net-c old U 6,000, V 2,000 and new U 3,500, V 500; net-d old V 800 (< 1,000).
"""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from atlas.calculated import store
from atlas.cli import main
from atlas.errors import UserError
from atlas.overlap import estimate, reference
from atlas.overlap.reference import Combos, Row, age, counts, load, read_combos
from atlas.storage import connect

pytest_plugins = ["test_storage"]

FIXTURES = Path(__file__).parent / "fixtures" / "overlap"
MEMBERS = frozenset({"net-a", "net-b"})
REFERENCE = (
    "reference --group-id limit-a --kind residential --members net-a,net-b --since 2026-11-19 "
    "--early-since 2026-11-14T18:00 --early-until 2026-11-19"
).split()
# Each network's total in each per-day file (the rows whose nets contain it).
DAY_TOTALS = {
    "2026-11-15": {"net-a": 2300, "net-c": 4000, "net-d": 5000},
    "2026-11-16": {"net-b": 2000, "net-c": 5000, "net-d": 6000},
}


def run(capsys, *argv):
    code = main(["overlap", *argv])
    out = capsys.readouterr()
    return code, json.loads(out.out) if out.out else out.err


def test_the_csv_parser_reads_psql_arrays_and_empty_old_nets():
    rows = read_combos(FIXTURES / "combos-recent.csv")
    assert rows[0] == Row(frozenset({"net-d"}), frozenset({"net-d"}), 5000)
    assert Row(frozenset({"net-b", "net-d"}), frozenset({"net-d"}), 800) in rows
    assert Row(frozenset({"net-a", "net-g"}), frozenset(), 1000) in rows


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("nets,ips\n{net-a},1\n", "has no column old_nets"),
        ("nets,old_nets,ips\nnet-a,{},1\n", "line 2: nets is not a {...} array"),
        ("nets,old_nets,ips\n{net-a},{},many\n", "line 2: ips is not a whole number"),
    ],
)
def test_the_csv_parser_refuses_a_bad_file(tmp_path, content, message):
    path = tmp_path / "combos-early.csv"
    path.write_text(content)
    with pytest.raises(UserError, match=message.replace("{", r"\{").replace(".", r"\.")):
        read_combos(path)


def test_a_missing_file_is_named(tmp_path):
    shutil.copy(FIXTURES / "combos-early.csv", tmp_path)
    with pytest.raises(UserError, match="no combos-day-"):
        load(tmp_path)
    with pytest.raises(UserError, match="cannot read combos-recent.csv: FileNotFoundError"):
        load(tmp_path, days=False)


def test_counts_give_u_and_v_for_the_excluded_and_catching_networks():
    early = load(FIXTURES).early
    assert counts(early, "net-c", MEMBERS, MEMBERS) == (17000, 10000, 4000)
    # The catcher net-g alone catches; net-a's rows stay in U without counting in V.
    assert counts(early, "net-c", MEMBERS | {"net-g"}, frozenset({"net-g"})) == (17000, 12000, 2000)
    assert counts(early, "net-x", MEMBERS, MEMBERS) == (0, 0, 0)


def test_age_compares_new_and_old_addresses_and_needs_enough_old_caught():
    recent = load(FIXTURES).recent
    aged = age(recent, "net-c", MEMBERS, MEMBERS)
    assert aged.pop("age") == pytest.approx(15 / 19)
    assert aged == {"u_old": 6000, "v_old": 2000, "u_new": 3500, "v_new": 500}
    assert age(recent, "net-d", MEMBERS, MEMBERS)["age"] == 1.0  # V_old 800 < 1,000
    assert age(recent, "net-g", MEMBERS, MEMBERS)["age"] == 1.0  # no age flags


def test_age_never_raises_the_share_and_is_1_without_new_addresses():
    old = Row(frozenset({"net-c"}), frozenset({"net-c"}), 3000)
    caught_old = Row(frozenset({"net-a", "net-c"}), frozenset({"net-c"}), 1000)
    caught_new = Row(frozenset({"net-a", "net-c"}), frozenset(), 1000)
    assert age([old, caught_old, caught_new], "net-c", MEMBERS, MEMBERS)["age"] == 1.0
    assert age([old, caught_old], "net-c", MEMBERS, MEMBERS)["age"] == 1.0


def test_reference_gives_p24_plong_age_1_and_pairs_and_skips_small_networks_and_members():
    values, rows, small = reference.reference(load(FIXTURES), MEMBERS)
    pairs = {key: values[key].pop("pairs") for key in values}
    assert values == {
        "net-c": {"p24": 0.375, "plong": 0.4, "age": 1.0},
        "net-d": {"p24": 0.1, "plong": 0.1, "age": 1.0},
    }
    assert small == ["net-e", "net-g"]
    detail = {"u24": 8000, "v24": 3000, "u_long": 10000, "v_long": 4000}
    diagnostics = {"age": round(15 / 19, 6), "u_old": 6000, "v_old": 2000}
    diagnostics |= {"u_new": 3500, "v_new": 500}
    assert rows[0] == {
        "network": "net-c",
        **values["net-c"],
        "pairs": pairs["net-c"],
        **detail,
        "diagnostics": diagnostics,
    }
    # The early file: net-c 17,000, net-d 15,000, net-a 4,500, net-b 1,000 addresses. The days:
    # net-c with net-a 1,000 of 4,000 and 2,300 on the 15th, with net-b 2,000 of 5,000 and 2,000
    # on the 16th; net-d with net-a 1,000 of 5,000 and 2,300 on the 15th, none on the 16th.
    expected = {
        "net-c": {
            "net-a": (0.125, 1000 / 2300 / 2, 3000 / 17000, 3000 / 4500),
            "net-b": (0.2, 0.5, 1000 / 17000, 1.0),
        },
        "net-d": {"net-a": (0.1, 1000 / 2300 / 2, 1000 / 15000, 1000 / 4500)},
    }
    for network, members in expected.items():
        assert pairs[network].keys() == members.keys()  # net-d shares nothing with net-b
        for member, shares in members.items():
            found = tuple(pairs[network][member][key] for key in estimate.PAIR_KEYS)
            assert found == pytest.approx(shares, rel=1e-5)


def test_the_pair_shares_of_the_operators_early_file():
    """One network and one member of the operator's real early file (made-up ids), MIN_PAIR."""
    early = read_combos(FIXTURES / "pairs" / "combos-early.csv")
    shared, ours, theirs = reference.pair_shares(early, "net-a", "net-b")
    assert (shared, round(ours, 4), round(theirs, 4)) == (1_321_815, 0.6404, 0.3984)
    found = reference.pairs(Combos({"2026-11-15": early}, early, []), "net-a", frozenset({"net-b"}))
    assert (found["net-b"]["ourslong"], found["net-b"]["theirslong"]) == (0.640376, 0.39844)
    assert found["net-b"]["ours24"] == found["net-b"]["ourslong"]
    small = [Row(frozenset({"net-a", "net-b"}), frozenset(), 999)]
    assert reference.pairs(Combos({}, small, []), "net-a", frozenset({"net-b"})) == {}
    assert reference._share(1e-9) == 1e-9  # six significant digits: never 0


def test_reference_prints_the_rows_and_a_group_that_passes_the_check(capsys):
    code, report = run(capsys, *REFERENCE, "--combos", str(FIXTURES))
    assert code == 0
    assert [row["network"] for row in report["networks"]] == ["net-c", "net-d"]
    assert report["no_estimate"] == ["net-e", "net-g"]
    assert (report["day_check"], report["applied"]) == (None, False)
    group = report["group"]
    assert group["members"] == [
        {"provider": "net-a", "since": "2026-11-19T00:00:00+00:00", "until": None},
        {"provider": "net-b", "since": "2026-11-19T00:00:00+00:00", "until": None},
    ]
    early = {"since": "2026-11-14T18:00:00+00:00", "until": "2026-11-19T00:00:00+00:00"}
    assert group["early"] == early
    assert estimate.check({"version": 1, "groups": [group]}) == (group,)


def test_reference_refuses_an_early_period_after_the_limit_and_apply_without_a_database(capsys):
    argv = [*REFERENCE, "--combos", str(FIXTURES)]
    code, err = run(capsys, *argv, "--early-until", "2026-11-20")  # the last value counts
    assert code == 2 and "early ends after the earliest member's since" in err
    code, err = run(capsys, *argv, "--apply")
    assert code == 2 and "--apply needs --database-file" in err


def test_backtest_passes_within_the_error_and_fails_above_it(capsys):
    argv = ["backtest", "--combos", str(FIXTURES), "--members", "net-a,net-b", "--catcher", "net-g"]
    code, report = run(capsys, *argv, "--min-ips", "1000")
    assert code == 0 and report["failed"] == []
    net_c, net_d = report["networks"]
    shares = {"p_early": 0.166667, "age": 0.666667, "p_recent": 0.095238, "error": 0.015873}
    assert net_c == {"network": "net-c", "ips": 10500, "u_recent": 10500, **shares}
    assert (net_d["network"], net_d["error"]) == ("net-d", 0.0)
    code, report = run(capsys, *argv, "--min-ips", "1000", "--max-error", "0.01")
    assert code == 1 and report["failed"] == ["net-c"]
    code, report = run(capsys, *argv)  # the default 50,000 addresses leave no network
    assert code == 0 and report["networks"] == []
    code, err = run(capsys, *argv[:-1], "net-a")
    assert code == 2 and "the catcher net-a is one of --members" in err


@pytest.mark.parametrize(("option", "value"), [("--members", ","), ("--since", "soon")])
def test_a_bad_network_list_or_time_stops_the_command(capsys, option, value):
    with pytest.raises(SystemExit):
        main(["overlap", *REFERENCE, "--combos", str(FIXTURES), option, value])
    assert "argument " + option in capsys.readouterr().err


def test_the_day_check_reads_the_day_from_the_file_name():
    combos = Combos({"15-11-2026": []}, [], [])
    with pytest.raises(UserError, match="does not name a day"):
        reference.day_check(None, combos, "residential")


@pytest.fixture
def calculated(database):
    store.initialize(database)
    return database


def store_days(database, totals):
    with connect(database) as conn:
        conn.execute("DELETE FROM calculated_unique_ips")
        for day, networks in totals.items():
            starts = datetime.fromisoformat(day).replace(tzinfo=UTC)
            for provider, ips in networks.items():
                conn.execute(
                    "INSERT INTO calculated_unique_ips(provider,kind,period,starts,unique_ips) "
                    "VALUES (%s,'residential','day',%s,%s)",
                    (provider, starts, ips),
                )


def stored(database):
    with connect(database) as conn:
        return estimate.read(conn).groups


def test_the_day_check_allows_1_percent_and_apply_writes_the_group(calculated, capsys):
    db = ["--database-file", str(calculated), "--combos", str(FIXTURES)]
    near = {**DAY_TOTALS, "2026-11-16": {**DAY_TOTALS["2026-11-16"], "net-c": 5040}}
    store_days(calculated, near)
    code, report = run(capsys, *REFERENCE, *db)
    assert (code, report["day_check"], report["applied"]) == (0, [], False)
    assert stored(calculated) == ()
    member = {"provider": "net-x", "since": "2026-11-19T00:00:00+00:00", "until": None}
    # Another group, kept in its place: its own member, so none of limit-a's pairs.
    other = {**report["group"], "id": "limit-b", "members": [member], "reference": {}}
    with connect(calculated) as conn:
        estimate.write_limits(conn, [other, {**report["group"], "reference": {}}], apply=True)
    code, report = run(capsys, *REFERENCE, *db, "--apply")
    assert (code, report["applied"]) == (0, True)
    groups = stored(calculated)
    assert [group["id"] for group in groups] == ["limit-b", "limit-a"]
    assert groups[1]["reference"] == report["group"]["reference"] != {}


def test_the_day_check_refuses_apply_when_a_network_differs(calculated, capsys):
    db = ["--database-file", str(calculated), "--combos", str(FIXTURES)]
    off = {**DAY_TOTALS, "2026-11-16": {"net-b": 2000, "net-c": 5100}}  # net-d missing
    store_days(calculated, off)
    code, report = run(capsys, *REFERENCE, *db)
    assert code == 0
    assert report["day_check"] == [
        {"day": "2026-11-16", "network": "net-c", "file": 5000, "stored": 5100},
        {"day": "2026-11-16", "network": "net-d", "file": 6000, "stored": 0},
    ]
    code, err = run(capsys, *REFERENCE, *db, "--apply")
    assert code == 2 and "day check failed (net-c on 2026-11-16, net-d on 2026-11-16)" in err
    assert stored(calculated) == ()
    code, report = run(capsys, *REFERENCE, *db, "--apply", "--skip-day-check")
    assert (code, report["day_check"], report["applied"]) == (0, None, True)
    assert [group["id"] for group in stored(calculated)] == ["limit-a"]


def test_apply_refuses_stored_limits_that_fail_their_check(calculated, capsys):
    with connect(calculated) as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES ('overlap_limits','{\"version\": 9}'::jsonb)"
        )
    argv = [*REFERENCE, "--database-file", str(calculated), "--combos", str(FIXTURES)]
    code, err = run(capsys, *argv, "--apply", "--skip-day-check")
    assert code == 2 and "fix it with `atlas overlap set` first" in err
