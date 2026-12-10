#!/usr/bin/env python3
"""Snapshot every API endpoint and variant, and compare two snapshots (ENDPOINT-COMPARE-1).

  endpoint_snapshot.py snapshot --base URL --out DIR [--routes FILE] [--plan] [--rate 5] ...
  endpoint_snapshot.py compare BEFORE_DIR AFTER_DIR [--report FILE] [--allow-status 404]
                                [--allow-asof-change]

Read-only GETs, paced and retried; answers saved normalised to a private folder outside the
repository; nothing printed holds the base URL or a body. Exit 0 when every answer is 2xx (and,
compare, nothing differs), 1 otherwise, 2 on bad use. docs/endpoint-snapshot.md has the rest.
"""

from __future__ import annotations

import argparse
import http.client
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
import snapshot_plan as sp  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
VOLATILE = Path(__file__).resolve().parent / "volatile-fields.txt"
RETRY_STATUS = {0, 429, 500, 502, 503, 504}  # 0: no answer (connection error, timeout)
META = "/v1/meta"  # its snapshot.asOf: the published build's as-of, kept in the manifest
ALLOWED_EXAMPLES = 5  # request ids kept per route for the allowed non-2xx answers


class Client:
    """Paced GETs against one base URL, with retries; the URL is never printed."""

    def __init__(self, args: argparse.Namespace):
        self.base, self.args, self.next = args.base.rstrip("/"), args, 0.0
        self.gap = 1 / args.rate if args.rate > 0 else 0

    def _once(self, url: str) -> tuple[int, bytes, str, float | None]:
        time.sleep(max(0.0, self.next - time.monotonic()))
        self.next = time.monotonic() + self.gap
        req = urllib.request.Request(self.base + url, headers={"User-Agent": "endpoint-snapshot"})
        try:
            with urllib.request.urlopen(req, timeout=self.args.timeout) as resp:
                return resp.status, resp.read(), resp.geturl(), None
        except urllib.error.HTTPError as e:
            wait = e.headers.get("Retry-After", "") if e.headers else ""
            try:
                body = e.read()
            except (OSError, http.client.HTTPException):  # a cut 4xx/5xx body: no answer
                return 0, b"", url, None
            return e.code, body, url, float(wait) if wait.isdigit() else None
        except (OSError, http.client.HTTPException):  # URLError, timeout, reset, cut body
            return 0, b"", url, None

    def get(self, url: str) -> tuple[int, bytes, str]:
        """(status, body, final URL) after the retries; status 0 is no answer."""
        for attempt in range(self.args.retries + 1):
            status, body, final, wait = self._once(url)
            if status not in RETRY_STATUS or attempt == self.args.retries:
                break
            time.sleep(min(30.0, self.args.backoff * 2**attempt if wait is None else wait))
        return status, body, final


class Snapshot:
    """Asks every request once, saving each answer to out (None: --plan, nothing saved)."""

    def __init__(
        self,
        client: Client,
        out: Path | None,
        volatile: list[sd.Volatile],
        allowed: frozenset[int] = frozenset(),
    ):
        self.client, self.out, self.volatile, self.allowed = client, out, volatile, allowed
        self.allowed_seen: dict[str, dict] = {}  # route -> {"count", "examples"}: allowed non-2xx
        self.done: dict[str, dict] = {}
        self.planned: dict[str, str] = {}  # request id -> route
        self.counts = {"requests": 0, "resumed": 0, "non2xx": 0, "bytes": 0}
        if out:
            (out / "answers").mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(out, 0o700)
            os.chmod(out / "answers", 0o700)

    def fetch(self, req: sp.Request) -> dict:
        """req's record (status, body, final path). A request asked before in this run gives
        its status only; a saved 2xx answer (resume) is not asked again."""
        if req.id in self.done:
            return self.done[req.id]
        self.planned[req.id] = req.route
        rec = sd.read_answer(self.out, req.id) if self.out else None
        if rec and sd.ok_status(rec["status"], self.allowed):
            self.counts["resumed"] += 1
        else:
            rec = self._ask(req)
        self.done[req.id] = {"status": rec["status"], "body": None, "final": rec["final"]}
        if rec["status"] in self.allowed:  # only 4xx codes get in (_client_error)
            seen = self.allowed_seen.setdefault(req.route, {"count": 0, "examples": []})
            seen["count"] += 1
            seen["examples"] += [req.id] if len(seen["examples"]) < ALLOWED_EXAMPLES else []
        elif not sd.ok_status(rec["status"]):
            self.counts["non2xx"] += 1
            print(f"non-2xx {rec['status']}: {req.id}", file=sys.stderr)
        return rec

    def _ask(self, req: sp.Request) -> dict:
        status, raw, final = self.client.get(req.url)
        self.counts["requests"] += 1
        self.counts["bytes"] += len(raw)
        body = sd.normalise(raw, req.route, self.volatile) if raw else None
        rec = {
            "id": req.id,
            "route": req.route,
            "url": req.url,
            "status": status,
            "bytes": len(raw),
        }
        rec |= {"final": urllib.parse.urlsplit(final).path, "body": body}
        if self.out:
            sd.write_private(sd.answer_path(self.out, req.id), json.dumps(rec, sort_keys=True))
        if self.counts["requests"] % 500 == 0:
            print(
                f"asked {self.counts['requests']}, non-2xx {self.counts['non2xx']}", file=sys.stderr
            )
        return rec


