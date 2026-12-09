"""VALUE-FILL-1 (#1548): a card target with no run or wire bytes in the window its cost is priced
from takes its cost figures from the network's shortest longer range that has a cost, so the
8-target bill, the value component and the Atlas Score stay ready; a target with a cost in no
range leaves value unavailable as before."""

import copy
from datetime import UTC, datetime, timedelta

import pytest
from calculated_cases import POLICY
from calculated_network_scores_cases import AS_OF as NETWORK_AS_OF
from calculated_network_scores_cases import unit_networks

from atlas.calculated import network_scores
from atlas.calculated.policy import load
from atlas.calculated.scores import component
from atlas.calculated.value_all import (
    NO_RUN,
    NO_SUCCESSES,
    NOT_MEASURED,
    by_rank_all,
    card_targets,
    reprice_windows,
    target_costs,
)

CONFIG, _ = load("configs/methodology.toml")
CARDS = card_targets(CONFIG)
BROWSER = CARDS[2:]
AS_OF = datetime(2027, 1, 10, 12, tzinfo=UTC)
# Two tries per success, 0.5 MB a try in 24 hours; 4 tries per success, 1 MB a try in 30 days.
DAY = {"completed": 1000, "successes": 500, "bytes_up": 1e8, "bytes_down": 4e8}
WEEK = DAY | {"bytes_down": 9e8}
MONTH = {"completed": 4000, "successes": 1000, "bytes_up": 1e9, "bytes_down": 3e9}


def targets(metrics, cards):
    last = AS_OF - timedelta(hours=1)
    return {t: {"metrics": metrics | {"last_observed": last}} for t in cards}


def network(day, week, month, price=2.0):
    """A network's windows and the raw value component of each, before reprice_windows()."""
    windows = {"24h": {"targets": day}, "7d": {"targets": week}, "30d": {"targets": month}}
    values = {
        label: component(price, inputs={"all_targets": target_costs(price, w["targets"], CONFIG)})
        for label, w in windows.items()
    }
    reprice_windows(windows, values, CONFIG, AS_OF)
    return values


def proxy_cheap():
    """9 Dec, build 596: no amazon_pdp run in 24 hours or 7 days, older runs in 30 days."""
    others = [t for t in CARDS if t != "amazon_pdp"]
    return network(targets(DAY, others), targets(WEEK, others), targets(MONTH, CARDS))


