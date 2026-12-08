"""STANDING-FREEZE-1: a network that is no longer measured keeps its published standing frozen at
its last values, and never ranks higher on stale data (calculated/standing.py). Unit cases over
hand-built network windows; test_calc_standing_db.py runs the rule through published builds."""

import copy
from datetime import UTC, datetime, timedelta

import pytest

from atlas.calculated import standing, standing_shift
from atlas.calculated.policy import STANDING, standing_settings

AS_OF = datetime(2026, 11, 19, 18, tzinfo=UTC)
HOUR = timedelta(hours=1)
CONFIG = {"standing": dict(STANDING)}
CURRENT = {
    "pool": {"unique_ips": 7},
    "lists": {"id": 99, "entries": {}},
    "breakdown_entries": {},
    "overlap": None,
}


def window(last, hours=24, label_hours=24, score=None):
    """A window as summaries() builds it: last its newest request, hours those with one."""
    return {
        "period": {"start": AS_OF - label_hours * HOUR, "end": AS_OF, "hours": label_hours},
        "metrics": {"last_observed": last, "completed": 500, "successes": 400, "errors": 100},
        "series": [],
        "scores": {"balanced": score} if score else {},
        "_hours": (hours, label_hours),
    }


def entry(last, hours=24, network="a:residential:network"):
    windows = {"24h": window(last, hours), "30d": window(last, 700, 720)}
    return {"id": network, "kind": "residential", "windows": windows, "days": ["today"]}


def stored(status=None, since=None):
    """A stored network entry (JSON times), its windows' standing status when given."""
    found = {}
    for label, hours in (("24h", 24), ("30d", 720)):
        w = {
            "period": {"start": "2026-11-18T13:00:00+00:00", "end": "2026-11-19T13:00:00+00:00"},
            "metrics": {"last_observed": "2026-11-19T12:50:00+00:00", "completed": 900},
            "series": [{"at": "2026-11-19T12:00:00+00:00", "success_score": {"score": 10}}],
            "scores": {"balanced": {"score": 90.0, "rank": 1, "state": "ready"}},
            "success_overall": {"score": 10.0, "rank": 1.0, "ranked_of": 4, "status": "ranked"},
            "pool": {"unique_ips": 500},
            "hours": hours,
        }
        if status:
            w["standing"] = {"status": status, "last_measured": w["metrics"]["last_observed"]}
            w["standing"] |= {"frozen_since": since, "values_from": "2026-11-19T13:00:00+00:00"}
        found[label] = w
    return {"id": "a:residential:network", "windows": found, "days": ["frozen day"]}


def test_settings_default_and_validation():
    assert standing_settings({}) == {"freeze_after_hours": 3, "lift_coverage": 0.9}
    assert standing_settings({"standing": {"freeze_after_hours": 0}})["freeze_after_hours"] == 0
    for bad in ({"freeze_after_hours": 1.5}, {"lift_coverage": 2}, {"other": 1}, []):
        with pytest.raises(ValueError, match="standing"):
            standing_settings({"standing": bad})


def test_one_missed_hour_does_not_freeze_three_hours_do():
    """Pulses are hourly: a newest request 2 h 59 min old is a missed hour, measured; at 3 h every
    window is held, frozen at the newest build in which it was still measured."""
    measured = [entry(AS_OF - 3 * HOUR + timedelta(minutes=1))]
    standing.mark(measured, {}, AS_OF, CONFIG)
    w = measured[0]["windows"]["24h"]
    assert w["standing"]["status"] == standing.MEASURED and "_held" not in w and "_hours" not in w
    assert w["standing"]["last_measured"] == AS_OF - 3 * HOUR + timedelta(minutes=1)
    lists = {"24h": [41], "30d": [42, 43]}
    found = {"as_of": AS_OF - 5 * HOUR, "entry": stored(), "lists": lists}
    source = {"held": None, "measured": found}
    stopped = [entry(AS_OF - 3 * HOUR)]
    held = standing.mark(stopped, {stopped[0]["id"]: source}, AS_OF, CONFIG)
    assert held == {(stopped[0]["id"], "24h"), (stopped[0]["id"], "30d")}
    for label, w in stopped[0]["windows"].items():
        assert w["_held"] is source["measured"]["entry"]["windows"][label]
        assert w["_lists"] == lists[label]  # its network list is the kept rows (HELD-POOL-1)
        assert w["standing"] == {
            "status": standing.FROZEN,
            "last_measured": AS_OF - 3 * HOUR,
            "frozen_since": AS_OF,
            "values_from": AS_OF - 5 * HOUR,
            "bests": {},  # no peers given: test_bests_are_the_apis_shift_groups()
            "pool_from": AS_OF - 5 * HOUR,
        }
    assert stopped[0]["days"] == ["frozen day"]


