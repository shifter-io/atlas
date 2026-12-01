"""The limit settings and the estimate rule (overlap/estimate.py) on hand-made numbers, and the
two settings keys read and written in a real database."""

import json
from collections import Counter
from datetime import UTC, datetime

import pytest

from atlas.overlap import estimate
from atlas.overlap.estimate import (
    LimitsError,
    Settings,
    check,
    factor,
    limited,
    outside,
    parse,
    serve,
    tally,
)
from atlas.storage import connect

pytest_plugins = ["test_storage"]

T0 = datetime(2026, 11, 20, tzinfo=UTC)
DAY = datetime(2026, 11, 21, tzinfo=UTC)
WEEK = datetime(2026, 11, 27, tzinfo=UTC)
OPEN_B = {"provider": "net-b", "since": "2026-11-20T00:00:00+00:00", "until": None}
EARLY = {"since": "2026-11-14T18:00:00+00:00", "until": "2026-11-19T00:00:00+00:00"}


def group(gid="limit-a", members=None, reference=None, kind="residential"):
    return {
        "id": gid,
        "kind": kind,
        "members": members
        or [{"provider": "net-a", "since": "2026-11-20T00:00:00+00:00", "until": None}],
        "early": dict(EARLY),
        "reference": {"net-b": {"p24": 0.5, "plong": 0.7, "age": 1.0}}
        if reference is None
        else reference,
        "computed_at": "2026-11-30T00:00:00+00:00",
        "note": "made-up",
    }


def document(*groups):
    return {"version": 1, "groups": list(groups) or [group()]}


def settings(*groups, mode="estimated"):
    return parse(mode, document(*groups))


def counted(ips=1000, outside_normal=600, outside_limited=200, exclusive=0.4):
    return {
        "exclusive_share": exclusive,
        "shared_share": 1 - exclusive,
        "ips": ips,
        "outside_normal": outside_normal,
        "outside_normal_limited": outside_limited,
        "limited": ["net-a"],
    }


def test_the_worked_example_serves_an_exclusive_share_of_0_30():
    # Amber (net-b): 1,000 addresses, 600 that no normal network saw, an early part of 0.5.
    exclusive, shared, used = serve(settings(), counted(), "net-b", "residential", T0, DAY, 24)
    assert exclusive == pytest.approx(0.30)
    assert shared == pytest.approx(0.70)
    assert used == {"factor": 0.5, "groups": ["limit-a"]}


def test_serve_never_goes_above_what_the_limited_networks_did_not_see():
    # U - V = 600 - 500 = 100 is below U * factor = 300: the share is 0.10.
    block = counted(outside_limited=500)
    exclusive, _, _ = serve(settings(), block, "net-b", "residential", T0, DAY, 24)
    assert exclusive == pytest.approx(0.10)


def test_serve_uses_plong_for_windows_over_a_day():
    exclusive, _, used = serve(settings(), counted(), "net-b", "residential", T0, WEEK, 168)
    assert used["factor"] == pytest.approx(0.3)
    assert exclusive == pytest.approx(0.18)


@pytest.mark.parametrize(
    ("chosen", "block", "provider", "since"),
    [
        (settings(mode="counted"), counted(), "net-b", T0),  # mode counted
        (settings(), counted(ips=0), "net-b", T0),  # nothing counted
        (settings(), counted(), "net-a", T0),  # the provider is limited itself
        (settings(), counted(), "net-c", T0),  # no reference for it: factor 1
        (settings(), counted(), "net-b", datetime(2026, 11, 1, tzinfo=UTC)),  # before the limit
    ],
)
def test_serve_gives_the_counted_shares(chosen, block, provider, since):
    until = since.replace(day=since.day + 1)
    assert serve(chosen, block, provider, "residential", since, until, 24) == (0.4, 0.6, None)


def test_serve_without_a_counted_block_serves_nothing():
    assert serve(settings(), None, "net-b", "residential", T0, DAY, 24) == (None, None, None)


def test_limited_gives_the_members_whose_period_overlaps_the_window():
    members = [
        {"provider": "net-a", "since": "2026-11-20T00:00:00+00:00", "until": None},
        dict(OPEN_B, provider="net-c", until="2026-11-22T00:00:00+00:00"),
    ]
    both = settings(group(members=members))
    assert limited(both, "residential", T0, DAY) == {"net-a", "net-c"}
    assert limited(both, "residential", datetime(2026, 11, 22, tzinfo=UTC), WEEK) == {"net-a"}
    assert limited(both, "residential", datetime(2026, 11, 19, tzinfo=UTC), T0) == set()
    assert limited(both, "mobile", T0, DAY) == set()


def test_factor_multiplies_the_groups_limited_in_the_window():
    second = group(
        "limit-b",
        members=[{"provider": "net-c", "since": "2026-11-22T00:00:00+00:00", "until": None}],
        reference={"net-b": {"p24": 0.2, "plong": 0.4, "age": 0.5}},
    )
    second["early"] = {"since": "2026-11-20T00:00:00+00:00", "until": "2026-11-21T00:00:00+00:00"}
    both = settings(group(), second)
    assert factor(both, "net-b", "residential", T0, DAY, 24) == (0.5, ["limit-a"])
    value, used = factor(both, "net-b", "residential", T0, WEEK, 168)
    assert value == pytest.approx(0.3 * 0.8)
    assert used == ["limit-a", "limit-b"]
    assert factor(both, "net-a", "residential", T0, WEEK, 168) == (1.0, [])
    assert factor(both, "net-b", "mobile", T0, WEEK, 168) == (1.0, [])