def test_proxy_cheaps_amazon_pdp_is_costed_from_30_days():
    values = proxy_cheap()
    assert values["7d"]["inputs"]["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]
    # The 24h bill prices its browser targets over 7 days, which have none: 30 days, too.
    assert values["24h"]["inputs"]["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]
    assert values["30d"]["inputs"]["filled_targets"] == []
    # The 30 days' tries per success and bytes per try.
    assert values["7d"]["inputs"]["all_targets"]["amazon_pdp"] == [4.0, None, 1e6]
    for label in ("24h", "7d"):
        [scored] = by_rank_all([values[label]], 1)
        inputs = scored["inputs"]
        assert (scored["state"], scored["value"], inputs["rank"]) == ("ready", 50, 1)
        assert inputs["missing_targets_all_targets"] == []
        assert inputs["targets_counted_all_targets"] == 8
        assert inputs["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]
    # 7 days: 7 targets at 2 tries per success of a 1 MB page ($4 at $2/GB), amazon_pdp at 4 of
    # its own page (1 MB, the only one measured): $8.
    [week] = by_rank_all([values["7d"]], 1)
    assert week["inputs"]["cost_per_1k_all_targets"] == pytest.approx((7 * 4 + 8) / 8)


def test_a_target_with_a_cost_in_no_range_stays_unavailable():
    others = [t for t in CARDS if t != "amazon_pdp"]
    values = network(targets(DAY, others), targets(WEEK, others), targets(MONTH, others))
    for label in ("24h", "7d", "30d"):
        assert values[label]["inputs"]["filled_targets"] == []
        [scored] = by_rank_all([values[label]], 1)
        assert (scored["state"], scored["value"]) == ("unavailable", None)
        assert scored["inputs"]["missing_targets_all_targets"] == ["amazon_pdp"]
        assert scored["inputs"]["filled_targets"] == []


def test_a_network_with_nothing_missing_is_unchanged():
    """Every figure and the scored component are what they were before VALUE-FILL-1: the same
    as a raw component that never went through fill(), but for the empty filled_targets."""
    values = network(targets(DAY, CARDS), targets(WEEK, CARDS), targets(MONTH, CARDS))
    for label, value in values.items():
        assert value["inputs"]["filled_targets"] == []
        before = copy.deepcopy(value)
        del before["inputs"]["filled_targets"]
        [now], [then] = by_rank_all([value], 1), by_rank_all([before], 1)
        assert now["inputs"].pop("filled_targets") == then["inputs"].pop("filled_targets") == []
        assert now == then, label
    week = target_costs(2.0, targets(WEEK, CARDS), CONFIG)
    assert values["7d"]["inputs"]["all_targets"] == week


def test_a_24h_http_target_without_a_run_falls_to_7_days_then_30():
    day = targets(DAY, CARDS[1:])  # no generic_http in 24 hours
    values = network(day, targets(WEEK, CARDS), targets(MONTH, CARDS))
    assert values["24h"]["inputs"]["filled_targets"] == [{"target": CARDS[0], "range": "7d"}]
    values = network(day, targets(WEEK, CARDS[1:]), targets(MONTH, CARDS))
    assert values["24h"]["inputs"]["filled_targets"] == [{"target": CARDS[0], "range": "30d"}]
    assert values["7d"]["inputs"]["filled_targets"] == [{"target": CARDS[0], "range": "30d"}]


def test_a_browser_target_carried_over_from_7_days_is_not_filled():
    day = targets(DAY, [t for t in CARDS if t != "amazon_pdp"])
    values = network(day, targets(WEEK, CARDS), targets(MONTH, CARDS))
    assert values["24h"]["inputs"]["filled_targets"] == []
    assert list(values["24h"]["inputs"]["carried_over_all_targets"]) == ["amazon_pdp"]


def test_no_wire_bytes_is_filled_and_no_successes_is_not():
    week = targets(WEEK, CARDS)
    week["amazon_pdp"]["metrics"] |= {"bytes_up": None, "bytes_down": None}
    week[BROWSER[1]]["metrics"] |= {"successes": 0}
    before = target_costs(2.0, week, CONFIG)
    assert (before["amazon_pdp"][1], before[BROWSER[1]][1]) == (NOT_MEASURED, NO_SUCCESSES)
    values = network(targets(DAY, CARDS), week, targets(MONTH, CARDS))
    raw = values["7d"]["inputs"]
    assert raw["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]
    assert raw["all_targets"][BROWSER[1]][1] == NO_SUCCESSES  # the network's own failure
    [scored] = by_rank_all([values["7d"]], 1)
    assert scored["inputs"]["missing_targets_all_targets"] == [BROWSER[1]]


def test_a_longer_range_without_a_cost_is_skipped():
    """The fill takes the first longer range with a cost: one with tries and no bytes is no
    source either."""
    others = [t for t in CARDS if t != "amazon_pdp"]
    month = targets(MONTH, CARDS)
    month["amazon_pdp"]["metrics"] |= {"bytes_up": 0, "bytes_down": 0}
    values = network(targets(DAY, others), targets(WEEK, others), month)
    assert values["7d"]["inputs"]["filled_targets"] == []
    assert values["7d"]["inputs"]["all_targets"]["amazon_pdp"] == [None, NO_RUN, None]
    month["amazon_pdp"]["metrics"] |= {"bytes_up": 1e9}
    values = network(targets(DAY, others), targets(WEEK, others), month)
    assert values["7d"]["inputs"]["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]


def test_without_a_price_nothing_is_filled():
    others = [t for t in CARDS if t != "amazon_pdp"]
    values = network(targets(DAY, others), targets(WEEK, others), targets(MONTH, CARDS), None)
    assert values["7d"]["inputs"]["filled_targets"] == []
    [scored] = by_rank_all([values["7d"]], 1)
    assert scored["value"] is None and scored["inputs"]["filled_targets"] == []


def test_a_filled_member_moves_no_other_networks_page_or_bill():
    """The standard pages come from the members' own figures: proxy-cheap's 30 days' 1 MB page
    for amazon_pdp does not count where another network measured it in 7 days."""
    full = network(targets(DAY, CARDS), targets(WEEK, CARDS), targets(MONTH, CARDS))["7d"]
    heavy = targets(MONTH | {"bytes_down": 1.5e10}, CARDS)  # 4 MB a try
    others = [t for t in CARDS if t != "amazon_pdp"]
    filled = network(targets(DAY, others), targets(WEEK, others), heavy)["7d"]
    [alone] = by_rank_all([copy.deepcopy(full)], 1)
    peer, dear = by_rank_all([full, filled], 2)
    assert dear["inputs"]["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]
    assert peer["inputs"]["page_bytes_all_targets"] == alone["inputs"]["page_bytes_all_targets"]
    pages = peer["inputs"]["page_bytes_all_targets"]
    assert pages["amazon_pdp"] == 1e6  # the peer's own 7d page, not the 4 MB of the filled 30d
    assert peer["inputs"]["cost_per_1k_all_targets"] == alone["inputs"]["cost_per_1k_all_targets"]
    # Ranked like any other: the filled bill is dearer (4 tries per success on amazon_pdp).
    assert (peer["inputs"]["rank"], dear["inputs"]["rank"], dear["inputs"]["ranked"]) == (1, 2, 2)


def test_the_atlas_score_of_proxy_cheap_is_ready():
    """The networks' path (network_scores.score()): one residential network has no amazon_pdp
    in 24 hours or 7 days; its value is ranked with the 30 days' cost and its score exists."""
    config, method_id = load(POLICY)
    networks = unit_networks()
    for n in networks:
        month = n["windows"]["30d"]
        day, week = copy.deepcopy(month), copy.deepcopy(month)
        if n is networks[0]:
            del day["targets"]["amazon_pdp"], week["targets"]["amazon_pdp"]
        n["windows"] = {"24h": day, "7d": week, "30d": month}
    payload = {"as_of": NETWORK_AS_OF, "methodology": {"id": method_id, "settings": config}}
    network_scores.score(networks, payload, None)
    for label in ("24h", "7d"):
        s = networks[0]["windows"][label]["scores"]["balanced"]
        value = s["components"]["value"]
        assert value["state"] == "ready" and value["inputs"]["rank"] is not None
        assert value["inputs"]["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]
        assert None not in (s["score"], s["grade"], s["rank"])
    for n in networks[1:3]:
        inputs = n["windows"]["7d"]["scores"]["balanced"]["components"]["value"]["inputs"]
        assert inputs["filled_targets"] == []


def test_a_filled_cost_is_the_lower_bounds_worst_only_where_no_member_has_its_own():
    """A network without a success on amazon_pdp is costed there at the kind's highest cost: a
    network's own, never a filled one, unless no network has its own."""
    failed = targets(WEEK, CARDS)
    failed["amazon_pdp"]["metrics"] |= {"successes": 0}
    others = [t for t in CARDS if t != "amazon_pdp"]

    def members(*weeks):
        return [network(targets(DAY, CARDS), w, targets(MONTH, CARDS))["7d"] for w in weeks]

    # $4 on every own target; the filled amazon_pdp is $8 (4 tries per success).
    low, filled, full = by_rank_all(members(failed, targets(WEEK, others), targets(WEEK, CARDS)), 3)
    assert filled["inputs"]["cost_per_1k_all_targets"] == pytest.approx((7 * 4 + 8) / 8)
    assert low["inputs"]["cost_is_lower_bound"] is True
    assert low["inputs"]["cost_per_1k_all_targets"] == pytest.approx(4)  # full's own $4
    low, filled = by_rank_all(members(failed, targets(WEEK, others)), 2)
    assert low["inputs"]["cost_per_1k_all_targets"] == pytest.approx((7 * 4 + 8) / 8)
    assert full["inputs"]["cost_per_1k_all_targets"] == pytest.approx(4)


def test_a_browser_target_without_bytes_in_7_days_is_filled_not_carried_over():
    """No amazon_pdp run in 24 hours and tries without wire bytes in 7 days: the 24h bill costs
    it from 30 days, and it is not listed as carried over from the 7 days."""
    day = targets(DAY, [t for t in CARDS if t != "amazon_pdp"])
    week = targets(WEEK, CARDS)
    week["amazon_pdp"]["metrics"] |= {"bytes_up": None, "bytes_down": None}
    values = network(day, week, targets(MONTH, CARDS))
    assert values["24h"]["inputs"]["filled_targets"] == [{"target": "amazon_pdp", "range": "30d"}]
    [scored] = by_rank_all([values["24h"]], 1)
    assert scored["inputs"]["carried_over_all_targets"] == {}
    assert scored["inputs"]["stale"] is False