def api_as_of(client: Client) -> str | None:
    """The published build's as-of (/v1/meta snapshot.asOf); None without an answer."""
    status, raw, _ = client.get(META)
    try:
        as_of = json.loads(raw)["snapshot"]["asOf"] if sd.ok_status(status) else None
    except (ValueError, KeyError, TypeError):
        return None
    return as_of if isinstance(as_of, str) else None


def _start_as_of(client: Client, out: Path) -> str | None:
    """The as-of at the start, kept in the manifest until the end; None when a resume finds
    an earlier run's other as-of (its answers came from another build)."""
    as_of, manifest = api_as_of(client), out / sd.MANIFEST
    if manifest.exists():
        return as_of if _manifest_as_of(out) == as_of else None
    sd.write_private(manifest, json.dumps({"asOf": as_of, "planned": {}}))
    return as_of


def load_routes(path: Path | None) -> dict:
    if path is None:
        cmd = ["go", "run", "./cmd/siteapi", "routes", "--json"]
        return json.loads(
            subprocess.run(cmd, cwd=ROOT / "api", check=True, capture_output=True).stdout
        )
    return json.loads(path.read_text(encoding="utf-8"))


def snapshot(args: argparse.Namespace) -> int:
    listing = load_routes(args.routes)
    routes, volatile, unvaried = listing["routes"], sd.load_volatile(args.volatile), set()
    allowed = frozenset(args.allow_status)
    snap = Snapshot(Client(args), None if args.plan else args.out, volatile, allowed)
    as_of = None if args.plan else _start_as_of(snap.client, args.out)
    src = sp.discover(snap, {r["pattern"]: r for r in routes}, listing["kinds"], args.max_values)
    if args.plan:
        return print_plan(routes, src, unvaried, args.rate)
    for route in sorted(routes, key=sp.needs_places):
        if sp.needs_places(route):
            reqs = sp.plan_places(route, src, listing["ranges"], args.max_values)
        else:
            reqs = sp.plan_route(route, src, unvaried)
        sp.fetch_all(snap, route, reqs, src, args.max_pages)
    asked = set(snap.planned.values())
    if as_of is None or api_as_of(snap.client) != as_of:  # none, or a new build landed
        print("as-of unknown or changed during the run: compare will refuse it", file=sys.stderr)
        as_of = None
    summary = {**snap.counts, "routes": len(routes), "variants": len(snap.planned), "asOf": as_of}
    summary |= {
        "allowedStatuses": sorted(allowed),
        "allowedNon2xx": snap.allowed_seen,
        "unvaried": sorted(unvaried),
        "notAsked": [r["pattern"] for r in routes if r["pattern"] not in asked],
    }
    sd.write_private(
        args.out / sd.MANIFEST, json.dumps({**summary, "planned": snap.planned}, indent=1)
    )
    print(json.dumps(summary, sort_keys=True))
    return 1 if snap.counts["non2xx"] or summary["notAsked"] else 0


def print_plan(routes: list[dict], src: dict, unvaried: set[str], rate: float) -> int:
    total = 0
    for route in routes:
        places = sp.needs_places(route)
        n = 0 if places else len(sp.plan_route(route, src, unvaried))
        total += n
        print(
            f"{n:7d}  {route['pattern']}"
            + ("  (+ every place key the lists give)" if places else "")
        )
    hours = total / rate / 3600 if rate > 0 else 0
    print(f"{total} requests before extra pages and place answers; {hours:.1f} h at {rate:g}/s")
    if unvaried:
        print("never varied (no value source): " + ", ".join(sorted(unvaried)))
    return 0