def test_an_empty_reference_means_no_estimate_yet():
    empty = settings(group(reference={}))
    assert factor(empty, "net-b", "residential", T0, DAY, 24) == (1.0, [])


def test_tally_counts_each_members_ips_by_the_other_members():
    rows = [
        (frozenset({"net-b"}), 400),
        (frozenset({"net-b", "net-a"}), 200),
        (frozenset({"net-b", "net-x"}), 300),
        (frozenset({"net-b", "net-a", "net-x"}), 100),
    ]
    result = tally(rows)
    assert result["net-b"] == Counter(
        {
            frozenset(): 400,
            frozenset({"net-a"}): 200,
            frozenset({"net-x"}): 300,
            frozenset({"net-a", "net-x"}): 100,
        }
    )
    assert result["net-a"] == Counter(
        {frozenset({"net-b"}): 200, frozenset({"net-b", "net-x"}): 100}
    )
    assert outside(result["net-b"], ["net-a"]) == (1000, 400, 600, 200)
    assert outside(result["net-b"], []) == (1000, 400, 400, 0)
    assert outside(Counter(), ["net-a"]) == (0, 0, 0, 0)


def test_parse_and_check_accept_a_valid_document():
    result = settings()
    assert (result.mode, result.problem) == ("estimated", None)
    assert result.groups == tuple(document()["groups"])
    assert check({"version": 1, "groups": []}) == ()
    # A value stored as a JSON string is read the same way.
    assert parse("counted", json.dumps(document())).groups == result.groups


@pytest.mark.parametrize(
    ("mode", "limits", "problem"),
    [
        ("estimated", None, "overlap_limits is not set"),
        (None, document(), "overlap_estimate is not set"),
        ("guess", document(), "overlap_estimate is not one of"),
        ("estimated", "{not json", "not valid JSON"),
        ("estimated", {"version": 2, "groups": []}, "needs version 1"),
    ],
)
def test_parse_falls_back_to_counted_and_says_why(mode, limits, problem):
    result = parse(mode, limits)
    assert result.mode == "counted"
    assert problem in result.problem


def bad(**changes):
    entry = group()
    for key, value in changes.items():
        entry[key] = value
    return entry


@pytest.mark.parametrize(
    ("groups", "message"),
    [
        ({"x": 1}, "groups is not a list"),
        (["x"], r"groups\[0\] is not an object"),
        ([bad(extra=1)], "unknown keys: extra"),
        ([bad(id="")], r"\.id is not a non-empty string"),
        ([bad(members=[])], r"\.members is empty"),
        ([bad(members=["x"])], r"members\[0\] is not an object"),
        ([bad(members=[dict(OPEN_B, provider="")])], "provider is not"),
        ([bad(members=[{"provider": "net-a", "since": "2026-11-20"}])], "has no UTC offset"),
        ([bad(members=[{"provider": "net-a", "since": 5}])], "is not an ISO time"),
        (
            [bad(members=[dict(OPEN_B, until="2026-11-19T00:00:00+00:00")])],
            "since is not before until",
        ),
        ([bad(early={"since": EARLY["since"]})], r"early\.until is not an ISO"),
        (
            [bad(early=dict(EARLY, until="2026-11-21T00:00:00+00:00"))],
            "ends after the earliest",
        ),
        ([bad(reference=[])], r"reference is not an object"),
        ([bad(reference={"net-b": {"p24": 0.5}})], "needs exactly p24, plong, age"),
        ([bad(reference={"net-b": {"p24": 1.5, "plong": 0, "age": 0}})], r"p24 is not a number"),
        ([bad(reference={"net-b": {"p24": True, "plong": 0, "age": 0}})], r"p24 is not a number"),
        ([group(), group()], "used twice"),
        ([group(), group("limit-b")], "open in two residential groups"),
    ],
)
def test_check_refuses_each_failed_rule(groups, message):
    with pytest.raises(LimitsError, match=message):
        check({"version": 1, "groups": groups})


def test_a_provider_may_be_open_in_groups_of_two_kinds():
    assert len(check(document(group(), group("limit-m", kind="mobile")))) == 2


def test_the_writers_check_first_and_write_only_with_apply(database):
    with connect(database) as conn:
        assert estimate.read(conn) == Settings(problem="overlap_limits is not set")
        assert estimate.write_mode(conn, "estimated") == {"overlap_estimate": "estimated"}
        assert estimate.write_limits(conn, [group()]) == {"overlap_limits": document()}
        assert estimate.read(conn).groups == ()
        with pytest.raises(LimitsError, match="must be one of"):
            estimate.write_mode(conn, "guess", apply=True)
        with pytest.raises(LimitsError, match="used twice"):
            estimate.write_limits(conn, [group(), group()], apply=True)
        estimate.write_mode(conn, "estimated", apply=True)
        estimate.write_limits(conn, [group()], apply=True)
        assert estimate.read(conn) == settings()
        estimate.write_mode(conn, "counted", apply=True)
        assert estimate.read(conn).mode == "counted"


def test_read_never_raises_on_stored_content(database):
    with connect(database) as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES ('overlap_estimate','\"estimated\"'),"
            "('overlap_limits','{\"version\": 1, \"groups\": [5]}')"
        )
        result = estimate.read(conn)
    assert result.mode == "counted"
    assert "is not an object" in result.problem