def test_without_earlier_values_a_stopped_network_has_no_standing():
    networks = [entry(AS_OF - 10 * HOUR), entry(None, 0, "b:residential:network")]
    standing.mark(networks, {}, AS_OF, CONFIG)
    for n in networks:
        for w in n["windows"].values():
            assert w["_held"] is None and w["standing"]["status"] == standing.STOPPED
        assert n["days"] == []
    assert standing.live(networks)[0]["windows"] == {}


def test_a_held_window_stays_held_until_measured_and_covered_again():
    """Measured again for two hours: the 24h window (2 of 24 hours) stays frozen with its first
    freeze's values and time; the 30d window (700 of 720 hours) lifts. With 22 hours it lifts."""
    since = "2026-11-19T16:00:00+00:00"
    found = {"a:residential:network": {"held": stored(standing.FROZEN, since), "measured": None}}
    networks = [entry(AS_OF - HOUR, hours=2)]
    standing.mark(networks, found, AS_OF, CONFIG)
    day, month = networks[0]["windows"]["24h"], networks[0]["windows"]["30d"]
    assert day["_held"] is found["a:residential:network"]["held"]["windows"]["24h"]
    assert day["standing"]["frozen_since"] == since
    assert day["standing"]["last_measured"] == AS_OF - HOUR
    assert month["standing"]["status"] == standing.MEASURED and "_held" not in month
    assert networks[0]["days"] == ["today"]
    covered = [entry(AS_OF - HOUR, hours=22)]
    standing.mark(covered, found, AS_OF, CONFIG)
    assert all(w["standing"]["status"] == standing.MEASURED for w in covered[0]["windows"].values())


def test_a_stopped_window_stays_stopped():
    found = {"a:residential:network": {"held": stored(standing.STOPPED), "measured": None}}
    networks = [entry(AS_OF - 8 * HOUR)]
    standing.mark(networks, found, AS_OF, CONFIG)
    assert all(w["_held"] is None for w in networks[0]["windows"].values())
    assert networks[0]["windows"]["24h"]["standing"]["status"] == standing.STOPPED


def test_zero_hours_turns_the_freeze_off():
    networks = [entry(AS_OF - 100 * HOUR, hours=0)]
    found = {"a:residential:network": {"held": stored(standing.FROZEN), "measured": None}}
    standing.mark(networks, found, AS_OF, {"standing": {"freeze_after_hours": 0}})
    assert all(
        w["standing"]["status"] == standing.MEASURED for w in networks[0]["windows"].values()
    )


def held_network(kept, status=standing.FROZEN):
    current = window(AS_OF - 5 * HOUR) | copy.deepcopy(CURRENT) | {"_lead": {}}
    del current["_hours"]
    current["_held"] = kept
    current["standing"] = {"status": status, "last_measured": AS_OF - 5 * HOUR}
    return {"id": "a:residential:network", "kind": "residential", "windows": {"24h": current}}