def compare(args: argparse.Namespace) -> int:
    allowed = frozenset(args.allow_status)
    result = sd.compare(args.before, args.after, sd.load_volatile(args.volatile), allowed)
    routes, bad = result["routes"], len(result["entries"])
    lines = {route: routes[route].line(route) for route in sorted(routes)}
    print("\n".join(lines.values()))
    differing = sum(r.differing for r in routes.values())
    print(
        f"{len(routes)} routes, {result['requests']} variants compared: {differing} differ, "
        f"{bad - differing} missing or non-2xx"
    )
    if allowed:
        print("statuses taken as answers (--allow-status): " + ", ".join(map(str, sorted(allowed))))
    as_of = {"before": _manifest_as_of(args.before), "after": _manifest_as_of(args.after)}
    same_t = as_of["before"] is not None and as_of["before"] == as_of["after"]
    print(
        f"as-of: before {as_of['before']}, after {as_of['after']}: "
        + ("same" if same_t else "DIFFERS or unknown")
        + (" (--allow-asof-change)" if args.allow_asof_change and not same_t else "")
    )
    report = args.report or args.after / "compare-report.json"
    body = {**result, "routes": lines, "asOf": as_of}
    sd.write_private(report, json.dumps(body, indent=1, sort_keys=True))
    print("report written" + ("" if args.report else f": {report.name} in the after folder"))
    return 1 if bad or not (same_t or args.allow_asof_change) else 0


def _manifest_as_of(folder: Path) -> str | None:
    return json.loads((folder / sd.MANIFEST).read_text(encoding="utf-8")).get("asOf")


def _private_out(value: str) -> Path:
    out = Path(value).expanduser().resolve()
    if out == ROOT or ROOT in out.parents:
        raise argparse.ArgumentTypeError(
            "must be outside the repository (snapshots and reports are private)"
        )
    return out


def _client_error(value: str) -> int:
    code = int(value)
    if not 400 <= code < 500:
        raise argparse.ArgumentTypeError("only a 4xx status can be an answer, never a 5xx or 0")
    return code


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="ask every endpoint and variant and save the answers")
    s.add_argument("--base", required=True, help="the API's base URL (never printed)")
    s.add_argument("--out", type=_private_out, help="private folder outside the repository")
    s.add_argument("--routes", type=Path, help="siteapi routes --json output")
    s.add_argument("--plan", action="store_true", help="print the request count and stop")
    s.add_argument("--rate", type=float, default=5.0, help="requests per second (0: no limit)")
    s.add_argument("--max-pages", type=int, help="pages asked of each paged answer (default all)")
    s.add_argument("--max-values", type=int, help="values kept of each index list (default all)")
    s.add_argument("--retries", type=int, default=4)
    s.add_argument("--backoff", type=float, default=1.0, help="first retry wait, doubled after")
    s.add_argument("--timeout", type=float, default=60.0)
    s.add_argument(
        "--allow-status",
        type=_client_error,
        action="append",
        default=[],
        help="a 4xx status taken as an answer, as in compare (repeatable; never a 5xx)",
    )
    c = sub.add_parser("compare", help="compare two snapshot folders field by field")
    c.add_argument("before", type=Path)
    c.add_argument("after", type=Path)
    c.add_argument(
        "--report", type=_private_out, help="report file outside the repository (default in AFTER)"
    )
    c.add_argument(
        "--allow-status",
        type=int,
        action="append",
        default=[],
        help="a non-2xx status both snapshots got, taken as an answer (printed)",
    )
    c.add_argument(
        "--allow-asof-change",
        action="store_true",
        help="compare snapshots of builds at different as-of times (printed)",
    )
    for p in (s, c):
        p.add_argument("--volatile", type=Path, default=VOLATILE, help="the volatile-field list")
    args = ap.parse_args(argv)
    if args.cmd == "snapshot" and not args.plan and not args.out:
        ap.error("snapshot needs --out (or --plan)")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return snapshot(args) if args.cmd == "snapshot" else compare(args)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as e:
        text = str(e).replace(getattr(args, "base", None) or "\0", "<base>")
        print(f"endpoint_snapshot: {type(e).__name__}: {text}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
