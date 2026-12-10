"""The volatile paths of the data fingerprint (API-DATA-FINGERPRINT-1, data_fingerprint.py): the
list's loader and the SQL that removes its paths from a row's jsonb before the row is hashed.
fingerprint-volatile.txt says what belongs in the list.
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

NAME = re.compile(r"[a-z_][a-z0-9_]*\Z")
KEY = re.compile(r"[A-Za-z0-9_]+\Z")


def load_volatile(path: Path) -> dict[str, list[tuple[str, ...]]]:
    """{table: [path, ...]}: `<schema.table> <column>[.<key>|.[]|.*]...  # <reason>` per line."""
    out: dict[str, list[tuple[str, ...]]] = {}
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        text, _, reason = raw.partition("#")
        if not text.strip():
            continue
        where = f"{path.name}:{n}"
        if not reason.strip():
            raise ValueError(f"{where}: no reason (# why it moves without a data change)")
        fields = text.split()
        steps = tuple(fields[-1].split("."))
        if len(fields) != 2 or not NAME.match(steps[0]) or steps[-1] in ("[]", "*"):
            raise ValueError(f"{where}: want `<schema.table> <column>[.<key>...]  # <reason>`")
        if not all(KEY.match(s) or s in ("[]", "*") for s in steps):
            raise ValueError(f"{where}: a key is letters, digits and _, or [] or *")
        out.setdefault(fields[0], []).append(steps)
    return out


def trie(paths: list[tuple[str, ...]]) -> dict:
    """The paths as nested {step: subtree}, a removed key's None. A path inside a removed key, a
    path given twice and a [] or * level holding anything else are refused."""
    root: dict = {}
    for path in paths:
        node = root
        for step in path[:-1]:
            node = node.setdefault(step, {})
            if node is None:
                raise ValueError(f"fingerprint-volatile.txt: {'.'.join(path)} overlaps another")
        if path[-1] in node:
            raise ValueError(f"fingerprint-volatile.txt: {'.'.join(path)} overlaps another")
        node[path[-1]] = None
    for node in _nodes(root):
        if {"[]", "*"} & node.keys() and len(node) > 1:
            raise ValueError("fingerprint-volatile.txt: a [] or * level holds nothing else")
    return root


def _nodes(node: dict):
    yield node
    for sub in node.values():
        if sub:
            yield from _nodes(sub)


def strip(value: str, node: dict, ids: itertools.count) -> str:
    """SQL of the jsonb value without the trie's paths. Each level is read once (OFFSET 0 keeps
    the planner from repeating it at each use); a value of another type is left as it is."""
    n = next(ids)
    v, sub = f"v{n}", node.get("[]") or node.get("*")
    if "[]" in node:
        body = (
            f"CASE WHEN jsonb_typeof({v}) = 'array' THEN (SELECT coalesce(jsonb_agg("
            f"{strip(f'x{n}', sub, ids)} ORDER BY i{n}), '[]') FROM jsonb_array_elements({v}) "
            f"WITH ORDINALITY a{n}(x{n}, i{n})) ELSE {v} END"
        )
    elif "*" in node:
        body = (
            f"CASE WHEN jsonb_typeof({v}) = 'object' THEN (SELECT coalesce(jsonb_object_agg("
            f"k{n}, {strip(f'x{n}', sub, ids)}), '{{}}') FROM jsonb_each({v}) a{n}(k{n}, x{n})) "
            f"ELSE {v} END"
        )
    else:
        keys, body = ",".join(sorted(k for k, s in node.items() if s is None)), v
        if keys:
            body = f"CASE WHEN jsonb_typeof({v}) = 'object' THEN {v} - '{{{keys}}}'::text[] "
            body += f"ELSE {v} END"
        for key, below in sorted((k, s) for k, s in node.items() if s is not None):
            body = _set(body, key, below, ids)
    return f"(SELECT {body} FROM (SELECT {value} AS {v} OFFSET 0) q{n})"


def _set(value: str, key: str, node: dict, ids: itertools.count) -> str:
    """value with its key's value stripped, when it is an object holding key."""
    w = f"w{next(ids)}"
    test = f"jsonb_typeof({w}) = 'object' AND {w} ? '{key}'"
    new = strip(f"({w}->'{key}')", node, ids)
    body = f"CASE WHEN {test} THEN jsonb_set({w}, '{{{key}}}', {new}) ELSE {w} END"
    return f"(SELECT {body} FROM (SELECT {value} AS {w} OFFSET 0) p{w})"