def test_a_frozen_window_keeps_its_values_and_the_current_pool():
    kept = stored()["windows"]["24h"]
    networks = [held_network(kept)]
    previous = {"networks": [{"id": "a:residential:network", "windows": {"24h": {"scores": {}}}}]}
    previous["networks"][0]["windows"]["24h"]["scores"]["balanced"] = {"rank": 3}
    standing.hold(networks, previous)
    w = networks[0]["windows"]["24h"]
    assert w["metrics"] == kept["metrics"] and w["series"] == kept["series"]
    assert w["period"] == kept["period"] and w["success_overall"]["score"] == 10.0
    assert {k: w[k] for k in CURRENT} == CURRENT
    assert w["standing"]["status"] == standing.FROZEN and "_held" not in w and "_lead" not in w
    assert w["scores"]["balanced"]["previous_rank"] == 3


def test_a_stopped_window_keeps_its_current_figures_without_scores():
    networks = [held_network(None, standing.STOPPED)]
    networks[0]["windows"]["24h"] |= {"_success": {}, "series": [{"at": AS_OF, "_short": True}]}
    standing.hold(networks, None)
    w = networks[0]["windows"]["24h"]
    assert w["scores"] == {} and w["pool"] == CURRENT["pool"] and w["series"] == [{"at": AS_OF}]
    assert not [k for k in w if k.startswith("_")]


def ranked(scores, frozen=(), average=True):
    """place() over live scores and frozen (score, rank at the stop): each one's rank, in order."""
    live = [{"score": s} for s in scores]
    kept = [({"score": s, "rank": r}, r) for s, r in frozen]
    standing.place(live, kept, average)
    return [s["rank"] for s in live], [s["rank"] for s, _ in kept], live, kept


def test_a_frozen_score_holds_its_place_falls_when_passed_and_never_rises():
    # Held: second of four, below the 9 it was below.
    assert ranked([9, 7, 5], [(8, 2)])[:2] == ([1, 3, 4], [2])
    # Passed: two measured networks now score above its 8, so it falls to third.
    assert ranked([9.5, 9, 7], [(8, 2)])[:2] == ([1, 2, 4], [3])
    # Never rises: the network above it fell below 8; it stays second, no duplicate #1.
    assert ranked([7, 5], [(8, 2)])[:2] == ([1, 3], [2])
    # With fewer networks it keeps its rank number.
    assert ranked([], [(8, 3)])[:2] == ([], [3])


def test_ties_share_by_each_rankings_rule():
    lives, kept, live, _ = ranked([8, 5], [(8, 1.5)])
    assert (lives, kept) == ([1.5, 3], [1.5]) and live[0]["ranked_of"] == 3
    lives, kept, live, _ = ranked([80, 80], [(90, 1)], average=False)
    assert (lives, kept) == ([2, 2], [1]) and "ranked_of" not in live[0]


def test_rerank_moves_only_the_kinds_with_a_frozen_network():
    def net(network, kind, score, rank, status=standing.MEASURED):
        w = {"standing": {"status": status}}
        w["scores"] = {"balanced": {"score": score, "rank": rank, "state": "ready"}}
        w["success_overall"] = {"score": score / 10, "rank": rank, "ranked_of": 2}
        return {"id": network, "kind": kind, "windows": {"24h": w}}

    networks = [net("a", "isp", 90, 1), net("b", "isp", 80, 2), net("c", "isp", 85, 1, "frozen")]
    networks += [net("d", "mobile", 70, 2), net("e", "mobile", 75, 1)]
    standing.rerank(networks)
    ranks = {n["id"]: n["windows"]["24h"]["scores"]["balanced"]["rank"] for n in networks}
    assert ranks == {"a": 1, "b": 3, "c": 2, "d": 2, "e": 1}
    overall = {n["id"]: n["windows"]["24h"]["success_overall"] for n in networks}
    assert [overall[k]["rank"] for k in "abc"] == [1, 3, 2]
    assert overall["b"]["ranked_of"] == 3 and overall["d"]["ranked_of"] == 2


