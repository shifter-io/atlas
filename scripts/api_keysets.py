#!/usr/bin/env python3
"""Compare the key sets of two captures of the public API answers (API-KEYSETS-1).

Usage: api_keysets.py [--allow-missing] [--verbose] BEFORE_DIR AFTER_DIR

The release gate "the API gained or lost no key" (docs/release-checklist.md). Each folder holds
the JSON answers of one capture under the same file names (for example overlap-7d.json,
home-24h.json, net-<slug>.json); every JSON file present in both folders is compared:

- Objects: a key added or removed at any path is a difference. Paths read like
  `.networks[].slug`; `[]` stands for the items of a list.
- Lists: items are compared by the UNION of their keys per path, so an item with fewer keys than
  its neighbours is no difference. A key in every item of a list before and in only some items
  after prints a WARN line with the counts; it is not a difference (it may be data).
- Event-shaped lists (items with `event` and a `values` object, such as `.tape[]` and the
  /v1/events items): the `values` keys are compared per event kind, as
  `.tape[]<ip_overlap>.values.peers`. A kind present in one capture only is no difference
  (printed as info); a key missing for a kind present in both is.
- Types: a value changing type at a path (number to string, object to list) is a difference.
  `null` against any type is not, because the API serves `null` with an `na` reason, except an
  object against a `null` that its capture does not list in `na`/`naReasons` (a real type
  change, printed as `object -> null`). A null by contract, which the API never lists
  (`CONTRACT_NULL`, a copy of the API's own set), is explained all the same. In the same way,
  the keys under a value that is null, or under a list that is empty, in the other capture are
  no difference: that capture has no evidence for them. Their count is printed per file ("not
  compared, no evidence on one side"), and with --verbose their paths, so a whole subtree gone
  null stays visible.
- N/A reasons (API-KEYSETS-2): `na`, `naReason` and `naReasons` are data, not keys. Their
  entries are the paths of an entity's nulls (from that entity, list positions as `[]`), so
  they never count as added or removed keys, and appearing or vanishing (`naReasons` is left
  out when empty) is no difference either; --verbose lists their changed entries. A path
  missing or null in a capture that lists it there (or a parent of it) is no difference: its
  keys are counted as "no evidence on one side".
- A file present in one folder only is reported, and is a difference unless --allow-missing.

Python standard library only, no network access. Exit 0 when no file has a difference, 1 when
one has, 2 when a folder does not exist.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

Qual = tuple[str, str]  # (path of an event list's items, event kind)
NA_KEYS = frozenset({"na", "naReason", "naReasons"})  # N/A reasons: data, never keys
_POSITION = re.compile(r"\[([^\]]*)\]")
_KIND = re.compile(r"<[^>]*>")
# Nulls by contract, never listed in `na` (api/internal/build/na.go: contractNull, as patterns
# from the entity with list positions as `[]`; a path ending in one is explained) ...
CONTRACT_NULL = frozenset(
    {
        "pricing.plans[].catalog.tier",
        "framework",
        "overlap.likelyUpstream",
        "pricing.plans[].gb",
        "pricing.plans[].ips",
        "at",
        "invoiceMonth",
        "linkedRunId",
        "providerReply",
        "rejectionReason",
        "overlapShare",
        "providerSlug",
        "providerName",
        "delta",
        "group",
        "incidents[].endedAt",
        "observedDays",
        "market.observedDays",
        "likelyUpstream",
        "insights.exclusivity[].upstream",
        "profile",
        "partialCostPer1k",
        "partialCostPer1kAllTargets",
    }
)
# ... and a tape row's fields that are (tapeContractNull), every null in its values included
TAPE_CONTRACT_NULL = ("country", "region", "target", "severity", "values")
_TAPE_NULL = re.compile(rf"(^|\.)tape\[\]\.({'|'.join(TAPE_CONTRACT_NULL)})(\.|$)")


@dataclass
class Shape:
    """The paths of one JSON answer: their types, parents, event kinds and item counts."""

    types: dict[str, set[str]] = field(default_factory=dict)
    parent: dict[str, str] = field(default_factory=dict)
    quals: dict[str, frozenset[Qual]] = field(default_factory=dict)
    kinds: dict[str, set[str]] = field(default_factory=dict)
    items: dict[str, int] = field(default_factory=dict)
    carried: dict[tuple[str, str], int] = field(default_factory=dict)
    explained: set[str] = field(default_factory=set)
    na_data: set[str] = field(default_factory=set)


def type_name(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "object" if isinstance(value, dict) else "list"


def is_event(item: Any) -> bool:
    return isinstance(item, dict) and "event" in item and isinstance(item.get("values"), dict)


def shape_of(doc: Any) -> Shape:
    shape = Shape()
    _add(shape, "", "", doc, frozenset())
    return shape


def _add(shape: Shape, path: str, parent: str, value: Any, quals: frozenset[Qual]) -> None:
    types = shape.types.setdefault(path, set())
    name = type_name(value)
    if name:
        types.add(name)
    shape.parent.setdefault(path, parent)
    shape.quals.setdefault(path, quals)
    if isinstance(value, dict):
        for key, child in value.items():
            if key in NA_KEYS:
                _add_na(shape, f"{path}.{key}", path, child)
            else:
                _add(shape, f"{path}.{key}", path, child, quals)
    elif isinstance(value, list):
        for item in value:
            if is_event(item):
                _add_event(shape, path, item, quals)
                continue
            if isinstance(item, dict):
                _count(shape, path + "[]", item)
            _add(shape, path + "[]", path, item, quals)


def _add_na(shape: Shape, path: str, entity: str, value: Any, kind: str | None = None) -> None:
    """Record an entity's N/A entries as data and the paths of the nulls they explain; on an
    event item (`kind`), a `values.<key>` entry names that kind's value."""
    names = value if isinstance(value, dict | list) else []
    for name in (n for n in names if isinstance(n, str)):
        shape.na_data.add(f"{path}: {name}")
        base = f"{entity}<{kind}>" if kind and name.startswith("values.") else entity
        # `plans[3]` is a list position; `targets[<id>]` may also be an object's key
        listed = _POSITION.sub("[]", name)
        keyed = _POSITION.sub(lambda m: f".{m[1]}" if m[1] and not m[1].isdigit() else "[]", name)
        shape.explained |= {f"{base}.{listed}", f"{base}.{keyed}"}


