#!/usr/bin/env python3
"""Snapshot every API endpoint and variant, and compare two snapshots (ENDPOINT-COMPARE-1).

Usage:
  endpoint_snapshot.py snapshot --base URL --out DIR [--routes FILE] [--plan] [--rate 5]
                       [--max-pages N] [--max-values N] [--retries 4] [--volatile FILE]
  endpoint_snapshot.py compare BEFORE_DIR AFTER_DIR [--report FILE] [--allow-status 404]

The routes, their parameters and the values to ask them with come from the API's own route
list (`siteapi routes --json`: the mux's routes, the registered answers' Key checks), read
from --routes (on a server: the deployed binary's) or from `go run ./cmd/siteapi routes`
in this checkout. Path and list values (networks and their kinds, countries, targets, place
keys, coverage ids, the dataset file and methodology names) are read from the API under
test's own index answers. Every request is a GET, paced to --rate per second, retried on
429, 5xx and connection errors. Each answer is saved normalised (sorted keys, volatile
fields removed) as one file under --out, a private folder (mode 700) outside the repository;
a second run with the same --out resumes, asking again only what is missing or failed.
Nothing logged holds the base URL or an answer body. docs/endpoint-snapshot.md has the rest.

Exit 0 when every answer is 2xx (compare: and no difference), 1 otherwise, 2 on bad use.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snapshot_diff as sd  # noqa: E402
from snapshot_plan import (  # noqa: E402
    Request,
    discover,
    fetch_all,
    needs_places,
    plan_places,
    plan_route,
)

ROOT = Path(__file__).resolve().parents[2]
VOLATILE = Path(__file__).resolve().parent / "volatile-fields.txt"
RETRY_STATUS = {429, 500, 502, 503, 504}


class Client:
    """Paced GETs against one base URL, with retries; the URL is never printed."""

    def __init__(self, base: str, rate: float, retries: int, backoff: float, timeout: float):
        self.base, self.gap, self.retries = base.rstrip("/"), (1 / rate if rate > 0 else 0), retries
        self.backoff, self.timeout, self.next = backoff, timeout, 0.0

    def _pace(self) -> None:
        now = time.monotonic()
        if self.next > now:
            time.sleep(self.next - now)
        self.next = max(now, self.next) + self.gap

    def _once(self, url: str) -> tuple[int, bytes, str, float | None]:
        self._pace()
        req = urllib.request.Request(self.base + url, headers={"User-Agent": "endpoint-snapshot"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read(), resp.geturl(), None
        except urllib.error.HTTPError as e:
            wait = e.headers.get("Retry-After") if e.headers else None
            return e.code, e.read(), url, float(wait) if wait and wait.isdigit() else None
        except (urllib.error.URLError, OSError):
            return 0, b"", url, None

    def get(self, url: str) -> tuple[int, bytes, str]:
        """(status, body, final URL) after the retries; status 0 is no answer."""
        for attempt in range(self.retries + 1):
            status, body, final, wait = self._once(url)
            if status not in RETRY_STATUS and status != 0 or attempt == self.retries:
                return status, body, final
            time.sleep(min(30.0, wait if wait is not None else self.backoff * 2**attempt))
        raise AssertionError("unreachable")


class Store:
    """The private snapshot folder: one file per request, resumable."""

    def __init__(self, out: Path):
        self.dir = out / "answers"
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(out, 0o700)
        os.chmod(self.dir, 0o700)

    def load(self, rid: str) -> dict | None:
        return sd.read_answer(self.dir.parent, rid)

    def save(self, rec: dict) -> None:
        self.write_private(
            sd.answer_path(self.dir.parent, rec["id"]),
            json.dumps(rec, sort_keys=True, separators=(",", ":")),
        )

    @staticmethod
    def write_private(f: Path, text: str) -> None:
        """Writes text to f, mode 600, replacing it whole."""
        tmp = f.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        tmp.replace(f)


class Snapshot:
    """Asks every planned request once; keeps the counts for the summary."""

    def __init__(self, client: Client, store: Store | None, volatile: list, resume: bool = True):
        self.client, self.store, self.volatile, self.resume = client, store, volatile, resume
        self.done: dict[str, dict] = {}
        self.planned: dict[str, str] = {}  # request id -> route
        self.counts = {"requests": 0, "resumed": 0, "non2xx": 0, "bytes": 0}

    def fetch(self, req: Request) -> dict:
        """req's record (status, body, final path); a request already asked in this run
        gives its status only, a saved 2xx answer (resume) is not asked again."""
        if req.id in self.done:
            return self.done[req.id]
        self.planned[req.id] = req.route
        rec = self.store.load(req.id) if self.store and self.resume else None
        if rec and sd.ok_status(rec["status"]):
            self.counts["resumed"] += 1
        else:
            rec = self._ask(req)
        self.done[req.id] = {
            "status": rec["status"],
            "body": None,
            "final": rec.get("final", req.url),
        }
        if not sd.ok_status(rec["status"]):
            self.counts["non2xx"] += 1
            print(f"non-2xx {rec['status']}: {req.id}", file=sys.stderr)
        return rec

    def _ask(self, req: Request) -> dict:
        status, raw, final = self.client.get(req.url)
        self.counts["requests"] += 1
        self.counts["bytes"] += len(raw)
        final_path = urllib.parse.urlsplit(final).path
        rec = {
            "id": req.id,
            "route": req.route,
            "url": req.url,
            "status": status,
            "bytes": len(raw),
            "final": final_path,
            "body": sd.normalise(raw, req.route, self.volatile) if raw else None,
        }
        if self.store:
            self.store.save(rec)
        if self.counts["requests"] % 500 == 0:
            print(
                f"asked {self.counts['requests']}, non-2xx {self.counts['non2xx']}", file=sys.stderr
            )
        return rec


def load_routes(path: Path | None) -> dict:
    if path:
        return json.loads(path.read_text(encoding="utf-8"))
    out = subprocess.run(
        ["go", "run", "./cmd/siteapi", "routes", "--json"],
        cwd=ROOT / "api",
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def snapshot(args: argparse.Namespace) -> int:
    listing = load_routes(args.routes)
    routes = listing["routes"]
    volatile = sd.load_volatile(args.volatile)
    client = Client(args.base, args.rate, args.retries, args.backoff, args.timeout)
    store = None if args.plan else Store(args.out)
    snap = Snapshot(client, store, volatile)
    src = discover(snap, {r["pattern"]: r for r in routes}, listing["kinds"], args.max_values)
    unvaried: set[str] = set()
    if args.plan:
        return print_plan(routes, src, unvaried, args.rate)
    for route in sorted(routes, key=needs_places):
        reqs = (
            plan_places(route, src, listing["ranges"], args.max_values)
            if needs_places(route)
            else plan_route(route, src, unvaried)
        )
        fetch_all(snap, route, reqs, src, args.max_pages)
    summary = {
        **snap.counts,
        "routes": len(routes),
        "variants": len(snap.planned),
        "unvaried": sorted(unvaried),
        "notAsked": [
            r["pattern"] for r in routes if r["pattern"] not in set(snap.planned.values())
        ],
    }
    manifest = {**summary, "planned": snap.planned}
    Store.write_private(args.out / sd.MANIFEST, json.dumps(manifest, indent=1, sort_keys=True))
    print(json.dumps(summary, sort_keys=True))
    return 1 if snap.counts["non2xx"] or summary["notAsked"] else 0


def print_plan(routes: list[dict], src: dict, unvaried: set[str], rate: float) -> int:
    total = 0
    for route in routes:
        n = 0 if needs_places(route) else len(plan_route(route, src, unvaried))
        total += n
        print(
            f"{n:7d}  {route['pattern']}"
            + ("  (+ every place key the lists give)" if needs_places(route) else "")
        )
    hours = total / rate / 3600 if rate > 0 else 0
    print(
        f"{total} requests before extra pages and place answers; "
        f"{hours:.1f} h at {rate:g} per second"
    )
    if unvaried:
        print("never varied (no value source): " + ", ".join(sorted(unvaried)))
    return 0


def compare(args: argparse.Namespace) -> int:
    result = sd.compare(
        args.before, args.after, sd.load_volatile(args.volatile), frozenset(args.allow_status)
    )
    routes = result["routes"]
    for route in sorted(routes):
        print(routes[route].line(route))
    bad = len(result["entries"])
    differing = sum(r.differing for r in routes.values())
    print(
        f"{len(routes)} routes, {result['requests']} variants compared: {differing} differ, "
        f"{bad - differing} missing or non-2xx"
    )
    if args.allow_status:
        print(
            "statuses taken as answers (--allow-status): "
            + ", ".join(map(str, sorted(args.allow_status)))
        )
    report = args.report or args.after / "compare-report.json"
    lines = {route: routes[route].line(route) for route in sorted(routes)}
    Store.write_private(report, json.dumps({**result, "routes": lines}, indent=1, sort_keys=True))
    print("report written" + ("" if args.report else f": {report.name} in the after folder"))
    return 1 if bad else 0


def _private_out(value: str) -> Path:
    out = Path(value).expanduser().resolve()
    if out == ROOT or ROOT in out.parents:
        raise argparse.ArgumentTypeError(
            "--out must be outside the repository (snapshots are private)"
        )
    return out


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="ask every endpoint and variant and save the answers")
    s.add_argument("--base", required=True, help="the API's base URL (never printed)")
    s.add_argument(
        "--out", type=_private_out, help="private snapshot folder outside the repository"
    )
    s.add_argument(
        "--routes", type=Path, help="siteapi routes --json output (default: go run in api/)"
    )
    s.add_argument("--plan", action="store_true", help="print the planned request count and stop")
    s.add_argument("--rate", type=float, default=5.0, help="requests per second (0: no limit)")
    s.add_argument(
        "--max-pages", type=int, help="pages asked of each paged answer (default every page)"
    )
    s.add_argument("--max-values", type=int, help="values kept of each index list (default all)")
    s.add_argument("--retries", type=int, default=4)
    s.add_argument(
        "--backoff", type=float, default=1.0, help="seconds before the first retry, doubled after"
    )
    s.add_argument("--timeout", type=float, default=60.0)
    c = sub.add_parser("compare", help="compare two snapshot folders field by field")
    c.add_argument("before", type=Path)
    c.add_argument("after", type=Path)
    c.add_argument("--report", type=Path, help="report file (default compare-report.json in AFTER)")
    c.add_argument(
        "--allow-status",
        type=int,
        action="append",
        default=[],
        help="a non-2xx status taken as an answer when both snapshots have it (printed)",
    )
    for p in (s, c):
        p.add_argument(
            "--volatile", type=Path, default=VOLATILE, help="the reviewed volatile-field list"
        )
    args = ap.parse_args(argv)
    if args.cmd == "snapshot" and not args.plan and not args.out:
        ap.error("snapshot needs --out (or --plan)")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return snapshot(args) if args.cmd == "snapshot" else compare(args)
    except (
        sd.VolatileListError,
        OSError,
        ValueError,
        KeyError,
        subprocess.CalledProcessError,
    ) as e:
        text = str(e).replace(getattr(args, "base", None) or "\0", "<base>")
        print(f"endpoint_snapshot: {type(e).__name__}: {text}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