def test_coverage_counts_from_the_first_request_in_the_window():
    """A network measured for two days and then three hours late is covered in its 7d window (45
    of its 48 hours, not 45 of 168): it lifts once measured again instead of staying frozen."""
    rows = [{"bucket_start": AS_OF - (k + 1) * HOUR} for k in range(48) if k not in (3, 4, 5)]
    assert standing.hours(rows, AS_OF) == (45, 48) and standing.hours([], AS_OF) == (0, 0)
    young = entry(AS_OF - HOUR)
    young["windows"]["7d"] = window(AS_OF - HOUR, 45, 168) | {"_hours": standing.hours(rows, AS_OF)}
    held = stored(standing.FROZEN)
    held["windows"]["7d"] = held["windows"]["24h"]
    standing.mark([young], {held["id"]: {"held": held, "measured": None}}, AS_OF, CONFIG)
    assert young["windows"]["7d"]["standing"]["status"] == standing.MEASURED


def test_a_stop_longer_than_the_window_is_not_lifted_on_its_first_hour_back():
    """Stopped for 45 hours, measured again for one hour: the 24h window holds only that hour
    (hours() gives 1 of 1), yet the 45 stopped hours count as uncovered, so it stays frozen; 22
    hours back it lifts. A stopped window whose freeze began 30 hours ago does the same."""
    held = stored(standing.FROZEN, (AS_OF - 42 * HOUR).isoformat())
    held["windows"]["24h"]["metrics"]["last_observed"] = (AS_OF - 45 * HOUR).isoformat()
    found = {held["id"]: {"held": held, "measured": None}}
    one = [{"bucket_start": AS_OF - HOUR + k * timedelta(minutes=5)} for k in range(12)]
    assert standing.hours(one, AS_OF) == (1, 1)  # the stop is longer than the window
    back = [entry(AS_OF - HOUR)]
    back[0]["windows"]["24h"]["_hours"] = standing.hours(one, AS_OF)
    standing.mark(back, found, AS_OF, CONFIG)
    assert back[0]["windows"]["24h"]["standing"]["status"] == standing.FROZEN
    covered = [entry(AS_OF - HOUR)]
    day = [{"bucket_start": AS_OF - (k + 1) * HOUR} for k in range(22)]
    covered[0]["windows"]["24h"]["_hours"] = standing.hours(day, AS_OF)
    standing.mark(covered, found, AS_OF, CONFIG)
    assert covered[0]["windows"]["24h"]["standing"]["status"] == standing.MEASURED
    stopped = stored(standing.STOPPED, (AS_OF - 30 * HOUR).isoformat())
    stopped["windows"]["24h"]["metrics"]["last_observed"] = None
    again = [entry(AS_OF - HOUR)]
    again[0]["windows"]["24h"]["_hours"] = standing.hours(one + day[1:2], AS_OF)
    standing.mark(again, {stopped["id"]: {"held": stopped, "measured": None}}, AS_OF, CONFIG)
    assert again[0]["windows"]["24h"]["standing"]["status"] == standing.STOPPED


def peer(browser, challenge, http, status=standing.MEASURED):
    """A stored peer network of one build with a 24h window: its browser overall and browser
    target score, its challenge overall and its HTTP target's success, challenge and block."""
    scores = {m: {"score": http} for m in ("success", "challenge", "block")}
    engine = {"scores": {"success": {"score": browser}}}
    w = {
        "standing": {"status": status},
        "browser_overall": {"camoufox": {"success": {"score": browser}}},
        "challenge_overall": {"score": challenge},
        "targets": {
            "generic_http": {"scores": scores},
            "x_web": {"browser": {"engine": "camoufox", "engines": {"camoufox": engine}}},
        },
    }
    return {"id": "p", "kind": "residential", "windows": {"24h": w}}


