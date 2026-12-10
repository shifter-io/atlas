"""Normalising, saving and comparing API answers for endpoint_snapshot.py (ENDPOINT-COMPARE-1).
A snapshot folder holds MANIFEST (request id -> route) and one file per answer under answers/."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ABSENT = "<absent>"
MAX_DIFFS, MAX_VALUE = 200, 200  # diffs kept per request, characters kept per value (report)
MANIFEST = "snapshot.json"


class VolatileListError(ValueError):
    """A volatile list line that is malformed or has no reason."""


@dataclass(frozen=True)
class Volatile:
    route: str
    path: tuple[str, ...]
    reason: str


def _tokens(path: str) -> tuple[str, ...]:
    out: list[str] = []
    for part in path.split("."):
        m = re.fullmatch(r"([^\[\]]*)((?:\[\])*)", part)
        if not m or not part:
            raise VolatileListError(f"bad path {path!r}")
        out += ([m.group(1)] if m.group(1) else []) + ["[]"] * (len(m.group(2)) // 2)
    if out[-1] in ("[]", "**"):
        raise VolatileListError(f"path {path!r} must end with a key")
    return tuple(out)


def load_volatile(path: Path) -> list[Volatile]:
    """Every entry of the volatile list; VolatileListError names the first bad line."""
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        body, _, reason = line.partition("#")
        parts = body.split()
        try:
            if parts and (len(parts) != 2 or not reason.strip()):
                raise VolatileListError("want '<route> <path>  # <reason>'")
            if parts and parts[0] != "*" and not parts[0].startswith("/"):
                raise VolatileListError(f"route {parts[0]!r} is not a pattern or *")
            out += [Volatile(parts[0], _tokens(parts[1]), reason.strip())] if parts else []
        except VolatileListError as e:
            raise VolatileListError(f"{path.name}:{n}: {e}") from None
    return out


def _strip(value: Any, pat: tuple[str, ...]) -> None:
    head, rest = pat[0], pat[1:]
    if head == "**":
        _strip(value, rest)
    kids = (
        value
        if isinstance(value, list)
        else list(value.values())
        if isinstance(value, dict)
        else []
    )
    if head in ("**", "[]"):
        for child in list(kids) if head == "**" or isinstance(value, list) else []:
            _strip(child, pat if head == "**" else rest)
        return
    keys = (list(value) if head == "*" else [head]) if isinstance(value, dict) else []
    for key in (k for k in keys if k in value):
        if rest:
            _strip(value[key], rest)
        else:
            del value[key]


def strip_volatile(body: Any, route: str, volatile: list[Volatile]) -> Any:
    """body without the volatile fields of route (in place, and returned)."""
    for v in volatile:
        if v.route in ("*", route):
            _strip(body, v.path)
    return body


def normalise(raw: bytes, route: str, volatile: list[Volatile]) -> Any:
    """The parsed body without its volatile fields; a body that is not JSON is kept as text."""
    try:
        return strip_volatile(json.loads(raw), route, volatile)
    except ValueError:
        return {"_text": raw.decode("utf-8", "replace")}


def _number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def diff(a: Any, b: Any, path: str = "") -> list[tuple[str, Any, Any]]:
    """Every (path, before, after) where a and b differ; list items by position."""
    if isinstance(a, dict) and isinstance(b, dict):
        keys, wrap = sorted(set(a) | set(b)), (".", "")
    elif isinstance(a, list) and isinstance(b, list):
        keys, wrap, a, b = (
            range(max(len(a), len(b))),
            ("[", "]"),
            dict(enumerate(a)),
            dict(enumerate(b)),
        )
    elif a == b and (type(a) is type(b) or _number(a) and _number(b)):
        return []
    else:
        return [(path or ".", a, b)]
    out = []
    for k in keys:
        sub = f"{path}{wrap[0]}{k}{wrap[1]}"  # never str.format: a key may hold a brace
        if k in a and k in b:
            out += diff(a[k], b[k], sub)
        else:
            out.append((sub, a.get(k, ABSENT), b.get(k, ABSENT)))
    return out


def short(value: Any) -> str:
    text = ABSENT if value is ABSENT else json.dumps(value, sort_keys=True)
    return text if len(text) <= MAX_VALUE else text[:MAX_VALUE] + "..."


def ok_status(status: int, allowed: frozenset[int] = frozenset()) -> bool:
    return 200 <= status < 300 or status in allowed


def answer_path(folder: Path, rid: str) -> Path:
    return folder / "answers" / (hashlib.sha256(rid.encode()).hexdigest()[:32] + ".json")


def read_answer(folder: Path, rid: str) -> dict[str, Any] | None:
    f = answer_path(folder, rid)
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def write_private(f: Path, text: str) -> None:
    """Writes text to f, mode 600, replacing it whole."""
    tmp = f.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        fh.write(text)
    tmp.replace(f)


@dataclass
class RouteResult:
    """One route's comparison: variants compared, differing, and differing paths by count."""

    compared: int = 0
    differing: int = 0
    problems: int = 0
    paths: dict[str, int] = field(default_factory=dict)

    def line(self, route: str) -> str:
        top = sorted(self.paths.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        text = f"{'DIFF' if self.differing or self.problems else 'ok'} {route}: "
        text += f"{self.compared} variants, {self.differing} differ"
        text += f", {self.problems} missing or non-2xx" if self.problems else ""
        return text + (": " + ", ".join(f"{p} ({n})" for p, n in top) if top else "")


def _compare_one(rid: str, a: dict | None, b: dict | None, ctx: dict) -> dict | None:
    """The report entry of one request, None when it is the same in both."""
    if a is None or b is None:
        return {"id": rid, "problem": "missing in " + ("before" if a is None else "after")}
    if a["status"] != b["status"] or not ok_status(a["status"], ctx["allowed"]):
        return {"id": rid, "problem": f"status {a['status']} before, {b['status']} after"}
    vol = ctx["volatile"]
    found = diff(
        strip_volatile(a["body"], a["route"], vol), strip_volatile(b["body"], a["route"], vol)
    )
    rows = [{"path": p, "before": short(x), "after": short(y)} for p, x, y in found[:MAX_DIFFS]]
    paths = sorted({re.sub(r"\[\d+\]", "[]", p) for p, _, _ in found})
    return {"id": rid, "differences": len(found), "diffs": rows, "paths": paths} if found else None


def compare(before: Path, after: Path, volatile: list[Volatile], allowed: frozenset[int]) -> dict:
    """Two snapshot folders compared: per-route results and every differing request. Answers
    are read one pair at a time, so a large snapshot fits in memory."""
    planned: dict[str, str] = {}
    for folder in (before, after):
        planned.update(json.loads((folder / MANIFEST).read_text(encoding="utf-8"))["planned"])
    routes: dict[str, RouteResult] = {}
    entries = []
    for rid in sorted(planned):
        res = routes.setdefault(planned[rid], RouteResult())
        res.compared += 1
        ctx = {"volatile": volatile, "allowed": allowed}
        entry = _compare_one(rid, read_answer(before, rid), read_answer(after, rid), ctx)
        if entry is not None:
            entries.append(entry)
            res.problems += "problem" in entry
            res.differing += "problem" not in entry
            for p in entry.pop("paths", []):
                res.paths[p] = res.paths.get(p, 0) + 1
    return {"requests": len(planned), "routes": routes, "entries": entries}
