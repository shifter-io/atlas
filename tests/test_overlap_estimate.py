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
    serve_pairs,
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


ENTRY = {"p24": 0.5, "plong": 0.7, "age": 1.0}
PAIR = {"ours24": 0.6, "theirs24": 0.5, "ourslong": 0.64, "theirslong": 0.4}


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
        ([bad(reference={"net-b": {**ENTRY, "pairs": []}})], r"pairs is not an object"),
        ([bad(reference={"net-b": {**ENTRY, "pairs": {"net-x": PAIR}}})], "net-x is not a member"),
        ([bad(reference={"net-b": {**ENTRY, "pairs": {"net-a": {}}}})], "needs exactly ours24"),
        (
            [bad(reference={"net-b": {**ENTRY, "pairs": {"net-a": PAIR | {"ourslong": 2}}}})],
            "ourslong is not a number",
        ),
        (
            [bad(reference={"net-b": {**ENTRY, "pairs": {"net-a": PAIR | {"ours24": 0}}}})],
            "ours24 and theirs24 differ on 0",
        ),
        ([bad(reference={"net-a": {**ENTRY, "pairs": {"net-a": PAIR}}})], "is a member and has"),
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


# serve_pairs (OVERLAP-EST-10): net-a limits our account from T0; net-b (1,000 IPs) and net-a
# (400 IPs) shared 100 IPs in the window; the early days measured 60% of net-b's addresses in
# net-a and 50% of net-a's in net-b (64% and 40% over the whole early period).
WINDOW = (T0, DAY, 24)
PRODUCTS = {"net-a": ("prod-a", 400), "net-b": ("prod-b", 1000), "net-c": ("prod-c", 300)}


def pair_settings(mode="estimated", members=None, pairs=None):
    reference = {"net-b": {**ENTRY, "pairs": pairs or {"net-a": PAIR}}}
    return settings(group(members=members, reference=reference), mode=mode)


def peer(provider, shared, ours, theirs):
    product = PRODUCTS[provider][0]
    return {"provider": provider, "product_id": product, "shared_ips": shared, "ips_ours": ours} | {
        "ips_theirs": theirs
    }


B_ROWS = [peer("net-a", 100, 1000, 400), peer("net-c", 50, 1000, 300)]
A_ROWS = [peer("net-b", 100, 400, 1000), peer("net-c", 10, 400, 300)]


def shares(row):
    return row["shared_ips"] / row["ips_ours"], row["shared_ips"] / row["ips_theirs"]


def by_provider(rows):
    return {row["provider"]: row for row in rows}


@pytest.mark.parametrize(
    ("period", "ours", "theirs"), [(WINDOW, 0.6, 0.5), ((T0, WEEK, 168), 0.64, 0.4)]
)
def test_the_two_sides_of_a_pair_read_the_same_served_shares(period, ours, theirs):
    chosen = pair_settings()
    b = by_provider(serve_pairs(chosen, B_ROWS, "net-b", "residential", period, 1000, PRODUCTS))
    a = by_provider(serve_pairs(chosen, A_ROWS, "net-a", "residential", period, 400, PRODUCTS))
    assert b["net-a"]["shared_ips"] == round(ours * 1000) and shares(b["net-a"])[1] == theirs
    assert shares(a["net-b"])[0] == theirs
    assert shares(a["net-b"])[1] == pytest.approx(
        ours, abs=0.5 / 400 + 0.5 / a["net-b"]["ips_theirs"]
    )
    # This side's shared / ips_ours is the other side's shared / ips_theirs, both ways.
    assert shares(b["net-a"])[0] == pytest.approx(shares(a["net-b"])[1], abs=0.002)
    assert shares(b["net-a"])[1] == pytest.approx(shares(a["net-b"])[0], abs=0.002)
    for rows, ips, counted in ((b, 1000, B_ROWS), (a, 400, A_ROWS)):
        assert all(row["ips_ours"] == ips for row in rows.values())  # every pool unchanged
        for before in counted:
            after = rows[before["provider"]]
            assert all(0 <= s <= 1 for s in shares(after))
            assert all(x >= y for x, y in zip(shares(after), shares(before), strict=True))
    assert b["net-c"] == B_ROWS[1] and a["net-c"] == A_ROWS[1]  # two normal networks: counted


def test_a_counted_share_above_the_reference_is_kept():
    rows = [peer("net-a", 700, 1000, 800)]  # ours 0.7 above 0.6; theirs 0.875 above 0.5
    found = serve_pairs(pair_settings(), rows, "net-b", "residential", WINDOW, 1000, PRODUCTS)
    assert found == rows


def test_a_pair_with_no_counted_row_is_added_in_provider_order():
    rows = [peer("net-c", 50, 1000, 300)]
    found = serve_pairs(pair_settings(), rows, "net-b", "residential", WINDOW, 1000, PRODUCTS)
    added = {"provider": "net-a", "product_id": "prod-a", "shared_ips": 600, "ips_ours": 1000}
    assert found == [added | {"ips_theirs": 1200}, rows[0]]
    alone = serve_pairs(pair_settings(), [], "net-a", "residential", WINDOW, 0, PRODUCTS)
    assert alone == []  # a limited network with no IPs shares nothing
    unknown = serve_pairs(pair_settings(), [], "net-b", "residential", WINDOW, 1000, {})
    assert unknown == []  # no product to name the pair with


@pytest.mark.parametrize(
    ("chosen", "period", "kind"),
    [
        (pair_settings("counted"), WINDOW, "residential"),
        (pair_settings(), (datetime(2026, 11, 1, tzinfo=UTC), T0, 24), "residential"),
        (pair_settings(), WINDOW, "mobile"),
        (settings(), WINDOW, "residential"),  # a reference without pairs
    ],
)
def test_serve_pairs_gives_back_the_counted_rows(chosen, period, kind):
    assert serve_pairs(chosen, B_ROWS, "net-b", kind, period, 1000, PRODUCTS) == B_ROWS


def test_pairs_between_two_limited_networks_stay_counted():
    """net-c is normal in net-a's group, with a pair, but limits our account in its own group."""
    first = group(reference={"net-c": {**ENTRY, "pairs": {"net-a": PAIR}}})
    second = group("limit-c", members=[dict(OPEN_B, provider="net-c")], reference={})
    chosen = settings(first, second)
    found = serve_pairs(chosen, A_ROWS, "net-a", "residential", WINDOW, 400, PRODUCTS)
    assert found == A_ROWS
    c_rows = [peer("net-a", 10, 300, 400)]
    assert serve_pairs(chosen, c_rows, "net-c", "residential", WINDOW, 300, PRODUCTS) == c_rows