def test_bests_are_the_apis_shift_groups():
    """A new freeze keeps the source build's best of each group the API's success shift scales
    by (success_shift.go window()): browser overalls by engine, the challenge overall, and each
    target's success, challenge and block by engine (an HTTP target's "http"), over the measured
    windows of the kind; a held peer counts for none."""

    peers = [peer(6.5, 4, 3), peer(7.25, None, 5), peer(9.9, 9.9, 9.9, standing.FROZEN)]
    assert standing.bests(peers, "24h") == {
        "browser|camoufox": 7.25,
        "challenge_overall": 4,
        "target|generic_http|http|success": 5,
        "target|generic_http|http|challenge": 5,
        "target|generic_http|http|block": 5,
        "target|x_web|camoufox|success": 7.25,
    }
    source = {"held": None, "measured": {"as_of": AS_OF - 5 * HOUR, "entry": stored()}}
    source["measured"]["peers"] = peers
    networks = [entry(AS_OF - 4 * HOUR)]
    standing.mark(networks, {networks[0]["id"]: source}, AS_OF, CONFIG)
    assert networks[0]["windows"]["24h"]["standing"]["bests"]["browser|camoufox"] == 7.25


def test_shifted_overalls_rank_on_the_values_the_api_serves():
    """A frozen browser overall of 4.5 published as 9.5 (its group's best was 5) against measured
    9.8 and 4.6, which the API serves as 10 and 4.8: it ranks between them, so a lower rank never
    serves a higher score; the challenge overall the same. The Success x/10 (shifted by the
    calculation) ranks on its own scores."""

    def net(network, score, frozen=False):
        own = {"score": score, "rank": 1 if frozen else None, "ranked_of": 2}
        w = {"browser_overall": {"camoufox": {"success": dict(own)}}}
        w["challenge_overall"] = dict(own)
        w["standing"] = {"status": standing.FROZEN if frozen else standing.MEASURED}
        if frozen:
            w["standing"]["bests"] = {"browser|camoufox": 5, "challenge_overall": 5}
        return {"id": network, "kind": "isp", "windows": {"24h": w}}

    networks = [net("a", 9.8), net("b", 4.6), net("f", 4.5, frozen=True)]
    standing.rerank(networks)
    browser = [n["windows"]["24h"]["browser_overall"]["camoufox"]["success"] for n in networks]
    challenge = [n["windows"]["24h"]["challenge_overall"] for n in networks]
    for scores in (browser, challenge):
        ranks = [s["rank"] for s in scores]
        assert ranks == [1, 3, 2]  # served 10, 4.8 and 9.5


class Cursor:
    """A cursor whose every statement returns rows (one value each); it records the params."""

    def __init__(self, rows):
        self.rows, self.params = rows, []

    def execute(self, _query, params):
        self.params.append(params)
        return iter([(row,) for row in self.rows])


def test_a_window_frozen_without_bests_gains_them_once():
    """A window frozen before the group bests were kept gains them from the newest published
    build at or before the cutoff its values are from, read once: carried with its standing,
    a window that has them reads no build again; with no such build kept it has none."""
    held = stored(standing.FROZEN, "2026-11-19T14:00:00+00:00") | {"kind": "residential"}
    builds = [(3, AS_OF), (2, datetime(2026, 11, 19, 13, tzinfo=UTC)), (1, AS_OF - 9 * HOUR)]
    cursor = Cursor([peer(6.5, 4, 3), peer(9.9, 9.9, 9.9, standing.FROZEN)])
    found = standing._refill(cursor, builds, held)
    assert found["24h"] == {"browser|camoufox": 6.5, "challenge_overall": 4} | {
        f"target|generic_http|http|{m}": 3 for m in ("success", "challenge", "block")
    } | {"target|x_web|camoufox|success": 6.5}
    assert found["30d"] == {}  # the peers have no 30d window
    assert [params[0] for params in cursor.params] == [2, 2]
    assert standing._refill(cursor, builds[:1], held) == {"24h": {}, "30d": {}}
    networks = [entry(AS_OF - 4 * HOUR)]
    source = {"held": held, "measured": None, "bests": found}
    standing.mark(networks, {networks[0]["id"]: source}, AS_OF, CONFIG)
    w = networks[0]["windows"]["24h"]
    assert w["standing"]["bests"] == found["24h"] and w["_held"] is held["windows"]["24h"]
    for w in held["windows"].values():
        w["standing"]["bests"] = {"challenge_overall": 4}
    assert standing._refill(cursor, builds, held) == {}


