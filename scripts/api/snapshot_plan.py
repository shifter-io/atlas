"""The requests of endpoint_snapshot.py (ENDPOINT-COMPARE-1): each route's values, read from the
API under test's own index answers, and every variant of a route."""

from __future__ import annotations

import itertools
import urllib.parse
from dataclasses import dataclass
from typing import Any

import snapshot_diff as sd

PATH_SAFE = "$&+:=@"  # kept in a path segment, as Go's url.PathEscape (the canonical form)
# Path values that name content (a hash): the request id keeps the placeholder, so two
# snapshots of different data still pair the same request.
OPAQUE_SOURCES = {"dataset-file", "methodology"}
INDEX_ROUTES = ["/v1/networks", "/v1/countries", "/v1/targets", "/v1/coverage", "/v1/meta"]


@dataclass
class Request:
    id: str  # stable across data: the path (opaque values as their placeholder) and sorted query
    route: str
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


def body_of(rec: dict) -> dict:
    return rec["body"] if sd.ok_status(rec["status"]) and isinstance(rec["body"], dict) else {}


def discover(snap: Any, routes: dict[str, dict], kinds: list[str], cap: int | None) -> dict:
    """The values the API under test lists in its own index answers, by source name."""
    body = {
        p: body_of(snap.fetch(make_request(routes[p], {}, {}))) for p in INDEX_ROUTES if p in routes
    }
    nets = [
        (n["slug"], [k for k in n.get("kinds") or [n.get("kind")] if k])
        for n in body.get("/v1/networks", {}).get("networks", [])
    ]
    nets = nets[:cap]
    countries = [c["countryCode"] for c in body.get("/v1/countries", {}).get("countries", [])][:cap]
    method = (body.get("/v1/meta", {}).get("snapshot") or {}).get("methodologyUrl")
    ds = (
        snap.fetch(make_request(routes["/v1/dataset"], {}, {})) if "/v1/dataset" in routes else None
    )
    return {
        "networks": [slug for slug, _ in nets],
        "network-kinds": dict(nets),
        "search": [s for s, _ in nets],
        "countries": countries,
        "query": [countries[0].lower()] if countries else ["as"],
        "kinds": kinds,
        "targets": [t["id"] for t in body.get("/v1/targets", {}).get("targets", [])][:cap],
        "coverage": [p["id"] for p in body.get("/v1/coverage", {}).get("providers", [])][:cap],
        "methodology": [method.rsplit("/", 1)[-1]] if method else [],
        "dataset-file": [ds["final"].rsplit("/", 1)[-1]]
        if ds and sd.ok_status(ds["status"])
        else [],
        "places": {},  # (dimension, range) -> keys, filled from the place lists asked
    }


def param_values(p: dict, path_values: dict[str, str], src: dict) -> list[str] | None:
    """The values to ask parameter p with (a {slug} network: each network and all); None for a
    parameter that is never varied."""
    if p.get("values"):
        return p["values"]
    if p["name"] == "kind" and p.get("source") == "kinds" and "slug" in path_values:
        return src["network-kinds"].get(path_values["slug"], [])  # its own kinds; all: none
    vals = src.get(p.get("source"))
    return [*vals, "all"] if p.get("source") == "networks" and path_values is None else vals


def plan_route(route: dict, src: dict, unvaried: set[str]) -> list[Request]:
    """route's requests: every path combination, each with every range x kind (none given
    included) and with every other parameter alone at each of its values. Pages come later."""
    out = []
    paths = [[(p["name"], v) for v in param_values(p, None, src) or []] for p in route["path"]]
    for pv in map(dict, itertools.product(*paths)):
        axes, others = [], []
        for p in (q for q in route["query"] if q["name"] != "page"):
            vals = param_values(p, pv, src)
            if not isinstance(vals, list):
                unvaried.add(f"{route['pattern']} {p['name']}")
            else:
                (axes if p["name"] in ("range", "kind") else others).append((p["name"], vals))
        for combo in itertools.product(*[[None, *v] for _, v in axes]):
            query = {n: v for (n, _), v in zip(axes, combo, strict=True) if v is not None}
            out.append(make_request(route, pv, query))
        out.extend(make_request(route, pv, {n: v}) for n, vals in others for v in vals)
    return out


def plan_places(route: dict, src: dict, ranges: list[str], cap: int | None) -> list[Request]:
    """The place answers of every place key the lists gave, in each range it was seen in."""
    dims = next(p.get("values", []) for p in route["path"] if p["name"] == "dimension")
    return [
        make_request(route, {"dimension": dim, "key": k}, {"range": rng} if rng else {})
        for dim, rng in itertools.product(dims, [None, *ranges])
        for k in sorted(src["places"].get((dim, rng or "30d"), set()))[:cap]
    ]


def collect_places(body: dict, src: dict) -> dict:
    if body.get("dimension") in ("city", "region") and isinstance(body.get("rows"), list):
        keys = src["places"].setdefault((body["dimension"], body.get("range", "30d")), set())
        keys.update(r["key"] for r in body["rows"] if isinstance(r, dict) and "key" in r)
    return body


def fetch_all(
    snap: Any, route: dict, reqs: list[Request], src: dict, max_pages: int | None
) -> None:
    """Asks reqs and, for a paged answer asked without page=, its other pages."""
    paged = any(p["name"] == "page" for p in route["query"])
    for req in reqs:
        pages = collect_places(body_of(snap.fetch(req)), src).get("pages")
        more = paged and "page" not in req.query and isinstance(pages, int)
        last = min(pages, max_pages or pages) if more else 1
        for n in range(2, last + 1):
            page = make_request(route, req.path_values, {**req.query, "page": str(n)})
            collect_places(body_of(snap.fetch(page)), src)


def needs_places(route: dict) -> bool:
    return any(p.get("source") == "places" for p in route["path"])
