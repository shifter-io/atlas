"""Normalising and comparing API answers for endpoint_snapshot.py (ENDPOINT-COMPARE-1).

The volatile list (scripts/api/volatile-fields.txt) names the fields removed before an answer
is saved and again before two are compared. One line per field: `<route> <path>  # <reason>`,
where <route> is a route pattern as `siteapi routes` prints it (`/v1/networks/{slug}`) or `*`
for every route, and <path> is dot-separated keys, `[]` any list item, `*` any key and `**`
any depth (`**.generatedAt`). A line without a reason is refused: every entry is reviewed.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ABSENT = "<absent>"
MAX_DIFFS = 200  # diffs kept per request in the report (all are counted)
MAX_VALUE = 200  # characters of a value kept in the report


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
        if not m or (not m.group(1) and not m.group(2)):
            raise VolatileListError(f"bad path {path!r}")
        if m.group(1):
            out.append(m.group(1))
        out.extend(["[]"] * (len(m.group(2)) // 2))
    if out[-1] in ("[]", "**"):
        raise VolatileListError(f"path {path!r} must end with a key")
    return tuple(out)


def load_volatile(path: Path) -> list[Volatile]:
    """Every entry of the volatile list; VolatileListError names the first bad line."""
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        body, _, reason = line.partition("#")
        if not body.strip():
            continue
        parts = body.split()
        if len(parts) != 2 or not reason.strip():
            raise VolatileListError(f"{path.name}:{n}: want '<route> <path>  # <reason>'")
        if parts[0] != "*" and not parts[0].startswith("/"):
            raise VolatileListError(f"{path.name}:{n}: route {parts[0]!r} is not a pattern or *")
        try:
            out.append(Volatile(parts[0], _tokens(parts[1]), reason.strip()))
        except VolatileListError as e:
            raise VolatileListError(f"{path.name}:{n}: {e}") from None
    return out


def _children(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return list(value.values())
    return list(value) if isinstance(value, list) else []


def _strip(value: Any, pat: tuple[str, ...]) -> None:
    head, rest = pat[0], pat[1:]
    if head == "**":
        _strip(value, rest)
        for child in _children(value):
            _strip(child, pat)
        return
    if head == "[]":
        for item in value if isinstance(value, list) else []:
            _strip(item, rest)
        return
    if not isinstance(value, dict):
        return
    for key in list(value) if head == "*" else [head] if head in value else []:
        if rest:
            _strip(value[key], rest)
        else:
            del value[key]


def strip_volatile(body: Any, route: str, volatile: list[Volatile]) -> Any:
    """body without the volatile fields of route (in place; returned for chaining)."""
    for v in volatile:
        if v.route in ("*", route):
            _strip(body, v.path)
    return body


def normalise(raw: bytes, route: str, volatile: list[Volatile]) -> Any:
    """The parsed JSON body without its volatile fields; a body that is not JSON is kept as
    its text, so a change still shows."""
    try:
        body = json.loads(raw)
    except ValueError:
        return {"_text": raw.decode("utf-8", "replace")}
    return strip_volatile(body, route, volatile)


def diff(a: Any, b: Any, path: str = "") -> list[tuple[str, Any, Any]]:
    """Every (path, before, after) where a and b differ; list items by position."""
    if type(a) is not type(b) and not (_number(a) and _number(b)):
        return [(path or ".", a, b)]
    if isinstance(a, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            sub = f"{path}.{k}"
            if k not in a or k not in b:
                out.append((sub, a.get(k, ABSENT), b.get(k, ABSENT)))
            else:
                out.extend(diff(a[k], b[k], sub))
        return out
    if isinstance(a, list):
        out = []
        for i in range(max(len(a), len(b))):
            sub = f"{path}[{i}]"
            if i >= len(a) or i >= len(b):
                out.append((sub, a[i] if i < len(a) else ABSENT, b[i] if i < len(b) else ABSENT))
            else:
                out.extend(diff(a[i], b[i], sub))
        return out
    return [] if a == b else [(path or ".", a, b)]


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def generic(path: str) -> str:
    """path with its list positions as [], to count differences by field."""
    return re.sub(r"\[\d+\]", "[]", path)


def short(value: Any) -> str:
    text = json.dumps(value, sort_keys=True) if value is not ABSENT else ABSENT
    return text if len(text) <= MAX_VALUE else text[:MAX_VALUE] + "..."


@dataclass
class RouteResult:
    """One route's comparison: variants compared, differing, and paths by count."""

    compared: int = 0
    differing: int = 0
    problems: int = 0
    paths: dict[str, int] = field(default_factory=dict)

    def line(self, route: str) -> str:
        top = sorted(self.paths.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        fields = ", ".join(f"{p} ({n})" for p, n in top)
        state = "ok" if not (self.differing or self.problems) else "DIFF"
        text = f"{state} {route}: {self.compared} variants, {self.differing} differ"
        if self.problems:
            text += f", {self.problems} missing or non-2xx"
        return text + (f": {fields}" if fields else "")


# The snapshot folder: MANIFEST names every planned request (id -> route); each answer is one
# file under answers/, named by the SHA-256 of its request id.
MANIFEST = "snapshot.json"


def ok_status(status: int, allowed: frozenset[int] = frozenset()) -> bool:
    return 200 <= status < 300 or status in allowed


def answer_path(folder: Path, rid: str) -> Path:
    return folder / "answers" / (hashlib.sha256(rid.encode()).hexdigest()[:32] + ".json")


def read_answer(folder: Path, rid: str) -> dict[str, Any] | None:
    f = answer_path(folder, rid)
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def _compare_one(rid: str, a: dict | None, b: dict | None, ctx: dict) -> dict | None:
    """The report entry of one request, None when it is the same in both."""
    if a is None or b is None:
        return {"id": rid, "problem": "missing in " + ("before" if a is None else "after")}
    sa, sb = a["status"], b["status"]
    if sa != sb or not ok_status(sa, ctx["allowed"]):
        return {"id": rid, "problem": f"status {sa} before, {sb} after"}
    route = a["route"]
    found = diff(
        strip_volatile(a["body"], route, ctx["volatile"]),
        strip_volatile(b["body"], route, ctx["volatile"]),
    )
    if not found:
        return None
    rows = [{"path": p, "before": short(x), "after": short(y)} for p, x, y in found[:MAX_DIFFS]]
    return {
        "id": rid,
        "differences": len(found),
        "diffs": rows,
        "paths": sorted({generic(p) for p, _, _ in found}),
    }


def compare(
    before: Path, after: Path, volatile: list[Volatile], allowed: frozenset[int]
) -> dict[str, Any]:
    """The comparison of two snapshot folders: per-route results and every differing request.
    Answers are read one pair at a time, so a large snapshot fits in memory."""
    planned = {}
    for folder in (before, after):
        planned.update(json.loads((folder / MANIFEST).read_text(encoding="utf-8"))["planned"])
    routes: dict[str, RouteResult] = {}
    entries = []
    ctx = {"volatile": volatile, "allowed": allowed}
    for rid in sorted(planned):
        res = routes.setdefault(planned[rid], RouteResult())
        res.compared += 1
        entry = _compare_one(rid, read_answer(before, rid), read_answer(after, rid), ctx)
        if entry is None:
            continue
        entries.append(entry)
        if "problem" in entry:
            res.problems += 1
            continue
        res.differing += 1
        for p in entry.pop("paths"):
            res.paths[p] = res.paths.get(p, 0) + 1
    return {
        "requests": len(planned),
        "routes": routes,
        "entries": entries,
        "allowedStatus": sorted(allowed),
    }
