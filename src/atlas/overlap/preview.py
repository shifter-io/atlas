"""`atlas overlap preview`: every network and range's exclusive share as published, as counted
and as the estimate would serve it (OVERLAP-EST-5), the release's dry run of the overlap step.

Read-only: the session runs with `default_transaction_read_only` and reads one repeatable-read
snapshot, so it runs on a live database with no build. It reads the published head (its networks'
windows), the IP state (the 24, 168 and 720-hour `calculated_ip_vectors` at
`calculated_ip_vector_state`'s as_of), `scope_stats` and `products`. A vector's scope (scope_id * 2
+ batched) is the network (provider, kind) of its product, the kind as the calculator gives it (the
methodology's `kind`, else the product name); a browser target's scopes never enter a network
figure and are left out. Each vector is then the set of networks of one kind that saw its IPs, and
estimate.py's `tally`, `outside` and `serve` give the counted and served shares, so the preview and
the build share one counting and one rule.

The checks (exit 1 when one fails): the state's as_of must be the head's (run it between
builds), else nothing is compared; the counted share must equal the published one, the head's
`counted` block when it has one, within 0.001 for 24 hours and 0.01 for longer ranges, which the
build carries from the day's first build; one counted in a `counted` block at the head's own
as_of (not carried) must match exactly. Each pair of a network and a network limited in the
range adds a pair row and its checks (pairs.py).
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from psycopg import IsolationLevel
from psycopg.errors import UndefinedTable
from psycopg.rows import tuple_row

from ..browser.contracts import BROWSER_ENGINE
from ..calculated.browser import engine
from ..calculated.policy import effective
from ..errors import UserError
from . import estimate, pairs

HOURS = (24, 168, 720)
DAY_TOLERANCE, LONG_TOLERANCE, EXACT = 0.001, 0.01, 1e-9
READ_ONLY = "default_transaction_read_only=on"
# The head's as_of and its methodology (the effective settings give each product its kind).
HEAD = """SELECT s.payload->>'as_of',m.definition
FROM current_calculation c JOIN calculated_snapshots s USING(build_id)
LEFT JOIN methodologies m ON m.methodology_id=s.payload->'methodology'->>'id'"""
# Each network window of the head, with only what the preview reads.
WINDOWS = """SELECT n->>'provider',n->>'kind',w.key,w.value->'period',w.value->'overlap',
 w.value->'pool'->'unique_ips',w.value->'estimated'->'unique_ips'->'value',
 w.value->'metrics'->'completed'
FROM current_calculation c JOIN calculated_snapshots s USING(build_id),
 jsonb_array_elements(CASE jsonb_typeof(s.payload->'networks') WHEN 'array'
 THEN s.payload->'networks' END) n,jsonb_each(n->'windows') w"""
STATE = "SELECT as_of FROM calculated_ip_vector_state"
SCOPES = """SELECT s.scope_id,s.target,p.provider,p.name
FROM scope_stats s JOIN products p USING(product_id)"""
VECTORS = "SELECT window_hours,scopes,ips FROM calculated_ip_vectors WHERE window_hours=ANY(%s)"
COLUMNS = (
    ("network", "provider"),
    ("kind", "kind"),
    ("range", "range"),
    ("published", "published"),
    ("counted", "counted"),
    ("served", "served"),
    ("exclusiveIps published", "exclusive_ips_published"),
    ("exclusiveIps served", "exclusive_ips_served"),
    ("rank before", "rank_before"),
    ("rank after", "rank_after"),
    ("U", "outside_normal"),
    ("V", "outside_normal_limited"),
    ("factor", "factor"),
    ("groups", "groups"),
)


@dataclass(frozen=True)
class Window:
    """One network window of the published head."""

    provider: str
    kind: str
    label: str
    hours: int
    since: datetime
    until: datetime
    overlap: dict
    pool_ips: float | None


def js_round(value: float) -> int:
    """Half up, as the API rounds (jsnum.Round)."""
    whole = math.floor(value)
    return whole + 1 if value - whole >= 0.5 else whole


def pool_ips(overlap: dict, unique_ips, estimated, completed):
    """The poolIps the API multiplies (overlap_answer.go overlapNetwork): the window's estimated
    unique IPs rounded when it ran, else its pair rows' ips_ours, else its unique IPs."""
    if estimated is not None and completed:
        return js_round(estimated)
    ours = [p["ips_ours"] for p in overlap.get("peers") or () if p.get("ips_ours") is not None]
    return ours[0] if ours else unique_ips


def of_pool(pool, share):
    return None if pool is None or share is None else js_round(pool * share)


def window(row) -> Window:
    provider, kind, label, period, overlap, unique_ips, estimated, completed = row
    overlap = overlap or {}
    return Window(
        provider,
        kind,
        label,
        period["hours"],
        datetime.fromisoformat(period["start"]),
        datetime.fromisoformat(period["end"]),
        overlap,
        pool_ips(overlap, unique_ips, estimated, completed),
    )