def _contract_null(path: str) -> bool:
    plain = _KIND.sub("", path)
    if _TAPE_NULL.search(plain):
        return True
    parts = plain.lstrip(".").split(".")
    return any(".".join(parts[i:]) in CONTRACT_NULL for i in range(len(parts)))


def _count(shape: Shape, items: str, item: dict[str, Any]) -> None:
    shape.items[items] = shape.items.get(items, 0) + 1
    for key in item.keys() - NA_KEYS:
        shape.carried[items, key] = shape.carried.get((items, key), 0) + 1


def _add_event(shape: Shape, path: str, item: dict[str, Any], quals: frozenset[Qual]) -> None:
    items, kind = path + "[]", str(item["event"])
    shape.kinds.setdefault(items, set()).add(kind)
    rest = {k: v for k, v in item.items() if k != "values" and k not in NA_KEYS}
    _add(shape, items, path, rest, quals)
    _add(shape, items + ".values", items, {}, quals)
    for key in NA_KEYS & item.keys():
        _add_na(shape, f"{items}<{kind}>.{key}", items, item[key], kind)
    inner = quals | {(items, kind)}
    for key, child in item["values"].items():
        _add(shape, f"{items}<{kind}>.values.{key}", items + ".values", child, inner)


def _opaque(path: str, shape: Shape) -> bool:
    """True when `shape` saw `path` only as null, or only as an empty list."""
    types = shape.types[path]
    return not types or ("list" in types and path + "[]" not in shape.types)


def _verdict(path: str, own: Shape, other: Shape) -> str:
    """For a path seen in `own` only: "kind" when its event kind is not in `other`, "unseen"
    when `other` lists it or a parent of it as N/A, or saw its nearest common parent only as
    null or an empty list, else "diff"."""
    if any(kind not in other.kinds.get(items, set()) for items, kind in own.quals[path]):
        return "kind"
    ancestor = path
    while ancestor not in other.types:
        if ancestor in other.explained:
            return "unseen"
        ancestor = own.parent[ancestor]
    return "unseen" if _opaque(ancestor, other) else "diff"