def test_only_the_browser_and_challenge_overalls_rank_shifted():
    """The Index Score and the Success x/10 rank on their own scores; a frozen browser overall
    without a stored best for its engine serves (and ranks on) its stored score."""
    assert standing_shift.group("challenge_overall") == "challenge_overall"
    assert standing_shift.group("browser:camoufox") == "browser|camoufox"
    assert standing_shift.group("balanced") is standing_shift.group("success_overall") is None
    live, frozen = [{"score": 8.0}, {"score": 6.0}], {"score": 5.0}
    values = standing_shift.served("success_overall", live, [(frozen, {})])
    assert sorted(values.values()) == [5.0, 6.0, 8.0]
    values = standing_shift.served("browser:camoufox", live, [(frozen, {"browser|chrome": 6})])
    assert [values[id(s)] for s in (*live, frozen)] == [10.0, 8.0, 5.0]


def test_hours_removed_as_not_measured_count_as_covered():
    """FREEZE-FAULT-1: an hour an operator removed as not measured counts as covered, once even
    when rows remain in it, and from it when it is the window's first."""
    rows = [{"bucket_start": AS_OF - (k + 1) * HOUR} for k in range(10)]
    removed = [AS_OF - (k + 1) * HOUR for k in range(9, 30)]
    assert standing.hours(rows, AS_OF, removed) == (30, 30)
    assert standing.hours([], AS_OF, removed[1:]) == (20, 30)
    assert standing.hours(rows, AS_OF, ()) == standing.hours(rows, AS_OF) == (10, 10)


def test_a_held_window_whose_stopped_hours_were_removed_lifts_at_once():
    """A 24h window frozen 20 hours ago and measured again for 3 hours stays frozen (3 of 24
    hours); with the 21 hours before them removed as not measured it lifts at once. With 19 of
    them removed (2 really missed, 22 of 24 hours) it still lifts; with 15 (18 of 24) it does
    not. A measured network's windows are measured whatever was removed."""
    held = stored(standing.FROZEN, (AS_OF - 20 * HOUR).isoformat())
    held["windows"]["24h"]["metrics"]["last_observed"] = (AS_OF - 21 * HOUR).isoformat()
    found = {held["id"]: {"held": held, "measured": None}}
    back = [{"bucket_start": AS_OF - (k + 1) * HOUR} for k in range(3)]
    removed = [AS_OF - (k + 1) * HOUR for k in range(3, 24)]
    status = {}
    for name, gone in (("none", []), ("all", removed), ("19", removed[2:]), ("15", removed[6:])):
        networks = [entry(AS_OF - HOUR)]
        networks[0]["windows"]["24h"]["_hours"] = standing.hours(back, AS_OF, gone)
        standing.mark(networks, found, AS_OF, CONFIG)
        status[name] = networks[0]["windows"]["24h"]["standing"]["status"]
    assert status == {"none": "frozen", "all": "measured", "19": "measured", "15": "frozen"}
    measured = [entry(AS_OF - HOUR)]
    measured[0]["windows"]["24h"]["_hours"] = standing.hours(back, AS_OF, removed)
    standing.mark(measured, {}, AS_OF, CONFIG)
    windows = measured[0]["windows"].values()
    assert {w["standing"]["status"] for w in windows} == {standing.MEASURED}
    assert all("_held" not in w for w in windows)


