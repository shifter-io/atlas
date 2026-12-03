"""API-KEYSETS-1: scripts/api_keysets.py compares the key sets of two captures of the API."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "api_keysets.py"
_spec = importlib.util.spec_from_file_location("api_keysets", SCRIPT)
ak = importlib.util.module_from_spec(_spec)
sys.modules["api_keysets"] = ak  # its dataclass looks its module up while it is defined
_spec.loader.exec_module(ak)


def write(folder: Path, files: dict[str, Any]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, doc in files.items():
        (folder / name).write_text(json.dumps(doc), encoding="utf-8")
    return folder


def run(tmp_path: Path, before: dict[str, Any], after: dict[str, Any], *flags: str):
    old, new = write(tmp_path / "before", before), write(tmp_path / "after", after)
    return ak.main([*flags, str(old), str(new)])


def compare(before: Any, after: Any) -> tuple[list[str], list[str]]:
    return ak.differences(ak.shape_of(before), ak.shape_of(after))


def event(kind: str, **values: Any) -> dict[str, Any]:
    return {"event": kind, "at": "2026-01-01T00:00:00Z", "network": "net-a", "values": values}


def test_an_event_kind_absent_from_the_newest_events_is_no_difference(tmp_path, capsys) -> None:
    # The 2 Dec case: one capture's tape holds an overlap event, the other's newest events do not.
    overlap = event("ip_overlap", share=0.2, peers=3, runs=40)
    before = {"tape": [overlap, event("latency_rise", ms=9)]}
    after = {"tape": [event("latency_rise", ms=12), event("latency_rise", ms=7)]}
    assert run(tmp_path, {"home-24h.json": before}, {"home-24h.json": after}) == 0
    out = capsys.readouterr().out
    assert "DIFF" not in out
    assert "info home-24h.json: event kinds in one capture only at .tape[]" in out
    assert "before ['ip_overlap'], after []" in out
    assert "api_keysets: 1 files compared, 0 with a difference" in out


def test_a_values_key_missing_for_a_kind_in_both_captures_is_a_difference() -> None:
    before = {"tape": [event("ip_overlap", share=0.2, peers=3)]}
    after = {"tape": [event("ip_overlap", share=0.3)]}
    assert compare(before, after) == (["removed .tape[]<ip_overlap>.values.peers"], [])


def test_a_removed_object_key_is_a_difference(tmp_path, capsys) -> None:
    before = {"generatedAt": "x", "networks": [{"slug": "net-a", "score": 1}]}
    after = {"networks": [{"slug": "net-a", "score": 2}]}
    assert run(tmp_path, {"overlap-7d.json": before}, {"overlap-7d.json": after}) == 1
    out = capsys.readouterr().out
    assert "DIFF overlap-7d.json: removed .generatedAt" in out
    assert "api_keysets: 1 files compared, 1 with a difference" in out


def test_an_added_key_is_a_difference() -> None:
    before = {"networks": [{"slug": "net-a"}]}
    after = {"networks": [{"slug": "net-a", "rank": 1}]}
    assert compare(before, after) == (["added .networks[].rank"], [])


def test_a_list_item_missing_a_key_its_neighbours_have_is_no_difference() -> None:
    before = {"networks": [{"slug": "net-a", "note": "x"}, {"slug": "net-b"}]}
    after = {"networks": [{"slug": "net-c"}, {"slug": "net-d", "note": "y"}]}
    assert compare(before, after) == ([], [])


def test_a_type_change_is_a_difference() -> None:
    before = {"score": 1, "range": {"from": "a"}}
    after = {"score": "1", "range": [{"from": "a"}]}
    found, _ = compare(before, after)
    assert "type .score: number -> string" in found
    assert "type .range: object -> list" in found


def test_null_against_any_type_is_no_difference() -> None:
    assert compare({"score": None, "ok": True}, {"score": 0.5, "ok": None}) == ([], [])


def test_keys_under_a_null_or_an_empty_list_are_counted_not_compared(tmp_path, capsys) -> None:
    before = {"tape": [], "latency": None, "na": ["latency"], "networks": [{"slug": "net-a"}]}
    after = {"tape": [{"at": "t", "kind": "x"}], "latency": {"p50": 1}, "networks": [{"slug": "b"}]}
    assert compare(before, after) == (
        [],
        ["added .latency.p50", "added .tape[]", "added .tape[].at", "added .tape[].kind"],
    )
    files = {"net-a.json": before}, {"net-a.json": after}
    assert run(tmp_path, *files, "--verbose") == 0
    out = capsys.readouterr().out
    assert "info net-a.json: not compared, no evidence on one side: 4 paths" in out
    assert "info net-a.json:   added .tape[].kind" in out


def test_an_object_gone_null_with_its_na_reason_is_data(tmp_path, capsys) -> None:
    # The 3 Dec case: no cheaper alternative qualified, so the field is null with a reason, and
    # `naReasons` (left out when empty) appears.
    before = {"stats": {"24h": {"alternative": {"slug": "net-b", "costPer1k": 1.2}, "na": []}}}
    reason = {"alternative": "no_cheaper_peer"}
    after = {"stats": {"24h": {"alternative": None, "na": [], "naReasons": reason}}}
    assert compare(before, after) == (
        [],
        ["removed .stats.24h.alternative.costPer1k", "removed .stats.24h.alternative.slug"],
    )
    assert run(tmp_path, {"net-a.json": before}, {"net-a.json": after}, "--verbose") == 0
    out = capsys.readouterr().out
    assert "DIFF" not in out
    assert "info net-a.json: N/A data added .stats.24h.naReasons: alternative" in out
    assert run(tmp_path, {"net-a.json": before}, {"net-a.json": after}) == 0
    assert "N/A data" not in capsys.readouterr().out


def test_a_change_its_na_reasons_do_not_explain_is_a_difference() -> None:
    before = {"stats": {"24h": {"alternative": {"slug": "net-b"}, "costPer1k": 1.0}}}
    after = {"stats": {"24h": {"alternative": None, "naReasons": {"latencyDeltaPct": "x"}}}}
    found, unseen = compare(before, after)
    assert found == [
        "removed .stats.24h.costPer1k",
        "type .stats.24h.alternative: object -> null",
    ]
    assert unseen == ["removed .stats.24h.alternative.slug"]
    assert compare(after, before)[0] == [
        "added .stats.24h.costPer1k",
        "type .stats.24h.alternative: null -> object",
    ]


def test_an_event_value_gone_null_with_its_na_reason_is_data() -> None:
    before = {"changelog": [event("catalog", plan={"gb": 5})]}
    after = {"changelog": [{**event("catalog", plan=None), "naReasons": {"values.plan": "x"}}]}
    assert compare(before, after) == ([], ["removed .changelog[]<catalog>.values.plan.gb"])
    assert compare({"changelog": [event("catalog", plan=None)]}, before)[0] == [
        "type .changelog[]<catalog>.values.plan: null -> object"
    ]


def test_an_entry_added_to_na_reasons_only_is_data() -> None:
    before = {"score": None, "rank": None, "naReasons": {"score": "few_requests"}}
    reasons = {"score": "few_requests", "rank": "held"}
    na = {"na": ["score", "rank"], "naReason": "x", "naReasons": reasons}
    after = {"score": None, "rank": None, **na}
    assert compare(before, after) == ([], [])
    assert ak.na_changes(ak.shape_of(before), ak.shape_of(after)) == [
        "N/A data added .na: rank",
        "N/A data added .na: score",
        "N/A data added .naReasons: rank",
    ]


def test_na_paths_name_list_positions_and_keys_from_their_entity() -> None:
    plans = {"plans": [{"gb": 5, "ips": 3}]}
    before = {"profile": {"pricing": plans, "targets": {"web": {"mb": 1}}}}
    na = ["pricing.plans[0].ips", "targets[web]", 7]
    after = {"profile": {"pricing": {"plans": [{"gb": 5}]}, "targets": {}, "na": na}}
    assert compare(before, after) == (
        [],
        [
            "removed .profile.pricing.plans[].ips",
            "removed .profile.targets.web",
            "removed .profile.targets.web.mb",
        ],
    )


def test_a_contract_null_object_gone_null_is_no_difference() -> None:
    # The API never lists a null by contract in `na` (a reseller signature that is not there).
    before = {"networks": [{"slug": "a", "likelyUpstream": {"slug": "b"}, "na": []}]}
    after = {"networks": [{"slug": "a", "likelyUpstream": None, "na": []}]}
    assert compare(before, after) == ([], ["removed .networks[].likelyUpstream.slug"])
    upstream = {"insights": {"exclusivity": [{"upstream": {"slug": "b"}}]}}
    assert compare(upstream, {"insights": {"exclusivity": [{"upstream": None}]}})[0] == []
    plans = {"productMeasurements": {"res": {"pricing": {"plans": [{"catalog": {"tier": {}}}]}}}}
    gone = {"productMeasurements": {"res": {"pricing": {"plans": [{"catalog": {"tier": None}}]}}}}
    assert compare(plans, gone)[0] == []


def test_tape_rows_and_their_values_are_null_by_contract() -> None:
    before = {"tape": [{**event("move", cell={"a": 1}), "target": {"id": "x"}}]}
    after = {"tape": [{**event("move", cell=None), "target": None}]}
    assert compare(before, after)[0] == []
    other = {"changelog": [event("move", cell={"a": 1})]}
    assert compare(other, {"changelog": [event("move", cell=None)]})[0] == [
        "type .changelog[]<move>.values.cell: object -> null"
    ]


def test_an_event_field_gone_null_with_its_na_reason_is_data() -> None:
    before = {"changelog": [{**event("outage"), "incident": {"id": 1}}]}
    after = {"changelog": [{**event("outage"), "incident": None, "naReasons": {"incident": "x"}}]}
    assert compare(before, after)[0] == []
    unlisted = {"changelog": [{**event("outage"), "incident": None}]}
    assert compare(before, unlisted)[0] == ["type .changelog[].incident: object -> null"]


def test_na_keys_in_some_list_items_do_not_warn() -> None:
    before = {"rows": [{"slug": "a", "naReasons": {"x": "y"}}, {"slug": "b", "naReasons": {}}]}
    after = {"rows": [{"slug": "a", "naReasons": {"x": "y"}}, {"slug": "b"}]}
    assert ak.warnings(ak.shape_of(before), ak.shape_of(after)) == []


def test_the_contract_nulls_match_the_api() -> None:
    source = (ROOT / "api" / "internal" / "build" / "na.go").read_text(encoding="utf-8")
    block = source.split("var contractNull = map[string]bool{", 1)[1].split("\n}", 1)[0]
    assert set(re.findall(r'"([^"]+)":\s*true', block)) == ak.CONTRACT_NULL
    tape = re.search(r"var tapeContractNull = \[\]string\{([^}]*)\}", source)
    assert tuple(re.findall(r'"([^"]+)"', tape[1])) == ak.TAPE_CONTRACT_NULL


def test_an_empty_object_stays_evidence() -> None:
    assert compare({"limits": {"rate": 1}}, {"limits": {}}) == (["removed .limits.rate"], [])


def test_a_key_dropped_from_some_items_warns_without_failing(tmp_path, capsys) -> None:
    before = {"networks": [{"slug": "net-a", "score": 1}, {"slug": "net-b", "score": 2}]}
    after = {"networks": [{"slug": "net-a", "score": 1}, {"slug": "net-b"}, {"slug": "net-c"}]}
    assert run(tmp_path, {"overlap-7d.json": before}, {"overlap-7d.json": after}) == 0
    out = capsys.readouterr().out
    assert "WARN overlap-7d.json: .networks[].score in 2/2 items before, 1/3 after" in out
    assert "DIFF" not in out


def test_a_file_in_one_folder_only_is_a_difference_unless_allowed(tmp_path, capsys) -> None:
    before = {"home-24h.json": {"a": 1}, "net-a.json": {"b": 1}}
    after = {"home-24h.json": {"a": 2}, "net-c.json": {"b": 1}}
    assert run(tmp_path, before, after) == 1
    out = capsys.readouterr().out
    assert "MISSING in after: net-a.json" in out
    assert "MISSING in before: net-c.json" in out
    assert "api_keysets: 1 files compared, 2 with a difference" in out
    assert run(tmp_path, before, after, "--allow-missing") == 0
    assert "MISSING in after: net-a.json (allowed)" in capsys.readouterr().out


def test_an_unreadable_answer_is_a_difference(tmp_path, capsys) -> None:
    old, new = write(tmp_path / "before", {"a.json": {}}), write(tmp_path / "after", {})
    (new / "a.json").write_text("{not json", encoding="utf-8")
    assert ak.main([str(old), str(new)]) == 1
    assert "UNREADABLE a.json" in capsys.readouterr().out


def test_a_missing_folder_is_a_usage_error(tmp_path, capsys) -> None:
    assert ak.main([str(tmp_path / "nowhere"), str(tmp_path)]) == 2
    assert "is not a folder" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "name"),
    [
        (None, None),
        (True, "boolean"),
        (3, "number"),
        (2.5, "number"),
        ("s", "string"),
        ({}, "object"),
        ([], "list"),
    ],
)
def test_type_names(value: Any, name: str | None) -> None:
    assert ak.type_name(value) == name
