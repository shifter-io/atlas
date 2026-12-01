"""CALC-SCALE-3 (#1307): the latest build counts each network window's overlap (its IPs, the
shared ones and each peer's) from the IP state's vectors (ipstate.network_counts()) instead of a
pass over the window's observations, which the 7d and 30d overlaps made at the first build of
every UTC day; the incremental build still equals the full one, which counts them in SQL.
"""

from collections import Counter
from datetime import UTC, datetime

import pytest
from calculated_cases import lenient_policy
from test_calculated_hourly_reads import HOUR, floor_hour
from test_calculated_incremental import assert_equal, history

from atlas.calculated import incremental, ipstate, network_scores

pytest_plugins = ["test_storage"]


def test_network_counts_follow_the_vectors_scopes_by_kind():
    # Scopes 2 and 3 are network a's, 4 network b's (both residential), 6 network c's (mobile).
    vectors = ipstate.Vectors([((2,), 5), ((2, 4), 3), ((3, 4, 6), 2), ((6,), 1), ((8,), 9)])
    members = [
        ({"kind": "residential"}, {"_runs": [10, 11]}),
        ({"kind": "residential"}, {"_runs": [12]}),
        ({"kind": "mobile"}, {"_runs": [13]}),
    ]
    scope_of = {10: 2, 11: 3, 12: 4, 13: 6, 99: 8}  # run 99 (scope 8) is in no member
    own, pairs, others = ipstate.network_counts(vectors, members, scope_of)
    assert own == {0: (10, 5), 1: (5, 5), 2: (3, 0)}  # c alone in its kind shares nothing
    assert pairs == {0: {1: 5}, 1: {0: 5}}
    # OVERLAP-EST-3: each network's IPs by the other networks of its kind that saw them too.
    empty, a, b = frozenset(), frozenset({0}), frozenset({1})
    assert others == {0: Counter({empty: 5, b: 5}), 1: Counter({a: 5}), 2: Counter({empty: 3})}


def test_both_paths_count_each_networks_ips_by_the_others_that_saw_them():
    """network_scores.counts(), which both the IP state and the database statement use, on the
    rows of each set of slots that saw some IPs."""
    rows = [(frozenset({0}), 5), (frozenset({0, 1}), 3), (frozenset({1, 2}), 2)]
    own, pairs, others = network_scores.counts(rows)
    assert own == {0: (8, 3), 1: (5, 5), 2: (2, 2)}
    assert pairs == {0: {1: 3}, 1: {0: 3, 2: 2}, 2: {1: 2}}
    one, two = frozenset({1}), frozenset({2})
    assert others == {
        0: Counter({frozenset(): 5, one: 3}),
        1: Counter({frozenset({0}): 3, two: 2}),
        2: Counter({one: 2}),
    }
    assert network_scores.counts(()) == ({}, {}, {})


def named(members, found):
    """counts() of one window with each slot named by its network id (both builds' members may
    differ in order), the peers without any IP left out."""
    ids = [entry["id"] for entry, _ in members]
    own, pairs, others = found
    return (
        {ids[s]: value for s, value in own.items()},
        {ids[a]: {ids[b]: n for b, n in peers.items()} for a, peers in pairs.items() if peers},
        {
            ids[s]: {frozenset(ids[o] for o in seen): n for seen, n in counter.items()}
            for s, counter in others.items()
        },
    )


@pytest.mark.asyncio
async def test_the_latest_build_counts_the_overlap_from_the_ip_state(
    database, tmp_path, monkeypatch
):
    end = floor_hour(datetime.now(UTC)) + HOUR
    await history(database, tmp_path, end)
    used, counted = [], incremental.Incremental.overlaps

    def spy(source, members):
        found = counted(source, members)
        hours = members[0][1]["period"]["hours"]
        used.append((hours, found, found and named(members, found)))
        return found

    monkeypatch.setattr(incremental.Incremental, "overlaps", spy)
    queried, sql = [], network_scores._counted

    def query(conn, members):
        found = sql(conn, members)
        queried.append((members[0][1]["period"]["hours"], named(members, found)))
        return found

    monkeypatch.setattr(network_scores, "_counted", query)
    payload = assert_equal(database, lenient_policy(tmp_path), end)  # the full build: SQL
    assert sorted(hours for hours, _, _ in used) == [24, 168, 720]
    assert all(found is not None for _, found, _ in used)
    assert len(queried) == 3  # the full build's three windows only
    # The IP state's and the statement's own, pairs and others are equal in every window.
    assert {h: c for h, _, c in used} == dict(queried)
    # Some network's IPs were seen by another network too.
    assert any(seen for _, (_, _, others) in queried for c in others.values() for seen in c)
    shared = [w["overlap"] for n in payload["networks"] for w in n["windows"].values()]
    assert any(o and o.get("peers") for o in shared)  # networks that share IPs