# HELD-POOL-1: a frozen window keeps its IP pool, places, lists, estimates and overlap.
KEPT_POOL = {
    "pool": {"unique_ips": 500, "countries": 40, "list_entries": {"country": 40}},
    "estimated": {"unique_ips": {"value": 2000}},
    "breakdown_entries": {"country": 40},
    "overlap": {"exclusive_share": 0.25, "peers": [{"provider": "b", "shared_ips": 9}]},
}


def kept_window(pool_from="2026-11-19T13:00:00+00:00"):
    kept = stored(standing.FROZEN)["windows"]["24h"] | copy.deepcopy(KEPT_POOL)
    kept["lists"] = {"id": 7, "entries": {"country": 40}}
    kept["standing"]["pool_from"] = pool_from
    return kept


def test_a_frozen_window_keeps_its_pool_places_estimates_and_overlap():
    """With a kept pool (standing pool_from) only the network list id is the current build's:
    the build wrote that list again from the kept list's rows."""
    networks = [held_network(kept_window())]
    w = networks[0]["windows"]["24h"]
    w["standing"]["pool_from"] = "2026-11-19T13:00:00+00:00"
    w |= {"estimated": {"unique_ips": {"value": 0}}, "_lists": [7]}
    standing.hold(networks, None)
    w = networks[0]["windows"]["24h"]
    assert {k: w[k] for k in KEPT_POOL} == KEPT_POOL
    assert w["lists"] == CURRENT["lists"] and not [k for k in w if k.startswith("_")]


def test_a_held_window_carries_its_kept_pool_and_list():
    """Held at the next build, a window with a kept pool keeps it and merges its stored list into
    its network list; one kept with no pool (pool_from null) merges the current group lists."""
    for pool_from, lists in (("2026-11-19T13:00:00+00:00", [7]), (None, None)):
        held = stored(standing.FROZEN, "2026-11-19T14:00:00+00:00")
        held["windows"]["24h"] = kept_window(pool_from)
        networks = [entry(AS_OF - 5 * HOUR)]
        source = {"held": held, "measured": None, "pools": {}}
        standing.mark(networks, {networks[0]["id"]: source}, AS_OF, CONFIG)
        w = networks[0]["windows"]["24h"]
        assert w["_held"] is held["windows"]["24h"] and w.get("_lists") == lists
        assert w["standing"]["pool_from"] == pool_from


def test_a_window_frozen_before_the_pool_was_kept_takes_it_once():
    """A frozen window stored without pool_from takes the pool, places, estimates and overlap of
    the newest retained build in which the network was measured (_pools()), and that build's
    list rows; with no such build, or no list there, it keeps taking them from the current build
    (pool_from null)."""
    held = stored(standing.FROZEN, "2026-11-19T14:00:00+00:00")
    found = {"as_of": AS_OF - 20 * HOUR, "entry": {"windows": {"24h": kept_window()}}}
    found["lists"] = {"24h": [5, 6]}
    unlisted = {"24h": found | {"lists": {}}}
    cases = (({"24h": found}, AS_OF - 20 * HOUR, [5, 6]), ({}, None, None), (unlisted, None, None))
    for pools, pool_from, lists in cases:
        networks = [entry(AS_OF - 5 * HOUR)]
        source = {"held": held, "measured": None, "pools": pools}
        standing.mark(networks, {networks[0]["id"]: source}, AS_OF, CONFIG)
        w = networks[0]["windows"]["24h"]
        assert w["standing"]["pool_from"] == pool_from and w.get("_lists") == lists
        assert "pool_from" not in held["windows"]["24h"]["standing"]  # the stored one unchanged
        assert w["_held"]["metrics"] == held["windows"]["24h"]["metrics"]
        if lists:
            assert {k: w["_held"][k] for k in KEPT_POOL} == KEPT_POOL
        else:
            assert w["_held"] is held["windows"]["24h"]


