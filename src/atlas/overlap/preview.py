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

The checks (exit 1 when one fails), the release gate's rules (OVERLAP-EST-15): the state's as_of
must be the head's (run it between builds), else nothing is compared. Then, per network window:

- Carried rows. A 7d or 30d overlap is counted once a UTC day and carried by the builds after
  it; one whose `as_of` is before the head's is reported "carried since <as_of>" and its counted
  and published shares are not compared, since the preview counts the head's newer IPs.
  `--strict` compares them too (within the range's tolerance below), for a run right after a
  recount. The report says how many rows were compared and how many were carried.
- Counted. The preview's count must equal the head's `counted` block when it has one, else its
  published share: exactly for a block counted at the head's own as_of, else within 0.001 for
  24 hours and 0.01 for longer ranges.
- Served (estimated mode). With a `counted` block, the published share must also equal the
  preview's served share, within the same difference, when the settings in force are the stored
  ones (mode and groups as parsed). With `--limits` or `--mode` giving other settings the run is
  a what-if: the served shares are shown, not checked, and the report's header says which.

Each pair of a network and a network limited in the range adds a pair row and its checks
(pairs.py), carried by the same rule; a served share may sit below its counted one by half an
IP of the row's pool.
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
    ("carried since", "carried"),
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


@dataclass(frozen=True)
class Gate:
    """What the checks compare (module docstring): the head's as_of; strict compares carried rows
    too; served compares the published share with the served one (the stored settings in force)."""

    as_of: datetime
    strict: bool = False
    served: bool = True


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


def carried_since(w: Window, as_of: datetime) -> str | None:
    """The overlap's as_of when the window is counted once a UTC day (above 24 hours) and was
    counted before the head, else None."""
    counted_at = w.overlap.get("as_of")
    if w.hours <= 24 or not counted_at or datetime.fromisoformat(counted_at) >= as_of:
        return None
    return counted_at


def tolerance(w: Window, gate: Gate) -> float | None:
    """The allowed difference of the window's shares; None for a carried one (not compared)."""
    if carried_since(w, gate.as_of) and not gate.strict:
        return None
    counted_at = w.overlap.get("as_of")
    fresh = counted_at and datetime.fromisoformat(counted_at) == gate.as_of
    return EXACT if fresh and w.overlap.get("counted") is not None else range_tolerance(w)


def _differs(where: str, value: tuple, reference: tuple, allowed: float) -> list[str]:
    """[the failed line] when value and reference, each (name, share), differ by more than
    allowed; two missing shares agree."""
    (name, share), (head, expected) = value, reference
    if expected is None and share is None:
        return []
    if expected is not None and share is not None and abs(expected - share) <= allowed:
        return []
    return [f"{where}: {name} {share} but {head} {expected} (allowed difference {allowed})"]


def window_problems(row: dict, w: Window, gate: Gate) -> list[str]:
    """Why the counted or served share differs from the head's (module docstring)."""
    allowed = tolerance(w, gate)
    if allowed is None:
        return []
    block, where = w.overlap.get("counted"), f"{w.provider} {w.kind} {w.label}"
    published = ("published", w.overlap.get("exclusive_share"))
    counted = ("counted", row["counted"])
    if block is None:
        return _differs(where, counted, published, allowed)
    found = _differs(where, counted, ("head counted", block.get("exclusive_share")), allowed)
    if gate.served:
        found += _differs(where, ("served", row["served"]), published, allowed)
    return found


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


def compare(windows, vectors, scope_of, settings, gate: Gate) -> tuple[list[dict], list[str], list]:
    """(the rows, the failed checks, the pair rows) of windows against vectors
    {hours: [(scopes, IPs)]}; each row and pair row names the as_of it was carried since."""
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
        rows[-1]["carried"] = carried_since(w, gate.as_of)
        problems += window_problems(rows[-1], w, gate)
    rank(rows, "exclusive_ips_published", "rank_before")
    rank(rows, "exclusive_ips_served", "rank_after")

    def pair_tolerance(w: Window) -> float | None:
        return None if tolerance(w, gate) is None else range_tolerance(w)

    pair_rows, pair_problems = pairs.compare(windows, combos, settings, pair_tolerance)
    since = {(w.provider, w.kind, w.label): carried_since(w, gate.as_of) for w in windows}
    for row in pair_rows:
        row["carried"] = since[row["provider"], row["kind"], row["range"]]
    return rows, problems + pair_problems, pair_rows


def chosen(conn, limits: Path | None, mode: str | None) -> tuple[estimate.Settings, bool]:
    """(the stored settings, with the limits file's groups and the mode given instead, whether
    they are the stored ones: mode and groups as parsed)."""
    stored = estimate.read(conn)
    if limits is None and mode is None:
        return stored, True
    groups = stored.groups
    if limits is not None:
        try:
            document = json.loads(limits.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            failure = f"cannot read {limits.name}: {type(exc).__name__}"
            raise estimate.LimitsError(failure) from None
        groups = estimate.check(document)
    settings = estimate.Settings(mode=mode or stored.mode, groups=tuple(groups))
    return settings, (settings.mode, settings.groups) == (stored.mode, stored.groups)


def preview(conn, settings: estimate.Settings, kind=None, strict=False, served=True) -> dict:
    """The report: settings, as_of, rows and failed checks ("problems"), read-only; strict and
    served as Gate's."""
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
    report |= {"vector_rows": 0, "strict": strict, "served_checked": served}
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
    found = compare(windows, vectors, scope_of, settings, Gate(as_of, strict, served))
    report["rows"], report["problems"], report["pairs"] = found
    rows = found[0] + found[2]
    report["carried"] = sum(row["carried"] is not None for row in rows)
    report["compared"] = len(rows) - (0 if strict else report["carried"])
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


def checks_line(report: dict) -> str:
    """Which checks ran: the served one (stored settings or a what-if) and the carried rows."""
    if report.get("served_checked", True):
        found = "Stored settings: published vs served checked"
    else:
        found = "What-if: published vs served shown only"
    found += f"; compared {report.get('compared', 0)} rows, {report.get('carried', 0)} carried"
    return found + (" (compared too: --strict)." if report.get("strict") else ".")


def markdown(report: dict) -> str:
    lines = [
        f"Overlap preview at {report['as_of']}: mode {report['mode']}, groups "
        f"{', '.join(report['groups']) or 'none'}; read {report['vector_rows']} vector rows in "
        f"{report.get('seconds', 0)} s.",
        checks_line(report),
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
    parser.add_argument(
        "--strict", action="store_true", help="also compare the carried 7d and 30d rows"
    )


def run(args) -> int:
    """Print the preview; exit 1 when a check fails. Never writes to the database."""
    from ..storage import connect

    with connect(args.database_file, READ_ONLY) as conn:
        # One read-only snapshot: a build that publishes during the run changes nothing read.
        conn.isolation_level, conn.read_only = IsolationLevel.REPEATABLE_READ, True
        settings, stored = chosen(conn, args.limits, args.mode)
        report = preview(conn, settings, args.kind, args.strict, stored)
    print(markdown(report))
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n")
    return 1 if report["problems"] else 0


COMMANDS = {"preview": (add_arguments, run)}
