"""Planning the requests of endpoint_snapshot.py (ENDPOINT-COMPARE-1): the values each route is
asked with, read from the API under test's own index answers, and every variant of a route."""

from __future__ import annotations

import itertools
import urllib.parse
from dataclasses import dataclass
from typing import Any

import snapshot_diff as sd

# Kept as they are in a path segment, as Go's url.PathEscape keeps them (the API's canonical form).
PATH_SAFE = "$&+:=@"
# Path values that name content (a hash): the request id keeps the placeholder, so two
# snapshots of different data still pair the same request.
OPAQUE_SOURCES = {"dataset-file", "methodology"}
INDEX_ROUTES = [
    "/v1/networks",
    "/v1/countries",
    "/v1/targets",
    "/v1/coverage",
    "/v1/meta",
    "/v1/dataset",
]


@dataclass
class Request:
    id: str  # the request, stable across data: path and sorted query
    route: str  # the route pattern
    url: str  # path and query as sent
    path_values: dict[str, str]
    query: dict[str, str]


def make_request(route: dict, path_values: dict[str, str], query: dict[str, str]) -> Request:
    path = ident = route["pattern"]
    for p in route["path"]:
        value = urllib.parse.quote(path_values[p["name"]], safe=PATH_SAFE)
        path = path.replace("{" + p["name"] + "}", value)
        if p.get("source") not in OPAQUE_SOURCES:
            ident = ident.replace("{" + p["name"] + "}", value)
    qs = urllib.parse.urlencode(sorted(query.items()))
    tail = "?" + qs if qs else ""
    return Request(ident + tail, route["pattern"], path + tail, path_values, query)


def _body(rec: dict) -> dict:
    return rec["body"] if sd.ok_status(rec["status"]) and isinstance(rec["body"], dict) else {}


def _name(url_path: str | None) -> list[str]:
    return [url_path.rsplit("/", 1)[-1]] if url_path else []


def discover(
    snap: Any, by_pattern: dict[str, dict], kinds: list[str], cap: int | None
) -> dict[str, Any]:
    """The values the API under test lists in its own index answers, by source name."""
    recs = {
        p: snap.fetch(make_request(by_pattern[p], {}, {})) for p in INDEX_ROUTES if p in by_pattern
    }
    body = {p: _body(r) for p, r in recs.items()}
    nets = [
        (n["slug"], n.get("kinds") or [n.get("kind", "")])
        for n in body.get("/v1/networks", {}).get("networks", [])
    ]
    nets = nets[:cap]
    countries = [c["countryCode"] for c in body.get("/v1/countries", {}).get("countries", [])][:cap]
    method = (body.get("/v1/meta", {}).get("snapshot") or {}).get("methodologyUrl")
    dataset = recs.get("/v1/dataset")
    return {
        "networks": [slug for slug, _ in nets],
        "network-kinds": dict(nets),
        "countries": countries,
        "targets": [t["id"] for t in body.get("/v1/targets", {}).get("targets", [])][:cap],
        "coverage": [p["id"] for p in body.get("/v1/coverage", {}).get("providers", [])][:cap],
        "methodology": _name(method),
        "dataset-file": _name(dataset["final"])
        if dataset and sd.ok_status(dataset["status"])
        else [],
        "search": [slug for slug, _ in nets],
        "query": [countries[0].lower()] if countries else ["as"],
        "kinds": kinds,
        "places": {},  # (dimension, range) -> keys, filled from the place lists asked
    }


def path_combos(route: dict, src: dict) -> list[dict[str, str]]:
    """Every combination of route's path values; a {slug} network is each network and all."""
    lists = []
    for p in route["path"]:
        vals = p.get("values") or src.get(p.get("source"), [])
        if p.get("source") == "networks":
            vals = [*vals, "all"]
        lists.append([(p["name"], v) for v in vals])
    return [dict(c) for c in itertools.product(*lists)]


def param_values(p: dict, path_values: dict[str, str], src: dict) -> list[str] | None:
    """The values to ask query parameter p with; None for one that is never varied."""
    if p.get("values"):
        return p["values"]
    source = p.get("source")
    if p["name"] == "kind" and source == "kinds" and "slug" in path_values:
        # A network answers its own kinds; "all" only its default.
        return src["network-kinds"].get(path_values["slug"], [])
    vals = src.get(source)
    return vals if isinstance(vals, list) else None


def plan_route(route: dict, src: dict, unvaried: set[str]) -> list[Request]:
    """route's requests: every path combination, each with every range x kind (none given
    included), and with every other parameter alone at each of its values. Pages follow."""
    out = []
    for pv in path_combos(route, src):
        axes, others = [], []
        for p in (q for q in route["query"] if q["name"] != "page"):
            vals = param_values(p, pv, src)
            if vals is None:
                unvaried.add(f"{route['pattern']} {p['name']}")
                continue
            (axes if p["name"] in ("range", "kind") else others).append((p["name"], vals))
        for combo in itertools.product(*[[None, *v] for _, v in axes]):
            out.append(
                make_request(
                    route,
                    pv,
                    {n: v for (n, _), v in zip(axes, combo, strict=True) if v is not None},
                )
            )
        for name, vals in others:
            out.extend(make_request(route, pv, {name: v}) for v in vals)
    return out


def plan_places(route: dict, src: dict, ranges: list[str], cap: int | None) -> list[Request]:
    """The place answers of every place key the lists gave, in each range it was seen in."""
    out = []
    dims = next(p.get("values", []) for p in route["path"] if p["name"] == "dimension")
    for dim, rng in itertools.product(dims, [None, *ranges]):
        keys = sorted(src["places"].get((dim, rng or "30d"), set()))[:cap]
        out.extend(
            make_request(route, {"dimension": dim, "key": k}, {"range": rng} if rng else {})
            for k in keys
        )
    return out


def _collect_places(body: dict, src: dict) -> None:
    if body.get("dimension") in ("city", "region") and isinstance(body.get("rows"), list):
        keys = src["places"].setdefault((body["dimension"], body.get("range", "30d")), set())
        keys.update(r["key"] for r in body["rows"] if isinstance(r, dict) and "key" in r)


def fetch_all(
    snap: Any, route: dict, reqs: list[Request], src: dict, max_pages: int | None
) -> None:
    """Asks reqs and, for a paged answer asked without page=, its other pages."""
    paged = any(p["name"] == "page" for p in route["query"])
    for req in reqs:
        body = _body(snap.fetch(req))
        _collect_places(body, src)
        pages = body.get("pages") if paged and "page" not in req.query else None
        last = min(pages, max_pages or pages) if isinstance(pages, int) else 1
        for n in range(2, last + 1):
            _collect_places(
                _body(
                    snap.fetch(make_request(route, req.path_values, {**req.query, "page": str(n)}))
                ),
                src,
            )


def needs_places(route: dict) -> bool:
    return any(p.get("source") == "places" for p in route["path"])