def differences(before: Shape, after: Shape) -> tuple[list[str], list[str]]:
    """The differences, and the paths not compared because one side has no evidence."""
    found, unseen = [], []
    for word, own, other in (("removed", before, after), ("added", after, before)):
        for path in sorted(own.types.keys() - other.types.keys()):
            verdict = _verdict(path, own, other)
            if verdict == "diff":
                found.append(f"{word} {path}")
            elif verdict == "unseen":
                unseen.append(f"{word} {path}")
    for path in sorted(before.types.keys() & after.types.keys()):
        old, new = before.types[path], after.types[path]
        if (old and new and old != new) or _unexplained_null(path, before, after):
            found.append(f"type {path}: {_types(old)} -> {_types(new)}")
    return found, unseen


def _types(names: set[str]) -> str:
    return "/".join(sorted(names)) or "null"


def _unexplained_null(path: str, before: Shape, after: Shape) -> bool:
    """An object in one capture and only null in the other, which does not list it as N/A."""
    for null, obj in ((before, after), (after, before)):
        if not null.types[path] and "object" in obj.types[path]:
            return path not in null.explained and not _contract_null(path)
    return False


def na_changes(before: Shape, after: Shape) -> list[str]:
    """The N/A entries in one capture only (data: printed with --verbose, never a difference)."""
    old, new = before.na_data, after.na_data
    return [f"N/A data removed {e}" for e in sorted(old - new)] + [
        f"N/A data added {e}" for e in sorted(new - old)
    ]


def warnings(before: Shape, after: Shape) -> list[str]:
    """Keys in every item of a list before and in only some items after (not a difference)."""
    out = []
    for items, key in sorted(before.carried.keys() & after.carried.keys()):
        old, new = before.items[items], after.items[items]
        kept = after.carried[items, key]
        if before.carried[items, key] == old and kept < new:
            out.append(f"{items}.{key} in {old}/{old} items before, {kept}/{new} after")
    return out


def one_side_kinds(before: Shape, after: Shape) -> list[str]:
    out = []
    for items in sorted(before.kinds.keys() | after.kinds.keys()):
        old, new = before.kinds.get(items, set()), after.kinds.get(items, set())
        if old != new:
            only = f"before {sorted(old - new)}, after {sorted(new - old)}"
            out.append(f"event kinds in one capture only at {items}: {only}")
    return out


def compare_file(name: Path, before: Path, after: Path, verbose: bool) -> tuple[list[str], bool]:
    """The lines printed for one file in both folders, and whether it has a difference."""
    try:
        old = shape_of(json.loads((before / name).read_text(encoding="utf-8")))
        new = shape_of(json.loads((after / name).read_text(encoding="utf-8")))
    except (OSError, ValueError) as error:
        return [f"UNREADABLE {name}: {error}"], True
    found, unseen = differences(old, new)
    lines = [f"DIFF {name}: {line}" for line in found]
    lines += [f"WARN {name}: {line}" for line in warnings(old, new)]
    lines += [f"info {name}: {line}" for line in one_side_kinds(old, new)]
    if unseen:
        lines.append(f"info {name}: not compared, no evidence on one side: {len(unseen)} paths")
        lines += [f"info {name}:   {line}" for line in unseen if verbose]
    if verbose:
        lines += [f"info {name}: {line}" for line in na_changes(old, new)]
    return lines, bool(found)


def compare_dirs(
    before: Path, after: Path, allow_missing: bool = False, verbose: bool = False
) -> tuple[list[str], int]:
    """Every line to print, and the number of files with a difference."""
    old = {p.relative_to(before) for p in before.rglob("*.json")}
    new = {p.relative_to(after) for p in after.rglob("*.json")}
    lines, bad = [], 0
    for name in sorted(old | new):
        if name not in old or name not in new:
            side = "after" if name in old else "before"
            lines.append(f"MISSING in {side}: {name}{' (allowed)' if allow_missing else ''}")
            bad += not allow_missing
            continue
        found, differs = compare_file(name, before, after, verbose)
        lines += found
        bad += differs
    lines.append(f"api_keysets: {len(old & new)} files compared, {bad} with a difference")
    return lines, bad


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the key sets of two API captures.")
    parser.add_argument("before", type=Path, help="folder of the capture before the release")
    parser.add_argument("after", type=Path, help="folder of the capture after the release")
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="a file in one folder only is reported but is no difference",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="list the paths not compared for lack of evidence on one side, and N/A changes",
    )
    args = parser.parse_args(argv)
    for folder in (args.before, args.after):
        if not folder.is_dir():
            print(f"api_keysets: {folder} is not a folder", file=sys.stderr)
            return 2
    lines, bad = compare_dirs(args.before, args.after, args.allow_missing, args.verbose)
    print("\n".join(lines))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