def scope_networks(rows, config, networks) -> dict[int, tuple[str, str]]:
    """{vector scope: (provider, kind)} of scope rows (scope_id, target, provider, product name)
    whose network is one of networks; a browser target's scopes are left out."""
    kinds, found = {}, {}
    for scope_id, target, provider, name in rows:
        if engine(target) == BROWSER_ENGINE:
            continue
        if (provider, name) not in kinds:
            kinds[provider, name] = effective(config, provider, name).get("kind", name)
        network = (provider, kinds[provider, name])
        if network in networks:
            found[scope_id * 2] = found[scope_id * 2 + 1] = network
    return found


def combinations(vectors, scope_of, members) -> dict[str, Counter]:
    """{kind: Counter{frozenset(the providers of the kind that saw the IPs): IPs}} of one range's
    vectors [(scopes, IPs)], counting the networks of members only."""
    found: dict[str, Counter] = defaultdict(Counter)
    for scopes, ips in vectors:
        seen = defaultdict(set)
        for scope in scopes:
            network = scope_of.get(scope)
            if network in members:
                seen[network[1]].add(network[0])
        for kind, providers in seen.items():
            found[kind][frozenset(providers)] += ips
    return found


def counted_block(counter: Counter, limited: set[str]) -> dict:
    """The build's counted block (estimate.py) of one network's tally."""
    ips, exclusive, outside_normal, outside_limited = estimate.outside(counter, limited)
    share = 1 - (ips - exclusive) / ips if ips else None
    return {
        "exclusive_share": share,
        "shared_share": None if share is None else 1 - share,
        "ips": ips,
        "outside_normal": outside_normal,
        "outside_normal_limited": outside_limited,
        "limited": sorted(limited),
    }


def network_row(w: Window, counter: Counter, settings: estimate.Settings) -> dict:
    """One network and range: published, counted and served shares and exclusive IPs."""
    limited = estimate.limited(settings, w.kind, w.since, w.until)
    block = counted_block(counter, limited)
    period = (w.since, w.until, w.hours)
    served, _, used = estimate.serve(settings, block, w.provider, w.kind, *period)
    published = w.overlap.get("exclusive_share")
    return {
        "provider": w.provider,
        "kind": w.kind,
        "range": w.label,
        "published": published,
        "counted": block["exclusive_share"],
        "served": served,
        "pool_ips": w.pool_ips,
        "exclusive_ips_published": of_pool(w.pool_ips, published),
        "exclusive_ips_served": of_pool(w.pool_ips, served),
        "ips": block["ips"],
        "outside_normal": block["outside_normal"],
        "outside_normal_limited": block["outside_normal_limited"],
        "limited": block["limited"],
        "factor": used and used["factor"],
        "groups": used["groups"] if used else [],
    }


def range_tolerance(w: Window) -> float:
    """The allowed difference of a share the build may carry from the day's first build."""
    return DAY_TOLERANCE if w.hours <= 24 else LONG_TOLERANCE


def problem(row: dict, w: Window, as_of: datetime) -> str | None:
    """Why the counted share differs from the published one, or None (module docstring)."""
    block = w.overlap.get("counted")
    reference = (block or w.overlap).get("exclusive_share")
    counted_at = w.overlap.get("as_of")
    fresh = block is not None and counted_at and datetime.fromisoformat(counted_at) == as_of
    tolerance = EXACT if fresh else range_tolerance(w)
    counted = row["counted"]
    if reference is None and counted is None:
        return None
    if reference is not None and counted is not None and abs(reference - counted) <= tolerance:
        return None
    return (
        f"{w.provider} {w.kind} {w.label}: counted {counted} but published {reference} "
        f"(allowed difference {tolerance})"
    )


def rank(rows: list[dict], key: str, into: str) -> None:
    """Each row's rank by key among the rows of its kind and range with a value (1 + those with
    strictly more); None without a value."""
    peers = defaultdict(list)
    for row in rows:
        if row[key] is not None:
            peers[row["kind"], row["range"]].append(row[key])
    for row in rows:
        value = row[key]
        others = peers[row["kind"], row["range"]]
        row[into] = None if value is None else 1 + sum(v > value for v in others)


def compare(windows, vectors, scope_of, settings, as_of) -> tuple[list[dict], list[str], list]:
    """(the rows, the failed checks, the pair rows) of windows against vectors
    {hours: [(scopes, IPs)]}."""
    tallies, combos = {}, {}
    for hours in {w.hours for w in windows}:
        members = {(w.provider, w.kind) for w in windows if w.hours == hours}
        found = combinations(vectors.get(hours, ()), scope_of, members)
        combos |= {(hours, kind): rows for kind, rows in found.items()}
        tallies[hours] = {kind: estimate.tally(rows.items()) for kind, rows in found.items()}
    rows, problems = [], []
    for w in windows:
        counter = tallies[w.hours].get(w.kind, {}).get(w.provider, Counter())
        rows.append(network_row(w, counter, settings))
        if found := problem(rows[-1], w, as_of):
            problems.append(found)
    rank(rows, "exclusive_ips_published", "rank_before")
    rank(rows, "exclusive_ips_served", "rank_after")
    pair_rows, pair_problems = pairs.compare(windows, combos, settings, range_tolerance)
    return rows, problems + pair_problems, pair_rows