def test_the_kept_pool_comes_from_the_newest_measured_build_before_the_values(monkeypatch):
    """_pools() reads, once per values_from, the builds at or before it; a window with a kept
    pool, a stopped one or a measured one reads none."""
    calls = []

    def measured(conn, builds, network, limit, peers=True):
        calls.append(([b for b, _ in builds], peers))
        return {"as_of": builds[0][1]} if builds else None

    monkeypatch.setattr(standing, "_measured", measured)
    held = stored(standing.FROZEN, "2026-11-19T14:00:00+00:00")
    builds = [(3, AS_OF), (2, datetime(2026, 11, 19, 13, tzinfo=UTC)), (1, AS_OF - 9 * HOUR)]
    found = standing._pools(None, builds, "a:residential:network", held, 3 * HOUR)
    assert found == {"24h": {"as_of": builds[1][1]}, "30d": {"as_of": builds[1][1]}}
    assert calls == [([2, 1], False)]
    held["windows"]["24h"]["standing"]["pool_from"] = None
    held["windows"]["30d"]["standing"]["status"] = standing.STOPPED
    assert standing._pools(None, builds, "a:residential:network", held, 3 * HOUR) == {}


class Lists:
    """A connection whose cursor answers LIVE with the list ids alive."""

    def __init__(self, alive):
        self.alive, self.params = alive, []

    def cursor(self, row_factory=None):
        return self

    def execute(self, query, params):
        self.params.append(params)
        return iter([(i,) for i in params[0] if i in self.alive])


def test_a_kept_list_is_merged_from_its_own_rows_while_it_lives(monkeypatch):
    """_lists(): a stored network entry's own lists while they exist (its build is current), else
    the network's group lists of its build."""
    groups = [
        {"provider": "a", "kind": "residential", "windows": {"24h": {"lists": {"id": 11}}}},
        {"provider": "a", "kind": "residential", "windows": {"24h": {"lists": {"id": 12}}}},
        {"provider": "a", "kind": "isp", "windows": {"24h": {"lists": {"id": 13}}}},
        {"provider": "b", "kind": "residential", "windows": {"24h": {"lists": None}}},
    ]
    monkeypatch.setattr(standing.parts, "stream", lambda conn, build, kind: iter(groups))
    found = {"id": "a:residential:network", "windows": {"24h": {"lists": {"id": 7}}}}
    found["windows"]["30d"] = {"lists": None}
    assert standing._lists(Lists({7}), 4, found) == {"24h": [7]}
    assert standing._lists(Lists(set()), 4, found) == {"24h": [11, 12]}


def test_a_kept_overlap_does_not_make_the_daily_count_run_again():
    """A network frozen with a kept overlap and held still is not checked by the daily carry rule
    (network_scores.carried()); one that lifts now, or frozen with no kept pool, is."""
    from atlas.calculated.network_scores import carried

    today = {"as_of": "2026-11-19T01:00:00+00:00", "counted": {"limited": []}}
    today["peers"] = [{"provider": "b", "shared_ips": 1}]
    old = today | {"as_of": "2026-11-17T01:00:00+00:00"}
    # The previous head as parts.previous() reads it: each window's overlap, no standing.
    previous = {"networks": [{"id": "a", "windows": {"30d": {"overlap": today}}}]}
    previous["networks"] += [{"id": "b", "windows": {"30d": {"overlap": old}}}]
    limits = {"a": [], "b": []}
    frozen = {"status": standing.FROZEN, "pool_from": "2026-11-17T01:00:00+00:00"}
    nets = [
        {"id": "a", "windows": {"30d": {"standing": {"status": standing.MEASURED}}}},
        {"id": "b", "windows": {"30d": {"_held": {"pool": {}}, "standing": frozen}}},
    ]
    assert carried(nets, previous, AS_OF, "30d", limits) == {"a": today, "b": old}
    assert standing.kept_overlaps(nets, "30d") == {"b"}
    lifted = [nets[0], {"id": "b", "windows": {"30d": {"standing": {"status": "measured"}}}}]
    assert carried(lifted, previous, AS_OF, "30d", limits) is None
    frozen["pool_from"] = None
    assert carried(nets, previous, AS_OF, "30d", limits) is None