def chosen(conn, limits: Path | None, mode: str | None) -> estimate.Settings:
    """The stored settings, with the limits file's groups and the mode given instead."""
    stored = estimate.read(conn)
    if limits is None and mode is None:
        return stored
    groups = stored.groups
    if limits is not None:
        try:
            document = json.loads(limits.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            failure = f"cannot read {limits.name}: {type(exc).__name__}"
            raise estimate.LimitsError(failure) from None
        groups = estimate.check(document)
    return estimate.Settings(mode=mode or stored.mode, groups=tuple(groups))


def preview(conn, settings: estimate.Settings, kind: str | None = None) -> dict:
    """The report: settings, as_of, rows and failed checks ("problems"), read-only."""
    began, cursor = time.monotonic(), conn.cursor(row_factory=tuple_row)
    try:
        head = cursor.execute(HEAD).fetchone()
    except UndefinedTable:
        head = None  # a database no calculation has run on: no calculated tables yet
    if head is None:
        raise UserError("no published build (current_calculation is empty)")
    if head[1] is None:
        raise UserError("the published build's methodology is not stored")
    as_of, config = datetime.fromisoformat(head[0]), head[1]
    report = {"as_of": as_of.isoformat(), "mode": settings.mode, "problem": settings.problem}
    report |= {"groups": [g["id"] for g in settings.groups], "rows": [], "pairs": []}
    report["vector_rows"] = 0
    state = cursor.execute(STATE).fetchone()
    if state is None or state[0] != as_of:
        at = state and state[0].isoformat()
        report["problems"] = [
            f"the IP state is at {at} but the published head at {report['as_of']}: "
            "run it between builds"
        ]
        return report
    windows = [window(r) for r in cursor.execute(WINDOWS) if kind in (None, r[1])]
    windows = [w for w in windows if w.hours in HOURS]
    networks = {(w.provider, w.kind) for w in windows}
    scope_of = scope_networks(cursor.execute(SCOPES), config, networks)
    vectors = defaultdict(list)
    for hours, scopes, ips in cursor.execute(VECTORS, (list(HOURS),)):
        vectors[hours].append((scopes, ips))
    report["vector_rows"] = sum(len(v) for v in vectors.values())
    found = compare(windows, vectors, scope_of, settings, as_of)
    report["rows"], report["problems"], report["pairs"] = found
    report["seconds"] = round(time.monotonic() - began, 3)
    return report


def cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return ", ".join(value) if isinstance(value, list) else str(value)


def table(rows: list[dict], columns) -> list[str]:
    lines = ["| " + " | ".join(title for title, _ in columns) + " |", "|" + "---|" * len(columns)]
    return lines + ["| " + " | ".join(cell(r[key]) for _, key in columns) + " |" for r in rows]


def markdown(report: dict) -> str:
    lines = [
        f"Overlap preview at {report['as_of']}: mode {report['mode']}, groups "
        f"{', '.join(report['groups']) or 'none'}; read {report['vector_rows']} vector rows in "
        f"{report.get('seconds', 0)} s.",
        "",
        *table(report["rows"], COLUMNS),
    ]
    if report.get("pairs"):
        lines += ["", "Pairs with a limited network:", "", *table(report["pairs"], pairs.COLUMNS)]
    if report["problem"]:
        lines += ["", f"Stored settings: {report['problem']} (served as counted)."]
    lines += ["", *(f"FAILED: {p}" for p in report["problems"])] if report["problems"] else []
    return "\n".join(lines)


def add_arguments(parser) -> None:
    parser.add_argument("--database-file", type=Path, required=True)
    parser.add_argument(
        "--limits", type=Path, help='{"version": 1, "groups": [...]} (default: the stored groups)'
    )
    parser.add_argument("--mode", choices=estimate.MODES, help="default: the stored mode")
    parser.add_argument("--kind", help="only the networks of this kind (default: every kind)")
    parser.add_argument("--json", type=Path, help="also write the report to this JSON file")


def run(args) -> int:
    """Print the preview; exit 1 when a check fails. Never writes to the database."""
    from ..storage import connect

    with connect(args.database_file, READ_ONLY) as conn:
        # One read-only snapshot: a build that publishes during the run changes nothing read.
        conn.isolation_level, conn.read_only = IsolationLevel.REPEATABLE_READ, True
        report = preview(conn, chosen(conn, args.limits, args.mode), args.kind)
    print(markdown(report))
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n")
    return 1 if report["problems"] else 0


COMMANDS = {"preview": (add_arguments, run)}
